"""Начисление билетов за реальные платежи: быстрый путь после commit платежа и сверка.

Билеты — не деньги. Начисление идёт в СВОЕЙ сессии, отдельной транзакцией на
каждый розыгрыш, и не может откатить или задержать зачисление платежа.
Идемпотентность держит ``UNIQUE (raffle_id, source_key)``: быстрый путь и сверка
вместе дают ровно одно начисление на пару (розыгрыш, платёж).

Блокировки: розыгрыш ``FOR SHARE`` (конфликтует только с заморозкой
``FOR UPDATE``). ``User`` и ``Subscription`` не блокируются, порядок
User → Subscription не затрагивается. С лимитом билетов на участника после
розыгрыша берётся advisory-лок (розыгрыш, участник) — см. ``remaining_capacity``.
"""

from __future__ import annotations

import asyncio
import time as _time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import and_, exists, func, insert, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    GuestPurchase,
    Raffle,
    RaffleParticipation,
    RafflePaymentAward,
    RaffleThreshold,
    RaffleTicket,
    Transaction,
    User,
    UserStatus,
)

from . import profile as profile_service
from .classifier import (
    ELIGIBLE_GIFT_STATUSES,
    ELIGIBLE_TRANSACTION_TYPES,
    REAL_PAYMENT_METHODS,
    PaymentFacts,
    facts_from_guest_gift,
    facts_from_transaction,
    in_accrual_gap,
    in_accrual_window,
    method_excluded,
    parse_gaps,
    pick_threshold,
    recurrent_transaction_clause,
    reissued_credit_clause,
    resolve_gift_method,
    transaction_is_candidate,
)
from .codes import generate_public_code
from .constants import (
    AWARD_ACTIVE,
    AWARD_LATE,
    CAPPED_TICKET_STATUSES,
    NOTIFY_PROFILE_MISSING,
    NOTIFY_TICKETS_ACCRUED,
    RAFFLE_ACTIVE,
    RAFFLE_FROZEN,
    TICKET_BURNED,
    TICKET_PENDING_PROFILE,
)
from .db import insert_ignore
from .queue import accrual_tag, enqueue
from .test_payments import admin_test_payment_clause


logger = structlog.get_logger(__name__)

# Окно поиска по created_at для индекса ix_transactions_type_method_created:
# счёт создаётся раньше оплаты (YooKassa пишет в created_at создание счёта).
# Запас — длина периода начисления, но не меньше 3 и не больше 90 дней: счёт,
# выставленный до старта и оплаченный в периоде, тоже находится. Выборка идёт
# пачками по id (RECONCILE_BATCH), поэтому длинный период не грузит память.
RECONCILE_CREATED_LOOKBACK_MIN = timedelta(days=3)
RECONCILE_CREATED_LOOKBACK_MAX = timedelta(days=90)


def reconcile_created_lookback(starts_at: datetime, ends_at: datetime) -> timedelta:
    return min(RECONCILE_CREATED_LOOKBACK_MAX, max(RECONCILE_CREATED_LOOKBACK_MIN, ends_at - starts_at))


RECONCILE_BATCH = 500
_ACCRUING_STATUSES = (RAFFLE_ACTIVE, RAFFLE_FROZEN)


@dataclass(slots=True)
class AccrualOutcome:
    raffle_id: int
    user_id: int
    award_id: int
    tickets_count: int
    ticket_status: str | None
    late: bool


# --- Кэш «есть ли вообще розыгрыш с начислением» для быстрого пути --------------

_CACHE_TTL_SECONDS = 30.0
_accruing_cache: dict[str, Any] = {'expires': 0.0, 'value': True}
_background_tasks: set[asyncio.Task] = set()
# Фоновые начисления после платежей: не больше трёх одновременно, чтобы всплеск
# оплат не забрал весь пул соединений БД. Остальные ждут слота.
_background_slots = asyncio.Semaphore(3)


