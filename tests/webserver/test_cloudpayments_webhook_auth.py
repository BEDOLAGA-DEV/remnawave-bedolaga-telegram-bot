"""Вебхук CloudPayments принимает только уведомления с верной подписью.

Зачисление по уведомлению — это деньги на балансе, поэтому подпись проверяется
всегда: пустой секрет — отказ, а не «проверять нечем, пропускаем». И сам
обработчик не заводит платёж по уведомлению о счёте, которого мы не выставляли:
сумма и получатель в таком уведомлении — что прислал отправитель.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from starlette.requests import Request

from app.config import settings
from app.services.payment.cloudpayments import CloudPaymentsPaymentMixin
from app.webserver import payments as payments_module
from app.webserver.payments import create_payment_router


SECRET = 'cp-test-secret'
BASE = '/cloudpayments-webhook'

PAY_FORM = {
    'TransactionId': '555001',
    'Amount': '10000.00',
    'Currency': 'RUB',
    'InvoiceId': 'cp_7_1797000000',
    'AccountId': '7',
    'Status': 'Completed',
    'Reason': 'Approved',
    'AuthCode': 'A1B2C3',
    'TestMode': '0',
}


@pytest.fixture
def cloudpayments_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_ENABLED', False, raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_PUBLIC_ID', 'pk_test', raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_API_SECRET', SECRET, raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_WEBHOOK_PATH', BASE, raising=False)


@pytest.fixture
def process_mock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(payments_module, '_process_payment_service_callback', mock)
    return mock


def _paths(router) -> set[str]:
    return {route.path for route in getattr(router, 'routes', []) if getattr(route, 'path', None)}


def _endpoint(router, path: str):
    for route in router.routes:
        if getattr(route, 'path', '') == path and 'POST' in getattr(route, 'methods', set()):
            return route.endpoint
    raise AssertionError(f'POST {path} не смонтирован')


def _sign(body: bytes, secret: str = SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def _request(path: str, body: bytes, headers: dict[str, str] | None = None) -> Request:
    all_headers = {'content-type': 'application/x-www-form-urlencoded', **(headers or {})}
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'method': 'POST',
        'path': path,
        'headers': [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in all_headers.items()],
        'client': ('203.0.113.10', 40000),
    }

    async def receive() -> dict:
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(scope, receive)


def _code(response) -> int:
    return json.loads(response.body)['code']


@pytest.mark.parametrize('blank', ['', '   '], ids=['empty', 'spaces'])
def test_blank_credentials_mount_no_endpoint(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    """Ровно конфиг из `.env.example`: ключи есть, но пустые, платёжка выключена."""
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_ENABLED', False, raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_PUBLIC_ID', blank, raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_API_SECRET', blank, raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_WEBHOOK_PATH', BASE, raising=False)

    router = create_payment_router(SimpleNamespace(), SimpleNamespace())

    assert not any(path.startswith(BASE) for path in _paths(router or SimpleNamespace(routes=[])))


@pytest.mark.anyio
@pytest.mark.parametrize('suffix', ['/pay', ''], ids=['pay', 'universal'])
async def test_unsigned_pay_notification_is_rejected(
    cloudpayments_configured, process_mock: AsyncMock, suffix: str
) -> None:
    router = create_payment_router(SimpleNamespace(), SimpleNamespace())
    body = urlencode(PAY_FORM).encode()

    response = await _endpoint(router, BASE + suffix)(_request(BASE + suffix, body))

    assert _code(response) == 13
    process_mock.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize('suffix', ['/pay', ''], ids=['pay', 'universal'])
async def test_wrong_signature_is_rejected(cloudpayments_configured, process_mock: AsyncMock, suffix: str) -> None:
    router = create_payment_router(SimpleNamespace(), SimpleNamespace())
    body = urlencode(PAY_FORM).encode()

    response = await _endpoint(router, BASE + suffix)(
        _request(BASE + suffix, body, {'Content-HMAC': _sign(body, 'not-the-secret')})
    )

    assert _code(response) == 13
    process_mock.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize('suffix', ['/pay', '/fail', '/check', ''], ids=['pay', 'fail', 'check', 'universal'])
async def test_secret_cleared_at_runtime_fails_closed(
    monkeypatch: pytest.MonkeyPatch, cloudpayments_configured, process_mock: AsyncMock, suffix: str
) -> None:
    """Маршрут смонтирован при старте, потом секрет стёрли из админки.

    Раньше проверка подписи стояла под `if settings.CLOUDPAYMENTS_API_SECRET:`
    и с пустым секретом просто пропускалась — уведомление шло в зачисление.
    """
    router = create_payment_router(SimpleNamespace(), SimpleNamespace())
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_API_SECRET', '', raising=False)
    body = urlencode(PAY_FORM).encode()

    response = await _endpoint(router, BASE + suffix)(_request(BASE + suffix, body, {'Content-HMAC': _sign(body, '')}))

    assert _code(response) == 13
    process_mock.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize('header', ['Content-HMAC', 'X-Content-HMAC'])
async def test_signed_pay_notification_is_processed(
    cloudpayments_configured, process_mock: AsyncMock, header: str
) -> None:
    router = create_payment_router(SimpleNamespace(), SimpleNamespace())
    body = urlencode(PAY_FORM).encode()

    response = await _endpoint(router, BASE + '/pay')(_request(BASE + '/pay', body, {header: _sign(body)}))

    assert _code(response) == 0
    process_mock.assert_awaited_once()
    assert process_mock.await_args.args[2] == 'process_cloudpayments_pay_webhook'


@pytest.mark.anyio
async def test_pay_for_unknown_invoice_credits_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Уведомление о счёте, которого мы не выставляли, не создаёт платёж.

    Каждый наш счёт CloudPayments сначала сохраняется локально и только потом
    отдаётся пользователю ссылкой. Неизвестный InvoiceId — аномалия: прежде
    обработчик заводил по нему платёж на AccountId из тела и зачислял сумму из
    тела же.
    """
    from app.database.crud import user as user_crud
    from app.services import payment_service as payment_service_module

    monkeypatch.setattr(
        payment_service_module, 'get_cloudpayments_payment_by_invoice_id', AsyncMock(return_value=None), raising=False
    )
    create_mock = AsyncMock()
    monkeypatch.setattr(payment_service_module, 'create_cloudpayments_payment', create_mock, raising=False)
    monkeypatch.setattr(user_crud, 'get_user_by_id', AsyncMock(return_value=SimpleNamespace(id=7)))

    webhook_data = {
        'transaction_id': 555001,
        'amount': 10000.0,
        'currency': 'RUB',
        'invoice_id': 'forged-invoice',
        'account_id': '7',
        'status': 'Completed',
        'test_mode': False,
        'reason': 'Approved',
        'auth_code': 'A1B2C3',
    }

    processed = await CloudPaymentsPaymentMixin().process_cloudpayments_pay_webhook(AsyncMock(), webhook_data)

    assert processed is False
    create_mock.assert_not_awaited()
