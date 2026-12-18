"""Возврат у провайдера на настоящем PostgreSQL: параллельные уведомления списывают один раз."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from app.database.models import Base, CloudPaymentsPayment, Transaction, TransactionType, User
from app.services.payment.cloudpayments import CloudPaymentsPaymentMixin
from tests.fixtures.postgres_db import postgres_sessions


pytestmark = pytest.mark.postgres


async def _seed(db) -> None:
    db.add(User(id=1, telegram_id=1, first_name='Test', balance_kopeks=100_000))
    await db.flush()
    deposit = Transaction(
        user_id=1,
        type=TransactionType.DEPOSIT.value,
        amount_kopeks=100_000,
        description='deposit',
        payment_method='cloudpayments',
        external_id='9001',
        is_completed=True,
    )
    db.add(deposit)
    await db.flush()
    db.add(
        CloudPaymentsPayment(
            user_id=1,
            invoice_id='cp_1_1',
            transaction_id_cp=9001,
            amount_kopeks=100_000,
            currency='RUB',
            status='completed',
            is_paid=True,
            transaction_id=deposit.id,
        )
    )
    await db.commit()


async def test_concurrent_refund_notifications_debit_once(postgres_database, monkeypatch):
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    alert = MagicMock()
    monkeypatch.setattr('app.services.payment.provider_refunds.alert_logger', alert)
    refund = {'transaction_id': 777, 'payment_transaction_id': '9001', 'amount': 1000.0, 'invoice_id': 'cp_1_1'}

    async with postgres_sessions(postgres_database, list(Base.metadata.sorted_tables), count=3) as sessions:
        await _seed(sessions[0])

        results = await asyncio.gather(
            *[CloudPaymentsPaymentMixin().process_cloudpayments_refund_webhook(db, dict(refund)) for db in sessions]
        )

        assert all(results)
        db = sessions[0]
        assert (await db.get(User, 1, populate_existing=True)).balance_kopeks == 0
        refunds = (await db.scalars(select(Transaction).where(Transaction.type == TransactionType.REFUND.value))).all()
        assert [t.amount_kopeks for t in refunds] == [-100_000]
        assert alert.error.call_count == 1