def set_accruing_cache(value: bool) -> None:
    _accruing_cache['value'] = bool(value)
    _accruing_cache['expires'] = _time.monotonic() + _CACHE_TTL_SECONDS


def _cache_says_nothing_to_do() -> bool:
    return _accruing_cache['expires'] > _time.monotonic() and not _accruing_cache['value']


async def any_accruing_raffle(db: AsyncSession) -> bool:
    found = await db.scalar(
        select(Raffle.id).where(Raffle.status.in_(_ACCRUING_STATUSES), Raffle.is_published.is_(True)).limit(1)
    )
    set_accruing_cache(found is not None)
    return found is not None


# --- Ядро: одно начисление в один розыгрыш -------------------------------------


async def load_thresholds(db: AsyncSession, raffle_id: int) -> list[tuple[int, int]]:
    rows = await db.execute(
        select(RaffleThreshold.min_amount_kopeks, RaffleThreshold.tickets_count).where(
            RaffleThreshold.raffle_id == raffle_id
        )
    )
    return [(int(amount), int(tickets)) for amount, tickets in rows.all()]


async def _issue_tickets(
    db: AsyncSession, raffle_id: int, award_id: int, user_id: int, count: int, status: str, now: datetime
) -> None:
    codes: set[str] = set()
    while len(codes) < count:
        batch = {generate_public_code() for _ in range(count - len(codes))}
        taken = set(
            (await db.execute(select(RaffleTicket.public_code).where(RaffleTicket.public_code.in_(batch))))
            .scalars()
            .all()
        )
        codes |= batch - taken
    await db.execute(
        insert(RaffleTicket),
        [
            {
                'public_code': code,
                'raffle_id': raffle_id,
                'origin_raffle_id': raffle_id,
                'award_id': award_id,
                'user_id': user_id,
                'status': status,
                'issued_at': now,
                'status_changed_at': now,
            }
            for code in sorted(codes)
        ],
    )


async def _transaction_payable_amount(db: AsyncSession, transaction_id: int, *, lock: bool) -> int | None:
    """Перепроверка платежа под блокировкой: он не удалён и не оспорен.

    Возвращает сумму, за которую положены билеты: платёж минус уже возвращённое
    провайдером (частичный возврат), или ``None``, если билетов не положено.

    ``FOR SHARE`` ждёт возврат или оспаривание, которые держат строку
    ``FOR NO KEY UPDATE``. Они сами пишут «надгробное» аннулированное начисление,
    поэтому после их commit вставка ниже упрётся в UNIQUE и билетов не будет.
    В режиме заморозки (``lock=False``) строку не блокируем: заморозка держит
    розыгрыш ``FOR UPDATE``, а возврат ждёт его ``FOR SHARE`` — встречная
    блокировка транзакции дала бы взаимоблокировку. Возврат, пришедший после
    commit заморозки, сам аннулирует начисленное.
    """
    query = select(Transaction.disputed_at, Transaction.amount_kopeks, Transaction.refunded_kopeks).where(
        Transaction.id == transaction_id
    )
    if lock:
        query = query.with_for_update(read=True)
    row = (await db.execute(query)).first()
    if row is None or row.disputed_at is not None:
        return None
    return max(0, abs(int(row.amount_kopeks or 0)) - int(row.refunded_kopeks or 0))


async def _ensure_participation(db: AsyncSession, raffle_id: int, user_id: int, now: datetime) -> None:
    await insert_ignore(
        db,
        RaffleParticipation.__table__,
        {'raffle_id': raffle_id, 'user_id': user_id, 'created_at': now},
        conflict_columns=['raffle_id', 'user_id'],
        returning=None,
    )


async def held_tickets(db: AsyncSession, raffle_id: int, user_id: int) -> int:
    """Билеты участника, которые идут в лимит: активные, ждущие анкеты и выигравшие."""
    return int(
        await db.scalar(
            select(func.count(RaffleTicket.id)).where(
                RaffleTicket.raffle_id == raffle_id,
                RaffleTicket.user_id == user_id,
                RaffleTicket.status.in_(CAPPED_TICKET_STATUSES),
            )
        )
        or 0
    )


