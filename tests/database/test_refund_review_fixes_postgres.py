"""Возвраты: порядок блокировок, частичный возврат во время заморозки, начисление после
возврата, счёт выплат и бэкфилл 0158 (PostgreSQL).
"""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import (
    Base,
    CasheraPayment,
    HeleketPayment,
    PaymentMethod,
    RaffleDrawEntry,
    RafflePaymentAward,
    RafflePrize,
    RaffleTicket,
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
    YooKassaPayment,
)
from app.services.payment.yookassa import YooKassaPaymentMixin
from app.services.payment_refund_share import RefundShare, record_source_refund
from app.services.raffle import annul, freeze
from app.services.referral_commission_ledger import (
    REVERSAL_REASON_PAYMENT_REFUND,
    credit_referral_commission,
    reverse_referral_commissions,
)
from tests.fixtures.postgres_db import postgres_engine, postgres_sessions
from tests.services.raffle._support import NOW, make_raffle, make_tx, user


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
ROOT = Path(__file__).resolve().parents[2]
TIMEOUT = 20


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr('app.services.payment.provider_refunds.alert_logger', MagicMock())

    async def no_kick(transaction_id):
        return None

    monkeypatch.setattr(annul, '_kick', no_kick)


async def _waiters(observer, count: int, timeout: float = 5.0) -> None:
    """Ждёт, пока ``count`` сессий встанут в очередь за блокировкой."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        found = (await observer.execute(query)).scalar() or 0
        await observer.rollback()
        if found >= count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f'за {timeout} с в очереди за блокировкой не оказалось {count} сессий')


async def _seed_referral(db, *, amount=30_000):
    db.add_all([User(id=1, telegram_id=1, first_name='Payer', balance_kopeks=amount), User(id=2, telegram_id=2)])
    await db.flush()
    deposit = Transaction(
        user_id=1,
        type=TransactionType.DEPOSIT.value,
        amount_kopeks=amount,
        description='deposit',
        payment_method=PaymentMethod.YOOKASSA.value,
        external_id='yk-pay-1',
        is_completed=True,
    )
    db.add(deposit)
    await db.flush()
    db.add(
        YooKassaPayment(
            user_id=1,
            yookassa_payment_id='yk-pay-1',
            amount_kopeks=amount,
            currency='RUB',
            status='succeeded',
            is_paid=True,
            transaction_id=deposit.id,
        )
    )
    await db.commit()
    return deposit.id


# --- 1. Порядок блокировок Transaction → User -------------------------------------------


async def test_refund_waits_for_source_before_payer_so_fk_writers_do_not_deadlock(postgres_database):
    """Начисление (комиссия, билеты, «надгробие») держит платёж FOR SHARE и пишет строку с FK
    на плательщика. Возврат, взявший плательщика FOR UPDATE раньше платежа, дал бы взаимоблокировку.
    """

    class _Service(YooKassaPaymentMixin):
        bot = None
        yookassa_service = SimpleNamespace(
            get_refund_info=AsyncMock(
                return_value={'id': 'rf-1', 'payment_id': 'yk-pay-1', 'status': 'succeeded', 'amount_value': '100.00'}
            )
        )

    async with postgres_sessions(postgres_database, TABLES, count=3) as (writer, refund, observer):
        deposit_id = await _seed_referral(writer)

        await writer.execute(select(Transaction.id).where(Transaction.id == deposit_id).with_for_update(read=True))
        refunding = asyncio.create_task(
            _Service().process_yookassa_refund_webhook(refund, {'event': 'refund.succeeded', 'object': {'id': 'rf-1'}})
        )
        await _waiters(observer, 1)  # возврат ждёт строку платежа и плательщика ещё не держит
        writer.add(
            ReferralEarning(
                user_id=2,
                referral_id=1,  # FK на плательщика: KEY SHARE
                amount_kopeks=3_000,
                reason='referral_commission_topup',
                source_transaction_id=deposit_id,
            )
        )
        await asyncio.wait_for(writer.commit(), TIMEOUT)
        assert await asyncio.wait_for(refunding, TIMEOUT) is True

        await writer.rollback()
        assert await writer.scalar(select(User.balance_kopeks).where(User.id == 1)) == 20_000
        # Комиссия, записанная до возврата, сторнирована на его долю: 3000 × 10000/30000.
        reversed_ = await writer.scalar(
            select(func.sum(ReferralEarning.amount_kopeks)).where(ReferralEarning.reversed_at.is_not(None))
        )
        assert reversed_ == 1_000


# --- 2. Частичный возврат во время заморозки ---------------------------------------------


async def test_partial_refund_processed_during_freeze_trims_the_award_the_freeze_inserts(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=5) as (seed, holder, freezer, refund, observer):
        seed.add(user(1))
        await seed.commit()
        raffle = await make_raffle(seed, thresholds=((10_000, 1), (20_000, 3)))
        raffle_id = raffle.id
        seed.add(RafflePrize(raffle_id=raffle_id, position=0, title_i18n={'ru': 'P'}, quantity=1))
        await seed.commit()
        tx = await make_tx(seed, 1, 30_000, external_id='fz-1', paid_at=NOW - timedelta(days=3))
        tx_id = tx.id

        # Заморозка возьмёт розыгрыш FOR UPDATE и встанет на вставке начисления (FK на User 1).
        await holder.execute(select(User.id).where(User.id == 1).with_for_update())

        async def do_freeze():
            await freeze.freeze_raffle(freezer, raffle_id, actor_user_id=None)
            await freezer.commit()

        freezing = asyncio.create_task(do_freeze())
        await _waiters(observer, 1)

        # Частичный возврат коммитится, пока заморозка не закоммичена (она прочитала долю 0).
        await record_source_refund(refund, tx_id, 15_000)
        await annul.safe_annul_for_transaction(refund, tx_id, reason='payment_refund')
        await refund.commit()

        maker = async_sessionmaker(seed.bind, expire_on_commit=False, autoflush=False)
        processing = asyncio.create_task(annul.process_annul_requests(session_factory=maker))
        await _waiters(observer, 2)  # обработчик ждёт розыгрыш окна, а не пропускает его

        await holder.commit()
        await asyncio.wait_for(freezing, TIMEOUT)
        assert await asyncio.wait_for(processing, TIMEOUT) == 1

        await seed.rollback()
        tickets = (
            await seed.execute(
                select(RaffleTicket.id, RaffleTicket.status)
                .join(RafflePaymentAward, RafflePaymentAward.id == RaffleTicket.award_id)
                .where(RafflePaymentAward.transaction_id == tx_id)
                .order_by(RaffleTicket.id)
            )
        ).all()
        assert [status for _, status in tickets] == ['active', 'annulled', 'annulled']
        excluded = dict(
            (
                await seed.execute(
                    select(RaffleDrawEntry.ticket_id, RaffleDrawEntry.excluded_at.is_not(None)).where(
                        RaffleDrawEntry.raffle_id == raffle_id
                    )
                )
            ).all()
        )
        assert excluded == {ticket_id: status == 'annulled' for ticket_id, status in tickets}


# --- 3. Начисление комиссии после возврата ----------------------------------------------


async def _credit(db, deposit_id, amount=3_000):
    inviter = await db.get(User, 2)
    return await credit_referral_commission(
        db,
        recipient=inviter,
        referral_id=1,
        amount_kopeks=amount,
        description='Комиссия',
        reason='referral_commission_topup',
        campaign_id=None,
        source_transaction_id=deposit_id,
    )


async def _earnings(db):
    await db.rollback()
    rows = (await db.execute(select(ReferralEarning.amount_kopeks, ReferralEarning.reversed_at.is_not(None)))).all()
    return sorted((int(amount), bool(reversed_)) for amount, reversed_ in rows)


async def test_commission_after_partial_refund_credits_the_rest_and_later_refunds_stack(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        deposit_id = await _seed_referral(db)
        await record_source_refund(db, deposit_id, 10_000)
        await db.commit()

        credit = await _credit(db, deposit_id)
        assert credit and credit.credited_kopeks == 2_000  # о зачисленном остатке и сообщают
        assert await _earnings(db) == [(1_000, True), (2_000, False)]
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 2)) == 2_000

        # Следующий возврат: доля от всей награды (3000 × 20000/30000 = 2000), сторно — только прирост.
        share = await record_source_refund(db, deposit_id, 10_000)
        reversal = await reverse_referral_commissions(
            db, deposit_id, reason=REVERSAL_REASON_PAYMENT_REFUND, share=share
        )
        await db.commit()
        assert reversal.reversed_kopeks == 1_000
        assert sum(amount for amount, reversed_ in await _earnings(db) if reversed_) == 2_000
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 2)) == 1_000


async def test_commission_after_full_refund_is_refused_and_bonus_gate_says_why(postgres_database):
    from app.services.referral_diagnostics_service import ReferralDiagnosticsService

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        deposit_id = await _seed_referral(db)
        await record_source_refund(db, deposit_id, 30_000)
        await db.commit()

        credit = await _credit(db, deposit_id)
        assert not credit and credit.refused == 'refunded'  # ожидаемый отказ, не ошибка
        assert await _earnings(db) == []
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 2)) == 0
        deposit = await db.get(Transaction, deposit_id)
        assert await ReferralDiagnosticsService._bonus_gate(db, deposit) == 'Пополнение возвращено'


# --- 4. Счёт выплат, а не строк ---------------------------------------------------------


async def test_split_rows_of_a_partial_refund_count_as_one_payment(postgres_database):
    from app.database.crud.referral import get_commission_payment_count
    from app.services.referral_reward_service import count_level_payments

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        deposit_id = await _seed_referral(db)
        assert await _credit(db, deposit_id)
        share = await record_source_refund(db, deposit_id, 10_000)
        await reverse_referral_commissions(db, deposit_id, reason=REVERSAL_REASON_PAYMENT_REFUND, share=share)
        await db.commit()
        assert await db.scalar(select(func.count(ReferralEarning.id))) == 2  # разбитая строка

        assert await get_commission_payment_count(db, 2, 1) == 1
        assert await count_level_payments(db, 2, 1, 1) == 1
        assert isinstance(share, RefundShare)


# --- Бэкфилл 0158 -----------------------------------------------------------------------


def _migration():
    path = ROOT / 'migrations' / 'alembic' / 'versions' / '0158_partial_refund_shares.py'
    spec = importlib.util.spec_from_file_location('migration_0158_backfill', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_migration_0158_backfills_only_reconstructible_full_refunds(postgres_database):
    migration = _migration()
    async with postgres_engine(postgres_database, TABLES) as engine:
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as db:
            db.add(User(id=1, telegram_id=1))
            await db.flush()

            def deposit(method, external_id, amount=10_000):
                return Transaction(
                    user_id=1,
                    type=TransactionType.DEPOSIT.value,
                    amount_kopeks=amount,
                    description='d',
                    payment_method=method,
                    external_id=external_id,
                    is_completed=True,
                )

            cashera, heleket, yookassa, untouched = (
                deposit('cashera', 'c-1'),
                deposit('heleket', 'h-1'),
                deposit('yookassa', 'y-1'),
                deposit('cashera', 'c-2'),
            )
            db.add_all([cashera, heleket, yookassa, untouched])
            await db.flush()
            db.add_all(
                [
                    CasheraPayment(
                        user_id=1,
                        order_id='c-1',
                        amount_kopeks=10_000,
                        metadata_json={'reversal': {'kind': 'refunded'}},
                        transaction_id=cashera.id,
                    ),
                    CasheraPayment(
                        user_id=1, order_id='c-2', amount_kopeks=10_000, metadata_json={}, transaction_id=untouched.id
                    ),
                    HeleketPayment(
                        user_id=1,
                        uuid='hel-1',
                        order_id='h-1',
                        amount='100.00',
                        currency='RUB',
                        status='refund_paid',
                        transaction_id=heleket.id,
                    ),
                    Transaction(
                        user_id=1,
                        type=TransactionType.REFUND.value,
                        amount_kopeks=-4_000,  # списано меньше: на балансе не хватило
                        description='r',
                        payment_method='heleket',
                        external_id='heleket_refund:hel-1',
                        is_completed=True,
                    ),
                    Transaction(
                        user_id=1,
                        type=TransactionType.REFUND.value,
                        amount_kopeks=-5_000,
                        description='Возврат платежа YooKassa y-1',
                        payment_method='yookassa',
                        external_id='yk_refund:rf-1',
                        is_completed=True,
                    ),
                ]
            )
            await db.commit()
            ids = {'cashera': cashera.id, 'heleket': heleket.id, 'yookassa': yookassa.id, 'untouched': untouched.id}

        async with engine.begin() as connection:

            def run(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()
                    migration.upgrade()
                return dict(sync.execute(sa.text('SELECT id, refunded_kopeks FROM transactions')).all())

            refunded = await connection.run_sync(run)

        assert refunded[ids['cashera']] == 10_000
        assert refunded[ids['heleket']] == 10_000  # весь счёт, а не списанные 4000
        assert refunded[ids['yookassa']] == 0  # сумму возврата по REFUND не восстановить
        assert refunded[ids['untouched']] == 0


# --- Уведомления и бонус приглашённому после возврата -----------------------------------


def _legacy_scheme(monkeypatch, **overrides):
    from app.config import settings

    values = {
        'REFERRAL_PROGRAM_ENABLED': True,
        'REFERRAL_REWARD_SCHEME': 'legacy',
        'REFERRAL_COMMISSION_PERCENT': 10,
        'REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT': None,
        'REFERRAL_RECURRING_COMMISSION_TIERS': '',
        'REFERRAL_MINIMUM_TOPUP_KOPEKS': 1_000,
        'REFERRAL_FIRST_TOPUP_BONUS_KOPEKS': 5_000,
        'REFERRAL_INVITER_BONUS_KOPEKS': 0,
        'REFERRAL_MAX_COMMISSION_PAYMENTS': 0,
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setattr(settings, key, value, raising=False)


async def _first_topup(db, monkeypatch, refunded_kopeks):
    from app.services import referral_service

    deposit_id = await _seed_referral(db)
    payer = await db.get(User, 1)
    payer.referred_by_id = 2
    await db.commit()
    await record_source_refund(db, deposit_id, refunded_kopeks)
    await db.commit()

    notify = AsyncMock()
    log = MagicMock()
    monkeypatch.setattr(referral_service, 'send_referral_notification', notify)
    monkeypatch.setattr(referral_service, 'logger', log)
    bot = MagicMock()
    await referral_service.process_referral_topup(db, 1, 30_000, bot, source_transaction_id=deposit_id)
    await db.rollback()
    return notify, log


async def test_notification_quotes_the_credited_remainder_after_partial_refund(postgres_database, monkeypatch):
    _legacy_scheme(monkeypatch)
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        notify, log = await _first_topup(db, monkeypatch, 10_000)

        inviter_amounts = [call.kwargs['bonus_kopeks'] for call in notify.await_args_list if call.args[1] is not None]
        # Комиссия 10% с 30 000 = 3000; треть платежа возвращена — зачислено и сообщено 2000.
        assert 2_000 in inviter_amounts and 3_000 not in inviter_amounts
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 2)) == 2_000
        log.error.assert_not_called()


async def test_full_refund_before_credit_refuses_both_bonuses_without_error_logs(postgres_database, monkeypatch):
    _legacy_scheme(monkeypatch)
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        notify, log = await _first_topup(db, monkeypatch, 30_000)

        assert await db.scalar(select(User.balance_kopeks).where(User.id == 2)) == 0
        # Бонус приглашённому за возвращённое пополнение не зачислен.
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == 30_000
        notify.assert_not_awaited()
        log.error.assert_not_called()
