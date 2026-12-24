"""Частичный возврат сторнирует комиссию пригласившего пропорционально (PostgreSQL).

Доля — по сумме возврата у провайдера, накопленной в ``transactions.refunded_kopeks``:
у получателя сторнировано ``floor(комиссия × возвращено / платёж)`` за все возвраты
вместе, возвраты на весь платёж — ровно 100%. Повтор уведомления не сторнирует снова,
параллельные возвраты одного платежа складываются.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select

from app.database.models import (
    Base,
    PaymentMethod,
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
    YooKassaPayment,
)
from app.services.payment.yookassa import YooKassaPaymentMixin
from app.services.referral_withdrawal_ledger import compute_referral_ledger
from tests.fixtures.postgres_db import postgres_sessions


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
PAYMENT = 30_000
COMMISSION = 2_999  # не делится на три: проверка округления


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr('app.services.payment.provider_refunds.alert_logger', MagicMock())
    monkeypatch.setattr('app.services.raffle.annul._kick', AsyncMock())


class _Service(YooKassaPaymentMixin):
    bot = None

    def __init__(self, refunds: dict[str, int]) -> None:
        async def info(refund_id: str):
            return {
                'id': refund_id,
                'payment_id': 'yk-pay-1',
                'status': 'succeeded',
                'amount_value': f'{refunds[refund_id] / 100:.2f}',
            }

        self.yookassa_service = SimpleNamespace(get_refund_info=info)


async def _seed(db) -> SimpleNamespace:
    inviter = User(id=1, telegram_id=900_001, first_name='Inviter', language='ru', balance_kopeks=COMMISSION)
    payer = User(id=2, telegram_id=900_002, first_name='Payer', language='ru', balance_kopeks=PAYMENT)
    db.add_all([inviter, payer])
    await db.flush()
    payer.referred_by_id = inviter.id
    deposit = Transaction(
        user_id=payer.id,
        type=TransactionType.DEPOSIT.value,
        amount_kopeks=PAYMENT,
        description='deposit',
        payment_method=PaymentMethod.YOOKASSA.value,
        external_id='yk-pay-1',
        is_completed=True,
    )
    db.add(deposit)
    await db.flush()
    db.add(
        Transaction(
            user_id=inviter.id,
            type=TransactionType.REFERRAL_REWARD.value,
            amount_kopeks=COMMISSION,
            description='commission',
            is_completed=True,
        )
    )
    db.add(
        ReferralEarning(
            user_id=inviter.id,
            referral_id=payer.id,
            amount_kopeks=COMMISSION,
            reason='referral_commission_topup',
            source_transaction_id=deposit.id,
        )
    )
    db.add(
        YooKassaPayment(
            user_id=payer.id,
            yookassa_payment_id='yk-pay-1',
            amount_kopeks=PAYMENT,
            currency='RUB',
            status='succeeded',
            is_paid=True,
            transaction_id=deposit.id,
        )
    )
    await db.commit()
    return SimpleNamespace(inviter_id=inviter.id, payer_id=payer.id, deposit_id=deposit.id)


async def _refund(db, refunds: dict[str, int], refund_id: str) -> None:
    event = {'event': 'refund.succeeded', 'object': {'id': refund_id}}
    assert await _Service(refunds).process_yookassa_refund_webhook(db, event) is True


async def _state(db, seed) -> SimpleNamespace:
    await db.rollback()
    earnings = (
        await db.execute(
            select(ReferralEarning.amount_kopeks, ReferralEarning.reversed_at.is_not(None)).order_by(ReferralEarning.id)
        )
    ).all()
    clawbacks = (
        (
            await db.execute(
                select(Transaction.amount_kopeks)
                .where(Transaction.user_id == seed.inviter_id, Transaction.amount_kopeks < 0)
                .order_by(Transaction.id)
            )
        )
        .scalars()
        .all()
    )
    return SimpleNamespace(
        active=sum(amount for amount, reversed_ in earnings if not reversed_),
        reversed=sum(amount for amount, reversed_ in earnings if reversed_),
        rows=len(earnings),
        clawbacks=list(clawbacks),
        inviter_balance=await db.scalar(select(User.balance_kopeks).where(User.id == seed.inviter_id)),
        refunded=await db.scalar(select(Transaction.refunded_kopeks).where(Transaction.id == seed.deposit_id)),
    )


async def test_single_partial_refund_reverses_the_same_share(postgres_database):
    refunds = {'rf-1': 10_000}
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db)
        await _refund(db, refunds, 'rf-1')

        state = await _state(db, seed)
        assert state.refunded == 10_000
        assert (state.reversed, state.active) == (999, 2_000)  # floor(2999 / 3)
        assert state.clawbacks == [-999]
        assert state.inviter_balance == COMMISSION - 999
        payer_refunds = (
            await db.execute(select(Transaction.amount_kopeks).where(Transaction.type == TransactionType.REFUND.value))
        ).all()
        assert payer_refunds == [(-10_000,)]


async def test_partials_summing_to_full_reverse_exactly_the_whole_commission(postgres_database):
    refunds = {'rf-1': 10_000, 'rf-2': 10_000, 'rf-3': 10_000}
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db)
        steps = []
        for refund_id in refunds:
            await _refund(db, refunds, refund_id)
            state = await _state(db, seed)
            steps.append((state.refunded, state.reversed, state.active))

        assert steps == [(10_000, 999, 2_000), (20_000, 1_999, 1_000), (30_000, COMMISSION, 0)]
        assert state.clawbacks == [-999, -1_000, -1_000]
        assert state.inviter_balance == 0
        # История строк сохраняет всю комиссию: действующая часть + сторнированные.
        assert await db.scalar(select(func.sum(ReferralEarning.amount_kopeks))) == COMMISSION
        # Реферальный остаток к выводу после всех сторно — ноль, а не «минус лишнее».
        ledger = await compute_referral_ledger(db, seed.inviter_id, hold_days=0)
        assert (ledger.matured, ledger.debt) == (0, 0)


async def test_ledger_after_one_partial_keeps_the_unreversed_part_withdrawable(postgres_database):
    refunds = {'rf-1': 10_000}
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db)
        await _refund(db, refunds, 'rf-1')
        await db.rollback()
        ledger = await compute_referral_ledger(db, seed.inviter_id, hold_days=0)
        assert (ledger.matured, ledger.debt) == (2_000, 0)


async def test_duplicate_refund_notification_reverses_once(postgres_database):
    refunds = {'rf-1': 10_000}
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db)
        await _refund(db, refunds, 'rf-1')
        await _refund(db, refunds, 'rf-1')

        state = await _state(db, seed)
        assert state.refunded == 10_000
        assert (state.reversed, state.clawbacks) == (999, [-999])


async def test_concurrent_partial_refunds_accumulate(postgres_database):
    refunds = {'rf-1': 10_000, 'rf-2': 5_000}
    async with postgres_sessions(postgres_database, TABLES, count=3) as (seed_db, a, b):
        seed = await _seed(seed_db)
        await asyncio.wait_for(
            asyncio.gather(_refund(a, refunds, 'rf-1'), _refund(b, refunds, 'rf-2')),
            20,
        )

        state = await _state(seed_db, seed)
        assert state.refunded == 15_000
        assert state.reversed == COMMISSION * 15_000 // PAYMENT  # 1499, в каком бы порядке ни пришли
        assert sum(state.clawbacks) == -state.reversed
        assert await seed_db.scalar(select(User.balance_kopeks).where(User.id == seed.payer_id)) == PAYMENT - 15_000


async def test_full_refund_after_partial_reverses_the_rest(postgres_database):
    refunds = {'rf-1': 10_000, 'rf-2': 25_000}  # второй больше остатка: доля упирается в платёж
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db)
        await _refund(db, refunds, 'rf-1')
        await _refund(db, refunds, 'rf-2')

        state = await _state(db, seed)
        assert state.refunded == PAYMENT
        assert (state.reversed, state.active) == (COMMISSION, 0)
        assert state.clawbacks == [-999, -2_000]


async def test_dispute_after_partial_refund_reverses_everything_and_restore_keeps_it(postgres_database):
    from app.services.payment_refund_share import clear_source_refund
    from app.services.referral_commission_ledger import mark_deposit_disputed, restore_referral_commissions

    refunds = {'rf-1': 10_000}
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db)
        await _refund(db, refunds, 'rf-1')
        await mark_deposit_disputed(db, seed.deposit_id, reason='chargeback')

        state = await _state(db, seed)
        assert (state.reversed, state.active) == (COMMISSION, 0)

        # Отмена возврата у провайдера не снимает оспаривание: сторно остаётся.
        await clear_source_refund(db, seed.deposit_id)
        await restore_referral_commissions(db, seed.deposit_id)
        await db.commit()
        state = await _state(db, seed)
        assert (state.reversed, state.active) == (COMMISSION, 0)


async def test_restore_after_partial_refund_returns_the_reversed_share(postgres_database):
    from app.services.payment_refund_share import clear_source_refund
    from app.services.referral_commission_ledger import restore_referral_commissions

    refunds = {'rf-1': 10_000}
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db)
        await _refund(db, refunds, 'rf-1')
        await clear_source_refund(db, seed.deposit_id)
        await restore_referral_commissions(db, seed.deposit_id)
        await db.commit()

        state = await _state(db, seed)
        assert (state.refunded, state.reversed, state.active) == (0, 0, COMMISSION)
        assert state.inviter_balance == COMMISSION