# Пространство ключей advisory-локов лимита (старший байт «R»); с двухключевыми
# локами grace (pg_advisory_xact_lock(int, int)) PostgreSQL их не пересекает.
_CAP_LOCK_NAMESPACE = 0x52 << 56


def cap_lock_key(raffle_id: int, user_id: int) -> int:
    return _CAP_LOCK_NAMESPACE | ((raffle_id & 0xFFFFFF) << 32) | (user_id & 0xFFFFFFFF)


async def remaining_capacity(db: AsyncSession, raffle: Raffle, user_id: int, now: datetime) -> int:
    """Сколько ещё билетов можно выдать участнику (лимит розыгрыша, решение владельца №18).

    Конкурентные начисления одному участнику сериализуются транзакционным
    advisory-локом (raffle, user), который берётся ПОСЛЕ розыгрыша ``FOR SHARE``
    (или ``FOR UPDATE`` у заморозки) и больше никем: цикла блокировок нет.
    Строку участия не блокируем — её держит ``accept_rules`` до розыгрыша.
    """
    await db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': cap_lock_key(raffle.id, user_id)})
    return max(0, int(raffle.max_tickets_per_user) - await held_tickets(db, raffle.id, user_id))


async def is_admin_test_transaction(db: AsyncSession, transaction_id: int) -> bool:
    """Тестовый платёж админа из настроек бота — билетов нет никогда (решение владельца)."""
    found = await db.scalar(select(Transaction.id).where(Transaction.id == transaction_id, admin_test_payment_clause()))
    return found is not None


async def is_recurrent_transaction(db: AsyncSession, transaction_id: int) -> bool:
    found = await db.scalar(
        select(Transaction.id).where(Transaction.id == transaction_id, recurrent_transaction_clause())
    )
    return found is not None


