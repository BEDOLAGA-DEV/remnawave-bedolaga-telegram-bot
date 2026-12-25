"""Срок триала считается от одного момента: конец = начало + длительность.

Начало и конец раньше брались из двух разных ``datetime.now()`` с запросами к БД
между ними, и всё время этих запросов вычиталось из триала.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.crud import subscription as sub_crud
from app.database.models import SubscriptionStatus


class _AdvancingClock(datetime):
    """``now()`` уходит вперёд на 5 секунд при каждом вызове."""

    calls = 0

    @classmethod
    def now(cls, tz=None):
        cls.calls += 1
        return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=5 * cls.calls)


def _db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.expunge = MagicMock()
    return db


@pytest.fixture
def clock(monkeypatch):
    _AdvancingClock.calls = 0
    monkeypatch.setattr(sub_crud, 'datetime', _AdvancingClock)
    monkeypatch.setattr(type(sub_crud.settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(sub_crud, 'generate_unique_short_id', AsyncMock(return_value='abc123'))
    return _AdvancingClock


@pytest.mark.asyncio
async def test_new_trial_ends_exactly_duration_after_start(monkeypatch, clock):
    monkeypatch.setattr(sub_crud, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    db = _db()

    subscription = await sub_crud.create_trial_subscription(
        db, user_id=7, duration_days=3, traffic_limit_gb=10, device_limit=1, connected_squads=['sq']
    )

    assert subscription.end_date - subscription.start_date == timedelta(days=3)


@pytest.mark.asyncio
async def test_pending_trial_activation_ends_exactly_duration_after_start(monkeypatch, clock):
    pending = MagicMock()
    pending.is_trial = True
    pending.status = SubscriptionStatus.PENDING.value
    pending.tariff_id = None
    pending.remnawave_short_id = 'xyz'
    monkeypatch.setattr(sub_crud, 'get_subscription_by_user_id', AsyncMock(return_value=pending))
    db = _db()

    subscription = await sub_crud.create_trial_subscription(
        db, user_id=7, duration_days=3, traffic_limit_gb=10, device_limit=1, connected_squads=['sq']
    )

    assert subscription is pending
    assert subscription.end_date - subscription.start_date == timedelta(days=3)


@pytest.mark.asyncio
async def test_new_paid_subscription_ends_exactly_duration_after_start(monkeypatch, clock):
    monkeypatch.setattr(sub_crud, '_trial_conversion_candidate', AsyncMock(return_value=None))
    monkeypatch.setattr(sub_crud, '_resolve_connected_squads', AsyncMock(return_value=['sq']))
    monkeypatch.setattr(sub_crud, 'deactivate_user_trial_subscriptions', AsyncMock(return_value=[]))
    db = _db()

    subscription = await sub_crud.create_paid_subscription(db, user_id=7, duration_days=30, connected_squads=['sq'])

    assert subscription.end_date - subscription.start_date == timedelta(days=30)
    assert subscription.pending_panel_expire_at == subscription.end_date
