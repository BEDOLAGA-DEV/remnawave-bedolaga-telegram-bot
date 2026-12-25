"""Wheel prize days go through the common subscription extension.

The spin loaded the subscription before it locked anything. The prize days are
counted from the end date read under the row lock, so a renewal committed in
between is kept. A disabled subscription or one billed by live autopay gets
the prize on the balance instead: the extension would lift the disable or
clash with the recurring payment.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app.config import Settings
from app.database.models import Base, Subscription, SubscriptionStatus, Transaction, User, WheelPrize
from app.services.wheel_service import FortuneWheelService
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)


@pytest.fixture(autouse=True)
def _single_tariff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Settings, 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr('app.services.event_emitter.event_emitter.emit', _noop)
    monkeypatch.setattr('app.services.promo_group_assignment.maybe_assign_promo_group_by_total_spent', _noop)


async def _noop(*args, **kwargs) -> None:
    return None


def _prize() -> WheelPrize:
    return WheelPrize(
        id=1,
        config_id=1,
        prize_type='subscription_days',
        prize_value=5,
        display_name='5 days',
        prize_value_kopeks=3000,
    )


async def _seed(db, status: str) -> tuple[User, Subscription, datetime]:
    end_date = datetime.now(UTC) + timedelta(days=10)
    user = User(id=1, telegram_id=1001, first_name='U', language='ru', status='active', balance_kopeks=0)
    db.add(user)
    await db.flush()
    subscription = Subscription(
        id=10,
        user_id=1,
        status=status,
        is_trial=False,
        start_date=end_date - timedelta(days=30),
        end_date=end_date,
        traffic_limit_gb=0,
        device_limit=1,
        connected_squads=[],
        remnawave_short_id='short10',
    )
    db.add(subscription)
    await db.commit()
    return user, subscription, end_date


async def _end_date(db) -> datetime:
    value = await db.scalar(select(Subscription.end_date).where(Subscription.id == 10))
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def test_prize_days_count_from_end_date_committed_after_the_spin_loaded_it(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user, subscription, end_date = await _seed(db, SubscriptionStatus.ACTIVE.value)
        # A renewal commits +30 days; the spin still holds the end date it loaded.
        await db.execute(
            update(Subscription)
            .where(Subscription.id == 10)
            .values(end_date=end_date + timedelta(days=30))
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        assert subscription.end_date == end_date

        await FortuneWheelService()._apply_prize(db, user, _prize(), config=None, subscription=subscription)
        await db.commit()

        assert await _end_date(db) - end_date == timedelta(days=35), 'the renewal +30 was overwritten'


async def test_expired_subscription_is_revived_by_prize_days(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user, subscription, _ = await _seed(db, SubscriptionStatus.EXPIRED.value)
        subscription.end_date = datetime.now(UTC) - timedelta(days=3)
        await db.commit()

        await FortuneWheelService()._apply_prize(db, user, _prize(), config=None, subscription=subscription)
        await db.commit()

        assert await db.scalar(select(Subscription.status).where(Subscription.id == 10)) == 'active'
        assert await _end_date(db) > datetime.now(UTC) + timedelta(days=4)


async def test_disabled_subscription_gets_prize_on_balance(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user, subscription, end_date = await _seed(db, SubscriptionStatus.DISABLED.value)

        await FortuneWheelService()._apply_prize(db, user, _prize(), config=None, subscription=subscription)
        await db.commit()

        assert await db.scalar(select(Subscription.status).where(Subscription.id == 10)) == 'disabled'
        assert await _end_date(db) == end_date
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == 3000
        assert [t.amount_kopeks for t in (await db.scalars(select(Transaction))).all()] == [3000]