async def accrue_facts(
    db: AsyncSession, raffle_id: int, facts: PaymentFacts, *, lock: bool = True
) -> AccrualOutcome | None:
    """Начисляет билеты за платёж в один розыгрыш. Без commit.

    ``lock=False`` — вызывающий уже держит розыгрыш (заморозка, ``FOR UPDATE``).
    Возвращает ``None``, если платёж не даёт билетов или уже учтён.
    """
    query = select(Raffle).where(Raffle.id == raffle_id).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update(read=True)
    raffle = await db.scalar(query)
    if raffle is None or not raffle.is_published or raffle.status not in _ACCRUING_STATUSES:
        return None
    if not in_accrual_window(raffle.accrual_starts_at, raffle.accrual_ends_at, facts.paid_at):
        return None
    if method_excluded(raffle.excluded_payment_methods, facts.payment_method):
        return None
    thresholds = await load_thresholds(db, raffle.id)
    picked = pick_threshold(thresholds, facts.amount_kopeks)
    if picked is None:
        return None
    if facts.transaction_id is not None:
        payable = await _transaction_payable_amount(db, facts.transaction_id, lock=lock)
        if payable is None:
            return None
        if payable < facts.amount_kopeks:
            # Частичный возврат до начисления: билеты — по остатку платежа.
            picked = pick_threshold(thresholds, payable)
            if picked is None:
                return None
    elif facts.guest_purchase_id is not None:
        # Подарок: остаток перечитывается под блокировкой строки покупки — той же, что берёт
        # возврат (FOR UPDATE): возврат либо уже учтён здесь, либо пересчитает начисление.
        query = select(GuestPurchase.amount_kopeks, GuestPurchase.refunded_kopeks).where(
            GuestPurchase.id == facts.guest_purchase_id
        )
        if lock:
            query = query.with_for_update(read=True)
        row = (await db.execute(query)).first()
        if row is None:
            return None
        payable = max(0, abs(int(row.amount_kopeks or 0)) - int(row.refunded_kopeks or 0))
        if payable < facts.amount_kopeks:
            picked = pick_threshold(thresholds, payable)
            if picked is None:
                return None

    if in_accrual_gap(raffle.accrual_gaps, facts.paid_at):
        # Розыгрыш был снят с публикации без догонки (решение владельца №17).
        return None
    if (
        not raffle.count_recurrent_payments
        and facts.transaction_id is not None
        and await is_recurrent_transaction(db, facts.transaction_id)
    ):
        # Автосписание провайдера, а розыгрыш их не учитывает (решение владельца №2).
        return None

    # Поздний платёж (после заморозки): билеты выпускаются сразу сгоревшими и
    # никуда не переносятся (решение владельца №7).
    late = raffle.status == RAFFLE_FROZEN
    now = datetime.now(UTC)
    tickets = picked[1]
    if raffle.max_tickets_per_user:
        tickets = min(tickets, await remaining_capacity(db, raffle, facts.user_id, now))
    award_id = await insert_ignore(
        db,
        RafflePaymentAward.__table__,
        {
            'raffle_id': raffle.id,
            'user_id': facts.user_id,
            'source_kind': facts.source_kind,
            'source_key': facts.source_key,
            'transaction_id': facts.transaction_id,
            'guest_purchase_id': facts.guest_purchase_id,
            'payment_method': facts.payment_method,
            'amount_kopeks': facts.amount_kopeks,
            'paid_at': facts.paid_at,
            'threshold_min_kopeks': picked[0],
            'thresholds_snapshot': [[amount, count] for amount, count in sorted(thresholds)],
            'tickets_count': tickets,
            'status': AWARD_LATE if late else AWARD_ACTIVE,
            'created_at': now,
        },
        conflict_columns=['raffle_id', 'source_key'],
    )
    if award_id is None:
        return None
    if late:
        if tickets:
            await _issue_tickets(db, raffle.id, award_id, facts.user_id, tickets, TICKET_BURNED, now)
        logger.info(
            'Платёж дошёл после заморозки, билеты сгорели', raffle_id=raffle.id, award_id=award_id, tickets=tickets
        )
        return AccrualOutcome(raffle.id, facts.user_id, award_id, tickets, TICKET_BURNED, late=True)
    if not tickets:
        logger.info('Лимит билетов на участника исчерпан', raffle_id=raffle.id, user_id=facts.user_id)
        return AccrualOutcome(raffle.id, facts.user_id, award_id, 0, None, late=False)

    complete = await profile_service.is_complete_for(db, raffle, facts.user_id)
    status = profile_service.initial_ticket_status(raffle, complete)
    await _issue_tickets(db, raffle.id, award_id, facts.user_id, tickets, status, now)
    await _ensure_participation(db, raffle.id, facts.user_id, now)
    await enqueue(db, raffle.id, facts.user_id, NOTIFY_TICKETS_ACCRUED, accrual_tag(now))
    if status == TICKET_PENDING_PROFILE:
        await enqueue(db, raffle.id, facts.user_id, NOTIFY_PROFILE_MISSING, 'pm:first')
    logger.info(
        'Начислены билеты розыгрыша',
        raffle_id=raffle.id,
        user_id=facts.user_id,
        award_id=award_id,
        tickets_count=tickets,
        ticket_status=status,
    )
    return AccrualOutcome(raffle.id, facts.user_id, award_id, tickets, status, late=False)


async def candidate_raffle_ids(db: AsyncSession, paid_at: datetime) -> list[int]:
    rows = await db.execute(
        select(Raffle.id)
        .where(
            Raffle.status.in_(_ACCRUING_STATUSES),
            Raffle.is_published.is_(True),
            Raffle.accrual_starts_at <= paid_at,
            Raffle.accrual_ends_at > paid_at,
        )
        .order_by(Raffle.id)
    )
    return list(rows.scalars().all())


