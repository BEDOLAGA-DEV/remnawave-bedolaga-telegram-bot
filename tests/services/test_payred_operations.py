from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.config import settings
from app.database.models import Base, PaymentMethod, PaymentMethodConfig, PayredPayment, User
from app.services.payment_search_service import SearchParams, search_payments
from app.services.payment_verification_service import get_payment_record, list_recent_pending_payments, run_manual_check
from app.webapi.routes import miniapp
from app.webapi.schemas.miniapp import MiniAppPaymentCreateRequest, MiniAppPaymentStatusQuery
from tests.fixtures.sqlite_memory import memory_session


INVOICE_ID = 9_876_543_210_123_456


@pytest.mark.asyncio
async def test_payred_invoice_is_searchable_by_provider_or_telegram_id(monkeypatch):
    async with memory_session(monkeypatch, list(Base.metadata.tables.values())) as db:
        db.add(User(id=1, telegram_id=1001, status='active'))
        db.add(
            PayredPayment(
                id=1,
                user_id=1,
                order_id='payred-order-1',
                payred_invoice_id=INVOICE_ID,
                amount_kopeks=10000,
                created_at=datetime.now(UTC),
            )
        )
        await db.commit()

        for term in (str(INVOICE_ID), '1001', 'payred-order-1'):
            records, total = await search_payments(db, SearchParams(search=term, method_filter=PaymentMethod.PAYRED))
            assert total == 1
            assert records[0].identifier == 'payred-order-1'

        record = await get_payment_record(db, PaymentMethod.PAYRED, 1)
        assert record.user.telegram_id == 1001
        assert record.amount_kopeks == 10000
        assert [pending.local_id for pending in await list_recent_pending_payments(db)] == [1]

        check = AsyncMock(return_value={'payment': record.payment})
        checked = await run_manual_check(
            db, PaymentMethod.PAYRED, 1, SimpleNamespace(check_payred_payment_status=check)
        )
        assert checked.identifier == record.identifier
        check.assert_awaited_once_with(db, 1)


@pytest.mark.asyncio
async def test_payred_miniapp_status_checks_ownership_before_sync(monkeypatch):
    async with memory_session(monkeypatch, list(Base.metadata.tables.values())) as db:
        payment = PayredPayment(
            id=1,
            user_id=1,
            order_id='payred-order-1',
            payred_invoice_id=INVOICE_ID,
            amount_kopeks=10000,
            status='expired',
        )
        db.add_all([User(id=1, telegram_id=1001, status='active'), payment])
        await db.commit()

        check = AsyncMock(return_value={'is_paid': False, 'status': 'expired', 'payment': payment})
        service = SimpleNamespace(check_payred_payment_status=check)
        query = MiniAppPaymentStatusQuery(method='payred', invoiceId=str(INVOICE_ID))
        other_user = await miniapp._resolve_payment_status_entry(
            payment_service=service, db=db, user=SimpleNamespace(id=2), query=query
        )
        assert other_user.message == 'Payment not found'
        assert other_user.external_id is None
        check.assert_not_awaited()

        owner = await miniapp._resolve_payment_status_entry(
            payment_service=service, db=db, user=SimpleNamespace(id=1), query=query
        )
        assert owner.status == 'failed'
        assert owner.external_id == str(INVOICE_ID)
        assert owner.amount_kopeks == 10000
        check.assert_awaited_once_with(db, 1)


@pytest.mark.asyncio
async def test_payred_miniapp_checkout_enforces_configured_limit_and_returns_invoice_id(monkeypatch):
    async with memory_session(monkeypatch, list(Base.metadata.tables.values())) as db:
        user = User(id=1, telegram_id=1001, status='active')
        db.add_all(
            [
                user,
                PaymentMethodConfig(method_id='payred', is_enabled=True, min_amount_kopeks=10000),
            ]
        )
        await db.commit()
        monkeypatch.setattr(type(settings), 'is_payred_enabled', lambda self: True)
        monkeypatch.setattr(miniapp, '_resolve_user_from_init_data', AsyncMock(return_value=(user, None)))
        create = AsyncMock(
            return_value={
                'payment_url': 'https://go.payred.io/invoice/example',
                'local_payment_id': 1,
                'payment_id': INVOICE_ID,
                'order_id': 'payred-order-1',
            }
        )
        monkeypatch.setattr(miniapp.PaymentService, 'create_payred_payment', create)

        with pytest.raises(HTTPException) as below_minimum:
            await miniapp.create_payment_link(
                MiniAppPaymentCreateRequest(initData='example', method='payred', amountKopeks=9999), db
            )
        assert below_minimum.value.status_code == 400
        create.assert_not_awaited()

        result = await miniapp.create_payment_link(
            MiniAppPaymentCreateRequest(initData='example', method='payred', amountKopeks=10000), db
        )
        assert result.extra['invoice_id'] == str(INVOICE_ID)
        assert create.await_args.kwargs['amount_kopeks'] == 10000
