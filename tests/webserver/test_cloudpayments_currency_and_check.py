"""CloudPayments: оплата нашего счёта принимается только в валюте магазина и от его владельца.

Сумма сверялась числом, валюта — никак: подписанные Check и Pay с Currency=UZS
и Amount=1000.00 по счёту на 1000 RUB проходили, и на баланс падали 100 000
копеек. Check отвечал «можно» на что угодно. Теперь Check сверяет счёт,
владельца, сумму и валюту, а Pay не зачисляет при несовпадении валюты или
AccountId. Обычная оплата по-прежнему зачисляется ровно один раз.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from app.config import settings
from app.database.models import (
    CloudPaymentsPayment,
    PromoGroup,
    Subscription,
    Tariff,
    Transaction,
    User,
    UserPromoGroup,
    tariff_promo_groups,
)
from app.services.payment.cloudpayments import CloudPaymentsPaymentMixin
from app.webserver import payments as payments_module
from app.webserver.payments import create_payment_router
from tests.fixtures.sqlite_memory import memory_session


SECRET = 'cp-test-secret'
BASE = '/cloudpayments-webhook'
INVOICE = 'cp_1_1766050000'
TABLES = (
    User.__table__,
    Transaction.__table__,
    CloudPaymentsPayment.__table__,
    Subscription.__table__,
    Tariff.__table__,
    PromoGroup.__table__,
    UserPromoGroup.__table__,
    tariff_promo_groups,
)


class _Service(CloudPaymentsPaymentMixin):
    bot = None


@pytest.fixture(autouse=True)
def cloudpayments_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_PUBLIC_ID', 'pk_test', raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_API_SECRET', SECRET, raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_WEBHOOK_PATH', BASE, raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_CURRENCY', 'RUB', raising=False)
    monkeypatch.setattr(settings, 'CLOUDPAYMENTS_TEST_MODE', False, raising=False)
    # Побочные эффекты после commit к проверке не относятся.
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr('app.services.referral_service.process_referral_topup', AsyncMock())
    monkeypatch.setattr('app.services.payment.common.send_cart_notification_after_topup', AsyncMock())
    monkeypatch.setattr(_Service, '_send_cloudpayments_success_notification', AsyncMock())


async def _seed(db) -> int:
    user = User(telegram_id=555000111, username='payer', balance_kopeks=0, language='ru')
    db.add(user)
    await db.flush()
    db.add(
        CloudPaymentsPayment(
            user_id=user.id,
            invoice_id=INVOICE,
            amount_kopeks=100_000,
            currency='RUB',
            status='pending',
            is_paid=False,
        )
    )
    await db.commit()
    return user.id


def _app(monkeypatch: pytest.MonkeyPatch, db) -> FastAPI:
    async def fake_get_db():
        yield db

    monkeypatch.setattr(payments_module, 'get_db', fake_get_db)
    app = FastAPI()
    app.include_router(create_payment_router(None, _Service()))
    return app


def _form(uid: int, **overrides: str) -> bytes:
    form = {
        'TransactionId': '9001',
        'Amount': '1000.00',
        'Currency': 'RUB',
        'InvoiceId': INVOICE,
        'AccountId': str(uid),
        'Status': 'Completed',
        'TestMode': '0',
    }
    form.update(overrides)
    return urlencode(form).encode()


async def _post(app: FastAPI, suffix: str, body: bytes) -> int:
    signature = base64.b64encode(hmac.new(SECRET.encode(), body, hashlib.sha256).digest()).decode()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as client:
        response = await client.post(
            BASE + suffix,
            content=body,
            headers={'Content-HMAC': signature, 'Content-Type': 'application/x-www-form-urlencoded'},
        )
    return json.loads(response.text)['code']


async def _state(db, uid: int) -> tuple[int, int]:
    await db.rollback()
    balance = (await db.execute(select(User.balance_kopeks).where(User.id == uid))).scalar_one()
    count = (await db.execute(select(func.count()).select_from(Transaction))).scalar_one()
    return balance, count


async def test_foreign_currency_is_refused_at_check_and_not_credited_at_pay(monkeypatch):
    """Порт repro_cloudpayments_currency.py: UZS по рублёвому счёту."""
    async with memory_session(monkeypatch, TABLES) as db:
        uid = await _seed(db)
        app = _app(monkeypatch, db)
        body = _form(uid, Currency='UZS')

        assert await _post(app, '/check', body) == 12
        assert await _post(app, '/pay', body) == 0  # уведомление принято, но не зачислено
        assert await _state(db, uid) == (0, 0)


async def test_pay_from_another_account_is_not_credited(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        uid = await _seed(db)
        app = _app(monkeypatch, db)
        body = _form(uid, AccountId=str(uid + 1))

        assert await _post(app, '/check', body) == 11
        await _post(app, '/pay', body)
        assert await _state(db, uid) == (0, 0)


async def test_check_refuses_unknown_invoice_and_wrong_amount(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        uid = await _seed(db)
        app = _app(monkeypatch, db)

        assert await _post(app, '/check', _form(uid, InvoiceId='cp_1_0')) == 10
        assert await _post(app, '/check', _form(uid, Amount='10.00')) == 12
        assert await _post(app, '/check', _form(uid, Currency='')) == 12
        # Универсальный endpoint с Check-уведомлением сверяет так же.
        assert await _post(app, '', _form(uid, Currency='KZT')) == 12


async def test_rub_payment_by_owner_is_checked_and_credited_once(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        uid = await _seed(db)
        app = _app(monkeypatch, db)
        body = _form(uid)

        assert await _post(app, '/check', body) == 0
        assert await _post(app, '/pay', body) == 0
        assert await _state(db, uid) == (100_000, 1)

        # Повтор Pay ничего не добавляет, а Check по оплаченному счёту отклоняется.
        assert await _post(app, '/pay', body) == 0
        assert await _state(db, uid) == (100_000, 1)
        assert await _post(app, '/check', body) == 13