async def _accrue_everywhere(db: AsyncSession, facts: PaymentFacts) -> list[AccrualOutcome]:
    """Пересекающиеся розыгрыши: каждый по своим порогам, отдельной транзакцией."""
    outcomes: list[AccrualOutcome] = []
    for raffle_id in await candidate_raffle_ids(db, facts.paid_at):
        try:
            outcome = await accrue_facts(db, raffle_id, facts)
            await db.commit()
        except Exception as error:
            await db.rollback()
            logger.warning(
                'Не удалось начислить билеты, догонит сверка',
                raffle_id=raffle_id,
                source_key=facts.source_key,
                error=str(error),
            )
            continue
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes


async def accrue_transaction(db: AsyncSession, transaction_id: int) -> list[AccrualOutcome]:
    """Быстрый путь для одной транзакции (своя сессия вызывающего, коммиты внутри)."""
    from app.services.referral_commission_ledger import is_test_payment_transaction

    transaction = await db.get(Transaction, transaction_id, populate_existing=True)
    facts = facts_from_transaction(transaction) if transaction is not None else None
    if facts is None or await is_test_payment_transaction(db, transaction_id):
        return []
    if await is_admin_test_transaction(db, transaction_id):
        return []
    return await _accrue_everywhere(db, facts)


async def resolve_gift_buyer(db: AsyncSession, purchase: GuestPurchase) -> int | None:
    """Зарегистрированный покупатель подарка (решение владельца, утро 24.12).

    Вошёл в кабинет — ``buyer_user_id``. Купил с лендинга без входа — аккаунт с
    ПОДТВЕРЖДЁННЫМ email покупателя (без учёта регистра): ровно одно совпадение,
    аккаунт не удалён и создан не позже оплаты (регистрация после покупки билетов
    задним числом не даёт — решение №3). Ник Telegram не используется: это
    свободный текст, ник могут сменить и занять. Иначе ``None``.
    """
    if purchase.buyer_user_id is not None:
        return purchase.buyer_user_id
    value = (purchase.contact_value or '').strip()
    if purchase.contact_type != 'email' or not value or purchase.paid_at is None:
        return None
    from app.services.rbac_bootstrap_service import has_proven_email

    users = (
        (
            await db.execute(
                select(User)
                .where(
                    func.lower(User.email) == value.lower(),
                    User.status != UserStatus.DELETED.value,
                    User.created_at <= purchase.paid_at,
                )
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    # Два аккаунта на один адрес — неоднозначно; неподтверждённый ящик — как в
    # доставке покупок (email_belongs_to_unconfirmed_account): не наш покупатель.
    if len(users) != 1 or not has_proven_email(users[0]):
        return None
    return users[0].id


async def accrue_guest_gift(db: AsyncSession, purchase_id: int) -> list[AccrualOutcome]:
    purchase = await db.get(GuestPurchase, purchase_id, populate_existing=True)
    buyer = await resolve_gift_buyer(db, purchase) if purchase is not None else None
    facts = facts_from_guest_gift(purchase, buyer) if purchase is not None else None
    if facts is None:
        return []
    return await _accrue_everywhere(db, facts)


# --- Быстрый путь из платёжного кода --------------------------------------------


def _spawn(coro) -> None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _accrue_transaction_bg(transaction_id: int) -> None:
    from app.database.database import AsyncSessionLocal

    try:
        async with _background_slots, AsyncSessionLocal() as db:
            if not await any_accruing_raffle(db):
                return
            await accrue_transaction(db, transaction_id)
    except Exception as error:
        logger.warning('Фоновое начисление билетов не удалось', transaction_id=transaction_id, error=str(error))


async def _accrue_gift_bg(purchase_id: int) -> None:
    from app.database.database import AsyncSessionLocal

    try:
        async with _background_slots, AsyncSessionLocal() as db:
            if not await any_accruing_raffle(db):
                return
            await accrue_guest_gift(db, purchase_id)
    except Exception as error:
        logger.warning('Фоновое начисление билетов за подарок не удалось', purchase_id=purchase_id, error=str(error))


def notify_real_payment(transaction: Any) -> None:
    """Вызывается ПОСЛЕ commit платежа. Дёшево отсекает неподходящее и ставит фоновую задачу.

    Никогда не бросает исключений: сбой модуля не должен влиять на платёж.
    """
    try:
        from app.config import settings

        if not settings.RAFFLES_ENABLED or _cache_says_nothing_to_do():
            return
        transaction_id = getattr(transaction, 'id', None)
        if transaction_id is None or not transaction_is_candidate(transaction):
            return
        _spawn(_accrue_transaction_bg(int(transaction_id)))
    except Exception as error:
        logger.warning('Хук розыгрыша после платежа не сработал', error=str(error))


def notify_guest_gift(purchase_id: int | None) -> None:
    """После PAID гостевого подарка (commit уже сделан)."""
    try:
        from app.config import settings

        if purchase_id is None or not settings.RAFFLES_ENABLED or _cache_says_nothing_to_do():
            return
        _spawn(_accrue_gift_bg(int(purchase_id)))
    except Exception as error:
        logger.warning('Хук розыгрыша после подарка не сработал', error=str(error))


# --- Сверка ---------------------------------------------------------------------


def _allowed_methods(raffle: Raffle) -> list[str]:
    excluded = set(raffle.excluded_payment_methods or ())
    return [method for method in REAL_PAYMENT_METHODS if method not in excluded]


def _transaction_filters(raffle: Raffle, starts_at: datetime, ends_at: datetime, min_amount: int) -> list[Any]:
    """Условия сверки по ``transactions``: §4.1, окно, порог, ещё не учтены в розыгрыше."""
    paid_at = func.coalesce(Transaction.completed_at, Transaction.created_at)
    filters = [
        Transaction.type.in_(ELIGIBLE_TRANSACTION_TYPES),
        Transaction.payment_method.in_(_allowed_methods(raffle)),
        Transaction.is_completed.is_(True),
        Transaction.created_at >= starts_at - reconcile_created_lookback(starts_at, ends_at),
        paid_at >= starts_at,
        paid_at < ends_at,
        func.abs(Transaction.amount_kopeks) - Transaction.refunded_kopeks >= min_amount,
        Transaction.disputed_at.is_(None),
        ~reissued_credit_clause(),
        ~admin_test_payment_clause(),
        ~exists().where(
            RafflePaymentAward.raffle_id == raffle.id,
            RafflePaymentAward.transaction_id == Transaction.id,
        ),
    ]
    for gap_start, gap_end in parse_gaps(raffle.accrual_gaps):
        filters.append(~and_(paid_at >= gap_start, paid_at < gap_end))
    if not raffle.count_recurrent_payments:
        filters.append(~recurrent_transaction_clause())
    return filters


def _gift_filters(raffle: Raffle, starts_at: datetime, ends_at: datetime, min_amount: int) -> list[Any]:
    filters = [
        GuestPurchase.is_gift.is_(True),
        or_(GuestPurchase.buyer_user_id.is_not(None), GuestPurchase.contact_type == 'email'),
        GuestPurchase.status.in_(ELIGIBLE_GIFT_STATUSES),
        GuestPurchase.paid_at >= starts_at,
        GuestPurchase.paid_at < ends_at,
        GuestPurchase.amount_kopeks - GuestPurchase.refunded_kopeks >= min_amount,
        ~exists().where(
            RafflePaymentAward.raffle_id == raffle.id,
            RafflePaymentAward.guest_purchase_id == GuestPurchase.id,
        ),
    ]
    for gap_start, gap_end in parse_gaps(raffle.accrual_gaps):
        filters.append(~and_(GuestPurchase.paid_at >= gap_start, GuestPurchase.paid_at < gap_end))
    return filters


async def count_missed_payments(db: AsyncSession, raffle: Raffle, starts_at: datetime, ends_at: datetime) -> int:
    """Сколько платежей окна ещё не учтено в розыгрыше (оценка для диалога «догонять?»).

    Порог — минимальный из порогов розыгрыша; тестовые платежи и исключённые
    методы подарков не вычитаются, поэтому число — верхняя оценка.
    """
    thresholds = await load_thresholds(db, raffle.id)
    starts_at = max(starts_at, raffle.accrual_starts_at)
    ends_at = min(ends_at, raffle.accrual_ends_at)
    if not thresholds or ends_at <= starts_at:
        return 0
    min_amount = min(amount for amount, _ in thresholds)
    transactions = await db.scalar(
        select(func.count(Transaction.id)).where(*_transaction_filters(raffle, starts_at, ends_at, min_amount))
    )
    gifts = await db.scalar(
        select(func.count(GuestPurchase.id)).where(*_gift_filters(raffle, starts_at, ends_at, min_amount))
    )
    return int(transactions or 0) + int(gifts or 0)


async def reconcile_raffle(db: AsyncSession, raffle: Raffle, *, locked: bool = False) -> int:
    """Догоняет пропущенные платежи периода. Возвращает число новых начислений.

    ``locked=False`` (цикл сервиса): каждое начисление — своя транзакция с commit.
    ``locked=True`` (заморозка): вызывающий держит ``FOR UPDATE`` и коммитит сам.
    """
    from app.services.referral_commission_ledger import is_test_payment_transaction

    thresholds = await load_thresholds(db, raffle.id)
    if not thresholds or not raffle.is_published:
        return 0
    min_amount = min(amount for amount, _ in thresholds)
    starts_at, ends_at = raffle.accrual_starts_at, raffle.accrual_ends_at
    transaction_filters = _transaction_filters(raffle, starts_at, ends_at, min_amount)
    gift_filters = _gift_filters(raffle, starts_at, ends_at, min_amount)
    created = 0

    async def _apply(facts: PaymentFacts) -> None:
        nonlocal created
        if locked:
            outcome = await accrue_facts(db, raffle.id, facts, lock=False)
        else:
            try:
                outcome = await accrue_facts(db, raffle.id, facts)
                await db.commit()
            except Exception as error:
                await db.rollback()
                logger.warning(
                    'Сверка: начисление не удалось', raffle_id=raffle.id, source_key=facts.source_key, error=str(error)
                )
                return
        if outcome is not None:
            created += 1

    last_id = 0
    while True:
        rows = (
            (
                await db.execute(
                    select(Transaction)
                    .where(Transaction.id > last_id, *transaction_filters)
                    .order_by(Transaction.id)
                    .limit(RECONCILE_BATCH)
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            break
        facts_batch = []
        for transaction in rows:
            last_id = transaction.id
            facts = facts_from_transaction(transaction)
            if facts is None or await is_test_payment_transaction(db, transaction.id):
                continue
            facts_batch.append(facts)
        for facts in facts_batch:
            await _apply(facts)
        if len(rows) < RECONCILE_BATCH:
            break

    last_id = 0
    while True:
        purchases = (
            (
                await db.execute(
                    select(GuestPurchase)
                    .where(GuestPurchase.id > last_id, *gift_filters)
                    .order_by(GuestPurchase.id)
                    .limit(RECONCILE_BATCH)
                )
            )
            .scalars()
            .all()
        )
        if not purchases:
            break
        facts_batch = []
        for purchase in purchases:
            last_id = purchase.id
            facts = facts_from_guest_gift(purchase, await resolve_gift_buyer(db, purchase))
            if facts is None or method_excluded(
                raffle.excluded_payment_methods, resolve_gift_method(facts.payment_method)
            ):
                continue
            facts_batch.append(facts)
        for facts in facts_batch:
            await _apply(facts)
        if len(purchases) < RECONCILE_BATCH:
            break
    return created
