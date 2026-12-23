"""#3376: an admin event write must not commit, roll back or expire the purchase session."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import func, inspect as sa_inspect, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.models import (
    Base,
    PromoGroup,
    Subscription,
    SubscriptionEvent,
    Tariff,
    Transaction,
    User,
    tariff_promo_groups,
)
from app.services import (
    admin_notification_service as notifications,
    subscription_auto_purchase_service as auto_purchase,
)
from tests.fixtures.sqlite_memory import ensure_real_aiosqlite


TABLES = [
    PromoGroup.__table__,
    tariff_promo_groups,
    User.__table__,
    Tariff.__table__,
    Subscription.__table__,
    Transaction.__table__,
    SubscriptionEvent.__table__,
]


@contextlib.asynccontextmanager
async def _sessions(tmp_path, monkeypatch):
    """Caller session and the factory the event helper uses, on one file database."""
    ensure_real_aiosqlite(monkeypatch)
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "events.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(notifications, 'AsyncSessionLocal', maker)
    try:
        async with maker() as db:
            yield db, maker
    finally:
        await engine.dispose()


async def _committed_purchase(db):
    user = User(telegram_id=101, username='masked-101', first_name='masked', language='ru', balance_kopeks=5000)
    db.add(user)
    db.add(Tariff(id=7, name='Masked tariff', is_active=True, device_limit=1, period_prices={'30': 30000}))
    await db.flush()
    subscription = Subscription(
        user_id=user.id,
        tariff_id=7,
        status='active',
        device_limit=1,
        start_date=datetime.now(UTC),
        end_date=datetime.now(UTC) + timedelta(days=30),
    )
    transaction = Transaction(
        user_id=user.id, type='subscription_payment', amount_kopeks=-30000, payment_method='balance', is_completed=True
    )
    db.add_all([subscription, transaction])
    await db.commit()
    return user, subscription, transaction


def _enabled_service(monkeypatch):
    service = notifications.AdminNotificationService(MagicMock())
    monkeypatch.setattr(service, '_is_enabled', lambda: True)
    service._send_message = AsyncMock(return_value=True)
    return service


async def test_failed_event_write_leaves_purchase_session_intact(tmp_path, monkeypatch):
    async with _sessions(tmp_path, monkeypatch) as (db, maker):
        user, subscription, transaction = await _committed_purchase(db)
        deadlock = OperationalError('INSERT INTO subscription_events', {}, Exception('deadlock detected'))

        async def deadlocked_insert(event_db, **kwargs):
            # The real INSERT runs inside the session's transaction before it fails.
            await event_db.execute(select(1))
            raise deadlock

        monkeypatch.setattr(notifications, 'create_subscription_event', deadlocked_insert)
        service = _enabled_service(monkeypatch)

        result = await service.send_subscription_purchase_notification(
            db, user, subscription, transaction, 30, purchase_type='renewal'
        )

        assert result is True
        assert 'Masked tariff' in service._send_message.call_args.args[0]
        for instance in (user, subscription, transaction):
            assert not sa_inspect(instance).expired_attributes
        # What the purchase handler reads after the notification.
        assert user.telegram_id == 101
        assert subscription.tariff_id == 7
        async with maker() as other:
            assert await other.scalar(select(func.count(Subscription.id))) == 1
            assert await other.scalar(select(func.count(Transaction.id))) == 1
            assert await other.scalar(select(func.count(SubscriptionEvent.id))) == 0


async def test_event_write_does_not_commit_caller_pending_changes(tmp_path, monkeypatch):
    async with _sessions(tmp_path, monkeypatch) as (db, maker):
        user, subscription, transaction = await _committed_purchase(db)
        user.balance_kopeks = 1  # pending in the caller's session, not ours to commit
        service = _enabled_service(monkeypatch)

        await service.send_subscription_purchase_notification(db, user, subscription, transaction, 30)

        async with maker() as other:
            event = await other.scalar(select(SubscriptionEvent))
            assert await other.scalar(select(User.balance_kopeks)) == 5000
        assert (event.event_type, event.user_id, event.subscription_id, event.transaction_id) == (
            'purchase',
            user.id,
            subscription.id,
            transaction.id,
        )
        assert event.amount_kopeks == 30000
        assert event.extra == {
            'period_days': 30,
            'was_trial_conversion': False,
            'payment_method': service._get_payment_method_display('balance'),
        }
        assert user.balance_kopeks == 1


async def test_email_notice_guard_does_not_raise_on_unreadable_user():
    class Expired:
        id = 1

        @property
        def telegram_id(self):
            raise RuntimeError('MissingGreenlet stand-in')

    await auto_purchase._notify_email_user_auto_purchase(Expired(), SimpleNamespace(), None, renewed=True)
