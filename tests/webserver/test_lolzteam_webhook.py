"""Тесты вебхук-эндпоинта Lolzteam Market (проверка x-secret-key и фоновая обработка)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.config import settings
from app.webserver.payments import create_payment_router


SECRET = 'lzt_merchant_secret_123'
WEBHOOK_PATH = '/lolzteam-webhook'


class DummyBot:
    pass


@pytest.fixture(autouse=True)
def lolzteam_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'LOLZTEAM_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_API_TOKEN', 'lzt_token', raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_MERCHANT_ID', '12345', raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_SECRET_KEY', SECRET, raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_WEBHOOK_PATH', WEBHOOK_PATH, raising=False)


def _get_route(router, path: str, method: str = 'POST'):
    for route in router.routes:
        if getattr(route, 'path', '') == path and method in getattr(route, 'methods', set()):
            return route
    raise AssertionError(f'Route {path} with method {method} not found')


def _build_request(body: bytes, headers: dict[str, str], method: str = 'POST') -> Request:
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'method': method,
        'path': WEBHOOK_PATH,
        'headers': [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in headers.items()],
        'client': ('127.0.0.1', 12345),
    }

    async def receive() -> dict:
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(scope, receive)


def _payload(status: str = 'paid') -> dict:
    return {
        'invoice_id': 98765,
        'merchant_id': 12345,
        'payment_id': 'lzt1_abcdef12',
        'amount': 250,
        'currency': 'rub',
        'status': status,
        'is_test': False,
        'payer_user_id': 424242,
    }


async def _drain() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.anyio
async def test_valid_secret_acks_200_and_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    callback_mock = AsyncMock(return_value=True)
    monkeypatch.setattr('app.webserver.payments._process_payment_service_callback', callback_mock)

    service = SimpleNamespace(process_lolzteam_webhook=AsyncMock(return_value=True))
    router = create_payment_router(DummyBot(), service)
    assert router is not None

    route = _get_route(router, WEBHOOK_PATH)
    payload = _payload()
    request = _build_request(
        json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'x-secret-key': SECRET},
    )

    response = await route.endpoint(request)
    await _drain()

    assert response.status_code == 200
    assert json.loads(response.body.decode('utf-8'))['status'] == 'ok'
    callback_mock.assert_awaited_once()
    assert callback_mock.await_args.args[1] == payload
    assert callback_mock.await_args.args[2] == 'process_lolzteam_webhook'


@pytest.mark.anyio
async def test_invalid_secret_returns_403_without_processing(monkeypatch: pytest.MonkeyPatch) -> None:
    callback_mock = AsyncMock(return_value=True)
    monkeypatch.setattr('app.webserver.payments._process_payment_service_callback', callback_mock)

    service = SimpleNamespace(process_lolzteam_webhook=AsyncMock(return_value=True))
    router = create_payment_router(DummyBot(), service)
    assert router is not None

    route = _get_route(router, WEBHOOK_PATH)
    request = _build_request(
        json.dumps(_payload()).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'x-secret-key': 'wrong_secret'},
    )

    response = await route.endpoint(request)
    await _drain()

    assert response.status_code == 403
    callback_mock.assert_not_awaited()


@pytest.mark.anyio
async def test_missing_secret_returns_403(monkeypatch: pytest.MonkeyPatch) -> None:
    callback_mock = AsyncMock(return_value=True)
    monkeypatch.setattr('app.webserver.payments._process_payment_service_callback', callback_mock)

    service = SimpleNamespace(process_lolzteam_webhook=AsyncMock(return_value=True))
    router = create_payment_router(DummyBot(), service)
    assert router is not None

    route = _get_route(router, WEBHOOK_PATH)
    request = _build_request(
        json.dumps(_payload()).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
    )

    response = await route.endpoint(request)
    await _drain()

    assert response.status_code == 403
    callback_mock.assert_not_awaited()


@pytest.mark.anyio
async def test_malformed_json_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    callback_mock = AsyncMock(return_value=True)
    monkeypatch.setattr('app.webserver.payments._process_payment_service_callback', callback_mock)

    service = SimpleNamespace(process_lolzteam_webhook=AsyncMock(return_value=True))
    router = create_payment_router(DummyBot(), service)
    assert router is not None

    route = _get_route(router, WEBHOOK_PATH)
    request = _build_request(
        b'{not-json',
        headers={'Content-Type': 'application/json', 'x-secret-key': SECRET},
    )

    response = await route.endpoint(request)
    await _drain()

    assert response.status_code == 400
    callback_mock.assert_not_awaited()


@pytest.mark.anyio
async def test_health_endpoint_returns_ok() -> None:
    service = SimpleNamespace()
    router = create_payment_router(DummyBot(), service)
    assert router is not None

    route = _get_route(router, WEBHOOK_PATH, method='GET')
    response = await route.endpoint()

    assert response.status_code == 200
    body = json.loads(response.body.decode('utf-8'))
    assert body['service'] == 'lolzteam_webhook'
    assert body['enabled'] is True
