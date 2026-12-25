"""The panel reports the bot's own change while the subscription is moving to managed traffic accounting."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from structlog.testing import capture_logs

from app.config import settings
from app.database.models import Base, Subscription, User
from app.services import traffic_accounting_service as accounting
from app.services.remnawave_webhook_service import RemnaWaveWebhookService
from app.services.subscription_service import SubscriptionService
from tests.fixtures.postgres_db import postgres_engine


pytestmark = pytest.mark.postgres

GIB = 1024**3
PANEL_ID = 9001


@asynccontextmanager
async def _shop(postgres_database, monkeypatch, *, on_update=None):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    now = datetime.now(UTC)
    panel = SimpleNamespace(
        id=PANEL_ID,
        created_at=now - timedelta(days=60),
        user_traffic=SimpleNamespace(used_traffic_bytes=30 * GIB, lifetime_used_traffic_bytes=30 * GIB),
        used_traffic_bytes=30 * GIB,
        traffic_limit_bytes=100 * GIB,
        traffic_limit_strategy='NO_RESET',
        status='ACTIVE',
        expire_at=now + timedelta(days=30),
        short_uuid='test-short',
        telegram_id=101,
        hwid_device_limit=2,
        active_internal_squads=[],
        subscription_url='https://panel.example/sub/test',
        happ_crypto_link=None,
        tag=None,
    )

    async def update_user(**changes):
        if on_update is not None:
            await on_update()
        return panel

    api = SimpleNamespace(get_user_by_id=AsyncMock(return_value=panel), update_user=update_user)

    @asynccontextmanager
    async def client(self):
        yield api

    monkeypatch.setattr(SubscriptionService, 'get_api_client', client)
    monkeypatch.setattr(accounting, 'schedule_projection_after_commit', lambda *args: None)
    async with postgres_engine(postgres_database, list(Base.metadata.sorted_tables)) as engine:
        maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with maker() as db:
            db.add(User(id=1, telegram_id=101, status='active', language='ru', remnawave_id=PANEL_ID))
            await db.flush()
            db.add(
                Subscription(
                    id=1,
                    user_id=1,
                    status='active',
                    is_trial=False,
                    start_date=now,
                    end_date=now + timedelta(days=30),
                    traffic_limit_gb=100,
                    device_limit=2,
                    connected_squads=[],
                    remnawave_id=PANEL_ID,
                    remnawave_short_uuid='test-short',
                )
            )
            await db.commit()
        yield SimpleNamespace(maker=maker, api=api)


async def _webhook(maker, event):
    async with maker() as db:
        return await RemnaWaveWebhookService(AsyncMock()).process_event(
            db, event, {'id': PANEL_ID, 'shortUuid': 'test-short', 'telegramId': 101, 'status': 'ACTIVE'}
        )


@pytest.mark.parametrize('event', ['user.modified', 'user.traffic_reset'])
async def test_the_event_waits_for_the_running_migration(postgres_database, monkeypatch, event):
    delivered = []

    async def panel_reports_the_change():
        delivered.append(asyncio.create_task(_webhook(shop.maker, event)))
        await asyncio.sleep(0.3)  # the event arrives and is handled while the migration is still open

    async with _shop(postgres_database, monkeypatch, on_update=panel_reports_the_change) as shop:
        with capture_logs() as logs:
            async with asyncio.timeout(20):
                await accounting.ensure_managed_account(shop.maker, shop.api, 1)
                assert [await task for task in delivered] == [True]
        assert [row for row in logs if row['log_level'] in ('error', 'critical')] == []
        assert [row for row in logs if 'skipped' in row['event']] == []
        async with shop.maker() as db:
            sub = await db.get(Subscription, 1)
            assert (sub.traffic_accounting_mode, sub.status, sub.traffic_limit_gb) == ('managed', 'active', 100)
            assert sub.last_webhook_update_at is not None


@pytest.mark.parametrize(
    'event', ['user.modified', 'user.traffic_reset', 'user.disabled', 'user.enabled', 'user.limited']
)
async def test_an_interrupted_migration_leaves_the_subscription_to_the_next_attempt(
    postgres_database, monkeypatch, event
):
    async def panel_goes_down():
        raise ConnectionError('panel is restarting')

    async with _shop(postgres_database, monkeypatch, on_update=panel_goes_down) as shop:
        with pytest.raises(ConnectionError):
            await accounting.ensure_managed_account(shop.maker, shop.api, 1)
        with capture_logs() as logs:
            async with asyncio.timeout(20):
                assert await _webhook(shop.maker, event) is True
        assert [row for row in logs if row['log_level'] in ('error', 'critical')] == []
        async with shop.maker() as db:
            sub = await db.get(Subscription, 1)
            assert (sub.traffic_accounting_mode, sub.status, sub.traffic_limit_gb) == ('migrating', 'active', 100)
