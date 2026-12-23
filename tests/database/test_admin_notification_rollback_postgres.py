"""TG-117 / #3376: a failed admin event write cannot touch the caller's session or repeat a credit."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, inspect as sa_inspect, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import CryptoBotPayment, Subscription, SubscriptionEvent, Transaction, User
from app.services import admin_notification_service as notifications
from app.services.payment import cryptobot
from tests.fixtures.postgres_db import lock_waiter_appeared, postgres_session, postgres_sessions


pytestmark = pytest.mark.postgres
TABLES = [User.__table__]


async def _seed(db, *, paid=False):
    user = User(
        telegram_id=1,
        username='masked-1',
        first_name='masked-1',
        language='ru',
        balance_kopeks=35000 if paid else 0,
        has_made_first_topup=True,
    )
    db.add(user)
    await db.flush()
    transaction = None
    if paid:
        transaction = Transaction(
            user_id=user.id,
            type='deposit',
            amount_kopeks=35000,
            payment_method='cryptobot',
            is_completed=True,
        )
        db.add(transaction)
        await db.flush()
    db.add(
        CryptoBotPayment(
            user_id=user.id,
            invoice_id='masked-invoice',
            amount='1.00',
            asset='USDT',
            status='paid' if paid else 'active',
            transaction_id=transaction.id if transaction else None,
        )
    )
    await db.commit()
    return user, transaction


async def _seed_purchase(db):
    user, transaction = await _seed(db, paid=True)
    subscription = Subscription(
        user_id=user.id,
        status='active',
        device_limit=1,
        start_date=datetime.now(UTC),
        end_date=datetime.now(UTC) + timedelta(days=30),
    )
    db.add(subscription)
    await db.commit()
    return user, subscription, transaction


def _event_sessions(monkeypatch, db):
    monkeypatch.setattr(notifications, 'AsyncSessionLocal', async_sessionmaker(db.bind, expire_on_commit=False))


def _capture_warnings(monkeypatch, raised=None):
    errors = []
    raised = [] if raised is None else raised

    def capture(message, **kwargs):
        error = sys.exception()
        errors.append((message, type(error).__name__, kwargs))
        raised.append(error)

    logger = MagicMock()
    logger.warning.side_effect = capture
    monkeypatch.setattr(notifications, 'logger', logger)
    return errors


def _fail_event_flush(monkeypatch):
    create_event = notifications.create_subscription_event

    async def invalid_event(db, **kwargs):
        # Настоящий PostgreSQL NOT NULL error ломает сессию события так же,
        # как ломал общую сессию до #3376; AsyncMock(exception) этого не делает.
        return await create_event(db, **{**kwargs, 'event_type': None})

    monkeypatch.setattr(notifications, 'create_subscription_event', invalid_event)
    return _capture_warnings(monkeypatch)


def _assert_loaded(*instances):
    for instance in instances:
        assert not sa_inspect(instance).expired_attributes


async def test_event_failure_logs_original_error_and_keeps_caller_session(postgres_database, monkeypatch):
    async with postgres_session(postgres_database, TABLES) as db:
        user, transaction = await _seed(db, paid=True)
        _event_sessions(monkeypatch, db)
        errors = _fail_event_flush(monkeypatch)
        service = notifications.AdminNotificationService(MagicMock())

        recorded = await service._record_subscription_event(
            event_type='balance_topup',
            user=user,
            subscription=None,
            transaction=transaction,
            amount_kopeks=35000,
        )

        assert recorded is False
        assert db.is_active
        _assert_loaded(user, transaction)
        assert [kind for _, kind, _ in errors] == ['IntegrityError']
        assert errors[0][2]['exc_info'] is True
        assert errors[0][2]['user_id'] == user.id
        assert await db.scalar(select(User.balance_kopeks)) == 35000
        assert await db.scalar(select(func.count(Transaction.id))) == 1
        assert await db.scalar(select(func.count(SubscriptionEvent.id))) == 0


@pytest.mark.parametrize('event_flush_fails', [False, True])
async def test_admin_event_does_not_repeat_cryptobot_credit(postgres_database, monkeypatch, event_flush_fails):
    from app.database.crud import transaction as transaction_crud
    from app.services import referral_service
    from app.services.payment import common

    async with postgres_session(postgres_database, TABLES) as db:
        await _seed(db)
        _event_sessions(monkeypatch, db)
        errors = _fail_event_flush(monkeypatch) if event_flush_fails else []
        monkeypatch.setattr(cryptobot, 'AsyncSessionLocal', async_sessionmaker(db.bind, expire_on_commit=False))
        monkeypatch.setattr(cryptobot.currency_converter, 'usd_to_rub', AsyncMock(return_value=350.0))
        monkeypatch.setattr(transaction_crud, 'emit_transaction_side_effects', AsyncMock())
        monkeypatch.setattr(referral_service, 'process_referral_topup', AsyncMock())
        monkeypatch.setattr(common, 'send_cart_notification_after_topup', AsyncMock())
        monkeypatch.setattr(notifications.AdminNotificationService, '_is_enabled', lambda self: True)
        admin_send = AsyncMock(return_value=True)
        monkeypatch.setattr(notifications.AdminNotificationService, '_send_message', admin_send)
        service = cryptobot.CryptoBotPaymentMixin()
        service.bot = MagicMock(send_message=AsyncMock())
        service.build_topup_success_keyboard = AsyncMock(return_value=None)
        payload = {'update_type': 'invoice_paid', 'payload': {'invoice_id': 'masked-invoice'}}

        assert await service.process_cryptobot_webhook(db, payload) is True
        assert admin_send.await_count == 1
        assert '350' in admin_send.call_args.args[0]
        assert [kind for _, kind, _ in errors if kind == 'IntegrityError'] == (
            ['IntegrityError'] if event_flush_fails else []
        )
        assert await db.scalar(select(User.balance_kopeks)) == 35000
        assert await db.scalar(select(func.count(Transaction.id))) == 1
        payment = await db.scalar(select(CryptoBotPayment))
        assert payment.status == 'paid'
        assert payment.transaction_id is not None

        assert await service.process_cryptobot_webhook(db, payload) is True
        assert await db.scalar(select(User.balance_kopeks)) == 35000
        assert await db.scalar(select(func.count(Transaction.id))) == 1
        assert admin_send.await_count == 1
        assert await db.scalar(select(func.count(SubscriptionEvent.id))) == int(not event_flush_fails)


async def test_topup_notification_is_sent_without_reload_after_event_failure(postgres_database, monkeypatch):
    async with postgres_session(postgres_database, TABLES) as db:
        user, transaction = await _seed(db, paid=True)
        _event_sessions(monkeypatch, db)
        errors = _fail_event_flush(monkeypatch)
        loaders = {
            name: AsyncMock(side_effect=AssertionError(name)) for name in ('get_user_by_id', 'get_transaction_by_id')
        }
        for name, loader in loaders.items():
            monkeypatch.setattr(notifications, name, loader)
        service = notifications.AdminNotificationService(MagicMock())
        service._send_message = AsyncMock(return_value=True)
        monkeypatch.setattr(service, '_is_enabled', lambda: True)

        result = await service.send_balance_topup_notification(
            user,
            transaction,
            0,
            topup_status='masked',
            referrer_info='Нет',
            subscription=None,
            promo_group=None,
            db=db,
        )

        assert result is True
        assert [kind for _, kind, _ in errors] == ['IntegrityError']
        assert db.is_active
        _assert_loaded(user, transaction)
        for loader in loaders.values():
            loader.assert_not_awaited()
        service._send_message.assert_awaited_once()


async def _fk_check_order(db) -> list[str]:
    """Tables in the order PostgreSQL runs the FK checks of a subscription_events INSERT."""
    rows = await db.execute(
        text(
            'SELECT c.confrelid::regclass::text FROM pg_trigger t '
            'JOIN pg_constraint c ON c.oid = t.tgconstraint '
            "WHERE t.tgrelid = 'subscription_events'::regclass "
            'AND t.tgfoid = \'pg_catalog."RI_FKey_check_ins"\'::regproc '
            'ORDER BY t.tgname'
        )
    )
    await db.commit()
    return [name.strip('"') for (name,) in rows]


async def test_deadlocked_event_insert_keeps_committed_purchase_and_caller_objects(postgres_database, monkeypatch):
    """#3376: the event INSERT deadlocks with a concurrent webhook transaction.

    The insert takes FOR KEY SHARE on each referenced row in FK-check order. The
    webhook holds FOR UPDATE on the second row, waits for the insert to queue, then
    asks for FOR UPDATE on the first one. The insert started waiting first, so its
    deadlock check fires first and PostgreSQL aborts it.
    """
    async with postgres_sessions(postgres_database, TABLES, count=3) as (db, webhook, observer):
        user, subscription, transaction = await _seed_purchase(db)
        _event_sessions(monkeypatch, db)
        raised = []
        errors = _capture_warnings(monkeypatch, raised)
        order = await _fk_check_order(observer)
        rows = {
            'users': (User, user.id),
            'subscriptions': (Subscription, subscription.id),
            'transactions': (Transaction, transaction.id),
        }
        assert set(order) == set(rows)

        def lock(table):
            model, row_id = rows[table]
            return select(model.id).where(model.id == row_id).with_for_update()

        await webhook.execute(lock(order[1]))
        service = notifications.AdminNotificationService(MagicMock())
        event = asyncio.create_task(
            service._record_subscription_event(
                event_type='purchase',
                user=user,
                subscription=subscription,
                transaction=transaction,
                amount_kopeks=35000,
                message='Subscription purchase',
            )
        )
        assert await lock_waiter_appeared(observer)
        await asyncio.sleep(0.3)
        await webhook.execute(lock(order[0]))
        recorded = await asyncio.wait_for(event, timeout=10)
        await webhook.commit()

        assert recorded is False
        assert len(errors) == 1
        assert isinstance(raised[0], DBAPIError)
        assert 'deadlock detected' in str(raised[0])
        # The purchase handler keeps reading its objects after the notification.
        _assert_loaded(user, subscription, transaction)
        assert (user.telegram_id, subscription.status, transaction.amount_kopeks) == (1, 'active', 35000)
        assert db.is_active
        assert await db.scalar(select(func.count(Subscription.id))) == 1
        assert await observer.scalar(select(func.count(Transaction.id))) == 1
        assert await observer.scalar(select(func.count(SubscriptionEvent.id))) == 0


async def test_event_insert_gives_up_on_rows_the_caller_still_locks(postgres_database, monkeypatch):
    """A caller that notifies before committing a FOR UPDATE must not hang on its own lock."""
    async with postgres_session(postgres_database, TABLES) as db:
        user, transaction = await _seed(db, paid=True)
        _event_sessions(monkeypatch, db)
        raised = []
        _capture_warnings(monkeypatch, raised)
        monkeypatch.setattr(notifications, 'EVENT_LOCK_TIMEOUT_MS', 300)
        await db.execute(select(User.id).where(User.id == user.id).with_for_update())
        service = notifications.AdminNotificationService(MagicMock())

        recorded = await asyncio.wait_for(
            service._record_subscription_event(
                event_type='balance_topup', user=user, subscription=None, transaction=transaction
            ),
            timeout=5,
        )
        await db.commit()

        assert recorded is False
        assert len(raised) == 1
        assert isinstance(raised[0], DBAPIError)
        assert 'lock timeout' in str(raised[0])
        _assert_loaded(user, transaction)
        assert await db.scalar(select(func.count(SubscriptionEvent.id))) == 0
