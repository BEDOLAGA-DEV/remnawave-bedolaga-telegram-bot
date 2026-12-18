"""RemnaWave webhook: перехваченное подписанное событие не применяется повторно.

HMAC покрывает только тело — ни метки времени, ни id события не проверялись,
и тот же user.disabled можно было прислать снова когда угодно. Теперь тело
запоминается по хэшу в Redis на сутки, а событие с timestamp старше суток
пропускается.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.config import settings
from app.utils.cache import cache
from app.webserver.remnawave_webhook import create_remnawave_webhook_router


SECRET = '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef'
PATH = '/remnawave-webhook'


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def delete(self, *keys):
        return sum(1 for key in keys if self.store.pop(key, None) is not None)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _FakeRedis:
    monkeypatch.setattr(settings, 'REMNAWAVE_WEBHOOK_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'REMNAWAVE_WEBHOOK_PATH', PATH, raising=False)
    monkeypatch.setattr(settings, 'REMNAWAVE_WEBHOOK_SECRET', SECRET, raising=False)
    fake = _FakeRedis()
    monkeypatch.setattr(cache, 'redis_client', fake, raising=False)
    monkeypatch.setattr(cache, '_connected', True, raising=False)
    return fake


def _service() -> SimpleNamespace:
    return SimpleNamespace(
        process_event=AsyncMock(return_value=True),
        is_admin_event=lambda _event: True,
        needs_db_session=lambda _event: False,
    )


def _request(body: bytes) -> Request:
    signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'method': 'POST',
        'path': PATH,
        'headers': [(b'x-remnawave-signature', signature.encode())],
    }

    async def receive() -> dict[str, Any]:
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(scope, receive)


def _endpoint(service: SimpleNamespace):
    router = create_remnawave_webhook_router(AsyncMock(), webhook_service=service)
    return next(r.endpoint for r in router.routes if getattr(r, 'path', '') == PATH and 'POST' in r.methods)


def _body(timestamp: datetime) -> bytes:
    return json.dumps(
        {
            'event': 'user.disabled',
            'data': {'id': 7, 'shortUuid': 'abc'},
            'timestamp': timestamp.isoformat().replace('+00:00', 'Z'),
        }
    ).encode()


async def test_replayed_event_is_applied_once(redis: _FakeRedis) -> None:
    service = _service()
    endpoint = _endpoint(service)
    body = _body(datetime.now(UTC))

    first = await endpoint(_request(body))
    replay = await endpoint(_request(body))

    assert first.status_code == replay.status_code == 200
    assert json.loads(replay.body)['reason'] == 'duplicate'
    service.process_event.assert_awaited_once()


async def test_event_older_than_window_is_skipped(redis: _FakeRedis) -> None:
    service = _service()

    response = await _endpoint(service)(_request(_body(datetime.now(UTC) - timedelta(days=2))))

    assert response.status_code == 200
    assert json.loads(response.body)['reason'] == 'stale'
    service.process_event.assert_not_awaited()


async def test_distinct_events_are_both_applied(redis: _FakeRedis) -> None:
    service = _service()
    endpoint = _endpoint(service)
    now = datetime.now(UTC)

    await endpoint(_request(_body(now)))
    await endpoint(_request(_body(now + timedelta(seconds=1))))

    assert service.process_event.await_count == 2


async def test_without_redis_events_are_still_processed(monkeypatch: pytest.MonkeyPatch, redis) -> None:
    monkeypatch.setattr(cache, '_connected', False, raising=False)
    service = _service()
    endpoint = _endpoint(service)
    body = _body(datetime.now(UTC))

    await endpoint(_request(body))
    await endpoint(_request(body))

    assert service.process_event.await_count == 2
