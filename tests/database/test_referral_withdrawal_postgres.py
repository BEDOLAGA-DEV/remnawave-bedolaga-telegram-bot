"""Заявки на вывод и сторно комиссии на настоящем PostgreSQL: блокировки и схема.

SQLite игнорирует ``FOR UPDATE``, поэтому конкурентные решения по заявке
проверяются здесь: две сессии — две транзакции, между которыми PostgreSQL
действительно расставляет блокировки. Вторая сессия держит заявку в identity
map со старым статусом — ровно как раньше держал её бот-хендлер.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs

from app.config import settings
from app.database.models import (
    Base,
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
    WithdrawalRequest,
    WithdrawalRequestStatus,
)
from app.services.referral_commission_ledger import REVERSAL_REASON_PAYMENT_REFUND, reverse_referral_commissions
from app.services.referral_withdrawal_ledger import EARNING_KIND, TRANSACTION_KIND, load_ledger_rows
from app.services.referral_withdrawal_service import referral_withdrawal_service
from tests.database.test_retired_gateway_migration_postgres import _load
from tests.fixtures.postgres_db import postgres_engine, postgres_sessions, wait_for_lock_waiter


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
PARTNER, REFEREE, ADMIN_A, ADMIN_B = 1, 2, 10, 11
BALANCE = 300_000
AMOUNT = 150_000


@pytest.fixture(autouse=True)
def withdrawal_on(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS', 100_000)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_COOLDOWN_DAYS', 30)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_TEST_MODE', False)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD', 0)


async def _seed(db, *, earned: int = BALANCE, earned_at: datetime | None = None) -> None:
    db.add_all(
        [
            User(id=PARTNER, telegram_id=1001, first_name='Partner', language='ru', balance_kopeks=BALANCE),
            User(id=REFEREE, telegram_id=1002, first_name='Referee', language='ru', referred_by_id=PARTNER),
            User(id=ADMIN_A, telegram_id=10, first_name='Admin A', language='ru'),
            User(id=ADMIN_B, telegram_id=11, first_name='Admin B', language='ru'),
        ]
    )
    await db.flush()
    if earned:
        db.add(
            ReferralEarning(
                user_id=PARTNER,
                referral_id=REFEREE,
                amount_kopeks=earned,
                reason='referral_commission_topup',
                created_at=earned_at or datetime.now(UTC) - timedelta(days=60),
            )
        )
    await db.commit()


async def _lock_partner(db) -> None:
    """Держатель блокировки: та же строка, которую сервис берёт первой."""
    await db.execute(select(User).where(User.id == PARTNER).with_for_update())


async def _money(db) -> tuple[int, int, int]:
    await db.rollback()
    balance = await db.scalar(select(User.balance_kopeks).where(User.id == PARTNER))
    withdrawals = await db.scalar(
        select(func.count(Transaction.id)).where(
            Transaction.user_id == PARTNER, Transaction.type == TransactionType.WITHDRAWAL.value
        )
    )
    refunds = await db.scalar(
        select(func.count(Transaction.id)).where(
            Transaction.user_id == PARTNER, Transaction.type == TransactionType.REFUND.value
        )
    )
    return balance, withdrawals, refunds


async def test_concurrent_approve_of_legacy_request_debits_once(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=3) as (first, second, observer):
        await _seed(first)
        first.add(WithdrawalRequest(id=7, user_id=PARTNER, amount_kopeks=AMOUNT, payment_details='SBP'))
        await first.commit()

        # Второй админ уже видел заявку в статусе pending — объект лежит в его identity map.
        stale = await second.get(WithdrawalRequest, 7)
        assert stale.status == WithdrawalRequestStatus.PENDING.value
        await second.commit()

        await _lock_partner(first)
        contender = asyncio.create_task(referral_withdrawal_service.approve_request(second, 7, ADMIN_B))
        await wait_for_lock_waiter(observer)
        assert await referral_withdrawal_service.approve_request(first, 7, ADMIN_A) == (True, '')

        assert await asyncio.wait_for(contender, 10) == (False, 'Заявка уже обработана')
        assert await _money(observer) == (BALANCE - AMOUNT, 1, 0)


async def test_reject_racing_approve_of_held_request_keeps_money_consistent(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=3) as (first, second, observer):
        await _seed(first)
        request, error = await referral_withdrawal_service.create_withdrawal_request(
            first, user_id=PARTNER, amount_kopeks=AMOUNT, payment_details='SBP'
        )
        assert request is not None, error
        await second.get(WithdrawalRequest, request.id)
        await second.commit()

        await _lock_partner(first)
        rejecter = asyncio.create_task(referral_withdrawal_service.reject_request(second, request.id, ADMIN_B))
        await wait_for_lock_waiter(observer)
        assert await referral_withdrawal_service.approve_request(first, request.id, ADMIN_A) == (True, '')

        assert await asyncio.wait_for(rejecter, 10) == (False, 'Заявка уже обработана')
        # Удержание стало выплатой, возврата нет.
        assert await _money(observer) == (BALANCE - AMOUNT, 1, 0)
        status = await observer.scalar(select(WithdrawalRequest.status).where(WithdrawalRequest.id == request.id))
        assert status == WithdrawalRequestStatus.APPROVED.value


async def test_concurrent_create_holds_amount_once(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=3) as (first, second, observer):
        await _seed(first)
        # Второй запрос видел баланс до удержания.
        assert (await second.get(User, PARTNER)).balance_kopeks == BALANCE
        await second.commit()

        await _lock_partner(first)
        contender = asyncio.create_task(
            referral_withdrawal_service.create_withdrawal_request(
                second, user_id=PARTNER, amount_kopeks=AMOUNT, payment_details='SBP'
            )
        )
        await wait_for_lock_waiter(observer)
        request, error = await referral_withdrawal_service.create_withdrawal_request(
            first, user_id=PARTNER, amount_kopeks=AMOUNT, payment_details='SBP'
        )
        assert request is not None, error

        other, other_error = await asyncio.wait_for(contender, 10)
        assert other is None
        assert other_error
        assert await _money(observer) == (BALANCE - AMOUNT, 1, 0)
        assert await observer.scalar(select(func.count(WithdrawalRequest.id))) == 1


async def test_second_pending_request_violates_unique_index(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await _seed(db)
        db.add(WithdrawalRequest(user_id=PARTNER, amount_kopeks=AMOUNT, status='completed'))
        db.add(WithdrawalRequest(user_id=PARTNER, amount_kopeks=AMOUNT))
        await db.commit()

        db.add(WithdrawalRequest(user_id=PARTNER, amount_kopeks=AMOUNT))
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()


async def test_concurrent_reversals_debit_once(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=3) as (first, second, observer):
        await _seed(first, earned=0)
        deposit = Transaction(
            user_id=REFEREE, type=TransactionType.DEPOSIT.value, amount_kopeks=500_000, payment_method='yookassa'
        )
        first.add(deposit)
        await first.flush()
        first.add(
            ReferralEarning(
                user_id=PARTNER,
                referral_id=REFEREE,
                amount_kopeks=50_000,
                reason='referral_commission_topup',
                source_transaction_id=deposit.id,
            )
        )
        await first.commit()

        await _lock_partner(first)
        contender = asyncio.create_task(
            reverse_referral_commissions(second, deposit.id, reason=REVERSAL_REASON_PAYMENT_REFUND)
        )
        await wait_for_lock_waiter(observer)
        winner = await reverse_referral_commissions(first, deposit.id, reason=REVERSAL_REASON_PAYMENT_REFUND)
        await first.commit()

        loser = await asyncio.wait_for(contender, 10)
        await second.commit()

        assert (winner.debited_kopeks, loser.debited_kopeks) == (50_000, 0)
        await observer.rollback()
        assert await observer.scalar(select(User.balance_kopeks).where(User.id == PARTNER)) == BALANCE - 50_000
        reversals = await observer.scalar(
            select(func.count(Transaction.id)).where(Transaction.user_id == PARTNER, Transaction.amount_kopeks < 0)
        )
        assert reversals == 1


async def test_fresh_earnings_are_maturing_on_timestamptz(postgres_database, monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS', 14)
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await _seed(db, earned=100_000)
        db.add(
            ReferralEarning(
                user_id=PARTNER,
                referral_id=REFEREE,
                amount_kopeks=50_000,
                reason='referral_commission_topup',
                created_at=datetime.now(UTC) - timedelta(days=13, hours=23),
            )
        )
        await db.commit()

        assert await referral_withdrawal_service.get_withdrawable_earnings(db, PARTNER) == (100_000, 50_000)


async def test_ledger_timeline_on_postgres(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await _seed(db, earned=0)
        # В одной транзакции now() один: начисление и трата получают одно время.
        db.add(
            ReferralEarning(
                user_id=PARTNER, referral_id=REFEREE, amount_kopeks=100_000, reason='referral_commission_topup'
            )
        )
        db.add(
            Transaction(
                user_id=PARTNER,
                type=TransactionType.SUBSCRIPTION_PAYMENT.value,
                amount_kopeks=-100_000,
                payment_method='balance',
            )
        )
        await db.commit()
        db.add(
            Transaction(
                user_id=PARTNER, type=TransactionType.DEPOSIT.value, amount_kopeks=100_000, payment_method='yookassa'
            )
        )
        await db.commit()

        rows = await load_ledger_rows(db, PARTNER)

        assert [(row.kind, row.type, row.amount) for row in rows] == [
            (EARNING_KIND, 'referral_earning', 100_000),
            (TRANSACTION_KIND, TransactionType.SUBSCRIPTION_PAYMENT.value, -100_000),
            (TRANSACTION_KIND, TransactionType.DEPOSIT.value, 100_000),
        ]
        assert rows[0].ts == rows[1].ts
        assert rows[0].ts.tzinfo is not None
        # Реферальный доход потрачен, пополнение — свои деньги.
        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert (stats['available_referral'], stats['referral_spent']) == (0, 100_000)


# --- миграция 0148 ----------------------------------------------------------------------

_TABLES_UNDER_TEST = ('withdrawal_requests', 'referral_earnings', 'transactions')


def _schema(sync) -> dict:
    inspector = sa.inspect(sync)
    return {
        name: {
            'columns': {(c['name'], str(c['type']), c['nullable']) for c in inspector.get_columns(name)},
            'indexes': {
                (i['name'], tuple(i['column_names']), bool(i['unique']))
                for i in inspector.get_indexes(name)
                if not i.get('duplicates_constraint')
            },
            'foreign_keys': {
                (fk['name'], tuple(fk['constrained_columns']), fk['referred_table'], fk['options'].get('ondelete'))
                for fk in inspector.get_foreign_keys(name)
            },
        }
        for name in _TABLES_UNDER_TEST
    }


def _requests(sync) -> dict[int, tuple]:
    rows = sync.execute(
        sa.text(
            'SELECT id, status, admin_comment, processed_at IS NOT NULL, release_transaction_id'
            ' FROM withdrawal_requests ORDER BY id'
        )
    )
    return {row[0]: tuple(row[1:]) for row in rows}


_DUPLICATE = 'Дубль заявки (автоматически при обновлении)'


async def test_migration_matches_fresh_schema_and_rejects_newer_duplicates(postgres_database):
    migration = _load('0148_referral_withdrawal_integrity.py')
    async with postgres_engine(postgres_database, TABLES) as engine:
        async with engine.begin() as conn:

            def exercise(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    fresh = _schema(sync)  # create_all + stamp head — свежая установка
                    pending_index = [
                        i
                        for i in sa.inspect(sync).get_indexes('withdrawal_requests')
                        if i['name'] == 'uq_withdrawal_requests_user_pending'
                    ]
                    assert pending_index
                    assert (
                        pending_index[0]['dialect_options']['postgresql_where'] == "((status)::text = 'pending'::text)"
                    )

                    migration.upgrade()  # на свежей схеме — ничего не делает
                    assert _schema(sync) == fresh

                    migration.downgrade()
                    columns = {c['name'] for c in sa.inspect(sync).get_columns('withdrawal_requests')}
                    assert 'hold_transaction_id' not in columns

                    # Установка, где у пользователя уже несколько заявок в ожидании.
                    sync.execute(User.__table__.insert().values(id=PARTNER, balance_kopeks=0))
                    sync.execute(User.__table__.insert().values(id=REFEREE, balance_kopeks=0))
                    sync.execute(
                        sa.text(
                            'INSERT INTO withdrawal_requests (id, user_id, amount_kopeks, status, created_at) VALUES'
                            " (1, :p, 200000, 'pending', now() - interval '1 day'),"
                            " (2, :p, 100000, 'pending', now() - interval '3 days'),"
                            " (3, :p, 50000, 'pending', NULL),"
                            " (4, :r, 100000, 'pending', now()),"
                            " (5, :p, 100000, 'approved', now() - interval '30 days')"
                        ),
                        {'p': PARTNER, 'r': REFEREE},
                    )
                    with capture_logs() as logs:
                        migration.upgrade()
                    assert _schema(sync) == fresh

                    rejected = ('rejected', _DUPLICATE, True, None)
                    kept = ('pending', None, False, None)
                    assert _requests(sync) == {
                        1: rejected,
                        2: kept,  # самая ранняя остаётся
                        3: rejected,
                        4: kept,
                        5: ('approved', None, False, None),
                    }
                    assert any(
                        log['log_level'] == 'warning'
                        and log.get('user_ids') == [PARTNER]
                        and log.get('rejected_request_ids') == [1, 3]
                        and log.get('released_request_ids') == []
                        for log in logs
                    ), logs
                    # У заявок до 0148 удержания нет: деньги не двигаются.
                    assert sync.scalar(sa.text('SELECT count(*) FROM transactions')) == 0
                    assert sync.scalar(sa.text('SELECT sum(balance_kopeks) FROM users')) == 0

                    # Повторный прогон на частично обновлённой базе: дубль с удержанием.
                    sync.execute(sa.text('DROP INDEX uq_withdrawal_requests_user_pending'))
                    hold_id = sync.execute(
                        Transaction.__table__.insert()
                        .values(user_id=REFEREE, type='withdrawal', amount_kopeks=-70_000, description='Удержание')
                        .returning(Transaction.__table__.c.id)
                    ).scalar_one()
                    sync.execute(
                        sa.text(
                            'INSERT INTO withdrawal_requests'
                            ' (id, user_id, amount_kopeks, status, held_amount_kopeks, hold_transaction_id)'
                            " VALUES (6, :r, 70000, 'pending', 70000, :hold)"
                        ),
                        {'r': REFEREE, 'hold': hold_id},
                    )
                    migration.upgrade()
                    migration.upgrade()
                    assert _schema(sync) == fresh

                    status, comment, processed, release_id = _requests(sync)[6]
                    assert (status, comment, processed) == ('rejected', _DUPLICATE, True)
                    release = sync.execute(
                        sa.text(
                            'SELECT user_id, type, amount_kopeks, description, is_completed, created_at'
                            ' FROM transactions WHERE id = :id'
                        ),
                        {'id': release_id},
                    ).one()
                    assert tuple(release[:5]) == (REFEREE, 'refund', 70_000, 'Возврат удержания по заявке #6', True)
                    assert release.created_at.tzinfo is not None
                    assert sync.scalar(sa.select(User.balance_kopeks).where(User.id == REFEREE)) == 70_000

                    # Откат возвращает удержание заявки в ожидании; заявка остаётся в ожидании.
                    sync.execute(User.__table__.insert().values(id=3, balance_kopeks=0))
                    sync.execute(
                        sa.text(
                            'INSERT INTO withdrawal_requests (id, user_id, amount_kopeks, status, held_amount_kopeks)'
                            " VALUES (8, 3, 40000, 'pending', 40000)"
                        )
                    )
                    migration.downgrade()
                    assert sync.scalar(sa.select(User.balance_kopeks).where(User.id == 3)) == 40_000
                    assert sync.scalar(sa.text('SELECT status FROM withdrawal_requests WHERE id = 8')) == 'pending'
                    assert sync.execute(
                        sa.text(
                            "SELECT amount_kopeks, description FROM transactions WHERE user_id = 3 AND type = 'refund'"
                        )
                    ).all() == [(40_000, 'Возврат удержания по заявке #8')]
                    migration.upgrade()
                    assert _schema(sync) == fresh

                    sync.execute(sa.text('DELETE FROM withdrawal_requests'))
                    sync.execute(sa.text('DELETE FROM transactions'))
                    sync.execute(sa.delete(User))

            await conn.run_sync(exercise)


# --- объединение аккаунтов -------------------------------------------------------------

SECONDARY, PRIMARY = 21, 22
SECONDARY_HELD, PRIMARY_HELD = 120_000, 110_000


async def _seed_merge_pair(db) -> tuple[int, int]:
    """Два аккаунта, у каждого заявка в ожидании с удержанием; заявка основного — новее."""
    db.add_all(
        [
            User(id=SECONDARY, telegram_id=2001, first_name='Secondary', language='ru', balance_kopeks=30_000),
            User(id=PRIMARY, email='primary@example.com', first_name='Primary', language='ru', balance_kopeks=5_000),
            User(id=ADMIN_A, telegram_id=10, first_name='Admin A', language='ru'),
        ]
    )
    await db.flush()
    older = WithdrawalRequest(
        user_id=SECONDARY,
        amount_kopeks=SECONDARY_HELD,
        held_amount_kopeks=SECONDARY_HELD,
        payment_details='SBP',
        created_at=datetime.now(UTC) - timedelta(days=2),
    )
    newer = WithdrawalRequest(
        user_id=PRIMARY,
        amount_kopeks=PRIMARY_HELD,
        held_amount_kopeks=PRIMARY_HELD,
        payment_details='card',
        created_at=datetime.now(UTC) - timedelta(days=1),
    )
    db.add_all([older, newer])
    await db.commit()
    return older.id, newer.id


async def test_merge_with_two_pending_requests_cancels_the_newer_and_returns_its_hold(postgres_database):
    from app.services.account_merge_service import execute_merge
    from app.services.referral_withdrawal_service import AUTO_CANCEL_MERGE_COMMENT

    async with postgres_sessions(postgres_database, TABLES, count=2) as (db, check):
        older_id, newer_id = await _seed_merge_pair(db)

        await execute_merge(db, primary_user_id=PRIMARY, secondary_user_id=SECONDARY)
        await db.commit()

        older = await check.get(WithdrawalRequest, older_id)
        newer = await check.get(WithdrawalRequest, newer_id)
        assert (older.user_id, older.status) == (PRIMARY, WithdrawalRequestStatus.PENDING.value)
        assert (newer.user_id, newer.status, newer.admin_comment) == (
            PRIMARY,
            WithdrawalRequestStatus.CANCELLED.value,
            AUTO_CANCEL_MERGE_COMMENT,
        )
        assert newer.release_transaction_id is not None
        # Удержание более новой заявки вернулось, затем балансы сложились.
        assert await check.scalar(select(User.balance_kopeks).where(User.id == PRIMARY)) == (
            5_000 + PRIMARY_HELD + 30_000
        )
        refund = await check.get(Transaction, newer.release_transaction_id)
        assert (refund.user_id, refund.type, refund.amount_kopeks) == (
            PRIMARY,
            TransactionType.REFUND.value,
            PRIMARY_HELD,
        )


async def test_decision_follows_a_request_moved_to_another_account(postgres_database):
    """Заявку перенесли на другой аккаунт, пока отказ ждал блокировку: удержание — новому владельцу."""
    async with postgres_sessions(postgres_database, TABLES, count=3) as (mover, admin, observer):
        older_id, newer_id = await _seed_merge_pair(mover)
        # Заявка основного больше не мешает индексу: отменяем её заранее.
        await mover.execute(
            sa.update(WithdrawalRequest)
            .where(WithdrawalRequest.id == newer_id)
            .values(status=WithdrawalRequestStatus.CANCELLED.value)
        )
        await mover.commit()

        # Объединение держит вторичный аккаунт и переносит его заявку на основной.
        await mover.execute(select(User).where(User.id == SECONDARY).with_for_update())
        await mover.execute(
            sa.update(WithdrawalRequest).where(WithdrawalRequest.id == older_id).values(user_id=PRIMARY)
        )
        rejecter = asyncio.create_task(referral_withdrawal_service.reject_request(admin, older_id, ADMIN_A))
        await wait_for_lock_waiter(observer)
        await mover.commit()

        assert await asyncio.wait_for(rejecter, 10) == (True, '')
        balances = dict((await observer.execute(select(User.id, User.balance_kopeks))).all())
        assert balances[SECONDARY] == 30_000
        assert balances[PRIMARY] == 5_000 + SECONDARY_HELD
        request = await observer.get(WithdrawalRequest, older_id)
        assert (request.user_id, request.status) == (PRIMARY, WithdrawalRequestStatus.REJECTED.value)
