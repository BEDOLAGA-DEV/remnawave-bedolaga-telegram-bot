"""user.deleted не роняет обработку хука, если строка пользователя исчезла.

Бот, удаляя аккаунт, сам удаляет его в панели, и панель присылает user.deleted,
пока транзакция удаления ещё идёт. Хук находил пользователя, вставал за
блокировкой строки и после коммита удаления получал NoResultFound.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import NoResultFound

from app.services import remnawave_webhook_service as webhook_module
from app.services.remnawave_webhook_service import RemnaWaveWebhookService


@pytest.fixture(autouse=True)
def _isolated_markers(monkeypatch):
    monkeypatch.setattr(RemnaWaveWebhookService, '_intentional_panel_deletions_by_id', {})
    monkeypatch.setattr(RemnaWaveWebhookService, '_intentional_panel_deletions_by_telegram_id', {})
    monkeypatch.setattr(RemnaWaveWebhookService, '_recent_recreations', {})


async def test_own_panel_deletion_echo_is_dropped_before_user_lookup(monkeypatch):
    """Эхо собственного удаления не ищет пользователя и не ждёт его блокировку."""
    service = RemnaWaveWebhookService(AsyncMock())
    RemnaWaveWebhookService.mark_intentional_panel_deletion(panel_user_ids=[185], telegram_id=1001)
    resolve = AsyncMock(return_value=(SimpleNamespace(id=7), None))
    monkeypatch.setattr(service, '_resolve_user_and_subscription', resolve)
    lock = AsyncMock(side_effect=NoResultFound())
    monkeypatch.setattr(webhook_module, 'lock_user_for_update', lock)
    handler = AsyncMock()

    processed = await service._process_user_event(MagicMock(), 'user.deleted', {'id': 185, 'telegramId': 1001}, handler)

    assert processed is True
    resolve.assert_not_awaited()
    lock.assert_not_awaited()
    handler.assert_not_awaited()


async def test_row_deleted_while_waiting_for_lock_is_treated_as_missing_user(monkeypatch):
    """Строку удалили, пока хук ждал блокировку: это «пользователя нет», а не ошибка."""
    service = RemnaWaveWebhookService(AsyncMock())
    resolve = AsyncMock(side_effect=[(SimpleNamespace(id=7), None), (None, None)])
    monkeypatch.setattr(service, '_resolve_user_and_subscription', resolve)
    lock = AsyncMock(side_effect=NoResultFound())
    monkeypatch.setattr(webhook_module, 'lock_user_for_update', lock)
    handler = AsyncMock()

    processed = await service._process_user_event(MagicMock(), 'user.deleted', {'id': 185, 'telegramId': 1001}, handler)

    assert processed is False
    assert resolve.await_count == 2
    lock.assert_awaited_once()
    handler.assert_not_awaited()


async def test_row_deleted_while_waiting_for_lock_follows_identity_to_survivor(monkeypatch):
    """Если идентичность перешла к другому аккаунту, обработчик получает его."""
    service = RemnaWaveWebhookService(AsyncMock())
    survivor = SimpleNamespace(id=8)
    resolve = AsyncMock(side_effect=[(SimpleNamespace(id=7), None), (survivor, None)])
    monkeypatch.setattr(service, '_resolve_user_and_subscription', resolve)
    monkeypatch.setattr(webhook_module, 'lock_user_for_update', AsyncMock(side_effect=NoResultFound()))
    handler = AsyncMock()

    processed = await service._process_user_event(MagicMock(), 'user.deleted', {'id': 185, 'telegramId': 1001}, handler)

    assert processed is True
    handler.assert_awaited_once()
    assert handler.await_args.args[1] is survivor
