import hashlib
import hmac
import json
import time
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI

from app.config import settings
from app.database.models import PayredPayment, Transaction, User
from app.services import payred_service
from app.services.payment.payred import PayredPaymentMixin
from app.services.payred_service import PayredAPIError, PayredValidationError, create_invoice, verify_payred_webhook
from app.webserver import payments
from tests.fixtures.sqlite_memory import memory_session


SECRET = 'whsec_synthetic_payred_test'
EVENT_ID = '158d79e7-9c3e-4d3f-89a7-769f2755cee1'
EVENT = {
    'eventId': EVENT_ID,
    'type': 'invoice.paid',
    'revision': 3,
    'invoiceId': 381,
    'projectId': 14,
    'orderId': 'bedolaga-test-order',
    'environment': 'live',
    'occurredAt': 1770000000,
    'amount': '125.09',
    'currency': 'RUB',
    'network': 'TRC-20',
}


def _signature(body: bytes, timestamp: str) -> str:
    signed = timestamp.encode() + b'.' + body
    return 'v1=' + hmac.new(SECRET.encode(), signed, hashlib.sha256).hexdigest()


def test_verify_payred_webhook_preserves_wire_bytes() -> None:
    body = json.dumps(EVENT, indent=2).encode()
    timestamp = str(int(time.time()))
    signature = _signature(body, timestamp)

    assert verify_payred_webhook(body, timestamp, signature, EVENT_ID, SECRET) == EVENT


@pytest.mark.parametrize('case', ['tampered', 'stale', 'future', 'event_id', 'missing_secret', 'invalid_json'])
def test_verify_payred_webhook_rejects_invalid_delivery(case: str) -> None:
    body = json.dumps(EVENT).encode() if case != 'invalid_json' else b'{'
    offset = -301 if case == 'stale' else 301 if case == 'future' else 0
    timestamp = str(int(time.time()) + offset)
    signature = _signature(body, timestamp)
    event_id = 'a2c8366c-5242-4a38-9fdd-015fc09986b9' if case == 'event_id' else EVENT_ID
    secret = '' if case == 'missing_secret' else SECRET
    if case == 'tampered':
        body += b' '

    with pytest.raises(PayredValidationError):
        verify_payred_webhook(body, timestamp, signature, event_id, secret)


@pytest.mark.asyncio
async def test_create_payred_invoice_sends_exact_rub_amount_and_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'PAYRED_API_KEY', 'pr_live_synthetic')
    monkeypatch.setattr(settings, 'PAYRED_WEBHOOK_URL', 'https://shop.example.test/payred-webhook')
    requests: list[httpx.Request] = []
    response = {'mode': 'live', 'invoice': {'id': 381}, 'checkoutUrl': 'https://go.payred.io/?invoice=sample'}

    def capture(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201, json=response)

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: client(transport=httpx.MockTransport(capture), **kwargs))

    order_id = 'bedolaga-test-order'
    assert await create_invoice(order_id, 12509, 'Balance top-up', 'https://shop.example.test/return') == response
    (request,) = requests
    assert request.method == 'POST'
    assert str(request.url) == 'https://api.payred.io/v1/invoices'
    assert request.headers['Authorization'] == 'Bearer pr_live_synthetic'
    assert request.headers['Idempotency-Key'] == order_id
    assert json.loads(request.content) == {
        'environment': 'live',
        'paymentMode': 'choice',
        'orderId': order_id,
        'amount': '125.09',
        'currency': 'RUB',
        'description': 'Balance top-up',
        'webhookUrl': 'https://shop.example.test/payred-webhook',
        'returnUrl': 'https://shop.example.test/return',
    }


@pytest.mark.asyncio
async def test_payred_client_rejects_sandbox_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'PAYRED_API_KEY', 'pr_test_synthetic')

    def rejected_client(**kwargs: object) -> None:
        pytest.fail('A test key must never be used to initiate a live payment')

    monkeypatch.setattr(httpx, 'AsyncClient', rejected_client)
    with pytest.raises(PayredAPIError):
        await create_invoice('bedolaga-test-order', 12509, 'Balance top-up')


