"""Реферальная комиссия: связь с платежом, сторно, оспоренный платёж, созревание.

* Начисление пригласившему ссылается на платёж приглашённого (source_transaction_id),
  а деньги, транзакция и строка ledger'а фиксируются одним commit.
* Сторно по платежу помечает начисления и списывает с кошелька не больше остатка;
  сторнированное больше не входит ни в «заработано», ни в доступное к выводу.
* Админ может пометить внешний платёж оспоренным — это то же сторно, идемпотентно.
* Выключенная программа и тестовый платёж наград не дают.
* Начисления моложе REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS тратятся, но не выводятся.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

import app.services.payment.common as payment_common
from app.config import settings
from app.database.crud import referral as referral_crud, transaction as transaction_crud
from app.database.models import (
    Base,
    ReferralEarning,
    ReferralRewardType,
    Transaction,
    TransactionType,
    User,
)
from app.localization.texts import get_texts
from app.services import manual_topup_service, referral_reward_service, referral_service
from app.services.referral_commission_ledger import (
    REVERSAL_REASON_PAYMENT_DISPUTED,
    REVERSAL_REASON_PAYMENT_REFUND,
    DepositNotFoundError,
    NotADepositError,
    credit_referral_commission,
    mark_deposit_disputed,
    reverse_referral_commissions,
)
from app.services.referral_withdrawal_service import referral_withdrawal_service
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)
GRAND, PARTNER, REFEREE = 1, 2, 3


@pytest.fixture(autouse=True)
def referral_on(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS', 0)
    monkeypatch.setattr(transaction_crud, 'emit_transaction_side_effects', AsyncMock())


async def _seed(db, *, partner_balance: int = 0, grand_balance: int = 0) -> None:
    db.add_all(
        [
            User(id=GRAND, telegram_id=1001, first_name='Grand', language='ru', balance_kopeks=grand_balance),
            User(
                id=PARTNER,
                telegram_id=1002,
                first_name='Partner',
                language='ru',
                balance_kopeks=partner_balance,
                referred_by_id=GRAND,
            ),
            User(id=REFEREE, telegram_id=1003, first_name='Referee', language='ru', referred_by_id=PARTNER),
        ]
    )
    await db.commit()


async def _payment(db, *, type_: TransactionType = TransactionType.DEPOSIT, method: str | None = 'yookassa') -> int:
    payment = Transaction(
        user_id=REFEREE,
        type=type_.value,
        amount_kopeks=100_000,
        description='payment',
        payment_method=method,
        is_completed=True,
    )
    db.add(payment)
    await db.commit()
    return payment.id


def _earning(
    source_id: int | None,
    *,
    user_id: int = PARTNER,
    amount: int = 10_000,
    reason: str = 'referral_commission_topup',
    **extra,
) -> ReferralEarning:
    return ReferralEarning(
        user_id=user_id,
        referral_id=REFEREE,
        amount_kopeks=amount,
        reason=reason,
        source_transaction_id=source_id,
        created_at=datetime.now(UTC) - timedelta(days=60),
        **extra,
    )


async def _balance(db, user_id: int) -> int:
    return await db.scalar(select(User.balance_kopeks).where(User.id == user_id))


# --- зачисление ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_credit_writes_money_transaction_and_linked_earning(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, partner_balance=500)
        source_id = await _payment(db)
        partner = await db.get(User, PARTNER)

        ok = await credit_referral_commission(
            db,
            recipient=partner,
            referral_id=REFEREE,
            amount_kopeks=2_500,
            description='Комиссия 25% с пополнения Referee',
            reason='referral_commission_topup',
            campaign_id=None,
            source_transaction_id=source_id,
        )

        assert ok and ok.credited_kopeks == 2500
        assert await _balance(db, PARTNER) == 3_000
        reward = (
            await db.execute(select(Transaction).where(Transaction.type == TransactionType.REFERRAL_REWARD.value))
        ).scalar_one()
        assert (reward.user_id, reward.amount_kopeks) == (PARTNER, 2_500)
        earning = (await db.execute(select(ReferralEarning))).scalar_one()
        assert (earning.user_id, earning.amount_kopeks, earning.source_transaction_id) == (PARTNER, 2_500, source_id)
        transaction_crud.emit_transaction_side_effects.assert_awaited_once()


@pytest.mark.asyncio
async def test_credit_failure_leaves_neither_money_nor_earning(monkeypatch) -> None:
    monkeypatch.setattr(referral_crud, 'create_referral_earning', AsyncMock(side_effect=RuntimeError('db down')))
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, partner_balance=500)
        partner = await db.get(User, PARTNER)

        ok = await credit_referral_commission(
            db,
            recipient=partner,
            referral_id=REFEREE,
            amount_kopeks=2_500,
            description='commission',
            reason='referral_commission_topup',
            campaign_id=None,
            source_transaction_id=None,
        )

        assert not ok and ok.refused is None  # сбой, а не ожидаемый отказ
        assert await _balance(db, PARTNER) == 500
        assert (await db.execute(select(Transaction))).scalars().all() == []
        transaction_crud.emit_transaction_side_effects.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_topup_commission_references_the_deposit(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'legacy')
    monkeypatch.setattr(settings, 'REFERRAL_COMMISSION_PERCENT', 25)
    monkeypatch.setattr(manual_topup_service, 'emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr(manual_topup_service, '_notify_admins', AsyncMock())
    monkeypatch.setattr(payment_common, 'send_cart_notification_after_topup', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        referee = await db.get(User, REFEREE)

        result = await manual_topup_service.credit_manual_topup(
            db, referee, 500_000, description='topup', bot=None, notify_user=False, apply_topup_bonuses=True
        )

        money = (
            (
                await db.execute(
                    select(ReferralEarning).where(ReferralEarning.user_id == PARTNER, ReferralEarning.amount_kopeks > 0)
                )
            )
            .scalars()
            .all()
        )
        assert money
        assert {earning.source_transaction_id for earning in money} == {result.transaction.id}


# --- выключенная программа и тестовый платёж ----------------------------------------


@pytest.mark.asyncio
async def test_disabled_program_grants_nothing_but_records_first_topup(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', False)
    monkeypatch.setattr(settings, 'REFERRAL_MINIMUM_TOPUP_KOPEKS', 10_000)
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        source_id = await _payment(db)

        assert await referral_service.process_referral_topup(db, REFEREE, 100_000, source_transaction_id=source_id)

        assert (await db.execute(select(ReferralEarning))).scalars().all() == []
        assert await _balance(db, PARTNER) == 0
        # Первое пополнение засчитано: после включения программы бонус за него не придёт.
        assert (await db.get(User, REFEREE)).has_made_first_topup is True


@pytest.mark.asyncio
async def test_test_payment_grants_nothing(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'legacy')
    monkeypatch.setattr(settings, 'REFERRAL_COMMISSION_PERCENT', 25)
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        source_id = await _payment(db)

        assert await referral_service.process_referral_topup(
            db, REFEREE, 100_000, source_transaction_id=source_id, is_test_payment=True
        )

        assert (await db.execute(select(ReferralEarning))).scalars().all() == []
        assert await _balance(db, PARTNER) == 0
        assert (await db.get(User, REFEREE)).has_made_first_topup is False


@pytest.mark.asyncio
async def test_level_rewards_are_not_granted_with_program_disabled(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', False)
    build = AsyncMock(return_value=['component'])
    monkeypatch.setattr(referral_reward_service, 'build_reward_components', build)
    referee = User(id=REFEREE, telegram_id=1003, referred_by_id=PARTNER)

    outcomes = await referral_reward_service.award_referral_rewards(
        AsyncMock(), referee, event='topup', topup_amount_kopeks=100_000, source_transaction_id=5
    )

    assert outcomes == []
    build.assert_not_awaited()


# --- сторно -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reversal_debits_up_to_balance_and_marks_earnings(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, partner_balance=50_000, grand_balance=1_000)
        source_id = await _payment(db)
        other_id = await _payment(db)
        db.add_all(
            [
                _earning(source_id, amount=10_000),
                _earning(source_id, user_id=GRAND, amount=3_000, level=2),
                _earning(other_id, amount=7_000),
                _earning(
                    source_id,
                    amount=0,
                    reward_type=ReferralRewardType.DAYS.value,
                    days_granted=7,
                ),
            ]
        )
        await db.commit()

        result = await reverse_referral_commissions(db, source_id, reason=REVERSAL_REASON_PAYMENT_REFUND)
        await db.commit()

        assert (result.earnings_reversed, result.reversed_kopeks) == (2, 13_000)
        # У второго уровня в кошельке 1000 — списываем их, недостача 2000 не уводит баланс в минус.
        assert (result.debited_kopeks, result.shortfall_kopeks) == (11_000, 2_000)
        assert await _balance(db, PARTNER) == 40_000
        assert await _balance(db, GRAND) == 0

        reversals = (
            (await db.execute(select(Transaction).where(Transaction.amount_kopeks < 0).order_by(Transaction.user_id)))
            .scalars()
            .all()
        )
        assert [(t.user_id, t.amount_kopeks, t.type, t.description) for t in reversals] == [
            (GRAND, -1_000, TransactionType.REFERRAL_REWARD.value, f'Сторно комиссии по платежу #{source_id}'),
            (PARTNER, -10_000, TransactionType.REFERRAL_REWARD.value, f'Сторно комиссии по платежу #{source_id}'),
        ]

        earnings = {(e.source_transaction_id, e.reward_type, e.amount_kopeks): e for e in await _all_earnings(db)}
        assert earnings[(source_id, 'money', 10_000)].reversal_reason == REVERSAL_REASON_PAYMENT_REFUND
        assert earnings[(source_id, 'money', 3_000)].reversed_at is not None
        assert earnings[(other_id, 'money', 7_000)].reversed_at is None
        assert earnings[(source_id, 'days', 0)].reversed_at is None

        # Сторнированное не входит ни в «заработано», ни в доступное к выводу.
        assert await referral_withdrawal_service.get_total_referral_earnings(db, PARTNER) == 7_000
        assert await referral_withdrawal_service.get_withdrawable_earnings(db, PARTNER) == (7_000, 0)

        # Повторное сторно по тому же платежу ничего не списывает.
        again = await reverse_referral_commissions(db, source_id, reason=REVERSAL_REASON_PAYMENT_REFUND)
        await db.commit()
        assert (again.earnings_reversed, again.debited_kopeks) == (0, 0)
        assert await _balance(db, PARTNER) == 40_000


async def _all_earnings(db) -> list[ReferralEarning]:
    return list((await db.execute(select(ReferralEarning).execution_options(populate_existing=True))).scalars().all())


# --- оспоренный платёж ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_disputed_deposit_reverses_commission_once(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, partner_balance=4_000)
        source_id = await _payment(db)
        db.add(_earning(source_id, amount=10_000))
        await db.commit()

        outcome = await mark_deposit_disputed(db, source_id, user_id=REFEREE, reason='chargeback from bank')

        assert outcome.already_disputed is False
        assert outcome.transaction.disputed_at is not None
        assert outcome.transaction.dispute_reason == 'chargeback from bank'
        assert (outcome.reversal.debited_kopeks, outcome.reversal.shortfall_kopeks) == (4_000, 6_000)
        earning = (await _all_earnings(db))[0]
        assert earning.reversal_reason == REVERSAL_REASON_PAYMENT_DISPUTED
        assert await _balance(db, PARTNER) == 0

        repeat = await mark_deposit_disputed(db, source_id, user_id=REFEREE)
        assert repeat.already_disputed is True
        assert repeat.reversal.earnings_reversed == 0
        assert outcome.transaction.dispute_reason == 'chargeback from bank'


@pytest.mark.asyncio
async def test_direct_provider_subscription_payment_can_be_disputed(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        source_id = await _payment(db, type_=TransactionType.SUBSCRIPTION_PAYMENT, method='telegram_stars')

        outcome = await mark_deposit_disputed(db, source_id)

        assert outcome.transaction.disputed_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('type_', 'method'),
    [
        (TransactionType.SUBSCRIPTION_PAYMENT, 'balance'),
        (TransactionType.SUBSCRIPTION_PAYMENT, None),
        (TransactionType.REFERRAL_REWARD, None),
        (TransactionType.WITHDRAWAL, None),
    ],
)
async def test_only_external_payment_can_be_disputed(monkeypatch, type_, method) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        transaction_id = await _payment(db, type_=type_, method=method)

        with pytest.raises(NotADepositError):
            await mark_deposit_disputed(db, transaction_id)


@pytest.mark.asyncio
async def test_dispute_of_missing_or_foreign_payment_is_not_found(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        source_id = await _payment(db)

        with pytest.raises(DepositNotFoundError):
            await mark_deposit_disputed(db, 999)
        with pytest.raises(DepositNotFoundError):
            await mark_deposit_disputed(db, source_id, user_id=PARTNER)


# --- созревание и тестовые начисления -----------------------------------------------


@pytest.mark.asyncio
async def test_fresh_earnings_mature_before_withdrawal(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS', 14)
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, partner_balance=150_000)
        fresh = _earning(None, amount=50_000)
        fresh.created_at = datetime.now(UTC) - timedelta(days=2)
        db.add_all([_earning(None, amount=100_000), fresh])
        await db.commit()

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)

        assert stats['total_earned'] == 150_000
        assert (stats['withdrawable_earned'], stats['maturing'], stats['earning_hold_days']) == (100_000, 50_000, 14)
        assert stats['available_referral'] == 100_000

        rendered = referral_withdrawal_service.format_balance_stats_for_user(stats, get_texts('ru'))
        assert 'Созревает' in rendered
        assert '14' in rendered

        monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS', 0)
        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert (stats['withdrawable_earned'], stats['maturing'], stats['available_referral']) == (150_000, 0, 150_000)


@pytest.mark.asyncio
async def test_admin_test_earning_is_not_withdrawable(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, partner_balance=100_000)
        db.add(_earning(None, amount=100_000, reason='test_earning'))
        await db.commit()

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)

        assert stats['total_earned'] == 100_000
        assert stats['withdrawable_earned'] == 0
        assert stats['available_referral'] == 0
