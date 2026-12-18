import hashlib
import hmac
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.config import settings
from app.services.remnawave_webhook_service import RemnaWaveWebhookService
from app.webserver.remnawave_webhook import create_remnawave_webhook_router


@pytest.fixture(autouse=True)
def reset_remnawave_webhook_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'REMNAWAVE_WEBHOOK_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'REMNAWAVE_WEBHOOK_PATH', '/remnawave-webhook', raising=False)
    monkeypatch.setattr(
        settings,
        'REMNAWAVE_WEBHOOK_SECRET',
        '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef',
        raising=False,
    )
    RemnaWaveWebhookService._intentional_panel_deletions_by_id.clear()
    RemnaWaveWebhookService._intentional_panel_deletions_by_telegram_id.clear()


def _get_route(router, path: str, method: str = 'POST'):
    for route in router.routes:
        if getattr(route, 'path', '') == path and method in getattr(route, 'methods', set()):
            return route
    raise AssertionError(f'Route {path} with method {method} not found')


def _build_request(path: str, body: bytes, headers: dict[str, str] | None = None) -> Request:
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'method': 'POST',
        'path': path,
        'headers': [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in (headers or {}).items()],
    }

    async def receive() -> dict[str, Any]:
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(scope, receive)


def _signature(body: bytes) -> str:
    secret = settings.REMNAWAVE_WEBHOOK_SECRET or ''
    return hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()


@pytest.mark.anyio('asyncio')
async def test_remnawave_webhook_accepts_event_without_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = AsyncMock()
    process_event = AsyncMock(return_value=True)
    service = SimpleNamespace(
        process_event=process_event,
        is_admin_event=lambda _event_name: True,
        # needs_db_session появился в роутере при добавлении dual events
        # (см. `process_event` логику в RemnaWaveWebhookService) — стаб должен
        # отвечать False, иначе тест уходит в DB-ветку и падает на сессии.
        needs_db_session=lambda _event_name: False,
    )

    monkeypatch.setattr(
        'app.webserver.remnawave_webhook.RemnaWaveWebhookService',
        lambda _bot: service,
    )

    # 3.0.0: ExtendedUsersSchema несёт числовой `id`, поля `uuid` в конверте нет.
    payload = {
        'event': 'user.modified',
        'data': {'id': 123, 'shortUuid': 'abc123'},
        'timestamp': datetime.now(UTC).isoformat().replace('+00:00', 'Z'),
    }
    raw_body = json.dumps(payload).encode('utf-8')

    router = create_remnawave_webhook_router(bot)
    path = settings.REMNAWAVE_WEBHOOK_PATH
    route = _get_route(router, path)
    request = _build_request(
        path,
        raw_body,
        headers={'X-Remnawave-Signature': _signature(raw_body)},
    )

    response = await route.endpoint(request)

    assert response.status_code == 200
    process_event.assert_awaited_once_with(None, 'user.modified', {'id': 123, 'shortUuid': 'abc123'})


@pytest.mark.anyio('asyncio')
async def test_remnawave_webhook_rejects_payload_without_event() -> None:
    bot = AsyncMock()
    payload = {'data': {'id': 123}}
    raw_body = json.dumps(payload).encode('utf-8')

    router = create_remnawave_webhook_router(bot)
    path = settings.REMNAWAVE_WEBHOOK_PATH
    route = _get_route(router, path)
    request = _build_request(
        path,
        raw_body,
        headers={'X-Remnawave-Signature': _signature(raw_body)},
    )

    response = await route.endpoint(request)

    assert response.status_code == 400
    assert json.loads(response.body.decode('utf-8')) == {'status': 'error', 'reason': 'missing_event'}


def test_intentional_panel_deletion_guard_marks_and_detects() -> None:
    """Verify that mark + is_intentional round-trip works correctly.

    3.0.0: гвард ключуется числовым панельным id (`data['id']`), не UUID.
    """
    RemnaWaveWebhookService.mark_intentional_panel_deletion(
        panel_user_ids=[123],
        telegram_id=8368498066,
    )

    assert RemnaWaveWebhookService._is_intentional_panel_deletion_event({'id': 123, 'telegramId': 8368498066})

    # Вложенный user.id (device-события) резолвится тем же гвардом
    assert RemnaWaveWebhookService._is_intentional_panel_deletion_event({'user': {'id': 123}})

    # Панель шлёт число, но JSON-мост может донести строку — она обязана
    # сматчиться с тем же ключом, иначе гвард молча протечёт.
    assert RemnaWaveWebhookService._is_intentional_panel_deletion_event({'id': '123'})

    # Unknown panel id should not match
    assert not RemnaWaveWebhookService._is_intentional_panel_deletion_event({'id': 999, 'telegramId': 99999})

    # Протухший UUID идентификатором больше не является — он не должен
    # случайно совпасть ни с одним ключом гварда.
    assert not RemnaWaveWebhookService._is_intentional_panel_deletion_event({'id': 'panel-user-123'})


def test_intentional_panel_deletion_guard_respects_hard_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that the guard stops accepting entries after hitting the cap."""
    monkeypatch.setattr(RemnaWaveWebhookService, '_MAX_INTENTIONAL_ENTRIES', 3)

    RemnaWaveWebhookService.mark_intentional_panel_deletion(panel_user_ids=[1, 2, 3])
    # 3 entries — at capacity
    RemnaWaveWebhookService.mark_intentional_panel_deletion(panel_user_ids=[4])
    # 4 should NOT be stored (cap reached)
    assert 4 not in RemnaWaveWebhookService._intentional_panel_deletions_by_id
    assert set(RemnaWaveWebhookService._intentional_panel_deletions_by_id) == {1, 2, 3}
