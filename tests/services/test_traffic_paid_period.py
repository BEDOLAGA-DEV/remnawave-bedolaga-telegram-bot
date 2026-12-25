"""MONTH_PAID_PERIOD: the monthly cycle follows the paid period, not the calendar 1st."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.services.traffic_accounting_schedule import (
    last_paid_period_boundary,
    next_base_refresh,
    next_paid_period_boundary,
)
from app.services.traffic_paid_period import advance_paid_period, paid_period_anchors, reset_due


UTC_ZONE = ZoneInfo('UTC')
PAID = datetime(2026, 11, 9, 15, 30, tzinfo=UTC)


def at(*args):
    return datetime(*args, tzinfo=UTC)


def test_cycle_follows_the_day_of_payment():
    """Paid on 9 Nov for 360 days: refresh on 9 Dec, 9 Jan, ... at the payment time."""
    refresh = next_paid_period_boundary(now=at(2026, 11, 20), anchor=PAID, next_anchor=None, timezone=UTC_ZONE)
    assert refresh == at(2026, 12, 9, 15, 30)
    refresh = next_paid_period_boundary(now=refresh, anchor=PAID, next_anchor=None, timezone=UTC_ZONE)
    assert refresh == at(2027, 1, 9, 15, 30)


def test_no_refresh_on_the_day_of_payment_itself():
    refresh = next_paid_period_boundary(now=PAID, anchor=PAID, next_anchor=None, timezone=UTC_ZONE)
    assert refresh == at(2026, 12, 9, 15, 30)
    assert last_paid_period_boundary(now=PAID, anchor=PAID, next_anchor=None, timezone=UTC_ZONE) == PAID


@pytest.mark.parametrize(
    ('now', 'expected'),
    [
        (at(2027, 2, 1), at(2027, 2, 28)),
        (at(2027, 3, 1), at(2027, 3, 31)),
        (at(2027, 4, 1), at(2027, 4, 30)),
        (at(2028, 2, 1), at(2028, 2, 29)),
    ],
)
def test_month_end_anchor_clamps_without_drifting(now, expected):
    anchor = at(2027, 1, 31)
    assert next_paid_period_boundary(now=now, anchor=anchor, next_anchor=None, timezone=UTC_ZONE) == expected


def test_last_boundary_with_month_end_anchor():
    anchor = at(2027, 1, 31)
    assert last_paid_period_boundary(now=at(2027, 3, 15), anchor=anchor, next_anchor=None, timezone=UTC_ZONE) == at(
        2027, 2, 28
    )
    assert last_paid_period_boundary(now=at(2027, 3, 31), anchor=anchor, next_anchor=None, timezone=UTC_ZONE) == at(
        2027, 3, 31
    )


def test_local_timezone_keeps_wall_clock_day():
    moscow = ZoneInfo('Europe/Moscow')
    anchor = datetime(2026, 11, 30, 23, 0, tzinfo=moscow)
    refresh = next_paid_period_boundary(
        now=anchor + timedelta(days=1), anchor=anchor, next_anchor=None, timezone=moscow
    )
    assert refresh.astimezone(moscow) == datetime(2026, 12, 30, 23, 0, tzinfo=moscow)


def test_next_paid_period_start_interrupts_the_cycle():
    """Early renewal: the new cycle starts when the next paid period starts."""
    next_period = at(2026, 12, 20)
    refresh = next_paid_period_boundary(now=at(2026, 12, 10), anchor=PAID, next_anchor=next_period, timezone=UTC_ZONE)
    assert refresh == next_period
    after = next_paid_period_boundary(now=next_period, anchor=PAID, next_anchor=next_period, timezone=UTC_ZONE)
    assert after == at(2027, 1, 20)
    assert (
        last_paid_period_boundary(now=at(2027, 1, 5), anchor=PAID, next_anchor=next_period, timezone=UTC_ZONE)
        == next_period
    )


def test_next_base_refresh_dispatches_paid_period():
    refresh = next_base_refresh('MONTH_PAID_PERIOD', now=at(2026, 11, 20), anchor=PAID, timezone=UTC_ZONE)
    assert refresh == at(2026, 12, 9, 15, 30)


def subscription(**fields):
    base = dict(
        traffic_cycle_anchor_at=None,
        traffic_cycle_next_anchor_at=None,
        start_date=PAID,
        created_at=PAID - timedelta(days=5),
    )
    base.update(fields)
    return SimpleNamespace(**base)


def test_anchor_falls_back_to_start_date():
    assert paid_period_anchors(subscription()) == (PAID, None)


def test_early_renewal_schedules_next_period_start():
    sub = subscription(traffic_cycle_anchor_at=PAID)
    old_end = PAID + timedelta(days=360)
    advance_paid_period(sub, previous_end=old_end, now=at(2027, 10, 1), restarted=False)
    assert sub.traffic_cycle_anchor_at == PAID
    assert sub.traffic_cycle_next_anchor_at == old_end


def test_second_early_renewal_keeps_the_earlier_period_start():
    first_end = PAID + timedelta(days=30)
    sub = subscription(traffic_cycle_anchor_at=PAID, traffic_cycle_next_anchor_at=first_end)
    advance_paid_period(sub, previous_end=first_end + timedelta(days=30), now=at(2026, 11, 20), restarted=False)
    assert sub.traffic_cycle_next_anchor_at == first_end


def test_renewal_after_next_period_started_promotes_it():
    first_end = PAID + timedelta(days=30)
    sub = subscription(traffic_cycle_anchor_at=PAID, traffic_cycle_next_anchor_at=first_end)
    second_end = first_end + timedelta(days=30)
    advance_paid_period(sub, previous_end=second_end, now=first_end + timedelta(days=3), restarted=False)
    assert sub.traffic_cycle_anchor_at == first_end
    assert sub.traffic_cycle_next_anchor_at == second_end


def test_expired_subscription_restarts_cycle_when_access_resumes():
    sub = subscription(traffic_cycle_anchor_at=PAID, traffic_cycle_next_anchor_at=PAID + timedelta(days=30))
    resumed = PAID + timedelta(days=400)
    advance_paid_period(sub, previous_end=PAID + timedelta(days=360), now=resumed, restarted=False)
    assert sub.traffic_cycle_anchor_at == resumed
    assert sub.traffic_cycle_next_anchor_at is None


def test_tariff_change_restarts_cycle():
    sub = subscription(traffic_cycle_anchor_at=PAID)
    moment = PAID + timedelta(days=10)
    advance_paid_period(sub, previous_end=PAID + timedelta(days=30), now=moment, restarted=True)
    assert (sub.traffic_cycle_anchor_at, sub.traffic_cycle_next_anchor_at) == (moment, None)


def panel(*, last_reset=None, known=True, created=PAID - timedelta(days=100)):
    return SimpleNamespace(last_traffic_reset_at=last_reset, last_traffic_reset_at_known=known, created_at=created)


def test_reset_due_only_before_boundary():
    boundary = at(2026, 12, 9, 15, 30)
    assert reset_due(panel(last_reset=at(2026, 11, 9, 16)), boundary) is True
    assert reset_due(panel(last_reset=boundary + timedelta(seconds=5)), boundary) is False


def test_fresh_account_needs_no_reset():
    assert reset_due(panel(created=PAID + timedelta(seconds=30)), PAID) is False


def test_unknown_reset_marker_is_not_a_reset_decision():
    assert reset_due(panel(known=False), PAID) is None


class LegacyPanel:
    def __init__(self, *, last_reset):
        self.user = SimpleNamespace(
            id=321,
            last_traffic_reset_at=last_reset,
            last_traffic_reset_at_known=True,
            created_at=PAID - timedelta(days=100),
            used_traffic_bytes=0,
        )
        self.resets = 0
        self.lose_response = False

    async def get_user_by_id(self, user_id):
        assert user_id == 321
        return self.user

    async def reset_user_traffic(self, user_id, *, enrich=True):
        self.resets += 1
        self.user.last_traffic_reset_at = datetime.now(UTC)
        if self.lose_response:
            raise TimeoutError('response lost')
        return self.user


async def _legacy_db(monkeypatch, db):
    from app.config import settings
    from app.database.models import Subscription, Tariff

    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda _self: True)
    db.add(Tariff(id=7, name='Paid', traffic_reset_mode='MONTH_PAID_PERIOD', traffic_limit_gb=200))
    sub = await db.get(Subscription, 1)
    sub.tariff_id = 7
    sub.status = 'active'
    sub.is_trial = False
    sub.traffic_limit_gb = 200
    sub.remnawave_id = 321
    sub.traffic_cycle_anchor_at = PAID
    sub.end_date = PAID + timedelta(days=360)
    # The mode was already on at the purchase boundary.
    sub.last_paid_reset_boundary_at = PAID
    await db.commit()


async def test_legacy_reset_happens_once_per_boundary_even_after_lost_response(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.traffic_paid_period import PaidPeriodResetScan, process_paid_period_resets
    from tests.services.test_traffic_accounting_store import database

    async with database(monkeypatch) as db:
        await _legacy_db(monkeypatch, db)
        factory = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        api = LegacyPanel(last_reset=at(2026, 11, 9, 16))
        api.lose_response = True
        now = at(2026, 12, 9, 16)
        assert await process_paid_period_resets(factory, api, now=now) == 0
        assert api.resets == 1
        # The lost response left no local marker; the panel's own marker prevents a repeat.
        api.lose_response = False
        assert await process_paid_period_resets(factory, api, now=now) == 0
        assert api.resets == 1
        # That answer is recorded: a fresh scan (restart) does not ask the panel again.
        fetched = []
        original = api.get_user_by_id

        async def counting(user_id):
            fetched.append(user_id)
            return await original(user_id)

        api.get_user_by_id = counting
        assert await process_paid_period_resets(factory, api, now=now, scan=PaidPeriodResetScan()) == 0
        assert fetched == []
        # Next boundary resets again.
        assert await process_paid_period_resets(factory, api, now=at(2027, 1, 9, 16)) == 1
        assert api.resets == 2


async def test_legacy_reset_skips_managed_and_other_modes(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.database.models import Subscription
    from app.services.traffic_paid_period import process_paid_period_resets
    from tests.services.test_traffic_accounting_store import database

    async with database(monkeypatch) as db:
        await _legacy_db(monkeypatch, db)
        sub = await db.get(Subscription, 1)
        sub.traffic_accounting_mode = 'managed'
        await db.commit()
        factory = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        api = LegacyPanel(last_reset=at(2026, 11, 9, 16))
        assert await process_paid_period_resets(factory, api, now=at(2026, 12, 9, 16)) == 0
        assert api.resets == 0


async def test_managed_paid_period_refresh_follows_subscription_anchor(monkeypatch):
    from app.database.models import Subscription
    from app.services.traffic_accounting import Allowance, TrafficAccount
    from app.services.traffic_accounting_service import lock_accounting_subscription, reconcile_account_locked
    from app.services.traffic_accounting_store import initialize_account, load_account
    from tests.services.test_traffic_accounting_service import snapshot
    from tests.services.test_traffic_accounting_store import database

    gb = 1024**3
    boundary = at(2026, 12, 9, 15, 30)
    async with database(monkeypatch) as db:
        state = await initialize_account(
            db,
            1,
            TrafficAccount('123@2025-11-16T00:00:00+00:00', 100, 100, (Allowance('base:migration', 0, boundary, gb),)),
            strategy='MONTH_PAID_PERIOD',
            timezone='UTC',
            anchor=at(2025, 11, 16),
            next_refresh_at=boundary,
        )
        state.phase = 'ready'
        sub = await db.get(Subscription, 1)
        sub.traffic_accounting_mode = 'managed'
        sub.traffic_limit_gb = 2
        sub.traffic_cycle_anchor_at = PAID
        await db.commit()
        sub, _ = await lock_accounting_subscription(db, 1)
        panel = snapshot(used=100, lifetime=100, strategy='NO_RESET')
        account = await reconcile_account_locked(db, sub, panel, now=boundary)
        _, state = await load_account(db, 1)
        assert account.remaining_bytes(boundary) == 2 * gb
        key = f'base:calendar:{at(2027, 1, 9, 15, 30).isoformat()}'
        assert key in {item.key for item in account.allowances}
        assert state.next_refresh_at.replace(tzinfo=UTC) == at(2027, 1, 9, 15, 30)


def test_panel_gets_no_reset_while_the_bot_keeps_the_calendar():
    from app.external.remnawave_api import TrafficLimitStrategy
    from app.services.panel_sync.traffic_strategy import get_business_reset_strategy, get_traffic_reset_strategy

    tariff = SimpleNamespace(traffic_reset_mode='MONTH_PAID_PERIOD', name='Paid')
    assert get_traffic_reset_strategy(tariff) is TrafficLimitStrategy.NO_RESET
    assert get_business_reset_strategy(tariff) == 'MONTH_PAID_PERIOD'
    assert get_business_reset_strategy(SimpleNamespace(traffic_reset_mode='MONTH_ROLLING', name='R')) == 'MONTH_ROLLING'


def test_bot_admin_lists_the_mode():
    from app.handlers.admin.tariffs import (
        TRAFFIC_RESET_MODES,
        _format_traffic_reset_mode,
        get_traffic_reset_mode_keyboard,
    )

    assert ('MONTH_PAID_PERIOD', 'ADMIN_TARIFF_RESET_PAID_PERIOD', 'ADMIN_TARIFF_RESET_PAID_PERIOD_DESC') in (
        TRAFFIC_RESET_MODES
    )
    assert 'paid period' in _format_traffic_reset_mode('MONTH_PAID_PERIOD', language='en')
    keyboard = get_traffic_reset_mode_keyboard(12345, 'MONTH_PAID_PERIOD', 'en')
    data = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert 'admin_tariff_set_reset_mode:12345:MONTH_PAID_PERIOD' in data
    assert all(len(item.encode()) <= 64 for item in data)


async def test_managed_refresh_is_only_pulled_earlier(monkeypatch):
    from app.database.models import Subscription
    from app.services.traffic_accounting import TrafficAccount
    from app.services.traffic_accounting_store import initialize_account, load_account
    from app.services.traffic_paid_period import align_managed_paid_period_refresh
    from tests.services.test_traffic_accounting_store import database

    scheduled = at(2026, 12, 9, 15, 30)
    async with database(monkeypatch) as db:
        state = await initialize_account(
            db,
            1,
            TrafficAccount('123@x', 0, 0, ()),
            strategy='MONTH_PAID_PERIOD',
            timezone='UTC',
            anchor=PAID,
            next_refresh_at=scheduled,
        )
        state.phase = 'ready'
        sub = await db.get(Subscription, 1)
        sub.traffic_accounting_mode = 'managed'
        sub.traffic_cycle_anchor_at = PAID
        # Early renewal whose next period starts after the scheduled refresh: unchanged.
        sub.traffic_cycle_next_anchor_at = at(2026, 12, 20)
        await db.commit()
        await align_managed_paid_period_refresh(db, sub, now=at(2026, 11, 20))
        _, state = await load_account(db, 1)
        assert state.next_refresh_at.replace(tzinfo=UTC) == scheduled
        # Return after expiry: the new cycle starts now, so its base is due now.
        resumed = at(2026, 11, 25)
        sub.traffic_cycle_anchor_at, sub.traffic_cycle_next_anchor_at = resumed, None
        await align_managed_paid_period_refresh(db, sub, now=resumed)
        _, state = await load_account(db, 1)
        assert state.next_refresh_at.replace(tzinfo=UTC) == resumed
