"""RioPay: подпись ключом b'' не принимается.

Пустой секрет вебхука — отказ, а не HMAC, который посчитает кто угодно.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.config import settings
from app.services.riopay_service import riopay_service
from app.webserver import payments as payments_module
from app.webserver.payments import create_payment_router


PATH = '/riopay-webhook'


@pytest.fixture(autouse=True)
def riopay_as_in_env_example(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'RIOPAY_ENABLED', False, raising=False)
    monkeypatch.setattr(settings, 'RIOPAY_API_TOKEN', '', raising=False)
    monkeypatch.setattr(settings, 'RIOPAY_WEBHOOK_SECRET', '', raising=False)
    monkeypatch.setattr(settings, 'RIOPAY_WEBHOOK_PATH', PATH, raising=False)
    # синглтон кэширует токен при первом чтении
    monkeypatch.setattr(riopay_service, '_api_token', None, raising=False)

    async def fake_get_db():
        yield SimpleNamespace()

    monkeypatch.setattr(payments_module, 'get_db', fake_get_db)


def _post_route(router):
    for route in getattr(router, 'routes', []) if router is not None else []:
        if getattr(route, 'path', '') == PATH and 'POST' in getattr(route, 'methods', set()):
            return route
    return None


def _request(body: bytes, headers: dict[str, str]) -> Request:
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'method': 'POST',
        'path': PATH,
        'headers': [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in headers.items()],
        'client': ('203.0.113.66', 40000),
    }

    async def receive() -> dict:
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(scope, receive)


def _sign(key: bytes, body: bytes) -> str:
    return hmac.new(key, body, hashlib.sha512).hexdigest()


FORGED_BODY = json.dumps(
    {'id': 'rp-forged-0001', 'externalId': 'rp123456789_abcdef', 'status': 'COMPLETED', 'amount': 5000}
).encode()


@pytest.mark.anyio
async def test_riopay_rejects_signature_made_with_empty_key() -> None:
    process = AsyncMock(return_value=True)
    router = create_payment_router(SimpleNamespace(), SimpleNamespace(process_riopay_webhook=process))
    route = _post_route(router)
    if route is None:
        return  # безопасно: без секрета эндпоинта нет

    response = await route.endpoint(
        _request(FORGED_BODY, {'Content-Type': 'application/json', 'X-Signature': _sign(b'', FORGED_BODY)})
    )

    assert process.await_count == 0, (
        f'вебхук с подписью HMAC(key=b"") принят и передан в process_riopay_webhook (HTTP {response.status_code})'
    )
    assert response.status_code in {401, 403, 404, 503}


@pytest.mark.anyio
async def test_control_configured_riopay_checks_signature(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'RIOPAY_API_TOKEN', 'real-token', raising=False)
    monkeypatch.setattr(settings, 'RIOPAY_WEBHOOK_SECRET', 'real-secret', raising=False)
    process = AsyncMock(return_value=True)
    route = _post_route(create_payment_router(SimpleNamespace(), SimpleNamespace(process_riopay_webhook=process)))
    assert route is not None

    forged = await route.endpoint(
        _request(FORGED_BODY, {'Content-Type': 'application/json', 'X-Signature': _sign(b'', FORGED_BODY)})
    )
    genuine = await route.endpoint(
        _request(FORGED_BODY, {'Content-Type': 'application/json', 'X-Signature': _sign(b'real-secret', FORGED_BODY)})
    )

    assert forged.status_code == 403
    assert genuine.status_code == 200
    assert process.await_count == 1
