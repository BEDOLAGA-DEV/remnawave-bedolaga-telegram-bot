"""Возврат у провайдера на PostgreSQL: сторно комиссий, билеты розыгрышей и знак списания.

* YooKassa ``refund.succeeded`` и Heleket ``refund_paid`` (provider_refunds) раньше
  списывали баланс, но не сторнировали комиссию пригласившего и не аннулировали
  билеты — в отличие от Cashera, Tribute, Apple IAP и пометки «оспорено».
* Cashera писала списание как WITHDRAWAL с положительной суммой: сумма операций
  расходилась с балансом. Теперь — REFUND со знаком «−», как у остальных.
* Миграция 0157 переписывает старые строки Cashera в ту же форму.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select

from app.database.models import (
    Base,
    CasheraPayment,
    HeleketPayment,
    PaymentMethod,
    RaffleAnnulRequest,
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
    YooKassaPayment,
)
from app.services.payment.cashera import CasheraPaymentMixin
from app.services.payment.heleket import HeleketPaymentMixin
from app.services.payment.yookassa import YooKassaPaymentMixin
from tests.fixtures.postgres_db import postgres_engine, postgres_session


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
AMOUNT = 20_000
COMMISSION = 2_000
ROOT = Path(__file__).resolve().parents[2]


class _Service(YooKassaPaymentMixin, HeleketPaymentMixin, CasheraPaymentMixin):
    bot = None
    yookassa_service = None


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    events = AsyncMock()
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', events)
    monkeypatch.setattr('app.services.payment.provider_refunds.alert_logger', MagicMock())
    monkeypatch.setattr('app.services.payment.cashera.alert_logger', MagicMock())
    # Аннулирование выполняется фоном после commit своей сессией — здесь проверяем запрос в очереди.
    kick = AsyncMock()
    monkeypatch.setattr('app.services.raffle.annul._kick', kick)
    return SimpleNamespace(events=events, kick=kick)


async def _seed(db, *, method: PaymentMethod, external_id: str) -> SimpleNamespace:
    """Приглашённый с зачисленным пополнением и пригласивший с комиссией с него."""
    inviter = User(telegram_id=900_001, username='inviter', language='ru', balance_kopeks=COMMISSION)
    db.add(inviter)
    await db.flush()
    payer = User(telegram_id=900_002, username='payer', language='ru', balance_kopeks=AMOUNT, referred_by_id=inviter.id)
    db.add(payer)
    await db.flush()
    deposit = Transaction(
        user_id=payer.id,
        type=TransactionType.DEPOSIT.value,
        amount_kopeks=AMOUNT,
        description='deposit',
        payment_method=method.value,
        external_id=external_id,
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
    await db.flush()
    return SimpleNamespace(inviter_id=inviter.id, payer_id=payer.id, deposit_id=deposit.id)


async def _balance(db, user_id: int) -> int:
    return (await db.execute(select(User.balance_kopeks).where(User.id == user_id))).scalar_one()


async def _ledger(db, user_id: int) -> int:
    return (
        await db.execute(
            select(func.coalesce(func.sum(Transaction.amount_kopeks), 0)).where(
                Transaction.user_id == user_id, Transaction.is_completed.is_(True)
            )
        )
    ).scalar_one()


async def _refund_amounts(db, user_id: int) -> list[int]:
    return list(
        (
            await db.execute(
                select(Transaction.amount_kopeks).where(
                    Transaction.user_id == user_id, Transaction.type == TransactionType.REFUND.value
                )
            )
        )
        .scalars()
        .all()
    )


async def _assert_rewards_reversed(db, seed: SimpleNamespace) -> None:
    await db.rollback()
    earning = (await db.execute(select(ReferralEarning))).scalar_one()
    assert earning.reversed_at is not None
    assert earning.reversal_reason == 'payment_refund'
    assert await _balance(db, seed.inviter_id) == 0
    clawbacks = (
        await db.execute(
            select(Transaction.amount_kopeks).where(
                Transaction.user_id == seed.inviter_id, Transaction.amount_kopeks < 0
            )
        )
    ).all()
    assert clawbacks == [(-COMMISSION,)], 'комиссия сторнирована ровно один раз'

    requests = (await db.execute(select(RaffleAnnulRequest))).scalars().all()
    assert [(r.transaction_id, r.reason, r.action) for r in requests] == [(seed.deposit_id, 'payment_refund', 'annul')]


async def _yookassa_refund(db) -> None:
    service = _Service()
    service.yookassa_service = SimpleNamespace(
        get_refund_info=AsyncMock(
            return_value={'id': 'rf-1', 'payment_id': 'yk-pay-1', 'status': 'succeeded', 'amount_value': '200.00'}
        )
    )
    event = {'event': 'refund.succeeded', 'object': {'id': 'rf-1'}}
    assert await service.process_yookassa_refund_webhook(db, event) is True


async def test_yookassa_refund_reverses_commission_and_annuls_tickets(postgres_database, _quiet):
    async with postgres_session(postgres_database, TABLES) as db:
        seed = await _seed(db, method=PaymentMethod.YOOKASSA, external_id='yk-pay-1')
        db.add(
            YooKassaPayment(
                user_id=seed.payer_id,
                yookassa_payment_id='yk-pay-1',
                amount_kopeks=AMOUNT,
                currency='RUB',
                status='succeeded',
                is_paid=True,
                transaction_id=seed.deposit_id,
            )
        )
        await db.commit()

        await _yookassa_refund(db)
        await _yookassa_refund(db)  # повтор уведомления

        await _assert_rewards_reversed(db, seed)
        assert await _balance(db, seed.payer_id) == 0
        assert await _refund_amounts(db, seed.payer_id) == [-AMOUNT]
        assert await _ledger(db, seed.payer_id) == 0
        _quiet.kick.assert_awaited_with(seed.deposit_id)


async def test_heleket_refund_reverses_commission_and_annuls_tickets(postgres_database):
    async with postgres_session(postgres_database, TABLES) as db:
        seed = await _seed(db, method=PaymentMethod.HELEKET, external_id='hel-uuid-1')
        db.add(
            HeleketPayment(
                user_id=seed.payer_id,
                uuid='hel-uuid-1',
                order_id='hel_1',
                amount='200.00',
                currency='RUB',
                status='paid',
                transaction_id=seed.deposit_id,
            )
        )
        await db.commit()
        payload = {'uuid': 'hel-uuid-1', 'order_id': 'hel_1', 'status': 'refund_paid'}

        assert await _Service().process_heleket_webhook(db, dict(payload)) is True
        assert await _Service().process_heleket_webhook(db, dict(payload)) is True

        await _assert_rewards_reversed(db, seed)
        assert await _refund_amounts(db, seed.payer_id) == [-AMOUNT]
        assert await _ledger(db, seed.payer_id) == 0


def _cashera_event(status: str) -> dict:
    return {
        'event': 'transaction.status_updated',
        'transaction': {'uuid': 'cash-uuid-1', 'external_id': 'cash_1', 'status': status, 'amount': AMOUNT},
    }


async def test_cashera_refund_is_a_negative_refund_and_stays_idempotent(postgres_database, _quiet):
    async with postgres_session(postgres_database, TABLES) as db:
        seed = await _seed(db, method=PaymentMethod.CASHERA, external_id='cash_1')
        db.add(
            CasheraPayment(
                user_id=seed.payer_id,
                order_id='cash_1',
                cashera_uuid='cash-uuid-1',
                amount_kopeks=AMOUNT,
                currency='RUB',
                status='paid',
                cashera_status='paid',
                is_paid=True,
                metadata_json={'balance_credited': True},
                transaction_id=seed.deposit_id,
            )
        )
        await db.commit()

        service = _Service()
        assert await service.process_cashera_webhook(db, _cashera_event('refunded')) is True
        assert await service.process_cashera_webhook(db, _cashera_event('refunded')) is True
        assert await service.process_cashera_webhook(db, _cashera_event('chargeback')) is True

        await _assert_rewards_reversed(db, seed)
        assert await _balance(db, seed.payer_id) == 0
        refunds = (
            await db.execute(
                select(Transaction.type, Transaction.amount_kopeks, Transaction.external_id).where(
                    Transaction.user_id == seed.payer_id, Transaction.type != TransactionType.DEPOSIT.value
                )
            )
        ).all()
        assert refunds == [(TransactionType.REFUND.value, -AMOUNT, 'cash_1:reversal')]
        assert await _ledger(db, seed.payer_id) == 0

        # События транзакции возврата — один раз, после commit, с суммой списания.
        refund_events = [
            call for call in _quiet.events.await_args_list if call.kwargs.get('type') == TransactionType.REFUND
        ]
        assert len(refund_events) == 1
        assert refund_events[0].kwargs['amount_kopeks'] == AMOUNT
        assert refund_events[0].kwargs['payment_method'] == PaymentMethod.CASHERA


def _migration():
    path = ROOT / 'migrations' / 'alembic' / 'versions' / '0157_cashera_reversal_sign.py'
    spec = importlib.util.spec_from_file_location('migration_0157', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_migration_0157_rewrites_old_cashera_reversals_once(postgres_database):
    migration = _migration()
    async with postgres_engine(postgres_database, TABLES) as engine:
        async with engine.begin() as connection:
            # Core insert: Python-умолчания колонок (auth_type и др.) подставляются сами.
            await connection.execute(sa.insert(User.__table__).values(id=1, telegram_id=1, balance_kopeks=0))
            rows = [
                # Старое списание Cashera — переписывается.
                ('withdrawal', 20_000, 'cashera', 'cash_1:reversal'),
                # Пополнение Cashera, вывод и спин колеса — не трогаются.
                ('deposit', 20_000, 'cashera', 'cash_1'),
                ('withdrawal', -5_000, None, None),
                ('withdrawal', -100, 'balance', None),
                # Уже правильная строка — не трогается (повторный прогон ничего не меняет).
                ('refund', -7_000, 'cashera', 'cash_2:reversal'),
            ]
            for index, (kind, amount, method, external_id) in enumerate(rows, start=1):
                await connection.execute(
                    sa.insert(Transaction.__table__).values(
                        id=index,
                        user_id=1,
                        type=kind,
                        amount_kopeks=amount,
                        description='x',
                        payment_method=method,
                        external_id=external_id,
                        is_completed=True,
                    )
                )

            def snapshot(sync) -> list[tuple]:
                return [
                    tuple(row)
                    for row in sync.execute(
                        sa.text('SELECT id, type, amount_kopeks FROM transactions ORDER BY id')
                    ).all()
                ]

            def upgrade(sync) -> list[tuple]:
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()
                    migration.upgrade()
                return snapshot(sync)

            def downgrade(sync) -> list[tuple]:
                with Operations.context(MigrationContext.configure(sync)):
                    migration.downgrade()
                return snapshot(sync)

            expected = [
                (1, 'refund', -20_000),
                (2, 'deposit', 20_000),
                (3, 'withdrawal', -5_000),
                (4, 'withdrawal', -100),
                (5, 'refund', -7_000),
            ]
            assert await connection.run_sync(upgrade) == expected
            downgraded = await connection.run_sync(downgrade)
            assert downgraded[0] == (1, 'withdrawal', 20_000)
            assert downgraded[2:4] == expected[2:4]
            assert await connection.run_sync(upgrade) == expected


async def test_migration_0158_is_idempotent_and_matches_the_models(postgres_database):
    path = ROOT / 'migrations' / 'alembic' / 'versions' / '0158_partial_refund_shares.py'
    spec = importlib.util.spec_from_file_location('migration_0158', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async with postgres_engine(postgres_database, TABLES) as engine:
        async with engine.begin() as connection:

            def columns(sync) -> dict[tuple[str, str], dict]:
                inspector = sa.inspect(sync)
                found = {}
                for table, name in (
                    ('transactions', 'refunded_kopeks'),
                    ('raffle_payment_awards', 'thresholds_snapshot'),
                ):
                    for column in inspector.get_columns(table):
                        if column['name'] == name:
                            found[(table, name)] = column
                return found

            def exercise(sync):
                fresh = columns(sync)  # create_all по моделям
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()  # колонки уже есть — ничего не делает
                    migration.downgrade()
                    migration.downgrade()
                    assert columns(sync) == {}
                    migration.upgrade()
                    migration.upgrade()
                return fresh, columns(sync)

            fresh, migrated = await connection.run_sync(exercise)
            assert (
                set(fresh)
                == set(migrated)
                == {
                    ('transactions', 'refunded_kopeks'),
                    ('raffle_payment_awards', 'thresholds_snapshot'),
                }
            )
            for key, column in fresh.items():
                other = migrated[key]
                assert str(column['type']) == str(other['type']), key
                assert column['nullable'] == other['nullable'], key
                assert (column['default'] is None) == (other['default'] is None), key
            assert str(migrated[('transactions', 'refunded_kopeks')]['default']).strip("'") == '0'
            assert migrated[('transactions', 'refunded_kopeks')]['nullable'] is False
