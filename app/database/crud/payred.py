from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import PayredPayment


async def get_payred_payment_by_id(db: AsyncSession, payment_id: int) -> PayredPayment | None:
    return await db.get(PayredPayment, payment_id)


async def get_payred_payment_by_invoice_id(db: AsyncSession, invoice_id: int) -> PayredPayment | None:
    return await db.scalar(select(PayredPayment).where(PayredPayment.payred_invoice_id == invoice_id))
