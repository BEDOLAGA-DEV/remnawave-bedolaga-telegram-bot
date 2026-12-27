"""Клиент Lolzteam Market Invoice API: форма запросов, сверка и проверка x-secret-key."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import settings
from app.services.lolzteam_service import LolzteamAPIError, LolzteamNetworkError, LolzteamService


@pytest.fixture
def anyio_backend() -> str:
    return 'asyncio'


@pytest.fixture(autouse=True)
def _creds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'LOLZTEAM_API_TOKEN', 'lzt_live_token', raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_MERCHANT_ID', '12345', raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_SECRET_KEY', 'lzt_secret_key', raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_BASE_URL', 'https://prod-api.lzt.market', raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_INVOICE_LIFETIME', 3600, raising=False)


class RecordingService(LolzteamService):
    """Клиент с перехваченным транспортом."""

    def __init__(self, responses: list[Any] | Any = None) -> None:
        super().__init__()
        self._responses = list(responses) if isinstance(responses, list) else [responses]
        self.calls: list[dict[str, Any]] = []

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        self.calls.append({'method': method, 'path': path, **kwargs})
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(item, Exception):
            raise item
        return item


def _ok_invoice_response(**overrides: Any) -> dict[str, Any]:
    invoice = {
        'invoice_id': 98765,
        'merchant_id': 12345,
        'payment_id': 'lzt1_abcdef12',
        'amount': 199,
        'currency': 'rub',
        'status': 'not_paid',
        'is_test': False,
        'url': 'https://lzt.market/invoice/98765/',
        'expires_at': 1800000000,
    }
    invoice.update(overrides)
    return {'invoice': invoice}


@pytest.mark.anyio('asyncio')
async def test_create_invoice_request_shape() -> None:
    service = RecordingService(_ok_invoice_response())

    result = await service.create_invoice(
        payment_id='lzt1_abcdef12',
        amount_kopeks=19950,
        currency='USD',
        comment='Пополнение баланса',
        url_success='https://bot.example/payment-success',
        url_callback='https://bot.example/lolzteam-webhook',
        lifetime=1800,
        additional_data={'order_id': 'lzt1_abcdef12', 'user_id': 7},
    )

    assert result['invoice_id'] == 98765
    assert result['url'] == 'https://lzt.market/invoice/98765/'

    call = service.calls[0]
    assert call['method'] == 'POST'
    assert call['path'] == '/invoice'
    assert call['json_payload'] == {
        'currency': 'usd',
        'amount': 199.5,
        'payment_id': 'lzt1_abcdef12',
        'comment': 'Пополнение баланса',
        'url_success': 'https://bot.example/payment-success',
        'url_callback': 'https://bot.example/lolzteam-webhook',
        'merchant_id': 12345,
        'lifetime': 1800,
        'additional_data': json.dumps({'order_id': 'lzt1_abcdef12', 'user_id': 7}, separators=(',', ':')),
    }


@pytest.mark.anyio('asyncio')
async def test_create_invoice_whole_amount_is_int_and_lifetime_clamped() -> None:
    service = RecordingService(_ok_invoice_response())

    await service.create_invoice(
        payment_id='lzt1_whole',
        amount_kopeks=25000,
        currency='rub',
        comment='Test',
        url_success='https://bot.example/ok',
        lifetime=10,
    )

    payload = service.calls[0]['json_payload']
    assert payload['amount'] == 250
    assert isinstance(payload['amount'], int)
    assert payload['lifetime'] == LolzteamService.MIN_LIFETIME_SECONDS
    assert 'url_callback' not in payload
    assert 'is_test' not in payload


def test_headers_use_bearer_token() -> None:
    service = LolzteamService()
    headers = service._headers()
    assert headers['Authorization'] == 'Bearer lzt_live_token'
    assert headers['Content-Type'] == 'application/json'


@pytest.mark.anyio('asyncio')
async def test_get_invoice_by_invoice_id_and_payment_id() -> None:
    service = RecordingService(_ok_invoice_response(status='paid'))

    inv = await service.get_invoice(invoice_id='98765')
    assert inv is not None
    assert inv['status'] == 'paid'
    assert service.calls[0]['method'] == 'GET'
    assert service.calls[0]['path'] == '/invoice'
    assert service.calls[0]['params'] == {'invoice_id': '98765'}

    await service.get_invoice(payment_id='lzt1_abcdef12')
    assert service.calls[1]['params'] == {'payment_id': 'lzt1_abcdef12'}


@pytest.mark.anyio('asyncio')
async def test_create_invoice_reconciled_recovers_after_network_error() -> None:
    service = RecordingService(
        [
            LolzteamNetworkError('connection reset'),
            _ok_invoice_response(),
        ]
    )

    invoice = await service.create_invoice_reconciled(
        payment_id='lzt1_abcdef12',
        amount_kopeks=19900,
        currency='rub',
        comment='Topup',
        url_success='https://bot.example/ok',
    )

    assert invoice['invoice_id'] == 98765
    assert [c['method'] for c in service.calls] == ['POST', 'GET']


@pytest.mark.anyio('asyncio')
async def test_create_invoice_reconciled_does_not_retry_4xx() -> None:
    service = RecordingService(LolzteamAPIError(400, 'Bad currency'))

    with pytest.raises(LolzteamAPIError) as exc_info:
        await service.create_invoice_reconciled(
            payment_id='lzt1_bad',
            amount_kopeks=19900,
            currency='bad',
            comment='Topup',
            url_success='https://bot.example/ok',
        )

    assert exc_info.value.status_code == 400
    assert len(service.calls) == 1


def test_verify_webhook_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    service = LolzteamService()

    assert service.verify_webhook_secret('lzt_secret_key') is True
    assert service.verify_webhook_secret('wrong_secret') is False
    assert service.verify_webhook_secret('') is False
    assert service.verify_webhook_secret(None) is False

    monkeypatch.setattr(settings, 'LOLZTEAM_SECRET_KEY', '', raising=False)
    assert service.verify_webhook_secret('') is False
    assert service.verify_webhook_secret('lzt_secret_key') is False
