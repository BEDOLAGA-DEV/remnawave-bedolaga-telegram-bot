"""user.deleted, пришедший во время удаления аккаунта, на настоящем PostgreSQL.

Удаление аккаунта удаляет его в панели внутри своей транзакции, и панель шлёт
user.deleted до коммита. Хук не должен падать на строке, которую удалили, пока
он ждал её блокировку, а эхо собственного удаления не должно этой блокировки ждать.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete

from app.config import settings
from app.database.models import Base, Subscription, User
from app.services.remnawave_webhook_service import RemnaWaveWebhookService
from tests.fixtures.postgres_db import postgres_sessions, wait_for_lock_waiter


pytestmark = pytest.mark.postgres

PANEL_ID = 185
TELEGRAM_ID = 1001
PAYLOAD = {'id': PANEL_ID, 'telegramId': TELEGRAM_ID, 'shortUuid': 'masked-short'}


@pytest.fixture(autouse=True)
def _single_tariff(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(RemnaWaveWebhookService, '_intentional_panel_deletions_by_id', {})
    monkeypatch.setattr(RemnaWaveWebhookService, '_intentional_panel_deletions_by_telegram_id', {})
    monkeypatch.setattr(RemnaWaveWebhookService, '_recent_recreations', {})


async def _seed(db) -> None:
    now = datetime.now(UTC)
    db.add(User(id=1, telegram_id=TELEGRAM_ID, status='active', language='ru', remnawave_id=PANEL_ID))
    db.add(
        Subscription(
            id=1,
            user_id=1,
            status='active',
            is_trial=True,
            start_date=now,
            end_date=now + timedelta(days=3),
            remnawave_id=PANEL_ID,
            remnawave_short_uuid='masked-short',
            subscription_url='https://subscription.example/masked',
        )
    )
    await db.commit()


async def _delete_account_rows(db) -> None:
    await db.execute(delete(Subscription).where(Subscription.user_id == 1))
    await db.execute(delete(User).where(User.id == 1))


def _service(monkeypatch) -> RemnaWaveWebhookService:
    service = RemnaWaveWebhookService(AsyncMock())
    monkeypatch.setattr(service, '_notify_user', AsyncMock())
    return service


async def test_event_waiting_on_deleted_account_row_finishes_without_error(postgres_database, monkeypatch):
    service = _service(monkeypatch)
    async with postgres_sessions(postgres_database, list(Base.metadata.sorted_tables), count=3) as (
        deleter,
        webhook_db,
        observer,
    ):
        await _seed(deleter)
        await _delete_account_rows(deleter)

        task = asyncio.create_task(
            service._process_user_event(webhook_db, 'user.deleted', dict(PAYLOAD), service._handle_user_deleted)
        )
        try:
            await wait_for_lock_waiter(observer)
            await deleter.commit()
            processed = await asyncio.wait_for(task, 10)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert processed is False


async def test_echo_of_own_deletion_does_not_wait_for_the_deleting_transaction(postgres_database, monkeypatch):
    service = _service(monkeypatch)
    async with postgres_sessions(postgres_database, list(Base.metadata.sorted_tables)) as (deleter, webhook_db):
        await _seed(deleter)
        RemnaWaveWebhookService.mark_intentional_panel_deletion(panel_user_ids=[PANEL_ID], telegram_id=TELEGRAM_ID)
        await _delete_account_rows(deleter)

        try:
            processed = await asyncio.wait_for(
                service._process_user_event(webhook_db, 'user.deleted', dict(PAYLOAD), service._handle_user_deleted),
                3,
            )
        finally:
            await webhook_db.rollback()
            await deleter.commit()

        assert processed is True
