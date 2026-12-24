"""MONTH_PAID_PERIOD classic reset scan: bounded, lock-free reads, durable marker, strict re-check."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import Base, Subscription, Tariff, User
from app.services.traffic_accounting_schedule import last_paid_period_boundary, next_paid_period_boundary
from app.services.traffic_paid_period import PaidPeriodResetScan
from tests.fixtures.sqlite_memory import memory_session


UTC_ZONE = ZoneInfo('UTC')
PAID = datetime(2026, 11, 9, 15, 30, tzinfo=UTC)
BOUNDARY = datetime(2026, 12, 9, 15, 30, tzinfo=UTC)
AFTER = BOUNDARY + timedelta(minutes=30)


def at(*args):
    return datetime(*args, tzinfo=UTC)


# --- item 1: month lengths -------------------------------------------------


def test_monthly_boundary_just_before_the_next_paid_period_is_skipped():
    """30 days from 1 Feb end on 3 Mar; the 1 Mar boundary would refresh twice in two days."""
    anchor, next_period = at(2027, 2, 1), at(2027, 3, 3)
    assert next_paid_period_boundary(
        now=at(2027, 2, 10), anchor=anchor, next_anchor=next_period, timezone=UTC_ZONE
    ) == (next_period)
    assert last_paid_period_boundary(now=at(2027, 3, 2), anchor=anchor, next_anchor=next_period, timezone=UTC_ZONE) == (
        anchor
    )
    # Without a known next period the monthly boundary stays.
    assert next_paid_period_boundary(now=at(2027, 2, 10), anchor=anchor, next_anchor=None, timezone=UTC_ZONE) == at(
        2027, 3, 1
    )


def test_boundary_well_before_the_next_paid_period_is_kept():
    anchor, next_period = at(2027, 1, 1), at(2027, 2, 9)
    assert next_paid_period_boundary(
        now=at(2027, 1, 10), anchor=anchor, next_anchor=next_period, timezone=UTC_ZONE
    ) == (at(2027, 2, 1))
    assert last_paid_period_boundary(now=at(2027, 2, 3), anchor=anchor, next_anchor=next_period, timezone=UTC_ZONE) == (
        at(2027, 2, 1)
    )


# --- fixtures --------------------------------------------------------------


class CountingFactory:
    """Session factory that knows how many sessions are open right now."""

    def __init__(self, maker):
        self.maker = maker
        self.open = 0

    def __call__(self):
        @asynccontextmanager
        async def session():
            self.open += 1
            try:
                async with self.maker() as db:
                    yield db
            finally:
                self.open -= 1

        return session()


class Panel:
    def __init__(self, factory=None, *, last_reset=PAID + timedelta(hours=1)):
        self.factory = factory
        self.last_reset = last_reset
        self.fetched: list[int] = []
        self.resets: list[int] = []
        self.on_fetch = None
        self.open_sessions_at_fetch: list[int] = []

    async def get_user_by_id(self, user_id):
        self.fetched.append(user_id)
        if self.factory is not None:
            self.open_sessions_at_fetch.append(self.factory.open)
        if self.on_fetch is not None:
            await self.on_fetch(user_id)
        return SimpleNamespace(
            id=user_id,
            last_traffic_reset_at=self.last_reset,
            last_traffic_reset_at_known=True,
            created_at=PAID - timedelta(days=100),
        )

    async def reset_user_traffic(self, user_id, *, enrich=True):
        self.resets.append(user_id)
        return SimpleNamespace(used_traffic_bytes=0)


def _subscription(index, *, tariff_id=7, marker=PAID):
    return Subscription(
        id=index,
        user_id=index,
        tariff_id=tariff_id,
        status='active',
        is_trial=False,
        traffic_limit_gb=200,
        traffic_used_gb=150.0,
        remnawave_id=1000 + index,
        remnawave_short_id=f's{index}',
        start_date=PAID,
        end_date=PAID + timedelta(days=360),
        traffic_cycle_anchor_at=PAID,
        last_paid_reset_boundary_at=marker,
    )


@asynccontextmanager
async def scan_db(monkeypatch, count=1, **subscription_fields):
    from app.config import settings

    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda _self: True)
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        db.add(Tariff(id=7, name='Paid', traffic_reset_mode='MONTH_PAID_PERIOD', traffic_limit_gb=200))
        for index in range(1, count + 1):
            db.add(User(id=index, telegram_id=index, status='active'))
            db.add(_subscription(index, **subscription_fields))
        await db.commit()
        yield db, CountingFactory(async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False))


async def _marker(db, subscription_id):
    await db.rollback()
    value = (await db.get(Subscription, subscription_id, populate_existing=True)).last_paid_reset_boundary_at
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


# --- item 2: bounded, lock-free, durable -----------------------------------


async def test_panel_is_read_with_no_session_open_and_reset_applied(monkeypatch):
    async with scan_db(monkeypatch) as (db, factory):
        panel = Panel(factory)
        assert await PaidPeriodResetScan().run(factory, panel, now=AFTER) == 1
        assert panel.fetched == [1001]
        assert panel.open_sessions_at_fetch == [0]
        assert panel.resets == [1001]
        assert await _marker(db, 1) == BOUNDARY
        assert (await db.get(Subscription, 1)).traffic_used_gb == 0


async def test_scan_is_bounded_and_continues_after_its_cursor(monkeypatch):
    async with scan_db(monkeypatch, count=3) as (_db, factory):
        panel = Panel(factory)
        scan = PaidPeriodResetScan(limit=2)
        assert await scan.run(factory, panel, now=AFTER) == 2
        assert panel.resets == [1001, 1002]
        assert await scan.run(factory, panel, now=AFTER) == 1
        assert panel.resets == [1001, 1002, 1003]
        # Everything handled: nothing more to ask, even from a fresh scan (restart).
        assert await PaidPeriodResetScan().run(factory, panel, now=AFTER) == 0
        assert len(panel.fetched) == 3


async def test_scan_stops_at_its_time_budget(monkeypatch):
    async with scan_db(monkeypatch, count=3) as (_db, factory):
        panel = Panel(factory)

        async def slow(_user_id):
            await asyncio.sleep(0.05)

        panel.on_fetch = slow
        assert await PaidPeriodResetScan(budget_seconds=0.02).run(factory, panel, now=AFTER) == 1
        assert panel.fetched == [1001]


async def test_unneeded_reset_is_marked_so_the_panel_is_not_asked_again(monkeypatch):
    async with scan_db(monkeypatch) as (db, factory):
        panel = Panel(factory, last_reset=BOUNDARY + timedelta(minutes=1))
        assert await PaidPeriodResetScan().run(factory, panel, now=AFTER) == 0
        assert await _marker(db, 1) == BOUNDARY
        assert await PaidPeriodResetScan().run(factory, panel, now=AFTER) == 0
        assert panel.fetched == [1001]
        assert panel.resets == []


async def test_worker_runs_the_reset_scan_as_its_own_task(monkeypatch):
    from app.services.traffic_accounting_worker import TrafficAccountingWorker

    class Service:
        is_configured = True

        @asynccontextmanager
        async def get_api_client(self):
            yield object()

    started = asyncio.Event()

    async def scan(self, *args, **kwargs):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(PaidPeriodResetScan, 'run', scan)
    worker = TrafficAccountingWorker(object(), Service, interval_seconds=3600)
    run_once_calls = []

    async def run_once(*, now=None):
        run_once_calls.append(now)
        return 0

    monkeypatch.setattr(worker, 'run_once', run_once)
    await worker.start()
    try:
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.sleep(0)
        # The hanging panel scan does not hold the accounting loop.
        assert run_once_calls
        assert worker.reset_task is not None and worker.reset_task is not worker.task
    finally:
        await worker.stop()
    assert worker.task is None and worker.reset_task is None


# --- item 4: enabling the mode ---------------------------------------------


async def test_first_scan_after_enabling_only_records_the_boundary(monkeypatch):
    async with scan_db(monkeypatch, marker=None) as (db, factory):
        panel = Panel(factory)
        assert await PaidPeriodResetScan().run(factory, panel, now=AFTER) == 0
        assert panel.fetched == [] and panel.resets == []
        assert await _marker(db, 1) == BOUNDARY
        next_boundary = at(2027, 1, 9, 15, 30)
        assert await PaidPeriodResetScan().run(factory, panel, now=next_boundary + timedelta(minutes=5)) == 1
        assert panel.resets == [1001]


async def test_switching_a_tariff_to_the_mode_forgets_old_markers(monkeypatch):
    from app.database.crud.tariff import update_tariff

    async with scan_db(monkeypatch) as (db, _factory):
        tariff = await db.get(Tariff, 7)
        tariff.traffic_reset_mode = 'MONTH'
        await db.commit()
        await update_tariff(db, tariff, traffic_reset_mode='MONTH_PAID_PERIOD')
        assert await _marker(db, 1) is None


# --- item 5: re-check under the lock ---------------------------------------


@pytest.mark.parametrize(
    ('table', 'field', 'value'),
    [
        ('subscription', 'grace_session_open', True),
        ('subscription', 'status', 'expired'),
        ('subscription', 'end_date', AFTER - timedelta(minutes=1)),
        ('subscription', 'traffic_accounting_mode', 'managed'),
        ('subscription', 'is_trial', True),
        ('tariff', 'traffic_reset_mode', 'MONTH'),
        ('tariff', 'is_daily', True),
        ('user', 'status', 'blocked'),
    ],
)
async def test_change_between_panel_read_and_lock_cancels_the_reset(monkeypatch, table, field, value):
    async with scan_db(monkeypatch) as (_db, factory):
        panel = Panel(factory)

        async def change(_user_id):
            async with factory() as session:
                row = await session.get(
                    {'subscription': Subscription, 'tariff': Tariff, 'user': User}[table], 1 if table != 'tariff' else 7
                )
                setattr(row, field, value)
                await session.commit()

        panel.on_fetch = change
        assert await PaidPeriodResetScan().run(factory, panel, now=AFTER) == 0
        assert panel.fetched == [1001]
        assert panel.resets == []


# --- item 7: classic subscriptions under the global default -----------------


async def test_global_default_covers_subscriptions_without_a_tariff(monkeypatch):
    from app.config import settings
    from app.services import traffic_reset_strategy_change

    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
    # The default-strategy reconcile has already applied the value (gate open).
    monkeypatch.setattr(traffic_reset_strategy_change, '_settled', True)
    async with scan_db(monkeypatch, tariff_id=None) as (_db, factory):
        panel = Panel(factory)
        assert await PaidPeriodResetScan().run(factory, panel, now=AFTER) == 1
        assert panel.resets == [1001]
    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH')
    async with scan_db(monkeypatch, tariff_id=None) as (_db, factory):
        panel = Panel(factory)
        assert await PaidPeriodResetScan().run(factory, panel, now=AFTER) == 0
        assert panel.fetched == []


def test_paid_period_counts_as_a_resetting_mode():
    from app.services.panel_sync.traffic_strategy import counter_resets_periodically

    assert counter_resets_periodically(SimpleNamespace(traffic_reset_mode='MONTH_PAID_PERIOD'))
    assert counter_resets_periodically(SimpleNamespace(traffic_reset_mode='MONTH'))
    assert not counter_resets_periodically(SimpleNamespace(traffic_reset_mode='NO_RESET'))


async def test_daily_service_defers_a_limit_drop_until_the_paid_period_reset(monkeypatch):
    from app.services.daily_subscription_service import DailySubscriptionService

    service = DailySubscriptionService.__new__(DailySubscriptionService)

    async def used(_db, _subscription):
        return 150.0

    monkeypatch.setattr(service, '_get_panel_used_gb', used)
    subscription = SimpleNamespace(
        id=1, user_id=1, tariff=SimpleNamespace(traffic_reset_mode='MONTH_PAID_PERIOD', is_daily=False)
    )
    expired = [SimpleNamespace(expires_at=datetime.now(UTC) - timedelta(days=1))]
    assert await service._should_defer_limit_drop(None, subscription, 100, expired) is True
    subscription.tariff.traffic_reset_mode = 'NO_RESET'
    assert await service._should_defer_limit_drop(None, subscription, 100, expired) is False
