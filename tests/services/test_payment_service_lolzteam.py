"""Тесты платежного сервиса, регистрации и ручной проверки Lolzteam Market."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import app.database.crud.lolzteam as lolzteam_crud_module
from app.config import settings
from app.database.crud.transaction import REAL_PAYMENT_METHODS
from app.database.models import PaymentMethod
from app.services import payment_service as payment_service_module, payment_verification_service as pvs
from app.services.payment_method_config_service import DEFAULT_METHOD_ORDER, _get_method_defaults
from app.services.payment_service import PaymentService
from app.utils.payment_utils import get_available_payment_methods, is_payment_method_available


@pytest.fixture
def anyio_backend() -> str:
    return 'asyncio'


class DummySession:
    async def commit(self) -> None:
        return None

    async def refresh(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def flush(self) -> None:
        return None


class FakeUser:
    def __init__(self, user_id: int = 77, telegram_id: int = 555001) -> None:
        self.id = user_id
        self.telegram_id = telegram_id
        self.username = 'lzt_buyer'
        self.first_name = 'Buyer'
        self.last_name = None
        self.email = None
        self.balance_kopeks = 0
        self.language = 'ru'
        self.has_made_first_topup = False
        self.referred_by_id = None
        self.referrer = None
        self.subscription = None
        self.user_promo_groups = []
        self.promo_group = None
        self.updated_at = None

    def get_primary_promo_group(self) -> None:
        return None


class FakeLolzteamPayment:
    def __init__(
        self,
        *,
        order_id: str = 'lzt1_order_ok',
        lzt_invoice_id: str | None = '88001',
        merchant_id: str | None = '12345',
        status: str = 'pending',
        is_paid: bool = False,
        is_test: bool = False,
        amount_kopeks: int = 25000,
        currency: str = 'RUB',
        processed_events: list[str] | None = None,
        expires_at: datetime | None = None,
    ) -> None:
        self.id = 7
        self.user_id = 77
        self.order_id = order_id
        self.lzt_invoice_id = lzt_invoice_id
        self.merchant_id = merchant_id
        self.amount_kopeks = amount_kopeks
        self.currency = currency
        self.description = 'Пополнение баланса'
        self.status = status
        self.is_paid = is_paid
        self.is_test = is_test
        self.payment_url = 'https://lzt.market/invoice/88001/'
        self.payer_user_id = None
        self.paid_at = None
        self.expires_at = expires_at
        self.created_at = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC)
        self.updated_at = None
        self.callback_payload = None
        self.metadata_json: dict[str, Any] = {}
        self.processed_events = processed_events if processed_events is not None else []
        self.transaction_id = None


@pytest.fixture(autouse=True)
def lolzteam_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'LOLZTEAM_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_API_TOKEN', 'lzt_token', raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_MERCHANT_ID', '12345', raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_SECRET_KEY', 'lzt_secret', raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_CURRENCY', 'rub', raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_MIN_AMOUNT_KOPEKS', 10000, raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_MAX_AMOUNT_KOPEKS', 10000000, raising=False)
    monkeypatch.setattr(settings, 'LOLZTEAM_IS_TEST', False, raising=False)
    monkeypatch.setattr(settings, 'WEBHOOK_URL', 'https://bot.example', raising=False)


def _make_service() -> PaymentService:
    service = PaymentService.__new__(PaymentService)  # type: ignore[call-arg]
    service.bot = None
    return service


def _wire_fake_payment_crud(
    monkeypatch: pytest.MonkeyPatch,
    payment: FakeLolzteamPayment,
    user: FakeUser,
) -> dict[str, Any]:
    """Подменяет CRUD-слой, оставляя всю бизнес-логику миксина настоящей."""
    created_transactions: list[dict[str, Any]] = []

    async def _get_by_order(_db: Any, order_id: str) -> FakeLolzteamPayment | None:
        return payment if payment.order_id == order_id else None

    async def _get_by_invoice(_db: Any, inv_id: str) -> FakeLolzteamPayment | None:
        return payment if payment.lzt_invoice_id == inv_id else None

    async def _get_by_id(_db: Any, payment_id: int) -> FakeLolzteamPayment | None:
        return payment if payment.id == payment_id else None

    async def _update_status(
        db: Any,
        payment: FakeLolzteamPayment,
        *,
        status: str,
        is_paid: bool | None = None,
        lzt_invoice_id: str | None = None,
        payer_user_id: str | None = None,
        callback_payload: dict | None = None,
        transaction_id: int | None = None,
    ) -> FakeLolzteamPayment:
        payment.status = status
        if is_paid is not None:
            payment.is_paid = is_paid
        if lzt_invoice_id is not None:
            payment.lzt_invoice_id = lzt_invoice_id
        if payer_user_id is not None:
            payment.payer_user_id = payer_user_id
        if callback_payload is not None:
            payment.callback_payload = callback_payload
        if transaction_id is not None:
            payment.transaction_id = transaction_id
        return payment

    async def _link_tx(_db: Any, *, payment: FakeLolzteamPayment, transaction_id: int) -> FakeLolzteamPayment:
        payment.transaction_id = transaction_id
        return payment

    async def _create_tx(_db: Any, **kwargs: Any) -> SimpleNamespace:
        tx = SimpleNamespace(id=len(created_transactions) + 100, **kwargs)
        created_transactions.append(kwargs)
        return tx

    monkeypatch.setattr(lolzteam_crud_module, 'get_lolzteam_payment_by_order_id', _get_by_order)
    monkeypatch.setattr(lolzteam_crud_module, 'get_lolzteam_payment_by_invoice_id', _get_by_invoice)
    monkeypatch.setattr(lolzteam_crud_module, 'get_lolzteam_payment_by_id', _get_by_id)
    monkeypatch.setattr(lolzteam_crud_module, 'get_lolzteam_payment_by_id_for_update', _get_by_id)
    monkeypatch.setattr(lolzteam_crud_module, 'update_lolzteam_payment_status', _update_status)
    monkeypatch.setattr(lolzteam_crud_module, 'link_lolzteam_payment_to_transaction', _link_tx)

    monkeypatch.setattr(payment_service_module, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(payment_service_module, 'get_transaction_by_external_id', AsyncMock(return_value=None))
    monkeypatch.setattr(payment_service_module, 'create_transaction', _create_tx)
    monkeypatch.setattr('app.database.crud.user.lock_user_for_update', AsyncMock(return_value=user))
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock(return_value=None))
    monkeypatch.setattr('app.services.referral_service.process_referral_topup', AsyncMock(return_value=None))
    monkeypatch.setattr('app.services.payment.common.try_fulfill_guest_purchase', AsyncMock(return_value=None))
    monkeypatch.setattr('app.services.payment.common.send_cart_notification_after_topup', AsyncMock(return_value=None))

    return {'transactions': created_transactions}


# ---------------------------------------------------------------------------
# Регистрация в общих реестрах бота
# ---------------------------------------------------------------------------


def test_lolzteam_registered_in_all_registries(monkeypatch: pytest.MonkeyPatch) -> None:
    assert 'lolzteam' in {m.value for m in PaymentMethod}
    assert 'lolzteam' in REAL_PAYMENT_METHODS
    assert 'lolzteam' in DEFAULT_METHOD_ORDER
    assert 'lolzteam' in _get_method_defaults()
    assert PaymentMethod.LOLZTEAM in pvs.SUPPORTED_MANUAL_CHECK_METHODS
    assert PaymentMethod.LOLZTEAM in pvs.SUPPORTED_AUTO_CHECK_METHODS
    assert PaymentMethod.LOLZTEAM in pvs.get_enabled_auto_methods()

    methods = [m for m in get_available_payment_methods() if m['id'] == 'lolzteam']
    assert len(methods) == 1
    assert methods[0]['callback'] == 'topup_lolzteam'
    assert is_payment_method_available('lolzteam') is True

    monkeypatch.setattr(settings, 'LOLZTEAM_ENABLED', False, raising=False)
    assert is_payment_method_available('lolzteam') is False
    assert PaymentMethod.LOLZTEAM not in pvs.get_enabled_auto_methods()
    assert not [m for m in get_available_payment_methods() if m['id'] == 'lolzteam']


# ---------------------------------------------------------------------------
# Создание инвойса (с настраиваемой валютой)
# ---------------------------------------------------------------------------


@pytest.mark.anyio('asyncio')
async def test_create_lolzteam_payment_uses_configured_currency(monkeypatch: pytest.MonkeyPatch) -> None:
    user = FakeUser()
    monkeypatch.setattr(settings, 'LOLZTEAM_CURRENCY', 'USD', raising=False)
    monkeypatch.setattr(payment_service_module, 'get_user_by_id', AsyncMock(return_value=user))

    api_mock = AsyncMock(
        return_value={
            'invoice_id': 77701,
            'merchant_id': 12345,
            'url': 'https://lzt.market/invoice/77701/',
            'status': 'not_paid',
            'is_test': False,
            'expires_at': int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
        }
    )
    monkeypatch.setattr('app.services.payment.lolzteam.lolzteam_service.create_invoice_reconciled', api_mock)

    saved_kwargs: dict[str, Any] = {}

    async def _fake_create_payment(**kwargs: Any) -> SimpleNamespace:
        saved_kwargs.update(kwargs)
        return SimpleNamespace(id=501)

    monkeypatch.setattr(lolzteam_crud_module, 'create_lolzteam_payment', _fake_create_payment)

    service = _make_service()
    result = await service.create_lolzteam_payment(
        db=DummySession(),  # type: ignore[arg-type]
        user_id=user.id,
        amount_kopeks=15000,
        description='Пополнение баланса',
    )

    assert result is not None
    assert result['currency'] == 'USD'
    assert result['payment_url'] == 'https://lzt.market/invoice/77701/'
    assert result['invoice_id'] == '77701'
    assert result['local_payment_id'] == 501

    api_mock.assert_awaited_once()
    assert api_mock.await_args.kwargs['currency'] == 'usd'
    assert api_mock.await_args.kwargs['amount_kopeks'] == 15000
    assert api_mock.await_args.kwargs['url_callback'] == 'https://bot.example/lolzteam-webhook'
    assert saved_kwargs['currency'] == 'USD'
    assert saved_kwargs['lzt_invoice_id'] == '77701'


# ---------------------------------------------------------------------------
# Вебхук: зачисление, идемпотентность, тестовый режим, сверка суммы/валюты
# ---------------------------------------------------------------------------


@pytest.mark.anyio('asyncio')
async def test_webhook_paid_credits_balance_once_and_ignores_duplicate(monkeypatch: pytest.MonkeyPatch) -> None:
    user = FakeUser()
    payment = FakeLolzteamPayment(order_id='lzt1_order_ok', lzt_invoice_id='88001', amount_kopeks=25000)
    state = _wire_fake_payment_crud(monkeypatch, payment, user)

    payload: dict[str, Any] = {
        'invoice_id': 88001,
        'merchant_id': 12345,
        'payment_id': 'lzt1_order_ok',
        'amount': 250,
        'currency': 'rub',
        'status': 'paid',
        'is_test': False,
        'payer_user_id': 424242,
    }

    service = _make_service()
    db = DummySession()
    assert await service.process_lolzteam_webhook(db, payload) is True  # type: ignore[arg-type]

    assert user.balance_kopeks == 25000
    assert payment.is_paid is True
    assert payment.status == 'success'
    assert payment.payer_user_id == '424242'
    assert payment.transaction_id == 100
    assert len(state['transactions']) == 1
    assert state['transactions'][0]['payment_method'] == PaymentMethod.LOLZTEAM

    # Повторный вебхук не должен начислить баланс второй раз
    assert await service.process_lolzteam_webhook(db, payload) is True  # type: ignore[arg-type]
    assert user.balance_kopeks == 25000
    assert len(state['transactions']) == 1


@pytest.mark.anyio('asyncio')
async def test_webhook_rejects_amount_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    user = FakeUser()
    payment = FakeLolzteamPayment(order_id='lzt1_mismatch', lzt_invoice_id='88002', amount_kopeks=25000)
    _wire_fake_payment_crud(monkeypatch, payment, user)

    service = _make_service()
    ok = await service.process_lolzteam_webhook(
        DummySession(),  # type: ignore[arg-type]
        {
            'invoice_id': 88002,
            'merchant_id': 12345,
            'payment_id': 'lzt1_mismatch',
            'amount': 100,
            'currency': 'rub',
            'status': 'paid',
            'is_test': False,
        },
    )

    assert ok is False
    assert user.balance_kopeks == 0
    assert payment.is_paid is False
    assert payment.status == 'amount_mismatch'


@pytest.mark.anyio('asyncio')
async def test_webhook_blocks_test_payment_credit(monkeypatch: pytest.MonkeyPatch) -> None:
    user = FakeUser()
    payment = FakeLolzteamPayment(order_id='lzt1_sandbox', lzt_invoice_id='88003', amount_kopeks=25000)
    _wire_fake_payment_crud(monkeypatch, payment, user)

    service = _make_service()
    ok = await service.process_lolzteam_webhook(
        DummySession(),  # type: ignore[arg-type]
        {
            'invoice_id': 88003,
            'merchant_id': 12345,
            'payment_id': 'lzt1_sandbox',
            'amount': 250,
            'currency': 'rub',
            'status': 'paid',
            'is_test': True,
        },
    )

    assert ok is True
    assert user.balance_kopeks == 0
    assert payment.is_test is True
    assert payment.is_paid is False


@pytest.mark.anyio('asyncio')
async def test_webhook_rejects_currency_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    user = FakeUser()
    payment = FakeLolzteamPayment(
        order_id='lzt1_curr',
        lzt_invoice_id='88004',
        amount_kopeks=25000,
        currency='USD',
    )
    _wire_fake_payment_crud(monkeypatch, payment, user)

    service = _make_service()
    ok = await service.process_lolzteam_webhook(
        DummySession(),  # type: ignore[arg-type]
        {
            'invoice_id': 88004,
            'merchant_id': 12345,
            'payment_id': 'lzt1_curr',
            'amount': 250,
            'currency': 'rub',
            'status': 'paid',
            'is_test': False,
        },
    )

    assert ok is False
    assert user.balance_kopeks == 0
    assert payment.status == 'amount_mismatch'


# ---------------------------------------------------------------------------
# Ручная и фоновая проверка через GET /invoice
# ---------------------------------------------------------------------------


@pytest.mark.anyio('asyncio')
async def test_manual_check_confirms_paid_invoice(monkeypatch: pytest.MonkeyPatch) -> None:
    user = FakeUser()
    payment = FakeLolzteamPayment(order_id='lzt1_manual', lzt_invoice_id='88005', amount_kopeks=30000)
    state = _wire_fake_payment_crud(monkeypatch, payment, user)

    monkeypatch.setattr(
        'app.services.payment.lolzteam.lolzteam_service.get_invoice',
        AsyncMock(
            return_value={
                'invoice_id': 88005,
                'merchant_id': 12345,
                'payment_id': 'lzt1_manual',
                'amount': 300,
                'currency': 'rub',
                'status': 'paid',
                'is_test': False,
                'payer_user_id': 999,
            }
        ),
    )

    service = _make_service()
    status_info = await service.get_lolzteam_payment_status(DummySession(), payment.id)  # type: ignore[arg-type]

    assert status_info is not None
    assert status_info['is_paid'] is True
    assert status_info['status'] == 'success'
    assert user.balance_kopeks == 30000
    assert len(state['transactions']) == 1
    assert state['transactions'][0]['payment_method'] == PaymentMethod.LOLZTEAM
    assert state['transactions'][0]['amount_kopeks'] == 30000


@pytest.mark.anyio('asyncio')
async def test_manual_check_marks_expired_invoice(monkeypatch: pytest.MonkeyPatch) -> None:
    user = FakeUser()
    payment = FakeLolzteamPayment(
        order_id='lzt1_expired',
        lzt_invoice_id='88006',
        amount_kopeks=10000,
        expires_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    _wire_fake_payment_crud(monkeypatch, payment, user)

    monkeypatch.setattr(
        'app.services.payment.lolzteam.lolzteam_service.get_invoice',
        AsyncMock(
            return_value={
                'invoice_id': 88006,
                'merchant_id': 12345,
                'payment_id': 'lzt1_expired',
                'amount': 100,
                'currency': 'rub',
                'status': 'not_paid',
                'is_test': False,
            }
        ),
    )

    service = _make_service()
    status_info = await service.check_lolzteam_payment_status(DummySession(), payment.order_id)  # type: ignore[arg-type]

    assert status_info is not None
    assert status_info['is_paid'] is False
    assert status_info['status'] == 'expired'
    assert payment.status == 'expired'
    assert user.balance_kopeks == 0
