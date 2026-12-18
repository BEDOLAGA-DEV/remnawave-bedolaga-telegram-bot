"""Cabinet device-limit reduction saves the new limit before any panel write.

Managed traffic accounting refuses panel delivery while the request session
holds uncommitted changes, so the route must commit first and then sync, with
the retry queue as the fallback — the same order as the device purchase.
"""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.cabinet.routes.subscription_modules import devices
from app.config import settings
from app.database.models import Base, CisPaySubscription, Subscription, User
from app.services.subscription_service import SubscriptionService
from tests.database.test_managed_purchase_intent_atomic_postgres import _manage
from tests.fixtures.postgres_db import postgres_session
from tests.services.test_daily_resume_traffic_reset import _rows


pytestmark = pytest.mark.postgres


class _FakeDevicesPanel:
    """Panel device list/removal; records the committed limit seen at removal time."""

    def __init__(self, db, hwids):
        self._factory = async_sessionmaker(db.bind, expire_on_commit=False)
        self.devices = [{'hwid': hwid, 'updatedAt': f'2026-01-0{i + 1}'} for i, hwid in enumerate(hwids)]
        self.removed: list[tuple[str, int]] = []

    @asynccontextmanager
    async def get_api_client(self):
        yield self

    async def get_user_devices_all(self, panel_user_id):
        return {'devices': list(self.devices)}

    async def remove_device(self, panel_user_id, hwid):
        async with self._factory() as other:
            committed = (await other.get(Subscription, 10)).device_limit
        self.removed.append((hwid, committed))
        return True


async def _prepare(db, monkeypatch, *, device_limit):
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    rows = _rows('NO_RESET', status='active')
    rows[2].end_date = datetime.now(UTC) + timedelta(days=10)
    rows[2].device_limit = device_limit
    db.add_all(rows)
    await db.commit()
    enqueued: list[tuple[int, int, str]] = []
    monkeypatch.setattr(
        'app.services.remnawave_retry_queue.remnawave_retry_queue.enqueue',
        lambda subscription_id, user_id, action='create', **_: enqueued.append((subscription_id, user_id, action)),
    )
    return enqueued


async def _committed_limit(db) -> int:
    async with async_sessionmaker(db.bind, expire_on_commit=False)() as other:
        return (await other.get(Subscription, 10)).device_limit


async def test_managed_reduction_commits_before_panel_delivery(postgres_database, monkeypatch):
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        enqueued = await _prepare(db, monkeypatch, device_limit=3)
        await _manage(db, await db.get(Subscription, 10))
        panel = _FakeDevicesPanel(db, ['a'])
        monkeypatch.setattr('app.services.remnawave_service.RemnaWaveService', lambda: panel)
        delivery_attempts: list[bool] = []

        @asynccontextmanager
        async def unavailable_panel(self):
            delivery_attempts.append(True)
            raise RuntimeError('panel unavailable')
            yield

        monkeypatch.setattr(SubscriptionService, 'get_api_client', unavailable_panel)
        user = await db.get(User, 1)

        result = await devices.reduce_devices(request={'new_device_limit': 2}, subscription_id=None, user=user, db=db)

        assert result['success'] is True
        assert result['new_device_limit'] == 2
        assert delivery_attempts == [True]
        assert enqueued == [(10, 1, 'update')]
        assert await _committed_limit(db) == 2


@pytest.mark.parametrize('panel_ok', [True, False])
async def test_excess_devices_are_removed_after_limit_is_saved(postgres_database, monkeypatch, panel_ok):
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        enqueued = await _prepare(db, monkeypatch, device_limit=3)
        panel = _FakeDevicesPanel(db, ['a', 'b', 'c'])
        monkeypatch.setattr('app.services.remnawave_service.RemnaWaveService', lambda: panel)
        sync_calls: list[int] = []

        class _Sync:
            async def update_remnawave_user(self, session, subscription, **kwargs):
                sync_calls.append(await _committed_limit(session))
                return SimpleNamespace(id=9001) if panel_ok else None

        monkeypatch.setattr(devices, 'SubscriptionService', _Sync)
        user = await db.get(User, 1)

        result = await devices.reduce_devices(request={'new_device_limit': 1}, subscription_id=None, user=user, db=db)

        assert result['success'] is True
        assert result['devices_removed'] == 2
        assert sync_calls == [1]
        assert panel.removed == [('b', 1), ('c', 1)]
        assert enqueued == ([] if panel_ok else [(10, 1, 'update')])
        assert await _committed_limit(db) == 1


async def test_reduction_cancels_recurring_payments_bound_to_the_old_price(postgres_database, monkeypatch):
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        await _prepare(db, monkeypatch, device_limit=3)
        db.add(
            CisPaySubscription(
                user_id=1,
                subscription_id=10,
                owner_id=1,
                shop_id='shop',
                checkout_id='checkout',
                snapshot={},
                purpose='test',
                status='ACTIVE',
            )
        )
        await db.commit()
        monkeypatch.setattr('app.services.remnawave_service.RemnaWaveService', lambda: _FakeDevicesPanel(db, []))

        class _Sync:
            async def update_remnawave_user(self, session, subscription, **kwargs):
                return SimpleNamespace(id=9001)

        monkeypatch.setattr(devices, 'SubscriptionService', _Sync)
        binding_syncs: list[tuple[int, int]] = []

        async def sync_bindings(session, subscription_id):
            binding_syncs.append((subscription_id, await _committed_limit(session)))

        monkeypatch.setattr('app.services.recurrent_amount.sync_recurrent_bindings_after_price_change', sync_bindings)
        user = await db.get(User, 1)

        result = await devices.reduce_devices(request={'new_device_limit': 2}, subscription_id=None, user=user, db=db)

        assert result['success'] is True
        # Provider bindings are checked against the price only after the new limit is saved.
        assert binding_syncs == [(10, 2)]
        async with async_sessionmaker(db.bind, expire_on_commit=False)() as other:
            binding = (await other.scalars(select(CisPaySubscription))).one()
        assert (binding.status, binding.reason) == ('CANCEL_PENDING', 'price_changed')
