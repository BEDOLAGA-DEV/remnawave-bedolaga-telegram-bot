"""Тесты для сценариев Platega в PaymentService."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import settings
from app.services.payment_service import PaymentService


@pytest.fixture
def anyio_backend() -> str:
    return 'asyncio'


class DummySession:
    async def commit(self) -> None:  # pragma: no cover - no custom logic required
        return None

    async def refresh(self, *_: Any) -> None:  # pragma: no cover - no custom logic required
        return None


class DummyLocalPayment:
    def __init__(self, payment_id: int = 101) -> None:
        self.id = payment_id
        self.created_at = datetime.now(UTC)


class StubPlategaService:
    def __init__(
        self,
        *,
        configured: bool = True,
        response: dict[str, Any] | None = None,
        transaction_payload: dict[str, Any] | None = None,
    ) -> None:
        self.is_configured = configured
        self.response = response or {
            'transactionId': 'trx-001',
            'redirect': 'https://platega.example/pay',
            'status': 'PENDING',
            'expiresIn': 900,
        }
        self.transaction_payload = transaction_payload
        self.calls: list[dict[str, Any]] = []
        self.raise_error: Exception | None = None

    async def create_payment(self, **kwargs: Any) -> dict[str, Any] | None:
        self.calls.append(kwargs)
        if self.raise_error:
            raise self.raise_error
        return self.response

    async def get_transaction(self, transaction_id: str) -> dict[str, Any] | None:
        self.calls.append({'transaction_lookup': transaction_id})
        return self.transaction_payload


def _make_service(stub: StubPlategaService | None) -> PaymentService:
    service = PaymentService.__new__(PaymentService)  # type: ignore[call-arg]
    service.bot = None
    service.platega_service = stub
    service.yookassa_service = None
    service.cryptobot_service = None
    service.heleket_service = None
    service.mulenpay_service = None
    service.pal24_service = None
    service.stars_service = None
    service.wata_service = None
    return service


@pytest.mark.anyio('asyncio')
async def test_create_platega_payment_success(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubPlategaService()
    service = _make_service(stub)
    db = DummySession()

    captured_args: dict[str, Any] = {}

    async def fake_create_platega_payment(*args: Any, **kwargs: Any) -> DummyLocalPayment:
        if args:
            captured_args['db_arg'] = args[0]
        captured_args.update(kwargs)
        return DummyLocalPayment(payment_id=777)

    monkeypatch.setattr(
        'app.services.payment_service.create_platega_payment',
        fake_create_platega_payment,
        raising=False,
    )
    monkeypatch.setattr(settings, 'PLATEGA_MIN_AMOUNT_KOPEKS', 10_000, raising=False)
    monkeypatch.setattr(settings, 'PLATEGA_MAX_AMOUNT_KOPEKS', 500_000, raising=False)
    monkeypatch.setattr(settings, 'PLATEGA_CURRENCY', 'RUB', raising=False)
    monkeypatch.setattr(settings, 'PLATEGA_RETURN_URL', 'https://return', raising=False)
    monkeypatch.setattr(settings, 'PLATEGA_FAILED_URL', 'https://failed', raising=False)

    with capture_logs() as events:
        result = await service.create_platega_payment(
            db=db,
            user_id=42,
            amount_kopeks=50_000,
            description='Пополнение счёта',
            language='ru',
            payment_method_code=11,
        )

    created = next(event for event in events if event.get('transaction_id') == 'trx-001')
    assert 'пользователя 42' in created['event']
    assert 'метод 11' in created['event']
    assert '500.00 RUB' in created['event']
    assert created['user_id'] == 42
    assert created['payment_method_code'] == 11
    assert created['amount_value'] == 500.0

    assert result is not None
    assert result['local_payment_id'] == 777
    assert result['transaction_id'] == 'trx-001'
    assert result['redirect_url'] == 'https://platega.example/pay'
    assert result['status'] == 'PENDING'
    assert 'correlation_id' in result and len(result['correlation_id']) == 32
    assert captured_args['user_id'] == 42
    assert captured_args['amount_kopeks'] == 50_000
    assert captured_args['payment_method_code'] == 11
    assert captured_args['metadata']['selected_method'] == 11
    assert stub.calls and stub.calls[0]['payment_method'] == 11
    assert stub.calls[0]['amount'] == pytest.approx(500.0)
    assert stub.calls[0]['currency'] == 'RUB'
    assert captured_args['metadata']['language'] == 'ru'


@pytest.mark.anyio('asyncio')
async def test_create_platega_payment_respects_limits_and_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubPlategaService()
    service = _make_service(stub)
    db = DummySession()

    monkeypatch.setattr(settings, 'PLATEGA_MIN_AMOUNT_KOPEKS', 20_000, raising=False)
    monkeypatch.setattr(settings, 'PLATEGA_MAX_AMOUNT_KOPEKS', 40_000, raising=False)

    too_low = await service.create_platega_payment(
        db=db,
        user_id=1,
        amount_kopeks=10_000,
        description='Пополнение',
        language='ru',
        payment_method_code=2,
    )
    assert too_low is None

    too_high = await service.create_platega_payment(
        db=db,
        user_id=1,
        amount_kopeks=100_000,
        description='Пополнение',
        language='ru',
        payment_method_code=2,
    )
    assert too_high is None

    not_configured_service = _make_service(StubPlategaService(configured=False))
    result = await not_configured_service.create_platega_payment(
        db=db,
        user_id=1,
        amount_kopeks=30_000,
        description='Пополнение',
        language='ru',
        payment_method_code=2,
    )
    assert result is None


@pytest.mark.anyio('asyncio')
async def test_create_platega_payment_handles_service_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubPlategaService()
    stub.raise_error = RuntimeError('network down')
    service = _make_service(stub)
    db = DummySession()

    async def fake_create_platega_payment(*_: Any, **__: Any) -> DummyLocalPayment:
        pytest.fail('local payment must not be created when Platega call fails')

    monkeypatch.setattr(
        'app.services.payment_service.create_platega_payment',
        fake_create_platega_payment,
        raising=False,
    )
    monkeypatch.setattr(settings, 'PLATEGA_MIN_AMOUNT_KOPEKS', 1_000, raising=False)
    monkeypatch.setattr(settings, 'PLATEGA_MAX_AMOUNT_KOPEKS', 1_000_000, raising=False)

    result = await service.create_platega_payment(
        db=db,
        user_id=5,
        amount_kopeks=25_000,
        description='Пополнение',
        language='ru',
        payment_method_code=13,
    )
    assert result is None
    assert stub.calls and 'payment_method' in stub.calls[0]


def test_get_platega_active_methods_parses_and_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings,
        'PLATEGA_ACTIVE_METHODS',
        ' 2, 11 ;12,13,13,invalid ',
        raising=False,
    )

    methods = settings.get_platega_active_methods()

    assert methods == [2, 11, 12, 13]


def test_get_platega_active_methods_returns_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'PLATEGA_ACTIVE_METHODS', '', raising=False)

    methods = settings.get_platega_active_methods()

    assert methods == [2]


def test_platega_method_display_helpers() -> None:
    assert settings.get_platega_method_display_name(11) == 'Карты (RUB)'
    assert settings.get_platega_method_display_title(11) == '💳 Карты (RUB)'
    assert settings.get_platega_method_display_name(999) == 'Метод 999'
    assert settings.get_platega_method_display_title(999) == 'Platega 999'


@pytest.mark.anyio('asyncio')
async def test_late_failed_webhook_preserves_is_paid_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Поздний CANCELED-коллбек поверх уже зачисленного платежа не сбрасывает is_paid,
    а повторный CONFIRMED не начисляет баланс второй раз."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    service = _make_service(StubPlategaService())
    db = DummySession()
    payment = SimpleNamespace(
        id=55,
        correlation_id='corr-55',
        platega_transaction_id='tx-55',
        status='CONFIRMED',
        is_paid=True,
        transaction_id=900,
        callback_payload=None,
        updated_at=datetime.now(UTC),
    )

    monkeypatch.setattr(
        'app.database.crud.platega.get_platega_payment_by_transaction_id',
        AsyncMock(return_value=payment),
    )
    monkeypatch.setattr(
        'app.database.crud.platega.get_platega_payment_by_id_for_update',
        AsyncMock(return_value=payment),
    )
    saved_updates: list[dict[str, Any]] = []

    async def fake_update(db_arg: Any, *, payment: Any, **kwargs: Any) -> Any:
        saved_updates.append(kwargs)
        for k, v in kwargs.items():
            setattr(payment, k, v)
        return payment

    monkeypatch.setattr('app.services.payment_service.update_platega_payment', fake_update, raising=False)
    finalize_mock = AsyncMock()
    monkeypatch.setattr(service, '_finalize_platega_payment', finalize_mock)

    ok = await service.process_platega_webhook(db, {'id': 'tx-55', 'status': 'CANCELED'})
    assert ok is True
    assert saved_updates and saved_updates[-1]['is_paid'] is True
    assert payment.is_paid is True

    # Даже если is_paid по какой-то причине был сброшен, наличие transaction_id блокирует повторное зачисление.
    payment.is_paid = False
    ok_dup = await service.process_platega_webhook(db, {'id': 'tx-55', 'status': 'CONFIRMED'})
    assert ok_dup is True
    finalize_mock.assert_not_awaited()
    assert payment.is_paid is True


def _paid_platega_payment(status: str) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        id=77,
        user_id=7,
        amount_kopeks=50000,
        correlation_id='corr-77',
        platega_transaction_id='tx-77',
        status=status,
        is_paid=True,
        transaction_id=901,
        callback_payload=None,
        updated_at=datetime.now(UTC),
    )


def _patch_platega_webhook_lookups(monkeypatch: pytest.MonkeyPatch, payment: Any) -> list[dict[str, Any]]:
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        'app.database.crud.platega.get_platega_payment_by_transaction_id',
        AsyncMock(return_value=payment),
    )
    monkeypatch.setattr(
        'app.database.crud.platega.get_platega_payment_by_id_for_update',
        AsyncMock(return_value=payment),
    )
    saved_updates: list[dict[str, Any]] = []

    async def fake_update(db_arg: Any, *, payment: Any, **kwargs: Any) -> Any:
        saved_updates.append(kwargs)
        for key, value in kwargs.items():
            if value is not None:
                setattr(payment, key, value)
        return payment

    monkeypatch.setattr('app.services.payment_service.update_platega_payment', fake_update, raising=False)
    return saved_updates


@pytest.mark.anyio('asyncio')
@pytest.mark.parametrize('dispute_status', ['DISPUTED', 'CHARGEBACKED', 'PARTIALLY_REFUNDED'])
async def test_repeated_confirmed_keeps_post_payment_status(
    monkeypatch: pytest.MonkeyPatch, dispute_status: str
) -> None:
    """Ретрай CONFIRMED по уже зачисленному платежу не стирает спор/возврат."""
    from unittest.mock import AsyncMock

    service = _make_service(StubPlategaService())
    payment = _paid_platega_payment(dispute_status)
    _patch_platega_webhook_lookups(monkeypatch, payment)
    finalize_mock = AsyncMock()
    monkeypatch.setattr(service, '_finalize_platega_payment', finalize_mock)

    ok = await service.process_platega_webhook(DummySession(), {'id': 'tx-77', 'status': 'CONFIRMED'})

    assert ok is True
    assert payment.status == dispute_status
    assert payment.is_paid is True
    finalize_mock.assert_not_awaited()


@pytest.mark.anyio('asyncio')
async def test_confirmed_restoring_is_paid_by_transaction_updates_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """Если is_paid был сброшен, а зачисление есть (transaction_id), CONFIRMED
    восстанавливает и флаг, и статус — без повторного зачисления."""
    from unittest.mock import AsyncMock

    service = _make_service(StubPlategaService())
    payment = _paid_platega_payment('CANCELED')
    payment.is_paid = False
    _patch_platega_webhook_lookups(monkeypatch, payment)
    finalize_mock = AsyncMock()
    monkeypatch.setattr(service, '_finalize_platega_payment', finalize_mock)

    ok = await service.process_platega_webhook(DummySession(), {'id': 'tx-77', 'status': 'CONFIRMED'})

    assert ok is True
    assert payment.is_paid is True
    assert payment.status == 'CONFIRMED'
    finalize_mock.assert_not_awaited()


@pytest.mark.anyio('asyncio')
async def test_dispute_on_paid_payment_keeps_is_paid_and_alerts_admins_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """DISPUTED (спор открыт, не решён) по зачисленному платежу: is_paid остаётся True, админы получают
    тревогу (логгер вне app.payments) один раз — ретрай того же статуса молчит. Проигранный
    чарджбэк (CHARGEBACKED) сторнирует награды — tests/database/test_provider_chargebacks_postgres.py."""
    from unittest.mock import MagicMock

    from app.services.payment import platega as platega_module

    alert = MagicMock()
    monkeypatch.setattr(platega_module, 'alert_logger', alert)
    service = _make_service(StubPlategaService())
    payment = _paid_platega_payment('CONFIRMED')
    saved_updates = _patch_platega_webhook_lookups(monkeypatch, payment)

    ok = await service.process_platega_webhook(DummySession(), {'id': 'tx-77', 'status': 'DISPUTED'})

    assert ok is True
    assert payment.status == 'DISPUTED'
    assert payment.is_paid is True
    assert saved_updates[-1].get('is_paid') in (None, True)
    assert alert.error.call_count == 1
    kwargs = alert.error.call_args.kwargs
    assert kwargs['payment_id'] == 77
    assert kwargs['user_id'] == 7
    assert kwargs['amount_kopeks'] == 50000
    assert kwargs['new_status'] == 'DISPUTED'

    await service.process_platega_webhook(DummySession(), {'id': 'tx-77', 'status': 'DISPUTED'})
    assert alert.error.call_count == 1
    assert payment.is_paid is True


@pytest.mark.anyio('asyncio')
async def test_status_check_dispute_alerts_admins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ручная проверка статуса, увидевшая DISPUTED у провайдера, тоже поднимает тревогу
    и не сбрасывает is_paid."""
    from unittest.mock import AsyncMock, MagicMock

    from app.services.payment import platega as platega_module

    alert = MagicMock()
    monkeypatch.setattr(platega_module, 'alert_logger', alert)
    payment = _paid_platega_payment('CONFIRMED')
    payment.metadata_json = {}
    monkeypatch.setattr('app.database.crud.platega.get_platega_payment_by_id', AsyncMock(return_value=payment))
    service = _make_service(StubPlategaService(transaction_payload={'id': 'tx-77', 'status': 'DISPUTED'}))

    result = await service.get_platega_payment_status(DummySession(), 77)

    assert result is not None
    assert result['status'] == 'DISPUTED'
    assert result['is_paid'] is True
    assert alert.error.call_count == 1