@pytest.mark.asyncio
async def test_payred_webhook_stays_available_for_reconciliation_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'PAYRED_ENABLED', False)
    monkeypatch.setattr(settings, 'PAYRED_API_KEY', 'pr_live_synthetic')
    monkeypatch.setattr(settings, 'PAYRED_WEBHOOK_SECRET', SECRET)
    processor = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(payments, '_process_payment_service_callback', processor)
    service = SimpleNamespace()
    app = FastAPI()
    app.include_router(payments.create_payment_router(SimpleNamespace(), service))
    body = json.dumps(EVENT).encode()
    timestamp = str(int(time.time()))
    headers = {
        'X-Payred-Timestamp': timestamp,
        'X-Payred-Signature': _signature(body, timestamp),
        'X-Payred-Event-Id': EVENT_ID,
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        assert (
            await client.post(settings.PAYRED_WEBHOOK_PATH, content=body + b' ', headers=headers)
        ).status_code == 400
        processor.assert_not_awaited()
        assert (await client.post(settings.PAYRED_WEBHOOK_PATH, content=body, headers=headers)).status_code == 503
        assert (await client.post(settings.PAYRED_WEBHOOK_PATH, content=body, headers=headers)).status_code == 200

    assert processor.await_count == 2
    assert processor.await_args.args == (service, EVENT, 'process_payred_callback')


def test_payred_migration_matches_model_and_guards_financial_history() -> None:
    migration = import_module('migrations.alembic.versions.0144_create_payred_payments')
    table = PayredPayment.__table__
    with (
        sa.create_engine('sqlite://').begin() as connection,
        Operations.context(MigrationContext.configure(connection)),
    ):
        connection.exec_driver_sql('CREATE TABLE users (id INTEGER PRIMARY KEY)')
        connection.exec_driver_sql('CREATE TABLE transactions (id INTEGER PRIMARY KEY)')
        migration.upgrade()
        schema = sa.inspect(connection)
        assert {column['name'] for column in schema.get_columns(table.name)} == set(table.columns.keys())
        assert {index['name'] for index in schema.get_indexes(table.name)} == {index.name for index in table.indexes}
        assert {tuple(unique['column_names']) for unique in schema.get_unique_constraints(table.name)} == {
            ('order_id',),
            ('payred_invoice_id',),
            ('transaction_id',),
        }
        connection.execute(
            table.insert().values(
                order_id='bedolaga-test-order',
                amount_kopeks=12509,
                payred_invoice_id=381,
                payred_project_id=14,
            )
        )
        with pytest.raises(RuntimeError, match='Payred'):
            migration.downgrade()
        assert connection.scalar(sa.select(sa.func.count()).select_from(table)) == 1


def _remote_invoice() -> dict:
    return {
        'mode': 'live',
        'invoice': {
            'id': EVENT['invoiceId'],
            'projectId': EVENT['projectId'],
            'orderId': EVENT['orderId'],
            'environment': 'live',
            'amount': EVENT['amount'],
            'currency': 'RUB',
            'status': 'paid',
            'expiresAt': '2026-02-02T03:00:00Z',
            'paidAt': '2026-02-02T02:50:00Z',
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('field', 'value'),
    [('amount', '125.08'), ('currency', 'USD'), ('projectId', 15), ('orderId', 'unrelated-order'), (None, None)],
)
async def test_payred_webhook_credits_verified_order_only_once(
    monkeypatch: pytest.MonkeyPatch, field: str | None, value: object
) -> None:
    response = _remote_invoice()
    if field:
        response['invoice'][field] = value
    lookup = AsyncMock(return_value=response)
    monkeypatch.setattr(payred_service, 'get_invoice', lookup)
    service = PayredPaymentMixin()
    after_payment = AsyncMock()
    monkeypatch.setattr(service, '_after_payred_payment', after_payment)

    async with memory_session(monkeypatch, [User.__table__, Transaction.__table__, PayredPayment.__table__]) as db:
        db.add(User(id=8, balance_kopeks=500))
        db.add(
            PayredPayment(
                id=1,
                user_id=8,
                order_id=EVENT['orderId'],
                payred_invoice_id=EVENT['invoiceId'],
                payred_project_id=EVENT['projectId'],
                amount_kopeks=12509,
            )
        )
        await db.commit()
        if field:
            with pytest.raises(PayredValidationError):
                await service.process_payred_callback(db, EVENT)
        else:
            assert await service.process_payred_callback(db, EVENT)
            assert await service.process_payred_callback(db, EVENT)

        lookup.assert_awaited_once_with(EVENT['invoiceId'])
        assert (await db.get(User, 8)).balance_kopeks == (500 if field else 13009)
        payment = await db.get(PayredPayment, 1)
        transactions = (await db.scalars(sa.select(Transaction))).all()
        if field:
            assert payment.status == 'pending'
            assert not payment.is_paid
            assert transactions == []
            after_payment.assert_not_awaited()
        else:
            assert payment.status == 'paid'
            assert payment.is_paid
            (transaction,) = transactions
            assert transaction.id == payment.transaction_id
            assert transaction.amount_kopeks == 12509
            assert transaction.payment_method == 'payred'
            after_payment.assert_awaited_once_with(db, payment.id, None)


@pytest.mark.asyncio
async def test_payred_status_remains_readable_after_post_credit_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payred_service, 'get_invoice', AsyncMock(return_value=_remote_invoice()))
    service = PayredPaymentMixin()

    async def rollback_failed_notification(db, payment_id: int, purchase_id: int | None) -> None:
        await db.execute(sa.select(1))
        await db.rollback()

    monkeypatch.setattr(service, '_after_payred_payment', rollback_failed_notification)
    async with memory_session(monkeypatch, [User.__table__, Transaction.__table__, PayredPayment.__table__]) as db:
        db.add(User(id=8, balance_kopeks=500))
        db.add(
            PayredPayment(
                id=1,
                user_id=8,
                order_id=EVENT['orderId'],
                payred_invoice_id=EVENT['invoiceId'],
                payred_project_id=EVENT['projectId'],
                amount_kopeks=12509,
            )
        )
        await db.commit()

        result = await service.check_payred_payment_status(db, 1)
        assert result is not None
        assert result['status'] == 'paid'
        assert result['is_paid'] is True
        assert (await db.get(User, 8)).balance_kopeks == 13009
