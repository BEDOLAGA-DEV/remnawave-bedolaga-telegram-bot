"""Сколько реферального дохода ещё лежит в кошельке: хронологический учёт.

Баланс кошелька — одна сумма, а к выводу доступен только реферальный доход.
Формула «заработано − выведено» не видит, на что ушёл реферальный доход: если он
потрачен на подписку, а кошелёк потом пополнен своими деньгами, она считала бы
доступными к выводу эти свои деньги. Поэтому кошелёк делится на две корзины и
проходится по времени:

* своя корзина — пополнения, возвраты на баланс, награды, бонус самому
  приглашённому, тестовые начисления;
* реферальная корзина — денежные реферальные начисления, партиями с датой
  начисления (по дате считается созревание).

Трата (покупка с баланса, списание, возврат платежа провайдером) берёт сначала
свои деньги, доступные на момент траты, и только остаток — из реферальной
корзины, начиная со старых партий. Вывод — наоборот: удержание под заявку и
списание по старой заявке берут сначала реферальные деньги. Возврат удержания
кладёт обратно ровно те партии, которые удержание взяло. Возврат на баланс той же
суммы сразу после покупки (откат неудавшейся покупки) кладёт обратно ровно то,
что взяла покупка; любой другой возврат на баланс считается своими деньгами.

Списание, которое обе корзины не покрывают (движение кошелька без строки в
истории, одинаковое время у траты и начисления), не теряется: остаток копится
долгом и гасится последующими поступлениями — сначала реферальными партиями, затем
своими деньгами. При сомнении сумма к выводу получается меньше, а не больше.

Сторно начисления остаётся в хронологии. Сторнированное начисление — партия до
момента сторно: его можно было потратить. Транзакция сторно (``REFERRAL_REWARD`` с
минусом, ``external_id = referral_reversal:N``) обрабатывается в свой момент:
сначала снимает непотраченный остаток сторнированных партий этого платежа, затем
другие реферальные партии (от старых), затем свои деньги. Если сторно ничего не
списало (баланс был пуст), остаток сторнированных партий снимается в момент
сторно без движения кошелька. Возврат сторно (``referral_restore:N``) отменяет
предшествующие сторно того же платежа: пара не учитывается.

Не учитываются как движение кошелька:

* положительные ``REFERRAL_REWARD`` пригласившему — их представляют строки
  ``referral_earnings`` (бонус самому приглашённому строки не имеет и узнаётся по
  описанию: это его собственные деньги);
* комиссии, которые до перехода на ``REFERRAL_REWARD`` записывались как
  ``DEPOSIT`` без метода оплаты («Комиссия …», «Бонус за первое пополнение
  реферала …», «Реферальная награда за первую покупку …»), — по той же причине:
  их представляет начисление;
* прямая оплата подписки у провайдера (``SUBSCRIPTION_PAYMENT``/``GIFT_PAYMENT`` с
  методом провайдера) — баланс она не трогает;
* незавершённые транзакции — кроме покупок с баланса: в оформлении заказа
  списание фиксируется вместе с незавершённой строкой покупки, а при сбое
  возврат пишется отдельной завершённой строкой.

При одинаковом времени начисление идёт раньше транзакции: трата в тот же момент
может взять и его — это сдвигает расчёт только в сторону меньшей суммы к выводу.

Всё читается одним запросом (UNION транзакций и начислений), корзины считаются
в Python.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Integer, String, and_, cast, literal, null, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.database.crud.transaction import REAL_PAYMENT_METHODS
from app.database.models import (
    PaymentMethod,
    ReferralEarning,
    ReferralRewardType,
    Transaction,
    TransactionType,
    WithdrawalRequest,
)
from app.services.referral_commission_ledger import RESTORE_EXTERNAL_ID_PREFIX, REVERSAL_EXTERNAL_ID_PREFIX


TEST_EARNING_REASON = 'test_earning'
# Списание при одобрении заявки, созданной до удержания (текст не менялся с появления вывода).
LEGACY_WITHDRAWAL_DESCRIPTION_PREFIX = 'Вывод реферального баланса'
# Награды рефереру, записанные как DEPOSIT без метода оплаты до перехода на REFERRAL_REWARD.
LEGACY_COMMISSION_DESCRIPTION_PREFIXES = (
    'Комиссия ',
    'Бонус за первое пополнение реферала',
    'Реферальная награда за первую покупку',
)
# Бонус самому приглашённому (REFERRAL_REWARD без строки referral_earnings) — свои деньги.
REFEREE_BONUS_DESCRIPTION_PREFIXES = (
    'Бонус по реферальной программе',
    'Бонус за первое пополнение по реферальной программе',
    'Восстановленный бонус за первое пополнение',
)
# Возврат за спин колеса — свои деньги, а не откат покупки с баланса.
WHEEL_REFUND_DESCRIPTION_PREFIX = 'Возврат за спин колеса'

EARNING_KIND = 0
TRANSACTION_KIND = 1

_EARNING_ROW = 'referral_earning'
_PROVIDER_METHODS = frozenset(REAL_PAYMENT_METHODS)
_BALANCE_DEBIT_TYPES = frozenset(
    {TransactionType.SUBSCRIPTION_PAYMENT.value, TransactionType.GIFT_PAYMENT.value, TransactionType.WITHDRAWAL.value}
)
_PURCHASE_TYPES = frozenset({TransactionType.SUBSCRIPTION_PAYMENT.value, TransactionType.GIFT_PAYMENT.value})
_IGNORED_TYPES = frozenset({TransactionType.REFERRAL_REWARD.value, TransactionType.FAILED_REFUND.value})
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class LedgerRow:
    """Строка хронологии: транзакция кошелька или реферальное начисление."""

    kind: int  # EARNING_KIND или TRANSACTION_KIND
    id: int
    ts: datetime | None
    type: str
    amount: int
    method: str | None = None
    note: str | None = None
    hold_request_id: int | None = None
    release_request_id: int | None = None
    external_id: str | None = None  # транзакция: сторно и его возврат ссылаются на платёж
    source_id: int | None = None  # начисление: платёж-источник
    reversed_at: datetime | None = None  # начисление: когда сторнировано


@dataclass(frozen=True)
class ReferralLedger:
    """Остаток реферального дохода в кошельке после всех движений."""

    matured: int = 0  # можно выводить
    maturing: int = 0  # ещё созревает
    spent_from_referral: int = 0  # сколько реферального дохода ушло на траты
    debt: int = 0  # списано сверх истории и ещё не погашено поступлениями


class _Lot:
    """Партия реферального дохода (или её часть)."""

    __slots__ = ('amount', 'earning_id', 'reversed_at', 'source_id', 'ts')

    def __init__(
        self, amount: int, ts: datetime | None, earning_id: int, source_id: int | None, reversed_at: datetime | None
    ) -> None:
        self.amount = amount
        self.ts = ts
        self.earning_id = earning_id
        self.source_id = source_id
        # Когда начисление сторнировано (None — действует). Частичный возврат
        # сторнирует платёж несколько раз: каждое сторно снимает только своё.
        self.reversed_at = reversed_at

    @property
    def reversed(self) -> bool:
        return self.reversed_at is not None

    def part(self, amount: int) -> _Lot:
        return _Lot(amount, self.ts, self.earning_id, self.source_id, self.reversed_at)


@dataclass
class _Debit:
    """Что взяло списание: свои деньги, партии и непокрытый остаток (долг)."""

    from_own: int
    taken: list[_Lot]
    missing: int


def _key(ts: datetime | None) -> datetime:
    if ts is None:
        return _EPOCH
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)


def _lot_key(lot: _Lot) -> datetime:
    return _key(lot.ts)


def _take(lots: list[_Lot], amount: int) -> tuple[list[_Lot], int]:
    """Забирает ``amount`` из партий, начиная со старых; возвращает взятое и недостачу."""
    taken: list[_Lot] = []
    used = 0
    while amount > 0 and used < len(lots):
        lot = lots[used]
        part = min(lot.amount, amount)
        lot.amount -= part
        amount -= part
        taken.append(lot.part(part))
        if lot.amount == 0:
            used += 1
    del lots[:used]
    return taken, amount


def _source_of(external_id: str | None, prefix: str) -> int | None:
    if not external_id or not external_id.startswith(prefix):
        return None
    try:
        return int(external_id[len(prefix) :])
    except ValueError:
        return None


def walk_referral_ledger(
    rows: Iterable[LedgerRow],
    *,
    hold_days: int,
    now: datetime | None = None,
    excluding_request_id: int | None = None,
) -> ReferralLedger:
    """Проходит хронологию и возвращает остаток реферальной корзины (чистая функция).

    ``rows`` — в порядке хронологии (время, начисление раньше транзакции, id).
    ``excluding_request_id`` — заявка, которую считать несуществующей: её удержание
    и возврат удержания пропускаются.
    """
    rows = list(rows)
    own = 0
    debt = 0
    lots: list[_Lot] = []  # от старых к новым
    held: dict[int, _Debit] = {}
    spent_from_referral = 0
    # Последняя покупка с баланса и то, что она взяла.
    last_purchase: tuple[int, _Debit] | None = None

    # Сторно, после которого был возврат сторно того же платежа, не учитывается —
    # вместе с самим возвратом.
    last_restore: dict[int, int] = {}
    for index, row in enumerate(rows):
        source = _source_of(row.external_id, RESTORE_EXTERNAL_ID_PREFIX)
        if row.kind == TRANSACTION_KIND and source is not None:
            last_restore[source] = index
    # Сторнированные начисления снимаются не позже момента сторно.
    markers = sorted(
        (_key(row.reversed_at), row.id)
        for row in rows
        if row.kind == EARNING_KIND and row.reversed_at is not None and row.note != TEST_EARNING_REASON
    )
    next_marker = 0

    def settle_debt() -> None:
        """Гасит долг: сначала реферальными партиями (от старых), затем своими деньгами."""
        nonlocal own, debt, spent_from_referral
        if debt <= 0:
            return
        taken, rest = _take(lots, debt)
        spent_from_referral += sum(lot.amount for lot in taken)
        from_own = min(own, rest)
        own -= from_own
        debt = rest - from_own

    def debit_own_first(amount: int) -> _Debit:
        nonlocal own, debt, spent_from_referral
        settle_debt()
        from_own = min(own, amount)
        own -= from_own
        taken, missing = _take(lots, amount - from_own)
        spent_from_referral += sum(lot.amount for lot in taken)
        debt += missing
        return _Debit(from_own, taken, missing)

    def debit_referral_first(amount: int) -> _Debit:
        nonlocal own, debt
        settle_debt()
        taken, rest = _take(lots, amount)
        from_own = min(own, rest)
        own -= from_own
        debt += rest - from_own
        return _Debit(from_own, taken, rest - from_own)

    def restore(debit: _Debit) -> None:
        nonlocal own, debt
        own += debit.from_own
        for lot in debit.taken:
            bisect.insort(lots, lot, key=_lot_key)
        cancelled = min(debt, debit.missing)
        debt -= cancelled
        own += debit.missing - cancelled  # долг уже погашен другими деньгами — вернулись свои

    def remove_reversed(predicate) -> int:
        removed = sum(lot.amount for lot in lots if lot.reversed and predicate(lot))
        if removed:
            lots[:] = [lot for lot in lots if not (lot.reversed and predicate(lot))]
        return removed

    def apply_markers(until: datetime | None) -> None:
        nonlocal next_marker
        while next_marker < len(markers) and (until is None or markers[next_marker][0] < until):
            earning_id = markers[next_marker][1]
            remove_reversed(lambda lot, earning_id=earning_id: lot.earning_id == earning_id)
            next_marker += 1

    for index, row in enumerate(rows):
        apply_markers(_key(row.ts))
        amount = abs(int(row.amount or 0))
        if amount == 0:
            continue

        if row.kind == EARNING_KIND:
            if row.note == TEST_EARNING_REASON:
                own += amount  # тестовое начисление админа: тратить можно, выводить нельзя
            else:
                bisect.insort(lots, _Lot(amount, row.ts, row.id, row.source_id, row.reversed_at), key=_lot_key)
            continue

        previous_purchase, last_purchase = last_purchase, None

        if excluding_request_id is not None and excluding_request_id in (row.hold_request_id, row.release_request_id):
            continue
        if row.hold_request_id is not None:  # удержание под заявку
            held[row.hold_request_id] = debit_referral_first(amount)
            continue
        if row.release_request_id is not None:  # возврат удержания
            restored = held.pop(row.release_request_id, None)
            if restored is None:
                own += amount  # удержание не найдено — считаем своими, это не расширяет вывод
            else:
                restore(restored)
            continue

        if row.type == TransactionType.REFERRAL_REWARD.value:
            clawback_source = _source_of(row.external_id, REVERSAL_EXTERNAL_ID_PREFIX)
            if clawback_source is not None and int(row.amount) < 0:
                if index < last_restore.get(clawback_source, -1):
                    continue  # сторно отменено последующим возвратом
                # Сначала непотраченный остаток сторнированных партий этого платежа,
                # затем другие реферальные партии, затем свои деньги. Только партии,
                # сторнированные не позже этого сторно: частичный возврат сторнирует
                # платёж несколько раз, и следующее сторно снимет свою часть.
                clawback_at = _key(row.ts)
                remaining = remove_reversed(
                    lambda lot, source=clawback_source, at=clawback_at: (
                        lot.source_id == source and _key(lot.reversed_at) <= at
                    )
                )
                extra = amount - min(amount, remaining)
                if extra:
                    debit_referral_first(extra)
                continue
            if _source_of(row.external_id, RESTORE_EXTERNAL_ID_PREFIX) is not None:
                continue  # возврат сторно: пара с отменённым сторно
            if int(row.amount) < 0:
                debit_referral_first(amount)  # прочее списание реферального дохода
            elif (row.note or '').startswith(REFEREE_BONUS_DESCRIPTION_PREFIXES):
                own += amount
            continue
        if row.type in _IGNORED_TYPES:
            continue
        if (
            row.type == TransactionType.DEPOSIT.value
            and row.method is None
            and (row.note or '').startswith(LEGACY_COMMISSION_DESCRIPTION_PREFIXES)
        ):
            continue  # старая запись комиссии, её представляет начисление
        if row.type in _PURCHASE_TYPES and row.method in _PROVIDER_METHODS:
            continue  # оплачено у провайдера напрямую, баланс не менялся
        if (
            row.type == TransactionType.WITHDRAWAL.value
            and row.method is None
            and (row.note or '').startswith(LEGACY_WITHDRAWAL_DESCRIPTION_PREFIX)
        ):
            debit_referral_first(amount)  # одобрение старой заявки без удержания
            continue

        is_debit = (
            row.type in _BALANCE_DEBIT_TYPES
            or (row.type == TransactionType.REFUND.value and row.method in _PROVIDER_METHODS)
            or int(row.amount) < 0
        )
        if is_debit:
            debit = debit_own_first(amount)
            if row.type in _PURCHASE_TYPES:
                last_purchase = (amount, debit)
        elif (
            row.type == TransactionType.REFUND.value
            and previous_purchase is not None
            and previous_purchase[0] == amount
            and not (row.note or '').startswith(WHEEL_REFUND_DESCRIPTION_PREFIX)
        ):
            debit = previous_purchase[1]
            restore(debit)  # откат покупки
            spent_from_referral -= sum(lot.amount for lot in debit.taken)
        else:
            own += amount

    apply_markers(None)
    settle_debt()
    remove_reversed(lambda _lot: True)  # сторнированное без события сторно не выводится

    if hold_days <= 0:
        return ReferralLedger(
            matured=sum(lot.amount for lot in lots), spent_from_referral=spent_from_referral, debt=debt
        )

    cutoff = (now or datetime.now(UTC)) - timedelta(days=hold_days)
    matured = sum(lot.amount for lot in lots if lot.ts is None or _key(lot.ts) <= cutoff)
    maturing = sum(lot.amount for lot in lots) - matured
    return ReferralLedger(matured=matured, maturing=maturing, spent_from_referral=spent_from_referral, debt=debt)


async def load_ledger_rows(db: AsyncSession, user_id: int) -> list[LedgerRow]:
    """Хронология кошелька и денежных начислений пользователя — одним запросом."""
    hold_request = aliased(WithdrawalRequest)
    release_request = aliased(WithdrawalRequest)
    timestamp_type = Transaction.__table__.c.created_at.type
    transactions = (
        select(
            literal(TRANSACTION_KIND, Integer).label('kind'),
            Transaction.id.label('id'),
            Transaction.created_at.label('ts'),
            Transaction.type.label('type'),
            Transaction.amount_kopeks.label('amount'),
            Transaction.payment_method.label('method'),
            Transaction.description.label('note'),
            hold_request.id.label('hold_request_id'),
            release_request.id.label('release_request_id'),
            Transaction.external_id.label('external_id'),
            cast(null(), Integer).label('source_id'),
            cast(null(), timestamp_type).label('reversed_at'),
        )
        .select_from(Transaction)
        .outerjoin(hold_request, hold_request.hold_transaction_id == Transaction.id)
        .outerjoin(release_request, release_request.release_transaction_id == Transaction.id)
        .where(
            Transaction.user_id == user_id,
            or_(
                Transaction.is_completed.is_(True),
                # Покупка в оформлении заказа: баланс списан вместе с незавершённой строкой.
                and_(
                    Transaction.type.in_(_PURCHASE_TYPES),
                    or_(
                        Transaction.payment_method.is_(None),
                        Transaction.payment_method == PaymentMethod.BALANCE.value,
                    ),
                ),
            ),
        )
    )
    earnings = select(
        literal(EARNING_KIND, Integer),
        ReferralEarning.id,
        ReferralEarning.created_at,
        literal(_EARNING_ROW, String(50)),
        ReferralEarning.amount_kopeks,
        cast(null(), String(50)),
        ReferralEarning.reason,
        cast(null(), Integer),
        cast(null(), Integer),
        cast(null(), String(255)),
        ReferralEarning.source_transaction_id,
        ReferralEarning.reversed_at,
    ).where(
        ReferralEarning.user_id == user_id,
        ReferralEarning.reward_type == ReferralRewardType.MONEY.value,
        ReferralEarning.amount_kopeks > 0,
    )
    timeline = union_all(transactions, earnings).subquery()
    result = await db.execute(select(timeline).order_by(timeline.c.ts.nulls_first(), timeline.c.kind, timeline.c.id))
    return [LedgerRow(*row) for row in result.all()]


async def compute_referral_ledger(
    db: AsyncSession, user_id: int, *, hold_days: int, excluding_request_id: int | None = None
) -> ReferralLedger:
    return walk_referral_ledger(
        await load_ledger_rows(db, user_id), hold_days=hold_days, excluding_request_id=excluding_request_id
    )
