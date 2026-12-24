"""Какие платежи дают билеты, ключ платежа и выбор порога (чистые функции).

Источник правды — уже записанные деньги: ``transactions`` и для подарков
``guest_purchases``. Классификатор повторяет правило §4.1 спеки:

* тип ``deposit`` / ``subscription_payment`` / ``gift_payment``;
* метод из ``REAL_PAYMENT_METHODS`` (это отсекает ``balance``, ``manual`` и
  бонусы с ``payment_method=None``) и не из исключённых в розыгрыше;
* платёж завершён, сумма не ноль (берётся ``abs``), не оспорен.

Смешанная оплата (продление через CryptoBot с доплатой с баланса) уже пишется
двумя строками: провайдерская — только на внешнюю часть, доплата — с методом
``balance`` (``SubscriptionRenewalService.finalize``). Поэтому билеты считаются
по ``abs(transaction.amount_kopeks)`` строки провайдера, а не по сумме события.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.database.crud.transaction import REAL_PAYMENT_METHODS
from app.database.models import GuestPurchaseStatus, TransactionType

from .constants import SOURCE_GUEST_GIFT, SOURCE_TRANSACTION


ELIGIBLE_TRANSACTION_TYPES: tuple[str, ...] = (
    TransactionType.DEPOSIT.value,
    TransactionType.SUBSCRIPTION_PAYMENT.value,
    TransactionType.GIFT_PAYMENT.value,
)
ELIGIBLE_GIFT_STATUSES: tuple[str, ...] = (
    GuestPurchaseStatus.PAID.value,
    GuestPurchaseStatus.DELIVERED.value,
    GuestPurchaseStatus.PENDING_ACTIVATION.value,
)
_REAL_METHODS = frozenset(REAL_PAYMENT_METHODS)


@dataclass(frozen=True, slots=True)
class PaymentFacts:
    """Всё, что движку начисления нужно знать о платеже."""

    source_kind: str
    source_key: str
    user_id: int
    amount_kopeks: int
    paid_at: datetime
    payment_method: str | None
    transaction_id: int | None = None
    guest_purchase_id: int | None = None


def is_real_payment_method(method: str | None) -> bool:
    return bool(method) and method in _REAL_METHODS


def resolve_gift_method(method: str | None) -> str:
    """``rollypay_sbp`` → ``rollypay``: та же нормализация, что у гостевых покупок."""
    from app.services.guest_purchase_service import _resolve_base_payment_method

    return _resolve_base_payment_method(method)


def transaction_source_key(transaction: Any) -> str:
    external_id = getattr(transaction, 'external_id', None)
    if external_id:
        return f'tx:{transaction.payment_method}:{external_id}'[:300]
    return f'txid:{transaction.id}'


def guest_gift_source_key(purchase: Any) -> str:
    method = resolve_gift_method(getattr(purchase, 'payment_method', None))
    payment_id = getattr(purchase, 'payment_id', None)
    if payment_id:
        return f'gp:{method}:{payment_id}'[:300]
    return f'gpid:{purchase.id}'


def transaction_paid_at(transaction: Any) -> datetime | None:
    """Момент оплаты — ``completed_at``: YooKassa пишет в ``created_at`` создание счёта."""
    return getattr(transaction, 'completed_at', None) or getattr(transaction, 'created_at', None)


def transaction_is_candidate(transaction: Any) -> bool:
    """Подходит ли транзакция под правило §4.1 без учёта конкретного розыгрыша."""
    if getattr(transaction, 'type', None) not in ELIGIBLE_TRANSACTION_TYPES:
        return False
    if not is_real_payment_method(getattr(transaction, 'payment_method', None)):
        return False
    if not getattr(transaction, 'is_completed', False):
        return False
    if not getattr(transaction, 'amount_kopeks', 0):
        return False
    if getattr(transaction, 'disputed_at', None) is not None:
        return False
    return transaction_paid_at(transaction) is not None


def gift_is_candidate(purchase: Any) -> bool:
    if not getattr(purchase, 'is_gift', False):
        return False
    if getattr(purchase, 'buyer_user_id', None) is None:
        # Анонимный покупатель с лендинга: билетов нет (решение владельца №3).
        return False
    if getattr(purchase, 'status', None) not in ELIGIBLE_GIFT_STATUSES:
        return False
    if getattr(purchase, 'paid_at', None) is None or not getattr(purchase, 'amount_kopeks', 0):
        return False
    return is_real_payment_method(resolve_gift_method(getattr(purchase, 'payment_method', None)))


def facts_from_transaction(transaction: Any) -> PaymentFacts | None:
    if not transaction_is_candidate(transaction):
        return None
    return PaymentFacts(
        source_kind=SOURCE_TRANSACTION,
        source_key=transaction_source_key(transaction),
        user_id=transaction.user_id,
        amount_kopeks=abs(int(transaction.amount_kopeks)),
        paid_at=transaction_paid_at(transaction),
        payment_method=transaction.payment_method,
        transaction_id=transaction.id,
    )


def facts_from_guest_gift(purchase: Any) -> PaymentFacts | None:
    if not gift_is_candidate(purchase):
        return None
    return PaymentFacts(
        source_kind=SOURCE_GUEST_GIFT,
        source_key=guest_gift_source_key(purchase),
        user_id=purchase.buyer_user_id,
        amount_kopeks=abs(int(purchase.amount_kopeks)),
        paid_at=purchase.paid_at,
        payment_method=resolve_gift_method(purchase.payment_method),
        guest_purchase_id=purchase.id,
    )


def pick_threshold(thresholds: Iterable[tuple[int, int]], amount_kopeks: int) -> tuple[int, int] | None:
    """Наибольший достигнутый порог ``(min_amount_kopeks, tickets)`` или ``None``."""
    reached = [item for item in thresholds if item[0] <= amount_kopeks]
    if not reached:
        return None
    return max(reached, key=lambda item: item[0])


def in_accrual_window(starts_at: datetime, ends_at: datetime, paid_at: datetime) -> bool:
    """Полуинтервал ``[start, end)``: платёж ровно в ``end`` не считается."""
    return starts_at <= paid_at < ends_at


def method_excluded(excluded: Sequence[str] | None, method: str | None) -> bool:
    return bool(method) and method in set(excluded or ())
