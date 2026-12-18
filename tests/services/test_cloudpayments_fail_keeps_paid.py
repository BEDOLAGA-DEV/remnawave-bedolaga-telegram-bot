"""A CloudPayments Fail notification never turns a paid invoice into a failed one.

The money for a paid invoice is already on the balance; a Fail that arrives
afterwards (or races the Pay notification) must leave the payment completed and
must not tell the user that the payment did not go through.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.services.payment_service as payment_service_module
from app.database.crud import cloudpayments as cloudpayments_crud
from app.services.payment.cloudpayments import CloudPaymentsPaymentMixin


def _payment(**overrides) -> SimpleNamespace:
    data = {
        'id': 11,
        'invoice_id': 'cp_7_1797000000',
        'status': 'pending',
        'is_paid': False,
        'transaction_id': None,
        'callback_payload': None,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _service() -> CloudPaymentsPaymentMixin:
    service = CloudPaymentsPaymentMixin()
    service._send_cloudpayments_fail_notification = AsyncMock()  # type: ignore[attr-defined]
    return service


def _patch_lookup(monkeypatch: pytest.MonkeyPatch, payment: SimpleNamespace) -> AsyncMock:
    monkeypatch.setattr(
        payment_service_module, 'get_cloudpayments_payment_by_invoice_id', AsyncMock(return_value=payment)
    )
    locked = AsyncMock(return_value=payment)
    monkeypatch.setattr(cloudpayments_crud, 'get_cloudpayments_payment_by_id_for_update', locked)
    return locked


WEBHOOK = {'invoice_id': 'cp_7_1797000000', 'reason': 'Declined', 'reason_code': 5051, 'account_id': ''}


@pytest.mark.anyio
@pytest.mark.parametrize(
    'paid_state',
    [
        {'status': 'completed', 'is_paid': True, 'transaction_id': 501},
        {'status': 'completed', 'is_paid': True},
        {'status': 'pending', 'is_paid': False, 'transaction_id': 501},
    ],
    ids=['completed', 'paid-flag', 'credited'],
)
async def test_fail_notification_keeps_paid_payment_completed(monkeypatch: pytest.MonkeyPatch, paid_state) -> None:
    payment = _payment(**paid_state)
    locked = _patch_lookup(monkeypatch, payment)
    db = AsyncMock()
    status_before = payment.status

    assert await _service().process_cloudpayments_fail_webhook(db, dict(WEBHOOK)) is True

    assert payment.status == status_before
    assert payment.callback_payload is None
    db.commit.assert_not_awaited()
    locked.assert_awaited_once()


@pytest.mark.anyio
async def test_fail_notification_marks_pending_payment_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    payment = _payment()
    _patch_lookup(monkeypatch, payment)
    db = AsyncMock()

    assert await _service().process_cloudpayments_fail_webhook(db, dict(WEBHOOK)) is True

    assert payment.status == 'failed'
    db.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_fail_notification_sees_pay_committed_after_first_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pay commits between the handler's first read and its row lock.

    The handler must judge the payment by the row it locked, not by the object
    it loaded before the lock.
    """
    from sqlalchemy import text

    from app.database.models import CloudPaymentsPayment, User
    from tests.fixtures.sqlite_memory import memory_session

    async with memory_session(monkeypatch, [User.__table__, CloudPaymentsPayment.__table__]) as db:
        db.add(
            CloudPaymentsPayment(
                id=11, invoice_id=WEBHOOK['invoice_id'], amount_kopeks=10_000, status='pending', is_paid=False
            )
        )
        await db.commit()

        async def read_then_pay_commits(session, invoice_id):
            payment = await cloudpayments_crud.get_cloudpayments_payment_by_invoice_id(session, invoice_id)
            # A concurrent Pay notification credits the invoice and commits.
            await session.execute(
                text("UPDATE cloudpayments_payments SET is_paid = 1, status = 'completed' WHERE id = :id"),
                {'id': payment.id},
            )
            return payment

        monkeypatch.setattr(payment_service_module, 'get_cloudpayments_payment_by_invoice_id', read_then_pay_commits)

        assert await _service().process_cloudpayments_fail_webhook(db, dict(WEBHOOK)) is True

        status = (await db.execute(text('SELECT status FROM cloudpayments_payments WHERE id = 11'))).scalar_one()
        assert status == 'completed'


@pytest.mark.anyio
async def test_payment_lock_reloads_row_loaded_before_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import text

    from app.database.models import CloudPaymentsPayment, User
    from tests.fixtures.sqlite_memory import memory_session

    async with memory_session(monkeypatch, [User.__table__, CloudPaymentsPayment.__table__]) as db:
        db.add(CloudPaymentsPayment(id=12, invoice_id='cp_lock', amount_kopeks=10_000, is_paid=False))
        await db.commit()

        loaded = await cloudpayments_crud.get_cloudpayments_payment_by_invoice_id(db, 'cp_lock')
        await db.execute(text('UPDATE cloudpayments_payments SET is_paid = 1 WHERE id = 12'))

        locked = await cloudpayments_crud.get_cloudpayments_payment_by_id_for_update(db, loaded.id)

        assert locked is loaded
        assert locked.is_paid is True
