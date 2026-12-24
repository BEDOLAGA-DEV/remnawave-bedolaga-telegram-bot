"""Возврат HOT Pay (PayHot): списание с баланса и сторно наград по накопленной сумме возврата.

У HOT Pay нет отдельного объекта возврата с id: платёж (``GET /payments/{id}``)
приходит со ``status = partially_refunded | refunded`` и накопленной суммой
``refunded_amount_minor`` (docs.pay.hot/overview/sandbox/results.md). Поэтому
учитывается прирост: «возвращено по данным HOT Pay» минус уже учтённое в
``transactions.refunded_kopeks`` платежа-источника. Повтор уведомления с той же
суммой ничего не меняет.

* Пополнение баланса (DEPOSIT) — как у остальных провайдеров
  (``apply_provider_refund``): списание не ниже нуля транзакцией REFUND и сторно
  доли комиссий и билетов.
* Оплата подписки напрямую (SUBSCRIPTION_PAYMENT) — деньги на баланс не
  приходили, баланс не трогается; сторнируются только доля комиссий и билеты.

Без commit. Вызывающий уже взял строку платежа-источника (``lock_source_for_refund``),
затем плательщика (User); после commit вызывает ``after_payhot_refund_commit``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import PaymentMethod, Transaction, TransactionType


alert_logger = structlog.get_logger('app.payment_refund_alert')

REFUND_STATUSES = ('refunded', 'partially_refunded')


class PayHotRefundNotConfirmed(RuntimeError):
    """``payment.refunded`` пришёл, а платёж по API ещё не возвращён: ответ не-200, HOT Pay повторит."""


def require_refund_confirmed(event_type: str | None, remote: dict[str, Any] | None, **context: object) -> None:
    """``payment.refunded`` без возврата в каноническом платеже не подтверждается молча."""
    if event_type != 'payment.refunded':
        return
    status = (remote or {}).get('status') if isinstance(remote, dict) else None
    if status in REFUND_STATUSES:
        return
    # Тревога админам, а не просто предупреждение: HOT Pay повторяет доставку не больше
    # четырёх раз (docs.pay.hot/webhooks.md), после этого возврат разбирается вручную.
    alert_logger.error(
        'HOT Pay: уведомление о возврате, а платёж по API не возвращён — HOT Pay повторит доставку '
        '(до четырёх попыток), иначе разобрать вручную',
        status=status,
        **context,
    )
    raise PayHotRefundNotConfirmed(str(status))


@dataclass(frozen=True)
class PayHotRefundOutcome:
    source_transaction_id: int
    refund_kopeks: int
    refunded_total_kopeks: int
    provider_result: Any | None  # ProviderRefundResult для пополнения, None — оплата подписки


def reported_refund_kopeks(data: dict[str, Any], amount_kopeks: int) -> int | None:
    """Накопленная сумма возврата по данным HOT Pay или ``None``, если её нет.

    ``refunded`` без суммы — весь платёж; ``partially_refunded`` без суммы — неизвестно,
    списывать нельзя (платёж остаётся на разборе).
    """
    raw = data.get('refunded_amount_minor')
    if raw is not None:
        if not isinstance(raw, str) or not raw.isdigit():
            raise ValueError('Invalid PayHot refunded amount')
        return min(int(raw), int(amount_kopeks))
    if data.get('status') == 'refunded':
        return int(amount_kopeks)
    return None


async def apply_payhot_refund(
    db: AsyncSession,
    *,
    source_transaction_id: int | None,
    data: dict[str, Any],
    amount_kopeks: int,
    refund_key: str,
) -> PayHotRefundOutcome | None:
    """Учитывает прирост возврата по платежу HOT Pay. Без commit."""
    if source_transaction_id is None or data.get('status') not in REFUND_STATUSES:
        return None
    reported = reported_refund_kopeks(data, amount_kopeks)
    if reported is None:
        alert_logger.error(
            'HOT Pay: частичный возврат без суммы — деньги и награды не тронуты, разобрать вручную',
            source_transaction_id=source_transaction_id,
            refund_key=refund_key,
        )
        return None
    source = await db.scalar(
        select(Transaction)
        .where(Transaction.id == source_transaction_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if source is None:
        return None
    reported = min(reported, abs(int(source.amount_kopeks or 0)))
    delta = reported - int(source.refunded_kopeks or 0)
    if delta <= 0:
        return None

    if source.type == TransactionType.DEPOSIT.value:
        from app.services.payment.provider_refunds import apply_provider_refund

        result = await apply_provider_refund(
            db,
            user_id=source.user_id,
            payment_method=PaymentMethod.PAYHOT,
            # Накопленная сумма в ключе: каждый прирост — своя операция, повтор — та же.
            refund_external_id=f'payhot_refund:{refund_key}:{reported}',
            refund_kopeks=delta,
            description=f'Возврат платежа HOT Pay {refund_key}',
            source_transaction_id=source.id,
        )
        return PayHotRefundOutcome(source.id, delta, reported, result)

    from app.services.payment_refund_share import reverse_rewards_for_refund

    await reverse_rewards_for_refund(db, source.id, delta)
    return PayHotRefundOutcome(source.id, delta, reported, None)


async def after_payhot_refund_commit(db: AsyncSession, outcome: PayHotRefundOutcome | None, **context: object) -> None:
    """События, уведомления и тревога — только после commit."""
    if outcome is None:
        return
    if outcome.provider_result is not None:
        from app.services.payment.provider_refunds import alert_provider_refund, emit_provider_refund_side_effects

        await emit_provider_refund_side_effects(db, outcome.provider_result, PaymentMethod.PAYHOT)
        alert_provider_refund(
            'payhot', outcome.provider_result, refunded_total_kopeks=outcome.refunded_total_kopeks, **context
        )
        return
    from app.services.referral_withdrawal_service import referral_withdrawal_service

    await referral_withdrawal_service.notify_remembered_auto_rejections(db)
    alert_logger.error(
        'Возврат оплаты подписки у провайдера: баланс не менялся, награды сторнированы',
        provider='payhot',
        source_transaction_id=outcome.source_transaction_id,
        refund_kopeks=outcome.refund_kopeks,
        refunded_total_kopeks=outcome.refunded_total_kopeks,
        **context,
    )
