"""Возврат или чарджбэк меняет деньги, комиссию и билеты только по аутентифицированному
уведомлению: поддельная подпись и тело без подписи не доходят до обработчика платежа.

Обработчик (``process_*``) — единственный путь к списанию, сторно комиссии и аннулированию
билетов, поэтому «не вызван» означает «ничего не тронуто». Overpay подписи не имеет — его
подтверждение через API проверяется в PG-тестах провайдеров.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.requests import Request

from app.config import settings
from app.webserver.payments import create_payment_router


CASES: dict[str, dict[str, Any]] = {
    'antilopay': {
        'settings': {
            'ANTILOPAY_SECRET_ID': 'sid',
            'ANTILOPAY_PRIVATE_KEY': 'cHJpdg==',
            'ANTILOPAY_PUBLIC_KEY': 'cHVi',
            'ANTILOPAY_WEBHOOK_PATH': '/antilopay-webhook',
        },
        'configured': 'is_antilopay_configured',
        'handler': 'process_antilopay_callback',
        'payload': {'type': 'refund', 'payment_id': 'p1', 'refund_id': 'r1', 'status': 'COMPLETE', 'amount': 100},
        'forged': {'X-Apay-Callback': 'Zm9yZ2Vk', 'X-Apay-Callback-Version': '1'},
    },
    'etoplatezhi': {
        'settings': {
            'ETOPLATEZHI_PROJECT_ID': 12345,
            'ETOPLATEZHI_SECRET_KEY': 'secret',
            'ETOPLATEZHI_WEBHOOK_PATH': '/etoplatezhi-webhook',
        },
        'configured': 'is_etoplatezhi_configured',
        'handler': 'process_etoplatezhi_callback',
        'payload': {
            'payment': {'id': 'o1', 'status': 'refunded'},
            'operation': {'id': 7, 'type': 'refund', 'status': 'success', 'sum_initial': {'amount': 100}},
        },
        'forged_body': {'signature': 'Zm9yZ2Vk'},
        'forged': {},
    },
    'rollypay': {
        'settings': {
            'ROLLYPAY_API_KEY': 'key',
            'ROLLYPAY_SIGNING_SECRET': 'secret',
            'ROLLYPAY_WEBHOOK_PATH': '/rollypay-webhook',
        },
        'configured': 'is_rollypay_configured',
        'handler': 'process_rollypay_webhook',
        'payload': {
            'event_type': 'payment.chargeback',
            'payment_id': 'pay_1',
            'order_id': 'o1',
            'status': 'chargeback',
        },
        'forged': {'X-Signature': 'ab' * 32, 'X-Timestamp': '1766000000'},
    },
    'cispay': {
        'settings': {'CISPAY_SHOP_ID': 'shop', 'CISPAY_API_KEY': 'key', 'CISPAY_WEBHOOK_PATH': '/cispay-webhook'},
        'configured': 'is_cispay_configured',
        'handler': 'process_cispay_webhook',
        'payload': {'id': 't1', 'order_id': 'o1', 'status': 'REFUNDED', 'amount': 100, 'currency': 'RUB'},
        'forged': {'X-Signature': 'ab' * 32},
    },
    'paritypay': {
        'settings': {
            'PARITYPAY_SHOP_ID': 'shop',
            'PARITYPAY_SECRET_KEY': 'key',
            'PARITYPAY_CALLBACK_SECRET': 'secret',
            'PARITYPAY_WEBHOOK_PATH': '/paritypay-webhook',
        },
        'configured': 'is_paritypay_configured',
        'handler': 'process_paritypay_callback',
        'payload': {'id': 'i1', 'order_id': 'o1', 'status': 'REFUNDED', 'amount': '1.00'},
        'forged': {'X-SIGNATURE': 'ab' * 32},
    },
    'tabpay': {
        'settings': {
            'TABPAY_API_KEY': 'tp_key',
            'TABPAY_WEBHOOK_SECRET': 'whsec',
            'TABPAY_WEBHOOK_PATH': '/tabpay-webhook',
            'TABPAY_WEBHOOK_MAX_AGE_SECONDS': 300,
        },
        'configured': 'is_tabpay_configured',
        'handler': 'process_tabpay_callback',
        'payload': {'id': 'p1', 'orderId': 'o1', 'status': 'REFUNDED', 'amountKopecks': 100},
        'forged': {'X-Signature-V2': 'ab' * 32, 'X-Timestamp': '1766000000', 'X-Signature': 'ab' * 32},
    },
    'platega': {
        'settings': {
            'PLATEGA_MERCHANT_ID': 'merchant',
            'PLATEGA_SECRET': 'secret',
            'PLATEGA_WEBHOOK_PATH': '/platega-webhook',
        },
        'configured': 'is_platega_configured',
        'handler': 'process_platega_webhook',
        'payload': {'id': 'tx1', 'status': 'CHARGEBACKED', 'amount': 1.0},
        'forged': {'X-MerchantId': 'merchant', 'X-Secret': 'forged'},
    },
}


def _request(path: str, body: bytes, headers: dict[str, str]) -> Request:
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'method': 'POST',
        'path': path,
        'headers': [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in headers.items()],
        'client': ('203.0.113.66', 40000),
    }

    async def receive() -> dict[str, Any]:
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(scope, receive)


@pytest.mark.anyio
@pytest.mark.parametrize('provider', sorted(CASES))
@pytest.mark.parametrize('variant', ['forged', 'unsigned'])
async def test_refund_or_chargeback_without_valid_signature_never_reaches_the_handler(
    monkeypatch: pytest.MonkeyPatch, provider: str, variant: str
) -> None:
    case = CASES[provider]
    for key, value in case['settings'].items():
        monkeypatch.setattr(settings, key, value, raising=False)
    monkeypatch.setattr(type(settings), case['configured'], lambda self: True)

    async def fake_get_db():
        yield SimpleNamespace()

    monkeypatch.setattr('app.webserver.payments.get_db', fake_get_db)
    handler = AsyncMock(return_value=True)
    service = SimpleNamespace(**{case['handler']: handler})
    router = create_payment_router(SimpleNamespace(), service)
    path = case['settings'][next(key for key in case['settings'] if key.endswith('_WEBHOOK_PATH'))]
    route = next(r for r in router.routes if getattr(r, 'path', '') == path and 'POST' in getattr(r, 'methods', set()))

    payload = dict(case['payload'])
    headers = {'Content-Type': 'application/json'}
    if variant == 'forged':
        payload.update(case.get('forged_body', {}))
        headers.update(case['forged'])
    response = await route.endpoint(_request(path, json.dumps(payload).encode(), headers))

    handler.assert_not_awaited()
    assert response.status_code >= 400


# --- Сбой обработки возврата: не-200 и тревога, без фоновой обработки после 200 ---------


SIGNED_ROUTES: dict[str, dict[str, Any]] = {
    'tabpay': {'verify': ('app.services.tabpay_service', 'tabpay_service', 'verify_webhook_signature')},
    'paritypay': {'verify': ('app.services.paritypay_service', 'paritypay_service', 'verify_callback_signature')},
    'etoplatezhi': {'verify': ('app.services.etoplatezhi_service', 'etoplatezhi_service', 'verify_callback_signature')},
    'rollypay': {'verify': ('app.services.rollypay_service', 'rollypay_service', 'verify_webhook_signature')},
    'antilopay': {'verify': ('app.services.antilopay_service', 'antilopay_service', 'verify_callback_signature')},
}


@pytest.mark.anyio
@pytest.mark.parametrize('provider', sorted(SIGNED_ROUTES))
@pytest.mark.parametrize('outcome', ['false', 'raises'])
async def test_failed_reversal_is_not_acknowledged_and_alerts(monkeypatch: pytest.MonkeyPatch, provider, outcome):
    import importlib

    case = CASES[provider]
    for key, value in case['settings'].items():
        monkeypatch.setattr(settings, key, value, raising=False)
    monkeypatch.setattr(type(settings), case['configured'], lambda self: True)
    module_name, attr, method = SIGNED_ROUTES[provider]['verify']
    service_obj = getattr(importlib.import_module(module_name), attr)
    monkeypatch.setattr(service_obj, method, lambda *args, **kwargs: True)
    if provider == 'paritypay':
        monkeypatch.setattr(service_obj, 'parse_callback_body', lambda raw: json.loads(raw))

    async def fake_get_db():
        yield SimpleNamespace()

    monkeypatch.setattr('app.webserver.payments.get_db', fake_get_db)
    spawned = []
    monkeypatch.setattr('app.webserver.payments._spawn_webhook_bg', lambda coro: spawned.append(coro))
    alert = MagicMock()
    monkeypatch.setattr('app.services.payment.provider_reversals.alert_logger', alert)
    handler = AsyncMock(return_value=False) if outcome == 'false' else AsyncMock(side_effect=RuntimeError('db down'))
    router = create_payment_router(SimpleNamespace(), SimpleNamespace(**{case['handler']: handler}))
    path = case['settings'][next(key for key in case['settings'] if key.endswith('_WEBHOOK_PATH'))]
    route = next(r for r in router.routes if getattr(r, 'path', '') == path and 'POST' in getattr(r, 'methods', set()))

    response = await route.endpoint(
        _request(path, json.dumps(case['payload']).encode(), {'Content-Type': 'application/json', **case['forged']})
    )

    assert response.status_code == 500  # шлюз повторит доставку
    handler.assert_awaited_once()  # синхронно, не фоном после 200
    assert spawned == []
    assert [call.kwargs.get('alert_kind') for call in alert.error.call_args_list] == ['failed']
