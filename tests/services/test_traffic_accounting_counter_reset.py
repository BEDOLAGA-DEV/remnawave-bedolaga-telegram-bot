"""A managed calendar refresh resets the panel counter once; the panel then shows the bot's numbers."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import Subscription
from app.services.traffic_accounting import Allowance, TrafficAccount, observe_usage
from app.services.traffic_accounting_store import initialize_account, load_account
from tests.services.test_traffic_accounting_service import NOW, PanelDouble
from tests.services.test_traffic_accounting_store import database


GB = 1024**3
IDENTITY = '123@2025-11-16T00:00:00+00:00'
BOUNDARY = NOW + timedelta(days=1)


def test_observe_usage_accepts_counter_drop_after_reset():
    """A reset zeroes only the resettable counter; lifetime settles the bytes."""
    account = TrafficAccount(IDENTITY, 50 * GB, 50 * GB, (Allowance('base:calendar:x', 10 * GB, BOUNDARY, 60 * GB),))
    after = observe_usage(account, IDENTITY, 52 * GB, 2 * GB, NOW)
    assert after.used_bytes == 2 * GB
    assert after.remaining_bytes(NOW) == 8 * GB
    # Projected limit becomes used + remaining: the panel shows 2/10, not 52/60.
    assert after.panel_limit_bytes(NOW) == 10 * GB


class ResettablePanel(PanelDouble):
    def __init__(self, *, used, lifetime, last_reset=None):
        super().__init__()
        self.user.user_traffic.used_traffic_bytes = used
        self.user.user_traffic.lifetime_used_traffic_bytes = lifetime
        self.user.traffic_limit_strategy = 'NO_RESET'
        self.user.traffic_limit_bytes = used
        self.user.last_traffic_reset_at = last_reset
        self.user.last_traffic_reset_at_known = True
        self.resets = 0

    async def reset_user_traffic(self, user_id, *, enrich=True):
        assert user_id == 123
        self.resets += 1
        self.user.user_traffic.used_traffic_bytes = 0
        self.user.last_traffic_reset_at = self.clock
        return self.user


async def seed(db, *, used, lifetime, next_refresh_at):
    state = await initialize_account(
        db,
        1,
        TrafficAccount(IDENTITY, lifetime, used, (Allowance('base:migration', 0, next_refresh_at, 60 * GB),)),
        strategy='MONTH',
        timezone='UTC',
        anchor=NOW - timedelta(days=60),
        next_refresh_at=next_refresh_at,
    )
    state.phase = 'ready'
    sub = await db.get(Subscription, 1)
    sub.traffic_accounting_mode = 'managed'
    sub.traffic_limit_gb = 60
    sub.remnawave_id = 123
    sub.status = 'active'
    sub.end_date = NOW + timedelta(days=300)
    await db.commit()


async def test_calendar_refresh_resets_counter_once_and_projects_remaining(monkeypatch):
    from app.services.traffic_accounting_delivery import deliver_account_projection

    async with database(monkeypatch) as db:
        await seed(db, used=50 * GB, lifetime=50 * GB, next_refresh_at=BOUNDARY)
        panel = ResettablePanel(used=50 * GB, lifetime=50 * GB, last_reset=NOW - timedelta(days=30))
        panel.clock = BOUNDARY + timedelta(minutes=1)
        factory = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        await deliver_account_projection(factory, panel, 1, now=BOUNDARY + timedelta(minutes=1))
        await db.rollback()
        account, state = await load_account(db, 1)
        assert panel.resets == 1
        assert state.counter_reset_after is None
        assert account.used_bytes == 0
        assert account.remaining_bytes(BOUNDARY) == 60 * GB
        assert panel.writes[-1]['traffic_limit_bytes'] == 60 * GB
        assert panel.writes[-1]['traffic_limit_strategy'].value == 'NO_RESET'

        # Repeated deliveries (webhook echo, worker) never reset again.
        await deliver_account_projection(factory, panel, 1, now=BOUNDARY + timedelta(minutes=5))
        assert panel.resets == 1


async def test_lost_commit_after_reset_does_not_reset_twice(monkeypatch):
    from app.services.traffic_accounting_delivery import deliver_account_projection

    async with database(monkeypatch) as db:
        await seed(db, used=40 * GB, lifetime=40 * GB, next_refresh_at=BOUNDARY)
        panel = ResettablePanel(used=40 * GB, lifetime=40 * GB, last_reset=NOW - timedelta(days=30))
        panel.clock = BOUNDARY + timedelta(minutes=1)
        original_update = panel.update_user
        panel.update_user = AsyncMock(side_effect=TimeoutError('lost'))
        factory = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        with pytest.raises(TimeoutError):
            await deliver_account_projection(factory, panel, 1, now=BOUNDARY + timedelta(minutes=1))
        await db.rollback()
        _, state = await load_account(db, 1)
        # The calendar grant committed with its marker; the reset rolled back locally.
        assert state.counter_reset_after is not None
        assert panel.resets == 1
        # New usage after the reset: it must be charged, not erased by a second reset.
        panel.user.user_traffic.used_traffic_bytes = 3 * GB
        panel.user.user_traffic.lifetime_used_traffic_bytes = 43 * GB
        panel.update_user = original_update
        await deliver_account_projection(factory, panel, 1, now=BOUNDARY + timedelta(minutes=10))
        await db.rollback()
        account, state = await load_account(db, 1)
        assert panel.resets == 1
        assert state.counter_reset_after is None
        assert account.remaining_bytes(BOUNDARY) == 57 * GB
        assert panel.writes[-1]['traffic_limit_bytes'] == 60 * GB


async def test_no_reset_without_calendar_refresh(monkeypatch):
    from app.services.traffic_accounting_delivery import deliver_account_projection

    async with database(monkeypatch) as db:
        await seed(db, used=10 * GB, lifetime=10 * GB, next_refresh_at=NOW + timedelta(days=10))
        panel = ResettablePanel(used=10 * GB, lifetime=10 * GB)
        panel.clock = NOW
        factory = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        await deliver_account_projection(factory, panel, 1, now=NOW)
        assert panel.resets == 0
