"""Возврат или чарджбэк у провайдера по уже зачисленному пополнению.

Провайдер вернул деньги плательщику — баланс в боте должен уменьшиться на ту же
сумму, иначе пополнение остаётся на руках у пользователя (его можно потратить
или вывести). Отрицательного баланса в боте нет, поэтому списывается не больше,
чем есть, а недостача уходит тревогой админам — решать вручную.

Списание пишется транзакцией REFUND с отрицательной суммой. Её external_id —
id возврата у провайдера, а уникальный индекс (external_id, payment_method)
делает обработку идемпотентной: повтор уведомления второй раз не списывает.

Вызывающий коммитит сам (списание, транзакция и статус платежа — один commit),
а после commit вызывает ``emit_provider_refund_side_effects`` и ``alert_provider_refund``.
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import PaymentMethod, Transaction, TransactionType


# Отдельный логгер: error уходит в журнал ошибок и админ-чат, а платёжные логгеры
# (app.payments, app.services.payment.*) из основного потока исключены.
alert_logger = structlog.get_logger('app.payment_refund_alert')


@dataclass(frozen=True)
class ProviderRefundResult:
    """Итог обработки возврата.

    ``applied`` — False, если этот возврат уже был учтён раньше (повтор уведомления).
    """

    applied: bool
    refund_kopeks: int
    debited_kopeks: int
    shortfall_kopeks: int
    user_id: int | None
    balance_before: int | None
    transaction: Transaction | None


async def apply_provider_refund(
    db: AsyncSession,
    *,
    user_id: int | None,
    payment_method: PaymentMethod,
    refund_external_id: str,
    refund_kopeks: int,
    description: str,
) -> ProviderRefundResult:
    """Списывает возвращённую сумму с баланса без commit.

    ``user_id`` — None, если пополнение не зачислялось на баланс (гостевая покупка):
    тогда списывать нечего, вся сумма — недостача для разбора.
    """
    from app.database.crud.transaction import create_transaction, get_transaction_by_external_id
    from app.database.crud.user import get_user_by_id, lock_user_for_update

    refund_kopeks = max(int(refund_kopeks), 0)

    existing = await get_transaction_by_external_id(db, refund_external_id, payment_method)
    if existing is not None:
        return ProviderRefundResult(False, refund_kopeks, 0, 0, existing.user_id, None, existing)

    user = await get_user_by_id(db, user_id) if user_id is not None else None
    if user is None:
        return ProviderRefundResult(True, refund_kopeks, 0, refund_kopeks, user_id, None, None)

    user = await lock_user_for_update(db, user)
    # Повтор под блокировкой: параллельное уведомление о том же возврате могло успеть первым.
    existing = await get_transaction_by_external_id(db, refund_external_id, payment_method)
    if existing is not None:
        return ProviderRefundResult(False, refund_kopeks, 0, 0, existing.user_id, None, existing)

    balance_before = user.balance_kopeks
    debit = min(max(balance_before, 0), refund_kopeks)
    user.balance_kopeks = balance_before - debit

    transaction = await create_transaction(
        db,
        user_id=user.id,
        type=TransactionType.REFUND,
        amount_kopeks=-debit,
        description=description,
        payment_method=payment_method,
        external_id=refund_external_id,
        is_completed=True,
        commit=False,
    )
    return ProviderRefundResult(True, refund_kopeks, debit, refund_kopeks - debit, user.id, balance_before, transaction)


async def emit_provider_refund_side_effects(
    db: AsyncSession, result: ProviderRefundResult, payment_method: PaymentMethod
) -> None:
    """События транзакции возврата — только после commit."""
    if not result.applied or result.transaction is None or result.user_id is None:
        return
    from app.database.crud.transaction import emit_transaction_side_effects

    await emit_transaction_side_effects(
        db,
        result.transaction,
        amount_kopeks=result.debited_kopeks,
        user_id=result.user_id,
        type=TransactionType.REFUND,
        payment_method=payment_method,
        external_id=result.transaction.external_id,
        description=result.transaction.description or '',
    )


def alert_provider_refund(provider: str, result: ProviderRefundResult, **context: object) -> None:
    """Тревога админам о возврате (после commit). Повтор уже учтённого возврата не тревожит."""
    if not result.applied:
        return
    alert_logger.error(
        'Возврат платежа у провайдера: баланс списан'
        if result.shortfall_kopeks == 0
        else 'Возврат платежа у провайдера: на балансе не хватило денег — разобрать вручную',
        provider=provider,
        user_id=result.user_id,
        refund_kopeks=result.refund_kopeks,
        debited_kopeks=result.debited_kopeks,
        shortfall_kopeks=result.shortfall_kopeks,
        balance_before=result.balance_before,
        **context,
    )
