"""Recovery must match a paid Payred invoice to the original guest purchase."""

import pytest

from app.database.models import PayredPayment
from app.services.guest_purchase_service import _find_succeeded_provider_payment
from tests.fixtures.sqlite_memory import memory_session


@pytest.mark.asyncio
async def test_guest_recovery_requires_matching_paid_payred_invoice(monkeypatch):
    async with memory_session(monkeypatch, [PayredPayment.__table__]) as db:
        for order_id, invoice_id, purpose, token, paid in (
            ('wrong-token', 11, 'guest_purchase', 'unrelated', True),
            ('wrong-purpose', 12, 'balance', 'balance-token', True),
            ('missing-invoice', None, 'guest_purchase', 'no-invoice', True),
            ('pending-order', 13, 'guest_purchase', 'pending-token', False),
            ('guest-order', 14, 'guest_purchase', 'guest-token', True),
        ):
            db.add(
                PayredPayment(
                    order_id=order_id,
                    payred_invoice_id=invoice_id,
                    amount_kopeks=12345,
                    is_paid=paid,
                    status='paid' if paid else 'pending',
                    metadata_json={'purpose': purpose, 'purchase_token': token},
                )
            )
        await db.flush()

        assert await _find_succeeded_provider_payment(db, 'payred', 'guest-token') == ('guest-order', 12345)
        for token in ('unknown-token', 'balance-token', 'no-invoice', 'pending-token'):
            assert await _find_succeeded_provider_payment(db, 'payred', token) is None
