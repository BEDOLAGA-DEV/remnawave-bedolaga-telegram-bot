"""finish_paid_sync ставит в очередь только настоящий отказ панели.

create/update_remnawave_user возвращают None и намеренно (грейс без панельного
аккаунта, удалённый аккаунт неживой подписки). Такой None в очередь не идёт:
повтор упрётся в тот же пропуск и закончится ложным «Retry exhausted».
Повторная постановка без нового платежа не сбрасывает счётчик попыток.
"""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.models import SubscriptionStatus
from app.external.remnawave_api import RemnaWaveAPIError
from app.services import remnawave_retry_queue as retry_module, subscription_service as service_module
from app.services.remnawave_retry_queue import RemnaWaveRetryQueue, finish_paid_sync, mark_panel_sync_skipped
from app.services.subscription_service import SubscriptionService


@pytest.fixture
def queue(monkeypatch):
    fresh = RemnaWaveRetryQueue()
    monkeypatch.setattr(retry_module, 'remnawave_retry_queue', fresh)
    mark_panel_sync_skipped(None)
    yield fresh
    mark_panel_sync_skipped(None)


def _db():
    db = MagicMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.__iter__ = MagicMock(return_value=iter(()))
    return db


def _subscription(*, days_left=10, status=SubscriptionStatus.ACTIVE.value, actual_status=None):
    return SimpleNamespace(
        id=11,
        user_id=1,
        status=status,
        actual_status=actual_status or status,
        end_date=datetime.now(UTC) + timedelta(days=days_left),
        remnawave_id=None,
        remnawave_short_uuid=None,
        tariff=None,
        is_trial=False,
    )


def _user():
    return SimpleNamespace(id=1, status='active', remnawave_id=None, telegram_id=100, email=None)


def _legacy_create_service(monkeypatch, user, *, open_grace_ids):
    service = SubscriptionService()
    monkeypatch.setattr(service, '_persisted_traffic_mode', AsyncMock(return_value='legacy'))
    monkeypatch.setattr(service, 'validate_and_clean_subscription', AsyncMock(return_value=True))
    monkeypatch.setattr(service_module, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(
        'app.services.grace_access_runtime.lock_grace_sensitive_panel_updates',
        AsyncMock(return_value=set(open_grace_ids)),
    )
    monkeypatch.setattr(service, '_resolve_user_tag', lambda _subscription: None)

    @asynccontextmanager
    async def fake_client():
        yield MagicMock()

    monkeypatch.setattr(service, 'get_api_client', fake_client)
    return service


async def test_grace_without_panel_id_is_not_queued(queue, monkeypatch):
    user = _user()
    subscription = _subscription(days_left=-1, actual_status=SubscriptionStatus.EXPIRED.value)
    service = _legacy_create_service(monkeypatch, user, open_grace_ids={subscription.id})
    db = _db()

    synced = await service.create_remnawave_user(db, subscription)
    await finish_paid_sync(db, synced, subscription, user)

    assert synced is None
    assert queue.pending_count == 0


async def test_deleted_panel_user_of_dead_subscription_is_not_queued(queue):
    user = _user()
    subscription = _subscription(days_left=-1, status=SubscriptionStatus.EXPIRED.value)
    db = _db()

    synced = await SubscriptionService().recreate_deleted_panel_user(db, subscription, user=user)
    await finish_paid_sync(db, synced, subscription, user)

    assert synced is None
    assert queue.pending_count == 0


async def test_panel_failure_is_queued_even_after_an_earlier_skip(queue, monkeypatch):
    user = _user()
    subscription = _subscription()
    service = _legacy_create_service(monkeypatch, user, open_grace_ids=set())
    monkeypatch.setattr(
        service,
        '_create_or_update_remnawave_user_single',
        AsyncMock(side_effect=RemnaWaveAPIError('internal', 500, {})),
    )
    monkeypatch.setattr(type(service_module.settings), 'is_multi_tariff_enabled', lambda _self: False)
    db = _db()
    mark_panel_sync_skipped('stale skip from an earlier call')

    synced = await service.create_remnawave_user(db, subscription)
    await finish_paid_sync(db, synced, subscription, user)

    assert synced is None
    assert queue.pending_count == 1
    assert queue._queue[0].action == 'create'


def test_repeat_enqueue_keeps_attempts(queue):
    queue.enqueue(11, 1, action='update')
    queue._queue[0].attempts = 3

    queue.enqueue(11, 1, action='update')
    assert queue._queue[0].attempts == 3

    queue.enqueue(11, 1, action='update', reset_attempts=True)
    assert queue._queue[0].attempts == 0


async def test_new_paid_change_restarts_attempts(queue):
    queue.enqueue(11, 1, action='create')
    queue._queue[0].attempts = 4
    user = _user()

    await finish_paid_sync(_db(), None, _subscription(), user)

    assert queue.pending_count == 1
    assert queue._queue[0].attempts == 0
