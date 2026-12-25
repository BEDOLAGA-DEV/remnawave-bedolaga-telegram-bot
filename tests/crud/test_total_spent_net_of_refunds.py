"""A refunded charge stops counting as spent (GAP-04).

Promo groups are auto-assigned by total spent. A charge followed by a REFUND
used to stay a completed SUBSCRIPTION_PAYMENT, so charge-then-refund cycles
reached the thresholds without real spending.
"""

from app.database.crud.transaction import (
    create_transaction,
    get_user_total_spent_kopeks,
    mark_transaction_reversed,
)
from app.database.models import Transaction, TransactionType, User
from tests.fixtures.sqlite_memory import memory_session


async def test_reversed_charge_is_excluded_from_total_spent(monkeypatch):
    async with memory_session(monkeypatch, [User.__table__, Transaction.__table__]) as db:
        db.add(User(id=1, telegram_id=1001))
        await db.flush()
        kept = await create_transaction(db, 1, TransactionType.SUBSCRIPTION_PAYMENT, 3000, 'kept', commit=False)
        refunded = await create_transaction(db, 1, TransactionType.SUBSCRIPTION_PAYMENT, 5000, 'refunded', commit=False)
        await db.commit()
        assert await get_user_total_spent_kopeks(db, 1) == 8000

        await create_transaction(db, 1, TransactionType.REFUND, 5000, 'refund', commit=False)
        await mark_transaction_reversed(db, refunded)
        await db.commit()

        assert await get_user_total_spent_kopeks(db, 1) == abs(kept.amount_kopeks)
        assert refunded.is_completed is False
        assert refunded.completed_at is None


async def test_mark_reversed_tolerates_missing_charge(monkeypatch):
    async with memory_session(monkeypatch, [User.__table__, Transaction.__table__]) as db:
        await mark_transaction_reversed(db, None)  # price 0: nothing was charged
