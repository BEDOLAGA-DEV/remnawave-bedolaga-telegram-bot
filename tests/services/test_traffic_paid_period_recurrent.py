"""Recurrent auto-charges move the managed MONTH_PAID_PERIOD cycle like a paid CRUD extension."""

from datetime import UTC, datetime, timedelta

from app.database.models import Subscription
from app.services.traffic_accounting import Allowance, TrafficAccount
from app.services.traffic_accounting_store import initialize_account, load_account
from tests.services.test_traffic_accounting_store import database


GB = 1024**3


async def _managed(db, *, now, end_date, anchor, last_base, next_refresh):
    state = await initialize_account(
        db,
        1,
        TrafficAccount('panel', 0, 0, (Allowance('base:old', GB // 2, next_refresh, GB),)),
        strategy='MONTH_PAID_PERIOD',
        timezone='UTC',
        anchor=anchor,
        next_refresh_at=next_refresh,
    )
    state.phase = 'ready'
    state.base_budget_bytes = GB
    state.last_base_operation_at = last_base
    sub = await db.get(Subscription, 1)
    sub.traffic_accounting_mode = 'managed'
    sub.traffic_limit_gb = 1
    sub.purchased_traffic_gb = 0
    sub.is_trial = False
    sub.status = 'expired' if end_date <= now else 'active'
    sub.end_date = end_date
    sub.traffic_cycle_anchor_at = anchor
    sub.traffic_cycle_next_anchor_at = None
    await db.commit()
    return sub


async def test_recurrent_charge_after_lapse_makes_the_new_cycle_base_due(monkeypatch):
    """Lava/Platega/Cashera/CisPay: model method + align → the restarted cycle gets its base now."""
    from app.services.traffic_paid_period import align_managed_paid_period_refresh

    now = datetime.now(UTC)
    async with database(monkeypatch) as db:
        old_anchor = now - timedelta(days=40)
        sub = await _managed(
            db,
            now=now,
            end_date=now - timedelta(days=5),
            anchor=old_anchor,
            last_base=now - timedelta(days=10),
            next_refresh=now + timedelta(days=20),
        )
        sub.extend_subscription(30)
        # The gateway's own clock runs later than the model method: no 1-second race.
        await align_managed_paid_period_refresh(db, sub, now=datetime.now(UTC) + timedelta(seconds=5))
        _, state = await load_account(db, 1)
        restarted = sub.traffic_cycle_anchor_at
        assert restarted > old_anchor
        assert state.next_refresh_at.replace(tzinfo=UTC) == restarted


async def test_recurrent_early_charge_keeps_the_running_cycle(monkeypatch):
    from app.services.traffic_paid_period import align_managed_paid_period_refresh

    now = datetime.now(UTC)
    async with database(monkeypatch) as db:
        anchor = now - timedelta(days=10)
        scheduled = now + timedelta(days=20)
        sub = await _managed(
            db,
            now=now,
            end_date=now + timedelta(days=50),
            anchor=anchor,
            last_base=anchor + timedelta(minutes=1),
            next_refresh=scheduled,
        )
        sub.extend_subscription(30)
        await align_managed_paid_period_refresh(db, sub, now=datetime.now(UTC))
        _, state = await load_account(db, 1)
        assert sub.traffic_cycle_anchor_at.replace(tzinfo=UTC) == anchor
        assert state.next_refresh_at.replace(tzinfo=UTC) == scheduled


async def test_paid_grant_of_a_restarted_cycle_issues_a_fresh_base(monkeypatch):
    """The grant staged by the gateway must not carry last cycle's consumption over."""
    from app.config import settings
    from app.services.traffic_base_grant_service import stage_paid_base_grant

    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
    now = datetime.now(UTC)
    async with database(monkeypatch) as db:
        sub = await _managed(
            db,
            now=now,
            end_date=now - timedelta(days=5),
            anchor=now - timedelta(days=40),
            last_base=now - timedelta(days=10),
            next_refresh=now + timedelta(days=20),
        )
        sub.extend_subscription(30)
        intent = await stage_paid_base_grant(db, sub, operation_key='lava:payment:1', reset_base=False)
        assert intent.reset_base is True


async def test_paid_grant_within_the_running_cycle_keeps_consumption(monkeypatch):
    from app.config import settings
    from app.services.traffic_base_grant_service import stage_paid_base_grant

    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
    now = datetime.now(UTC)
    async with database(monkeypatch) as db:
        anchor = now - timedelta(days=10)
        sub = await _managed(
            db,
            now=now,
            end_date=now + timedelta(days=50),
            anchor=anchor,
            last_base=anchor + timedelta(minutes=1),
            next_refresh=now + timedelta(days=20),
        )
        sub.extend_subscription(30)
        intent = await stage_paid_base_grant(db, sub, operation_key='lava:payment:2', reset_base=False)
        assert intent.reset_base is False


def test_unissued_cycle_start_needs_a_base_operation_reference():
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from app.services.traffic_paid_period import unissued_cycle_start

    now = datetime(2027, 1, 15, tzinfo=UTC)
    sub = SimpleNamespace(traffic_cycle_anchor_at=datetime(2027, 1, 10, tzinfo=UTC), traffic_cycle_next_anchor_at=None)
    utc = ZoneInfo('UTC')
    assert unissued_cycle_start(SimpleNamespace(last_base_operation_at=None), sub, now=now, timezone=utc) is None
    issued = SimpleNamespace(last_base_operation_at=datetime(2027, 1, 10, 0, 1, tzinfo=UTC))
    assert unissued_cycle_start(issued, sub, now=now, timezone=utc) is None
    stale = SimpleNamespace(last_base_operation_at=datetime(2026, 12, 20, tzinfo=UTC))
    assert unissued_cycle_start(stale, sub, now=now, timezone=utc) == datetime(2027, 1, 10, tzinfo=UTC)
