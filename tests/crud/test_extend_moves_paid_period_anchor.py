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


async def _extend(monkeypatch, row, days=30, **kwargs):
    _configure(monkeypatch, reset_on_payment=False, traffic_mode='selectable', fixed_gb=0)
    kwargs.setdefault('paid_period', True)
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_user())
        db.add(_tariff())
        other = _tariff()
        other.id, other.name = 2, 'Другой'
        db.add(other)
        db.add(row)
        await db.commit()
        subscription = await db.get(Subscription, 10)
        previous_end = _aware(subscription.end_date)
        before = datetime.now(UTC)
        await extend_subscription(db, subscription, days, **kwargs)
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


@pytest.mark.parametrize('status', [SubscriptionStatus.ACTIVE.value, SubscriptionStatus.EXPIRED.value])
async def test_bonus_days_never_move_the_anchor(monkeypatch, status):
    """Referral, promo, wheel, contest and admin days: no early renewal, no extra base."""
    row = _subscription(status=status, days_from_now=10 if status == 'active' else -3)
    anchor = datetime.now(UTC) - timedelta(days=20)
    row.traffic_cycle_anchor_at = anchor
    subscription, _, _ = await _extend(monkeypatch, row, days=7, paid_period=False)
    assert _aware(subscription.traffic_cycle_anchor_at) == anchor
    assert subscription.traffic_cycle_next_anchor_at is None


async def test_free_tariff_switch_keeps_the_cycle(monkeypatch):
    """A switch that does not reset usage (free) grants no fresh base."""
    row = _subscription(status=SubscriptionStatus.ACTIVE.value, days_from_now=10)
    anchor = datetime.now(UTC) - timedelta(days=20)
    row.traffic_cycle_anchor_at = anchor
    for paid, reset in ((False, None), (True, False)):
        subscription, _, _ = await _extend(
            monkeypatch,
            row if paid is False else _with_anchor(anchor),
            days=30,
            tariff_id=2,
            traffic_limit_gb=50,
            paid_period=paid,
            reset_used_traffic=reset,
        )
        assert _aware(subscription.traffic_cycle_anchor_at) == anchor
        assert subscription.traffic_cycle_next_anchor_at is None


async def test_paid_tariff_switch_with_reset_restarts_the_cycle(monkeypatch):
    row = _with_anchor(datetime.now(UTC) - timedelta(days=20))
    subscription, _, before = await _extend(
        monkeypatch, row, days=30, tariff_id=2, traffic_limit_gb=50, reset_used_traffic=True
    )
    assert _aware(subscription.traffic_cycle_anchor_at) >= before
    assert subscription.traffic_cycle_next_anchor_at is None


def _with_anchor(anchor):
    row = _subscription(status=SubscriptionStatus.ACTIVE.value, days_from_now=10)
    row.traffic_cycle_anchor_at = anchor
    return row


def test_recurring_model_extension_moves_the_anchor():
    """Lava, Platega, Cashera and CisPay extend through the model method."""
    anchor = datetime.now(UTC) - timedelta(days=20)
    end = datetime.now(UTC) + timedelta(days=10)
    sub = Subscription(status='active', end_date=end, traffic_cycle_anchor_at=anchor)
    sub.extend_subscription(30)
    assert (sub.traffic_cycle_anchor_at, sub.traffic_cycle_next_anchor_at) == (anchor, end)
    expired = Subscription(
        status='expired', end_date=datetime.now(UTC) - timedelta(days=1), traffic_cycle_anchor_at=anchor
    )
    before = datetime.now(UTC)
    expired.extend_subscription(30)
    assert expired.traffic_cycle_anchor_at >= before
