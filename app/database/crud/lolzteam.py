"""CRUD операции для платежей Lolzteam Market (prod-api.lzt.market/invoice)."""

from datetime import UTC, datetime

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import LolzteamPayment


logger = structlog.get_logger(__name__)


async def create_lolzteam_payment(
    db: AsyncSession,
    *,
    user_id: int | None,
    order_id: str,
    amount_kopeks: int,
    currency: str = 'RUB',
    description: str | None = None,
    payment_url: str | None = None,
    lzt_invoice_id: str | None = None,
    merchant_id: str | None = None,
    is_test: bool = False,
    expires_at: datetime | None = None,
    metadata_json: dict | None = None,
) -> LolzteamPayment:
    """Создаёт запись о платеже Lolzteam."""
    payment = LolzteamPayment(
        user_id=user_id,
        order_id=order_id,
        amount_kopeks=amount_kopeks,
        currency=currency.upper(),
        description=description,
        payment_url=payment_url,
        lzt_invoice_id=lzt_invoice_id,
        merchant_id=merchant_id,
        is_test=is_test,
        expires_at=expires_at,
        metadata_json=metadata_json,
        processed_events=[],
        status='pending',
        is_paid=False,
    )
    db.add(payment)
    await db.commit()
    await db.refresh(payment)
    logger.info('Создан платеж Lolzteam', order_id=order_id, user_id=user_id)
    return payment


async def get_lolzteam_payment_by_order_id(db: AsyncSession, order_id: str) -> LolzteamPayment | None:
    """Получает платёж по нашему order_id (payment_id в LZT API)."""
    result = await db.execute(select(LolzteamPayment).where(LolzteamPayment.order_id == order_id))
    return result.scalar_one_or_none()


async def get_lolzteam_payment_by_invoice_id(db: AsyncSession, lzt_invoice_id: str) -> LolzteamPayment | None:
    """Получает платёж по invoice_id, выданному Lolzteam Market."""
    result = await db.execute(select(LolzteamPayment).where(LolzteamPayment.lzt_invoice_id == lzt_invoice_id))
    return result.scalar_one_or_none()


async def get_lolzteam_payment_by_id(db: AsyncSession, payment_id: int) -> LolzteamPayment | None:
    """Получает платёж по локальному ID."""
    result = await db.execute(select(LolzteamPayment).where(LolzteamPayment.id == payment_id))
    return result.scalar_one_or_none()


async def get_lolzteam_payment_by_id_for_update(db: AsyncSession, payment_id: int) -> LolzteamPayment | None:
    """Получает платёж с блокировкой FOR UPDATE."""
    result = await db.execute(
        select(LolzteamPayment)
        .where(LolzteamPayment.id == payment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def update_lolzteam_payment_status(
    db: AsyncSession,
    payment: LolzteamPayment,
    *,
    status: str,
    is_paid: bool | None = None,
    lzt_invoice_id: str | None = None,
    payer_user_id: str | None = None,
    callback_payload: dict | None = None,
    transaction_id: int | None = None,
) -> LolzteamPayment:
    """Обновляет статус платежа Lolzteam."""
    payment.status = status
    payment.updated_at = datetime.now(UTC)

    if is_paid is not None:
        payment.is_paid = is_paid
        if is_paid and payment.paid_at is None:
            payment.paid_at = datetime.now(UTC)
    if lzt_invoice_id is not None:
        payment.lzt_invoice_id = lzt_invoice_id
    if payer_user_id is not None:
        payment.payer_user_id = payer_user_id
    if callback_payload is not None:
        payment.callback_payload = callback_payload
    if transaction_id is not None:
        payment.transaction_id = transaction_id

    await db.commit()
    await db.refresh(payment)
    logger.info(
        'Обновлён статус платежа Lolzteam',
        order_id=payment.order_id,
        status=status,
        is_paid=payment.is_paid,
    )
    return payment


def is_lolzteam_event_processed(payment: LolzteamPayment, event_key: str) -> bool:
    """Обрабатывалась ли уже пара (invoice_id, status) из вебхука/сверки."""
    return event_key in (payment.processed_events or [])


def remember_lolzteam_event(payment: LolzteamPayment, event_key: str) -> None:
    """Помечает событие обработанным, пересобирая список для отслеживания в SQLAlchemy."""
    processed = list(payment.processed_events or [])
    if event_key not in processed:
        processed.append(event_key)
    payment.processed_events = processed


async def get_pending_lolzteam_payments(db: AsyncSession, user_id: int) -> list[LolzteamPayment]:
    """Возвращает незавершённые платежи пользователя."""
    result = await db.execute(
        select(LolzteamPayment).where(
            LolzteamPayment.user_id == user_id,
            LolzteamPayment.status.in_(('pending', 'not_paid')),
            LolzteamPayment.is_paid == False,
        )
    )
    return list(result.scalars().all())


async def link_lolzteam_payment_to_transaction(
    db: AsyncSession,
    *,
    payment: LolzteamPayment,
    transaction_id: int,
) -> LolzteamPayment:
    """Связывает платёж с транзакцией."""
    payment.transaction_id = transaction_id
    payment.updated_at = datetime.now(UTC)
    await db.flush()
    await db.refresh(payment)
    return payment
