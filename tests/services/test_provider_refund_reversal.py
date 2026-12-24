"""Возврат у провайдера списывает зачисленное пополнение и тревожит админов.

Раньше refund.succeeded ЮKassa, Refund CloudPayments и refund_paid Heleket
игнорировались: деньги возвращались плательщику, а баланс в боте оставался.
Теперь возврат пишется транзакцией REFUND с отрицательной суммой, списывает не
больше остатка (недостача — в тревоге) и идемпотентен по id возврата.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from app.database.models import (
    CloudPaymentsPayment,
    HeleketPayment,
    PaymentMethod,
    PromoGroup,
    RaffleAnnulRequest,
    ReferralEarning,
    Subscription,
    Tariff,
    Transaction,
    TransactionType,
    User,
    UserPromoGroup,
    WithdrawalRequest,
    YooKassaPayment,
    tariff_promo_groups,
)
from app.services.payment.cloudpayments import CloudPaymentsPaymentMixin
from app.services.payment.heleket import HeleketPaymentMixin
from app.services.payment.yookassa import YooKassaPaymentMixin
from tests.fixtures.sqlite_memory import memory_session


TABLES = (
    User.__table__,
    Transaction.__table__,
    CloudPaymentsPayment.__table__,
    YooKassaPayment.__table__,
    HeleketPayment.__table__,
    Subscription.__table__,
    Tariff.__table__,
    PromoGroup.__table__,
    UserPromoGroup.__table__,
    tariff_promo_groups,
    ReferralEarning.__table__,
    WithdrawalRequest.__table__,
    RaffleAnnulRequest.__table__,
)


class _Service(CloudPaymentsPaymentMixin, YooKassaPaymentMixin, HeleketPaymentMixin):
    bot = None
    yookassa_service = None


@pytest.fixture
def alert(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    mock = MagicMock()
    monkeypatch.setattr('app.services.payment.provider_refunds.alert_logger', mock)
    return mock


async def _seed_credited(db, *, method: PaymentMethod, external_id: str, balance: int = 100_000) -> tuple[int, int]:
    """Пользователь с зачисленным пополнением на 100 000 коп.; баланс — сколько осталось."""
    user = User(telegram_id=555000111, username='payer', balance_kopeks=balance, language='ru')
    db.add(user)
    await db.flush()
    deposit = Transaction(
        user_id=user.id,
        type=TransactionType.DEPOSIT.value,
        amount_kopeks=100_000,
        description='deposit',
        payment_method=method.value,
        external_id=external_id,
        is_completed=True,
    )
    db.add(deposit)
    await db.flush()
    return user.id, deposit.id


async def _balance_and_refunds(db, uid: int) -> tuple[int, list[int]]:
    await db.rollback()
    balance = (await db.execute(select(User.balance_kopeks).where(User.id == uid))).scalar_one()
    refunds = (
        (await db.execute(select(Transaction.amount_kopeks).where(Transaction.type == TransactionType.REFUND.value)))
        .scalars()
        .all()
    )
    return balance, list(refunds)


async def test_cloudpayments_refund_debits_once_and_alerts(monkeypatch, alert):
    async with memory_session(monkeypatch, TABLES) as db:
        uid, deposit_id = await _seed_credited(db, method=PaymentMethod.CLOUDPAYMENTS, external_id='9001')
        db.add(
            CloudPaymentsPayment(
                user_id=uid,
                invoice_id='cp_1_1',
                transaction_id_cp=9001,
                amount_kopeks=100_000,
                status='completed',
                is_paid=True,
                transaction_id=deposit_id,
            )
        )
        await db.commit()
        refund = {'transaction_id': 777, 'payment_transaction_id': '9001', 'amount': 1000.0, 'invoice_id': 'cp_1_1'}

        assert await _Service().process_cloudpayments_refund_webhook(db, dict(refund)) is True
        assert await _balance_and_refunds(db, uid) == (0, [-100_000])

        assert await _Service().process_cloudpayments_refund_webhook(db, dict(refund)) is True
        assert await _balance_and_refunds(db, uid) == (0, [-100_000])
        assert alert.error.call_count == 1
        assert alert.error.call_args.kwargs['shortfall_kopeks'] == 0


async def test_yookassa_refund_is_confirmed_by_api_and_spent_balance_is_a_shortfall(monkeypatch, alert):
    async with memory_session(monkeypatch, TABLES) as db:
        uid, deposit_id = await _seed_credited(
            db, method=PaymentMethod.YOOKASSA, external_id='yk-pay-1', balance=30_000
        )
        db.add(
            YooKassaPayment(
                user_id=uid,
                yookassa_payment_id='yk-pay-1',
                amount_kopeks=100_000,
                currency='RUB',
                status='succeeded',
                is_paid=True,
                transaction_id=deposit_id,
            )
        )
        await db.commit()
        service = _Service()
        event = {'event': 'refund.succeeded', 'object': {'id': 'rf-1', 'amount': {'value': '1.00'}}}

        # API не подтвердил — тело уведомления не используется, ЮKassa повторит.
        service.yookassa_service = SimpleNamespace(get_refund_info=AsyncMock(return_value=None))
        assert await service.process_yookassa_refund_webhook(db, event) is False
        assert await _balance_and_refunds(db, uid) == (30_000, [])

        service.yookassa_service = SimpleNamespace(
            get_refund_info=AsyncMock(
                return_value={
                    'id': 'rf-1',
                    'payment_id': 'yk-pay-1',
                    'status': 'succeeded',
                    'amount_value': '1000.00',
                    'amount_currency': 'RUB',
                }
            )
        )
        assert await service.process_yookassa_refund_webhook(db, event) is True
        assert await service.process_yookassa_refund_webhook(db, event) is True

        assert await _balance_and_refunds(db, uid) == (0, [-30_000])
        assert alert.error.call_count == 1
        assert alert.error.call_args.kwargs['shortfall_kopeks'] == 70_000


async def test_heleket_refund_paid_debits_once(monkeypatch, alert):
    async with memory_session(monkeypatch, TABLES) as db:
        uid, deposit_id = await _seed_credited(db, method=PaymentMethod.HELEKET, external_id='hel-uuid-1')
        db.add(
            HeleketPayment(
                user_id=uid,
                uuid='hel-uuid-1',
                order_id='hel_1',
                amount='1000.00',
                currency='RUB',
                status='paid',
                transaction_id=deposit_id,
            )
        )
        await db.commit()
        payload = {'uuid': 'hel-uuid-1', 'order_id': 'hel_1', 'status': 'refund_paid'}

        assert await _Service().process_heleket_webhook(db, dict(payload)) is True
        assert await _Service().process_heleket_webhook(db, dict(payload)) is True

        assert await _balance_and_refunds(db, uid) == (0, [-100_000])
        assert alert.error.call_count == 1


def _route(router, path: str):
    for route in router.routes:
        if getattr(route, 'path', '') == path and 'POST' in getattr(route, 'methods', set()):
            return route.endpoint
    raise AssertionError(f'POST {path} не смонтирован')


def _request(path: str, body: bytes, headers: dict[str, str]):
    from starlette.requests import Request

    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'method': 'POST',
        'path': path,
        'headers': [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in headers.items()],
        'client': ('185.71.76.1', 40000),
    }

    async def receive() -> dict:
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(scope, receive)


async def test_routes_dispatch_refund_notifications(monkeypatch):
    import base64
    import hashlib
    import hmac
    import json
    from urllib.parse import urlencode

    from app.config import settings
    from app.webserver import payments as payments_module

    monkeypatch.setattr(settings, 'YOOKASSA_SHOP_ID', 'shop', raising=False)
    monkeypatch.setattr(settings, 'YOOKASSA_SECRET_KEY', 'key', raising=False)
    monkeypatch.setattr(settings, 'YOOKASSA_WEBHOOK_PATH', '/yookassa', raising=False)
    monkeypatch.setattr(settings, 'YOOKASSA_SKIP_IP_CHECK', True, raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_PUBLIC_ID', 'pk', raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_API_SECRET', 'cp-secret', raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_WEBHOOK_PATH', '/cp', raising=False)
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(payments_module, '_process_payment_service_callback', dispatch)
    router = payments_module.create_payment_router(None, SimpleNamespace())

    yk_body = json.dumps({'event': 'refund.succeeded', 'object': {'id': 'rf-1'}}).encode()
    response = await _route(router, '/yookassa')(_request('/yookassa', yk_body, {}))
    assert response.status_code == 200
    assert dispatch.await_args.args[2] == 'process_yookassa_refund_webhook'

    cp_body = urlencode({'TransactionId': '777', 'PaymentTransactionId': '9001', 'Amount': '10.00'}).encode()
    sig = base64.b64encode(hmac.new(b'cp-secret', cp_body, hashlib.sha256).digest()).decode()
    headers = {'Content-HMAC': sig, 'content-type': 'application/x-www-form-urlencoded'}
    for path in ('/cp/refund', '/cp'):
        dispatch.reset_mock()
        response = await _route(router, path)(_request(path, cp_body, headers))
        assert json.loads(response.body)['code'] == 0
        assert dispatch.await_args.args[2] == 'process_cloudpayments_refund_webhook'
