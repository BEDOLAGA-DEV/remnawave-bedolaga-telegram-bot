"""Cabinet admin add_traffic and the accounting preflight share the owner lock.

The accounting preflight runs in its own transactions and takes the owner row
lock there. The route must not already hold that lock in the request
transaction, otherwise the preflight waits for its own caller until the
database timeout. The recurring-billing guard still has to hold under the
owner lock right before the grant.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.cabinet.routes import admin_users
from app.cabinet.schemas.users import UpdateSubscriptionRequest
from app.config import settings
from app.database.models import Base, CisPaySubscription, Subscription, TrafficPurchase, User
from app.services import cispay_recurrent_guard
from app.services.subscription_service import SubscriptionService
from app.services.traffic_accounting import Allowance, TrafficAccount
from app.services.traffic_accounting_service import read_counters
from app.services.traffic_accounting_store import initialize_account, load_account
from tests.fixtures.postgres_db import postgres_session, postgres_sessions


pytestmark = pytest.mark.postgres

ROUTE_DEADLINE_SECONDS = 10
OWNER_ID = 1
SUBSCRIPTION_ID = 1
PANEL_ID = 123


async def _seed_managed_subscription(db, panel, now):
    db.add(User(id=OWNER_ID, telegram_id=101, language='ru', remnawave_id=PANEL_ID))
    db.add(
        Subscription(
            id=SUBSCRIPTION_ID,
            user_id=OWNER_ID,
            start_date=now,
            end_date=now + timedelta(days=30),
            status='active',
            is_trial=False,
            traffic_limit_gb=10,
            traffic_accounting_mode='managed',
        )
    )
    await db.flush()
    state = await initialize_account(
        db,
        SUBSCRIPTION_ID,
        TrafficAccount(
            read_counters(panel).identity, 0, 0, (Allowance('base:test', 10 * 1024**3, now + timedelta(days=30)),)
        ),
        strategy='MONTH',
        timezone='UTC',
        anchor=now,
        next_refresh_at=now + timedelta(days=30),
    )
    state.phase = 'ready'
    await db.commit()


@pytest.fixture
def panel(monkeypatch):
    now = datetime.now(UTC)
    snapshot = SimpleNamespace(
        id=PANEL_ID,
        created_at=now,
        traffic_limit_strategy='NO_RESET',
        user_traffic=SimpleNamespace(used_traffic_bytes=0, lifetime_used_traffic_bytes=0),
    )

    @asynccontextmanager
    async def api_client(self):
        yield SimpleNamespace(get_user_by_id=AsyncMock(return_value=snapshot))

    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(SubscriptionService, 'get_api_client', api_client)
    monkeypatch.setattr(SubscriptionService, 'enable_remnawave_user', AsyncMock(return_value=True))
    monkeypatch.setattr(admin_users, '_sync_subscription_to_panel', AsyncMock())
    monkeypatch.setattr(admin_users, '_build_subscription_info_async', AsyncMock(return_value=None))
    monkeypatch.setattr('app.services.traffic_accounting_service.schedule_projection_after_commit', MagicMock())
    return SimpleNamespace(now=now, snapshot=snapshot)


def _add_traffic(db, gb=5):
    return admin_users.update_user_subscription(
        OWNER_ID,
        UpdateSubscriptionRequest(action='add_traffic', traffic_gb=gb),
        SimpleNamespace(id=999),
        db,
    )


async def test_admin_add_traffic_completes_while_accounting_preflight_takes_owner_lock(postgres_database, panel):
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        await _seed_managed_subscription(db, panel.snapshot, panel.now)

        try:
            result = await asyncio.wait_for(_add_traffic(db), ROUTE_DEADLINE_SECONDS)
        except TimeoutError:
            pytest.fail('add_traffic waits for an owner lock held by its own request transaction')

        assert result.success
        subscription = await db.get(Subscription, SUBSCRIPTION_ID, populate_existing=True)
        assert subscription.traffic_limit_gb == 15
        assert subscription.purchased_traffic_gb == 5
        assert await db.scalar(select(func.count()).select_from(TrafficPurchase)) == 1
        account, _ = await load_account(db, SUBSCRIPTION_ID)
        assert account.remaining_bytes(datetime.now(UTC)) == 15 * 1024**3


async def test_admin_add_traffic_rechecks_recurring_billing_under_owner_lock(postgres_database, panel, monkeypatch):
    async with postgres_sessions(postgres_database, list(Base.metadata.sorted_tables), count=2) as (db, other):
        await _seed_managed_subscription(db, panel.snapshot, panel.now)
        original_guard = cispay_recurrent_guard.require_no_cispay
        guard_calls = []

        async def guard(session, **kwargs):
            guard_calls.append(kwargs.get('lock_user', True))
            await original_guard(session, **kwargs)
            if len(guard_calls) == 1:
                # Recurring billing is enrolled by another transaction after the first check passed.
                other.add(
                    CisPaySubscription(
                        user_id=OWNER_ID,
                        subscription_id=SUBSCRIPTION_ID,
                        owner_id=OWNER_ID,
                        shop_id='shop',
                        checkout_id='checkout',
                        snapshot={},
                        purpose='test',
                        status='ACTIVE',
                    )
                )
                await asyncio.wait_for(other.commit(), ROUTE_DEADLINE_SECONDS)

        monkeypatch.setattr(cispay_recurrent_guard, 'require_no_cispay', guard)

        with pytest.raises(HTTPException) as caught:
            await asyncio.wait_for(_add_traffic(db), ROUTE_DEADLINE_SECONDS)

        assert caught.value.status_code == 409
        # The decisive check runs with the owner row locked, right before the grant.
        assert guard_calls[-1] is True
        await other.rollback()
        subscription = await other.get(Subscription, SUBSCRIPTION_ID, populate_existing=True)
        assert subscription.traffic_limit_gb == 10
        assert await other.scalar(select(func.count()).select_from(TrafficPurchase)) == 0
