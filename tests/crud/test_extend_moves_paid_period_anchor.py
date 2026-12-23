"""extend_subscription keeps the MONTH_PAID_PERIOD anchors in step with paid periods."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.database.crud.subscription import extend_subscription
from app.database.models import Subscription, SubscriptionStatus
from tests.crud.test_extend_expired_keeps_tariff_traffic_limit import (
    TABLES,
    _configure,
    _subscription,
    _tariff,
    _user,
)
from tests.fixtures.sqlite_memory import memory_session


def _aware(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def _extend(monkeypatch, row, days=30):
    _configure(monkeypatch, reset_on_payment=False, traffic_mode='selectable', fixed_gb=0)
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_user())
        db.add(_tariff())
        db.add(row)
        await db.commit()
        subscription = await db.get(Subscription, 10)
        previous_end = _aware(subscription.end_date)
        before = datetime.now(UTC)
        await extend_subscription(db, subscription, days)
        await db.refresh(subscription)
        return subscription, previous_end, before


async def test_early_renewal_starts_next_cycle_at_previous_end(monkeypatch):
    row = _subscription(status=SubscriptionStatus.ACTIVE.value, days_from_now=10)
    anchor = datetime.now(UTC) - timedelta(days=20)
    row.traffic_cycle_anchor_at = anchor
    subscription, previous_end, _ = await _extend(monkeypatch, row)
    assert _aware(subscription.traffic_cycle_anchor_at) == anchor
    assert _aware(subscription.traffic_cycle_next_anchor_at) == previous_end


@pytest.mark.parametrize('status', [SubscriptionStatus.EXPIRED.value, SubscriptionStatus.ACTIVE.value])
async def test_renewal_after_expiry_restarts_cycle_now(monkeypatch, status):
    row = _subscription(status=status, days_from_now=-3)
    row.traffic_cycle_anchor_at = datetime.now(UTC) - timedelta(days=33)
    subscription, _, before = await _extend(monkeypatch, row)
    assert _aware(subscription.traffic_cycle_anchor_at) >= before
    assert subscription.traffic_cycle_next_anchor_at is None


async def test_shortening_keeps_anchors(monkeypatch):
    row = _subscription(status=SubscriptionStatus.ACTIVE.value, days_from_now=10)
    anchor = datetime.now(UTC) - timedelta(days=20)
    row.traffic_cycle_anchor_at = anchor
    subscription, _, _ = await _extend(monkeypatch, row, days=-2)
    assert _aware(subscription.traffic_cycle_anchor_at) == anchor
    assert subscription.traffic_cycle_next_anchor_at is None
