"""Platega: пустые креды не аутентифицируют коллбек.

`compare_digest('', '')` истинно, поэтому запрос без заголовков нельзя пускать
дальше, когда MERCHANT_ID/SECRET пусты — ни при монтировании, ни в рантайме.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.config import settings
from app.webserver import payments as payments_module
from app.webserver.payments import create_payment_router


PATH = '/platega-webhook'


@pytest.fixture(autouse=True)
def platega_as_in_env_example(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'PLATEGA_ENABLED', False, raising=False)
    monkeypatch.setattr(settings, 'PLATEGA_MERCHANT_ID', '', raising=False)
    monkeypatch.setattr(settings, 'PLATEGA_SECRET', '', raising=False)
    monkeypatch.setattr(settings, 'PLATEGA_WEBHOOK_PATH', PATH, raising=False)


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def recorder(_payment_service, _payload, method_name):
        calls.append(method_name)
        return True

    monkeypatch.setattr(payments_module, '_process_payment_service_callback', recorder)
    return calls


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


FORGED_CALLBACKS = [
    pytest.param(
        {'id': 'victim-or-own-pending-tx', 'status': 'CONFIRMED'},
        id='one_off_payment_marked_paid',
    ),
    pytest.param(
        {'SubscriptionId': 'ps-known', 'Status': 'CONFIRMED', 'Id': 'forged-charge-0001'},
        id='sbp_subscription_extended',
    ),
]


@pytest.mark.anyio
@pytest.mark.parametrize('payload', FORGED_CALLBACKS)
async def test_platega_rejects_headerless_callback_when_credentials_are_empty(payload, recorded) -> None:
    router = create_payment_router(SimpleNamespace(), SimpleNamespace())
    route = _post_route(router)
    if route is None:
        return  # безопасно: без учётных данных эндпоинта нет

    response = await route.endpoint(_request(json.dumps(payload).encode(), {'Content-Type': 'application/json'}))

    assert recorded == [], (
        f'коллбек без X-MerchantId/X-Secret дошёл до обработчика {recorded} '
        f'(HTTP {response.status_code}) — PLATEGA_MERCHANT_ID/PLATEGA_SECRET пустые'
    )
    assert response.status_code in {401, 403, 404, 503}


@pytest.mark.anyio
async def test_control_configured_platega_accepts_correct_headers(monkeypatch, recorded) -> None:
    monkeypatch.setattr(settings, 'PLATEGA_MERCHANT_ID', 'merchant-1', raising=False)
    monkeypatch.setattr(settings, 'PLATEGA_SECRET', 'secret-1', raising=False)

    route = _post_route(create_payment_router(SimpleNamespace(), SimpleNamespace()))
    assert route is not None

    body = json.dumps({'id': 'tx-1', 'status': 'CONFIRMED'}).encode()
    good = await route.endpoint(
        _request(body, {'Content-Type': 'application/json', 'X-MerchantId': 'merchant-1', 'X-Secret': 'secret-1'})
    )
    bad = await route.endpoint(_request(body, {'Content-Type': 'application/json'}))

    assert good.status_code == 200
    assert bad.status_code == 401
    assert recorded == ['process_platega_webhook']
