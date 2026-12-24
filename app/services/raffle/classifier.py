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
from datetime import UTC, datetime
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
    if is_reissued_credit(transaction):
        return False
    return transaction_paid_at(transaction) is not None


# Повторное зачисление тех же денег, а не новый платёж: отмена возврата Apple
# пишет ещё одну строку apple_iap без external_id (``AppleIAPService`` REFUND_REVERSED),
# а билеты исходной покупки восстанавливает ``safe_restore_for_transaction``.
# Настоящая покупка Apple всегда несёт external_id (transactionId).
REISSUED_CREDIT_METHODS: tuple[str, ...] = ('apple_iap',)


def is_reissued_credit(transaction: Any) -> bool:
    return getattr(transaction, 'payment_method', None) in REISSUED_CREDIT_METHODS and not getattr(
        transaction, 'external_id', None
    )


def reissued_credit_clause():
    from sqlalchemy import and_

    from app.database.models import Transaction

    return and_(Transaction.payment_method.in_(REISSUED_CREDIT_METHODS), Transaction.external_id.is_(None))


def gift_is_candidate(purchase: Any, buyer_user_id: int | None = None) -> bool:
    """``buyer_user_id`` — покупатель, найденный по контакту (иначе ``purchase.buyer_user_id``)."""
    if not getattr(purchase, 'is_gift', False):
        return False
    if (buyer_user_id or getattr(purchase, 'buyer_user_id', None)) is None:
        # Анонимный покупатель без аккаунта: билетов нет (решение владельца №3).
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


def facts_from_guest_gift(purchase: Any, buyer_user_id: int | None = None) -> PaymentFacts | None:
    if not gift_is_candidate(purchase, buyer_user_id):
        return None
    return PaymentFacts(
        source_kind=SOURCE_GUEST_GIFT,
        source_key=guest_gift_source_key(purchase),
        user_id=buyer_user_id or purchase.buyer_user_id,
        # Возврат подарка, пришедший раньше начисления: билеты — по остатку покупки.
        amount_kopeks=max(abs(int(purchase.amount_kopeks)) - int(getattr(purchase, 'refunded_kopeks', 0) or 0), 0),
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


# Как отличить автосписание провайдера от платежа, который пользователь сделал сам
# (решение владельца №2). Транзакция признака не хранит, поэтому платёжный код пишет
# его в описание или внешний ключ (проверено по документации провайдеров 24.12):
#   CisPay   — external_id ``cisrec:*``; в вебхуке типа события нет (api.cispay.app/openapi.json),
#              первый платёж подписки отличаем сами: у соглашения ещё нет учтённых списаний →
#              описание CISPAY_FIRST_CHARGE_DESCRIPTION;
#   HOT Pay  — ``data.origin = recurring`` (docs.pay.hot/webhooks.md) → external_id
#              ``payhot:charge:*``; первый платёж ``payhot:first:*``;
#   Platega  — в колбэке первое списание подписки не отличается (docs.platega.io «Колбэки»),
#              отличаем по charges_success == 0 → PLATEGA_FIRST_CHARGE_DESCRIPTION;
#   Lava     — то же по charges_success (документация dev.lava.ru не описывает поле);
#   Cashera  — то же (docs.cashera.cash/subscriptions: флага в вебхуке нет);
#   YooKassa — в объекте платежа признака нет (yookassa.ru, recurring-payments), только наши
#              metadata ``purpose = recurrent_topup``, которые YooKassa возвращает в вебхуке:
#              описание YOOKASSA_RECURRENT_DESCRIPTION_PREFIX и строка yookassa_payments;
#   Tribute  — событие ``recurrent_donation`` (wiki.tribute.tg «Вебхуки») → описание
#              TRIBUTE_RECURRENT_DESCRIPTION_PREFIX.
PLATEGA_RECURRENT_DESCRIPTION = 'СБП-автопродление Platega'
PLATEGA_FIRST_CHARGE_DESCRIPTION = 'СБП-подписка Platega: первый платёж'
LAVA_RECURRENT_DESCRIPTION = 'Автопродление Lava'
LAVA_FIRST_CHARGE_DESCRIPTION = 'Подписка Lava: первый платёж'
CASHERA_RECURRENT_DESCRIPTION_PREFIX = 'Автопродление '
CASHERA_FIRST_CHARGE_DESCRIPTION_PREFIX = 'Первый платёж подписки '
CISPAY_FIRST_CHARGE_DESCRIPTION = 'CisPay: первый платёж подписки'
YOOKASSA_RECURRENT_DESCRIPTION_PREFIX = 'Автопополнение сохранённой картой YooKassa: '
TRIBUTE_RECURRENT_DESCRIPTION_PREFIX = 'Автоплатёж Tribute: '


def recurrent_transaction_clause():
    """SQL-условие «транзакция — автосписание провайдера» (для ``transactions``)."""
    from sqlalchemy import and_, exists, func, or_

    from app.database.models import PaymentMethod, Transaction, YooKassaPayment

    # NULL в описании или ключе дал бы NULL всего условия, и «NOT условие» в сверке
    # отбросило бы обычный платёж: сравниваем с пустой строкой вместо NULL.
    description = func.coalesce(Transaction.description, '')
    external_id = func.coalesce(Transaction.external_id, '')
    subscription = Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value
    return or_(
        and_(external_id.like('cisrec:%'), description != CISPAY_FIRST_CHARGE_DESCRIPTION),
        external_id.like('payhot:charge:%'),
        and_(
            subscription,
            Transaction.payment_method == PaymentMethod.PLATEGA.value,
            description == PLATEGA_RECURRENT_DESCRIPTION,
        ),
        and_(
            subscription,
            Transaction.payment_method == PaymentMethod.LAVA.value,
            description == LAVA_RECURRENT_DESCRIPTION,
        ),
        and_(
            subscription,
            Transaction.payment_method == PaymentMethod.CASHERA.value,
            description.like(f'{CASHERA_RECURRENT_DESCRIPTION_PREFIX}%'),
        ),
        and_(
            Transaction.payment_method == PaymentMethod.TRIBUTE.value,
            description.like(f'{TRIBUTE_RECURRENT_DESCRIPTION_PREFIX}%'),
        ),
        and_(
            Transaction.payment_method == PaymentMethod.YOOKASSA.value,
            or_(
                description.like(f'{YOOKASSA_RECURRENT_DESCRIPTION_PREFIX}%'),
                exists().where(
                    YooKassaPayment.transaction_id == Transaction.id,
                    YooKassaPayment.metadata_json['purpose'].as_string() == 'recurrent_topup',
                ),
            ),
        ),
    )


def parse_gaps(gaps: Any) -> list[tuple[datetime, datetime]]:
    """``accrual_gaps`` розыгрыша → список ``[start, end)`` (битые записи пропускаются)."""
    result: list[tuple[datetime, datetime]] = []
    for item in gaps or ():
        try:
            start, end = (datetime.fromisoformat(str(value)) for value in item)
        except (TypeError, ValueError):
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        if end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        if end > start:
            result.append((start, end))
    return result


def in_accrual_gap(gaps: Any, paid_at: datetime) -> bool:
    """Платёж попал в окно, когда розыгрыш был выключен без догонки (решение владельца №17)."""
    if paid_at.tzinfo is None:
        paid_at = paid_at.replace(tzinfo=UTC)
    return any(start <= paid_at < end for start, end in parse_gaps(gaps))


def method_excluded(excluded: Sequence[str] | None, method: str | None) -> bool:
    return bool(method) and method in set(excluded or ())
