"""Доля возврата платежа и сторно наград с него (решение владельца: пропорционально).

Возврат у провайдера (YooKassa, Heleket, CloudPayments, Cashera, Tribute, Apple IAP)
копит возвращённую сумму в ``transactions.refunded_kopeks`` платежа-источника — по
данным провайдера, а не по тому, сколько удалось списать с баланса, и не больше
самого платежа. По доле ``refunded / сумма платежа``:

* комиссии пригласивших сторнируются на ту же долю (``reverse_referral_commissions``
  со ``share``), полный возврат — на 100%;
* билеты розыгрышей пересчитываются по остатку платежа (обработчик
  ``raffle.annul`` читает ``refunded_kopeks``).

Всё — в транзакции вызывающего, без commit. Порядок блокировок: строка платежа
(``FOR NO KEY UPDATE``, ``lock_source_for_refund``) → плательщик (User) → получатели
комиссий — как у пометки «оспорено». Начисление билетов, комиссии и «надгробия»
держат строку платежа и пишут строки с FK на плательщика (KEY SHARE), поэтому
плательщик, взятый ``FOR UPDATE`` раньше платежа, дал бы взаимоблокировку.
Путь возврата обязан вызвать ``lock_source_for_refund`` до блокировки плательщика.
Повтор уведомления о том же возврате сюда не доходит: идемпотентность держит
вызывающий (id возврата, статус платежа).
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import Transaction


logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class RefundShare:
    """Сколько из платежа уже возвращено: ``refunded_kopeks`` из ``original_kopeks``."""

    refunded_kopeks: int
    original_kopeks: int

    @property
    def is_full(self) -> bool:
        return self.original_kopeks <= 0 or self.refunded_kopeks >= self.original_kopeks

    def part_of(self, amount_kopeks: int) -> int:
        """Доля суммы, целые копейки с округлением вниз; полный возврат — вся сумма."""
        if self.is_full:
            return amount_kopeks
        return amount_kopeks * max(self.refunded_kopeks, 0) // self.original_kopeks


async def lock_source_for_refund(db: AsyncSession, source_transaction_id: int | None) -> Transaction | None:
    """Первая блокировка пути возврата: строка платежа-источника, до плательщика."""
    if source_transaction_id is None:
        return None
    return await _lock_source(db, source_transaction_id)


async def _lock_source(db: AsyncSession, source_transaction_id: int) -> Transaction | None:
    return await db.scalar(
        select(Transaction)
        .where(Transaction.id == source_transaction_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


async def record_source_refund(db: AsyncSession, source_transaction_id: int, refund_kopeks: int) -> RefundShare | None:
    """Прибавляет возврат к платежу-источнику и возвращает накопленную долю. Без commit."""
    source = await _lock_source(db, source_transaction_id)
    if source is None:
        return None
    original = abs(int(source.amount_kopeks or 0))
    refunded = min(original, int(source.refunded_kopeks or 0) + max(int(refund_kopeks), 0))
    source.refunded_kopeks = refunded
    await db.flush()
    return RefundShare(refunded, original)


async def clear_source_refund(db: AsyncSession, source_transaction_id: int) -> None:
    """Провайдер отменил возврат целиком (Apple REFUND_REVERSED): доля снова 0. Без commit."""
    source = await _lock_source(db, source_transaction_id)
    if source is not None and source.refunded_kopeks:
        source.refunded_kopeks = 0
        await db.flush()


async def reverse_rewards_for_refund(db: AsyncSession, source_transaction_id: int | None, refund_kopeks: int):
    """Возврат ``refund_kopeks`` по платежу: доля, сторно комиссий и запрос пересчёта билетов.

    Без commit. После commit вызывающий уведомляет об автоматически отклонённых
    заявках (``referral_withdrawal_service.notify_remembered_auto_rejections``).
    """
    if source_transaction_id is None or int(refund_kopeks) <= 0:
        return None
    from app.services.raffle.annul import safe_annul_for_transaction
    from app.services.referral_commission_ledger import (
        REVERSAL_REASON_PAYMENT_REFUND,
        reverse_referral_commissions,
    )

    share = await record_source_refund(db, source_transaction_id, refund_kopeks)
    if share is None:
        return None
    reversal = await reverse_referral_commissions(
        db, source_transaction_id, reason=REVERSAL_REASON_PAYMENT_REFUND, share=share
    )
    await safe_annul_for_transaction(db, source_transaction_id, reason='payment_refund')
    logger.info(
        'Возврат платежа учтён в наградах',
        source_transaction_id=source_transaction_id,
        refund_kopeks=int(refund_kopeks),
        refunded_kopeks=share.refunded_kopeks,
        original_kopeks=share.original_kopeks,
        commission_reversed_kopeks=reversal.reversed_kopeks,
    )
    return reversal
