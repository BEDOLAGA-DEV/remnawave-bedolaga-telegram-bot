"""HMAC-вебхуки (RollyPay, AuraPay, Jupiter, Donut, Etoplatezhi) с пустым секретом.

Пустые креды не монтируют маршрут, а проверка подписи с пустым ключом
отказывает — секрет могли стереть уже после старта процесса.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.config import settings
from app.webserver.payments import create_payment_router


EMPTY_CREDS: dict[str, dict[str, Any]] = {
    # Ровно как в .env.example (строки 1000-1025): провайдер выключен, ключи пустые.
    'rollypay': {
        'ROLLYPAY_ENABLED': False,
        'ROLLYPAY_API_KEY': '',
        'ROLLYPAY_SIGNING_SECRET': '',
        'ROLLYPAY_WEBHOOK_PATH': '/rollypay-webhook',
    },
    'aurapay': {
        'AURAPAY_ENABLED': False,
        'AURAPAY_API_KEY': '',
        'AURAPAY_SHOP_ID': '',
        'AURAPAY_SECRET_KEY': '',
        'AURAPAY_WEBHOOK_PATH': '/aurapay-webhook',
    },
    # Нет в .env.example, но тот же предикат `is not None` и тот же HMAC без guard'а.
    'jupiter': {
        'JUPITER_ENABLED': False,
        'JUPITER_TOKEN': '',
        'JUPITER_SECRET': '',
        'JUPITER_WEBHOOK_PATH': '/jupiter-webhook',
    },
    'donut': {
        'DONUT_ENABLED': False,
        'DONUT_TOKEN': '',
        'DONUT_SECRET': '',
        'DONUT_WEBHOOK_PATH': '/donut-webhook',
    },
    'etoplatezhi': {
        'ETOPLATEZHI_ENABLED': False,
        'ETOPLATEZHI_PROJECT_ID': 12345,
        'ETOPLATEZHI_SECRET_KEY': '',
        'ETOPLATEZHI_WEBHOOK_PATH': '/etoplatezhi-webhook',
    },
}


def _apply(monkeypatch: pytest.MonkeyPatch, provider: str) -> str:
    path = ''
    for key, value in EMPTY_CREDS[provider].items():
        monkeypatch.setattr(settings, key, value, raising=False)
        if key.endswith('_WEBHOOK_PATH'):
            path = value
    return path


def _paths(router) -> set[str]:
    return {route.path for route in getattr(router, 'routes', []) if getattr(route, 'path', None)}


@pytest.mark.parametrize('provider', sorted(EMPTY_CREDS))
def test_empty_credentials_do_not_mount_webhook(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    path = _apply(monkeypatch, provider)
    router = create_payment_router(SimpleNamespace(), SimpleNamespace())
    assert path not in _paths(router), f'{provider}: вебхук смонтирован при пустых кредах и выключенном провайдере'


# --- Подпись, вычисленная атакующим ключом b'' (секрета он не знает — его просто нет) ---


def _forge_rollypay() -> bool:
    from app.services.rollypay_service import rollypay_service

    body = b'{"event_type":"payment.paid","payment_id":"rp_x","order_id":"rp1_abcdef","status":"paid"}'
    ts = '1766000000'
    sig = hmac.new(b'', f'{ts}.{body.decode()}'.encode(), hashlib.sha256).hexdigest()
    return rollypay_service.verify_webhook_signature(body, sig, ts)


def _forge_aurapay() -> bool:
    from app.services.aurapay_service import aurapay_service

    payload = {'id': 'inv_x', 'order_id': 'ap1_abcdef', 'status': 'PAID'}
    concatenated = ''.join(str(payload[k]) for k in sorted(payload))
    sig = hmac.new(b'', concatenated.encode(), hashlib.sha256).hexdigest()
    return aurapay_service.verify_webhook_signature(payload, sig)


def _fpgate_string(payload: dict[str, Any]) -> str:
    # Публичный алгоритм FPGate P2P v2.1: name=value подряд, пустые поля пропускаются.
    parts = [
        ('token', payload.get('token')),
        ('transaction_id', payload.get('transaction_id')),
        ('order_id', payload.get('order_id')),
        ('amount.value', payload['amount'].get('value')),
        ('amount.currency', payload['amount'].get('currency')),
        ('status.type', payload['status'].get('type')),
    ]
    return ''.join(f'{k}={v}' for k, v in parts if v not in (None, ''))


def _forge_jupiter() -> bool:
    from app.services.jupiter_service import jupiter_service

    payload: dict[str, Any] = {
        'transaction_id': 'tx_x',
        'order_id': 'jp_1',
        'amount': {'value': '1000.00', 'currency': 'RUB'},
        'status': {'type': 'success'},
    }
    payload['signature'] = hmac.new(b'', _fpgate_string(payload).encode(), hashlib.sha256).hexdigest()
    return jupiter_service.verify_callback_signature(payload)


def _forge_donut() -> bool:
    from app.services.donut_service import donut_service

    payload: dict[str, Any] = {
        'transaction_id': 'tx_x',
        'order_id': 'dn_1',
        'amount': {'value': '1000.00', 'currency': 'RUB'},
        'status': {'type': 'success'},
    }
    payload['signature'] = hmac.new(b'', _fpgate_string(payload).encode(), hashlib.sha256).hexdigest()
    return donut_service.verify_callback_signature(payload)


def _forge_etoplatezhi() -> bool:
    from app.services.etoplatezhi_service import etoplatezhi_service

    payload: dict[str, Any] = {
        'project_id': 12345,
        'payment': {'id': 'ep_1', 'status': 'success', 'sum': {'amount': 100000, 'currency': 'RUB'}},
    }
    message = ';'.join(
        sorted(
            [
                'payment:id:ep_1',
                'payment:status:success',
                'payment:sum:amount:100000',
                'payment:sum:currency:RUB',
                'project_id:12345',
            ]
        )
    )
    payload['signature'] = base64.b64encode(hmac.new(b'', message.encode(), hashlib.sha512).digest()).decode()
    return etoplatezhi_service.verify_callback_signature(payload)


FORGERS = {
    'rollypay': _forge_rollypay,
    'aurapay': _forge_aurapay,
    'jupiter': _forge_jupiter,
    'donut': _forge_donut,
    'etoplatezhi': _forge_etoplatezhi,
}


@pytest.mark.parametrize('provider', sorted(FORGERS))
def test_signature_forged_with_empty_key_is_rejected(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    _apply(monkeypatch, provider)
    assert FORGERS[provider]() is False, f'{provider}: подпись, посчитанная ключом b"", принята (fail-open)'


# --- Сквозной путь RollyPay: поддельный POST доходит до обработчика зачисления ---


def _build_request(path: str, body: bytes, headers: dict[str, str]) -> Request:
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
async def test_rollypay_forged_post_never_reaches_credit_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    path = _apply(monkeypatch, 'rollypay')

    async def fake_get_db():
        yield SimpleNamespace()

    monkeypatch.setattr('app.webserver.payments.get_db', fake_get_db)
    process_mock = AsyncMock(return_value=True)
    service = SimpleNamespace(process_rollypay_webhook=process_mock)

    router = create_payment_router(SimpleNamespace(), service)
    route = next(
        (
            r
            for r in getattr(router, 'routes', [])
            if getattr(r, 'path', '') == path and 'POST' in getattr(r, 'methods', set())
        ),
        None,
    )
    if route is None:
        return  # Безопасно: маршрут не смонтирован.

    body = json.dumps(
        {'event_type': 'payment.paid', 'payment_id': 'rp_x', 'order_id': 'rp1_abcdef', 'status': 'paid'}
    ).encode()
    ts = '1766000000'
    sig = hmac.new(b'', f'{ts}.{body.decode()}'.encode(), hashlib.sha256).hexdigest()

    response = await route.endpoint(_build_request(path, body, {'X-Signature': sig, 'X-Timestamp': ts}))

    process_mock.assert_not_awaited()
    assert response.status_code in {400, 401, 403, 404, 503}
