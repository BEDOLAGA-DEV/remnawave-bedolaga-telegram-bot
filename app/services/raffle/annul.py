"""Аннулирование билетов при возврате или оспаривании платежа и отмена возврата.

Платёжный код (возврат Apple/Tribute/Cashera, пометка «оспорено») в своей
транзакции только пишет запрос в ``raffle_annul_requests`` (``safe_*``): он
держит ``User FOR UPDATE``, а заморозка — розыгрыш ``FOR UPDATE`` и ждёт ``User``,
так что брать строки розыгрышей там нельзя. Сами билеты аннулирует
``process_annul_requests`` после commit — фоновой задачей и в цикле сервиса.
Порядок блокировок обработчика: строка ``transactions`` (``FOR NO KEY UPDATE``)
→ розыгрыши ``FOR SHARE`` по возрастанию id → билеты и победы → строка запроса.

Для розыгрышей, в которых начисления ещё не было, пишется «надгробное»
аннулированное начисление: иначе сверка выдала бы билеты за уже возвращённый
платёж (возврат Apple/Tribute/Cashera не помечает саму транзакцию).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

import structlog
from sqlalchemy import and_, delete, exists, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    Raffle,
    RaffleAnnulRequest,
    RaffleDrawEntry,
    RafflePaymentAward,
    RafflePrize,
    RaffleTicket,
    RaffleWinner,
    Transaction,
)

from . import profile as profile_service
from .audit import append_event
from .classifier import transaction_paid_at, transaction_source_key
from .constants import (
    ANNUL_PAYMENT_DISPUTED,
    ANNUL_PAYMENT_REFUND,
    AWARD_ACTIVE,
    AWARD_ANNULLED,
    EV_REDRAW_REQUIRED,
    EV_REFUND_RESTORED,
    HANDOVER_HANDED_OVER,
    NOTIFY_TICKET_ANNULLED,
    RAFFLE_ACTIVE,
    RAFFLE_COMPLETED,
    RAFFLE_DRAFT,
    RAFFLE_FROZEN,
    SOURCE_GUEST_GIFT,
    SOURCE_TRANSACTION,
    TICKET_ANNULLED,
    TICKET_BURNED,
    TICKET_CARRIED,
    WINNER_CONFIRMED,
    WINNER_REVOKED,
)
from .db import dialect_insert, insert_ignore
from .queue import enqueue
from .side_effects import escape, notify_admin_chat, on_commit, ws_to_admins


logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class AnnulResult:
    awards_annulled: int = 0
    tickets_annulled: int = 0
    winners_revoked: list[int] = field(default_factory=list)
    tombstones: int = 0


def _winner_reason(reason: str) -> str:
    return 'payment_disputed' if reason == ANNUL_PAYMENT_DISPUTED else 'payment_refund'


async def _lock_raffles(db: AsyncSession, raffle_ids: set[int]) -> dict[int, Raffle]:
    raffles: dict[int, Raffle] = {}
    for raffle_id in sorted(raffle_ids):
        raffle = await db.scalar(
            select(Raffle)
            .where(Raffle.id == raffle_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if raffle is not None:
            raffles[raffle_id] = raffle
    return raffles


async def annul_awards(
    db: AsyncSession,
    awards: list[RafflePaymentAward],
    *,
    reason: str,
    actor_user_id: int | None = None,
    raffles: dict[int, Raffle] | None = None,
) -> AnnulResult:
    """Аннулирует начисления и все их билеты (где бы билеты ни были после переноса). Без commit."""
    result = AnnulResult()
    if not awards:
        return result
    award_ids = [award.id for award in awards]
    tickets = list(
        (
            await db.execute(
                select(RaffleTicket)
                .where(RaffleTicket.award_id.in_(award_ids))
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    raffles = await _ensure_locked(db, raffles, {award.raffle_id for award in awards} | {t.raffle_id for t in tickets})

    now = datetime.now(UTC)
    for award in awards:
        if award.status != AWARD_ANNULLED:
            award.status = AWARD_ANNULLED
            award.annulled_at = now
            award.annul_reason = reason
            result.awards_annulled += 1

    await _annul_tickets(
        db,
        tickets,
        reason=reason,
        actor_user_id=actor_user_id,
        raffles=raffles,
        notify_tag=f'ann:a{min(award_ids)}',
        result=result,
        now=now,
    )
    logger.info(
        'Билеты розыгрыша аннулированы',
        award_ids=award_ids,
        reason=reason,
        tickets_annulled=result.tickets_annulled,
        winners_revoked=len(result.winners_revoked),
    )
    return result


async def _ensure_locked(
    db: AsyncSession, raffles: dict[int, Raffle] | None, raffle_ids: set[int]
) -> dict[int, Raffle]:
    if raffles is None:
        raffles = {}
    missing = raffle_ids - set(raffles)
    if missing:
        raffles.update(await _lock_raffles(db, missing))
    return raffles


async def _annul_tickets(
    db: AsyncSession,
    tickets: list[RaffleTicket],
    *,
    reason: str,
    actor_user_id: int | None,
    raffles: dict[int, Raffle],
    notify_tag: str,
    result: AnnulResult,
    now: datetime,
) -> None:
    """Аннулирует билеты: номер в снимке становится «дырой», победа снимается. Без commit."""
    ticket_ids = [ticket.id for ticket in tickets if ticket.status != TICKET_ANNULLED]
    notify_users: dict[tuple[int, int], int] = {}
    for ticket in tickets:
        if ticket.status == TICKET_ANNULLED:
            continue
        was_burned = ticket.status == TICKET_BURNED
        ticket.status = TICKET_ANNULLED
        ticket.status_changed_at = now
        result.tickets_annulled += 1
        if was_burned:
            # Билет позднего платежа уже сгорел: участнику сообщать не о чем.
            continue
        notify_users[(ticket.raffle_id, ticket.user_id)] = notify_users.get((ticket.raffle_id, ticket.user_id), 0) + 1

    if ticket_ids:
        # Замороженный розыгрыш: номер остаётся «дырой», N и хэш не меняются.
        await db.execute(
            update(RaffleDrawEntry)
            .where(RaffleDrawEntry.ticket_id.in_(ticket_ids), RaffleDrawEntry.excluded_at.is_(None))
            .values(excluded_at=now, excluded_reason=reason)
        )
        winners = list(
            (
                await db.execute(
                    select(RaffleWinner)
                    .where(RaffleWinner.ticket_id.in_(ticket_ids), RaffleWinner.status == WINNER_CONFIRMED)
                    .order_by(RaffleWinner.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for winner in winners:
            raffle = raffles.get(winner.raffle_id)
            closed = raffle is not None and raffle.status == RAFFLE_COMPLETED
            winner.status = WINNER_REVOKED
            winner.revoked_reason = _winner_reason(reason)
            winner.revoked_at = now
            # После complete розыгрыш закрыт: победа снимается для истории, без переразыгрыша.
            winner.needs_redraw = not closed
            result.winners_revoked.append(winner.id)
            _schedule_winner_revoked_effects(
                db, winner, raffle, handed_over=winner.handover_status == HANDOVER_HANDED_OVER
            )
        await db.flush()
        for winner in winners:
            await append_event(
                db,
                winner.raffle_id,
                EV_REDRAW_REQUIRED,
                actor_user_id=actor_user_id,
                live_number=winner.live_number,
                winner_id=winner.id,
                prize_id=winner.prize_id,
                ticket_id=winner.ticket_id,
                result=winner.revoked_reason,
                details={'needs_redraw': winner.needs_redraw},
            )

    for raffle_id, user_id in notify_users.keys():
        await enqueue(db, raffle_id, user_id, NOTIFY_TICKET_ANNULLED, notify_tag)
    await db.flush()


def _schedule_winner_revoked_effects(
    db: AsyncSession, winner: RaffleWinner, raffle: Raffle | None, *, handed_over: bool
):
    raffle_id = winner.raffle_id
    prize_id = winner.prize_id
    slot_no = winner.slot_no
    live_number = winner.live_number
    needs_redraw = winner.needs_redraw

    async def effect() -> None:
        from app.config import settings
        from app.database.database import AsyncSessionLocal
        from app.localization.texts import get_texts

        await ws_to_admins(
            {
                'type': 'raffle.redraw_required',
                'raffle_id': raffle_id,
                'prize_id': prize_id,
                'slot_no': slot_no,
                'needs_redraw': needs_redraw,
            }
        )
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        async with AsyncSessionLocal() as session:
            prize = await session.get(RafflePrize, prize_id)
            current = await session.get(Raffle, raffle_id)
        from .i18n import pick_text

        prize_title = pick_text(prize.title_i18n if prize else None, settings.DEFAULT_LANGUAGE) or f'#{prize_id}'
        raffle_title = pick_text(current.title_i18n if current else None, settings.DEFAULT_LANGUAGE) or f'#{raffle_id}'
        key = 'RAFFLE_ADMIN_PRIZE_HANDED_OVER_REFUNDED' if handed_over else 'RAFFLE_ADMIN_REDRAW_REQUIRED'
        await notify_admin_chat(
            texts.t(key).format(
                raffle=escape(raffle_title),
                prize=escape(prize_title),
                slot=slot_no,
                number=live_number,
            )
        )

    on_commit(db, effect)


async def annul_for_transaction(
    db: AsyncSession, transaction_id: int, *, reason: str, actor_user_id: int | None = None
) -> AnnulResult:
    """Аннулирует билеты платежа во всех розыгрышах и ставит «надгробия». Без commit.

    Частичный возврат (``refunded_kopeks`` меньше платежа, платёж не оспорен) не
    аннулирует всё, а пересчитывает билеты по остатку — ``_trim_for_partial_refund``.
    """
    transaction = await db.scalar(
        select(Transaction)
        .where(Transaction.id == transaction_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if transaction is None:
        return AnnulResult()
    awards = list(
        (
            await db.execute(
                select(RafflePaymentAward)
                .where(RafflePaymentAward.transaction_id == transaction_id)
                .order_by(RafflePaymentAward.id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    paid_at = transaction_paid_at(transaction)
    window_raffle_ids: set[int] = set()
    if paid_at is not None:
        window_raffle_ids = set(
            (
                await db.execute(
                    select(Raffle.id).where(
                        Raffle.status.in_((RAFFLE_DRAFT, RAFFLE_ACTIVE, RAFFLE_FROZEN)),
                        Raffle.accrual_starts_at <= paid_at,
                        Raffle.accrual_ends_at > paid_at,
                    )
                )
            )
            .scalars()
            .all()
        )
    raffles = await _lock_raffles(db, window_raffle_ids | {award.raffle_id for award in awards})
    # Перечитываем под блокировкой: конкурентное начисление могло закоммититься.
    awards = list(
        (
            await db.execute(
                select(RafflePaymentAward)
                .where(RafflePaymentAward.transaction_id == transaction_id)
                .order_by(RafflePaymentAward.id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    remaining = partial_refund_remainder(transaction, reason)
    if remaining is not None:
        # Розыгрыши окна уже взяты FOR SHARE: начисление незакоммиченной заморозки
        # (её финальная сверка) видно здесь после её commit, а не пропускается.
        return await _trim_for_partial_refund(
            db, transaction, awards, remaining, raffles=raffles, reason=reason, actor_user_id=actor_user_id
        )
    result = await annul_awards(db, awards, reason=reason, actor_user_id=actor_user_id, raffles=raffles)

    covered = {award.raffle_id for award in awards}
    now = datetime.now(UTC)
    source_key = transaction_source_key(transaction)
    for raffle_id in sorted(window_raffle_ids - covered):
        inserted = await insert_ignore(
            db,
            RafflePaymentAward.__table__,
            {
                'raffle_id': raffle_id,
                'user_id': transaction.user_id,
                'source_kind': SOURCE_TRANSACTION,
                'source_key': source_key,
                'transaction_id': transaction.id,
                'payment_method': transaction.payment_method,
                'amount_kopeks': abs(int(transaction.amount_kopeks or 0)),
                'paid_at': paid_at,
                'tickets_count': 0,
                'status': AWARD_ANNULLED,
                'annulled_at': now,
                'annul_reason': reason,
                'created_at': now,
            },
            conflict_columns=['raffle_id', 'source_key'],
        )
        if inserted is not None:
            result.tombstones += 1
    return result


async def annul_for_guest_purchase(
    db: AsyncSession, guest_purchase_id: int, *, reason: str, remaining_kopeks: int | None = None
) -> AnnulResult:
    """Возврат или чарджбэк подарка (без транзакции): все его билеты и «надгробия». Без commit.

    ``remaining_kopeks`` — остаток после частичного возврата: билеты пересчитываются по нему.

    Как полное аннулирование платежа: сначала розыгрыши окна и начислений FOR SHARE,
    затем начисления под блокировкой; розыгрышам окна без начисления — «надгробие»,
    чтобы сверка не выдала билеты позже. Вызывать без блокировок пользователя:
    заморозка держит розыгрыш FOR UPDATE и пишет начисления с FK на пользователя.
    """
    from app.database.models import GuestPurchase

    from .classifier import guest_gift_source_key, resolve_gift_method

    purchase = await db.get(GuestPurchase, guest_purchase_id, populate_existing=True)
    if purchase is None:
        return AnnulResult()
    query = (
        select(RafflePaymentAward)
        .where(RafflePaymentAward.guest_purchase_id == guest_purchase_id)
        .order_by(RafflePaymentAward.id)
        .execution_options(populate_existing=True)
    )
    awards = list((await db.execute(query)).scalars().all())
    paid_at = getattr(purchase, 'paid_at', None)
    window_raffle_ids: set[int] = set()
    if paid_at is not None:
        window_raffle_ids = set(
            (
                await db.execute(
                    select(Raffle.id).where(
                        Raffle.status.in_((RAFFLE_DRAFT, RAFFLE_ACTIVE, RAFFLE_FROZEN)),
                        Raffle.accrual_starts_at <= paid_at,
                        Raffle.accrual_ends_at > paid_at,
                    )
                )
            )
            .scalars()
            .all()
        )
    raffles = await _lock_raffles(db, window_raffle_ids | {award.raffle_id for award in awards})
    awards = list((await db.execute(query)).scalars().all())
    if remaining_kopeks:
        # Частичный возврат подарка: билеты по остатку покупки, как у платежа; розыгрыши
        # без начисления «надгробия» не получают — сверка начислит по остатку.
        from types import SimpleNamespace

        return await _trim_for_partial_refund(
            db, SimpleNamespace(id=None), awards, remaining_kopeks, raffles=raffles, reason=reason, actor_user_id=None
        )
    result = await annul_awards(db, awards, reason=reason, raffles=raffles)

    buyer_id = getattr(purchase, 'buyer_user_id', None)
    if buyer_id is None or paid_at is None:
        return result
    covered = {award.raffle_id for award in awards}
    now = datetime.now(UTC)
    for raffle_id in sorted(window_raffle_ids - covered):
        inserted = await insert_ignore(
            db,
            RafflePaymentAward.__table__,
            {
                'raffle_id': raffle_id,
                'user_id': buyer_id,
                'source_kind': SOURCE_GUEST_GIFT,
                'source_key': guest_gift_source_key(purchase),
                'guest_purchase_id': purchase.id,
                'payment_method': resolve_gift_method(getattr(purchase, 'payment_method', None)),
                'amount_kopeks': abs(int(purchase.amount_kopeks or 0)),
                'paid_at': paid_at,
                'tickets_count': 0,
                'status': AWARD_ANNULLED,
                'annulled_at': now,
                'annul_reason': reason,
                'created_at': now,
            },
            conflict_columns=['raffle_id', 'source_key'],
        )
        if inserted is not None:
            result.tombstones += 1
    return result


def partial_refund_remainder(transaction: Transaction, reason: str) -> int | None:
    """Остаток платежа после частичного возврата или ``None`` — аннулировать целиком.

    Целиком: оспаривание, полный возврат и запрос без учтённой доли (старые запросы
    и пути, где провайдер возвращает только весь платёж).
    """
    if reason == ANNUL_PAYMENT_DISPUTED or transaction.disputed_at is not None:
        return None
    original = abs(int(transaction.amount_kopeks or 0))
    refunded = int(getattr(transaction, 'refunded_kopeks', 0) or 0)
    if refunded <= 0 or refunded >= original:
        return None
    return original - refunded


def tickets_for_amount(thresholds, amount_kopeks: int) -> int:
    from .classifier import pick_threshold

    picked = pick_threshold([(int(a), int(t)) for a, t in thresholds or ()], amount_kopeks)
    return int(picked[1]) if picked else 0


async def _award_tickets(db: AsyncSession, award_ids: list[int]) -> dict[int, list[RaffleTicket]]:
    tickets = (
        (
            await db.execute(
                select(RaffleTicket)
                .where(RaffleTicket.award_id.in_(award_ids))
                .order_by(RaffleTicket.id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[int, list[RaffleTicket]] = {award_id: [] for award_id in award_ids}
    for ticket in tickets:
        grouped[ticket.award_id].append(ticket)
    return grouped


async def _trim_for_partial_refund(
    db: AsyncSession,
    transaction: Transaction,
    awards: list[RafflePaymentAward],
    remaining: int,
    *,
    raffles: dict[int, Raffle],
    reason: str,
    actor_user_id: int | None,
) -> AnnulResult:
    """Частичный возврат: у каждого начисления остаётся столько билетов, сколько даёт остаток.

    Билеты считаются по порогам розыгрыша на момент начисления (снимок в начислении;
    у старых — текущие пороги) и не больше уже выданных (лимит на участника не
    превышается). Лишние аннулируются начиная с последних выданных (``issued_at``,
    затем ``id`` по убыванию) — выигравший билет снимается тем же путём, что и при
    полном возврате. Остаток ниже порога — начисление аннулируется целиком.
    Розыгрыши без начисления «надгробие» не получают: сверка начислит по остатку.
    Повтор с тем же остатком ничего не меняет. ``awards`` прочитаны под блокировкой
    розыгрышей окна и розыгрышей начислений (``raffles``).
    """
    from .accrual import load_thresholds

    awards = [award for award in awards if award.status != AWARD_ANNULLED]
    result = AnnulResult()
    if not awards:
        return result
    grouped = await _award_tickets(db, [award.id for award in awards])
    # Билеты, перенесённые в другие розыгрыши, — их розыгрыши тоже под блокировкой.
    await _ensure_locked(db, raffles, {t.raffle_id for items in grouped.values() for t in items})
    grouped = await _award_tickets(db, [award.id for award in awards])

    now = datetime.now(UTC)
    for award in awards:
        thresholds = award.thresholds_snapshot
        if thresholds is None:
            thresholds = await load_thresholds(db, award.raffle_id)
        keep = tickets_for_amount(thresholds, remaining)
        if keep <= 0:
            partial = await annul_awards(db, [award], reason=reason, actor_user_id=actor_user_id, raffles=raffles)
            result.awards_annulled += partial.awards_annulled
            result.tickets_annulled += partial.tickets_annulled
            result.winners_revoked.extend(partial.winners_revoked)
            continue
        alive = [t for t in grouped.get(award.id, []) if t.status not in (TICKET_ANNULLED, TICKET_CARRIED)]
        alive.sort(key=lambda t: (_sort_time(t.issued_at), t.id), reverse=True)
        surplus = alive[: max(0, len(alive) - keep)]
        if not surplus:
            continue
        await _annul_tickets(
            db,
            surplus,
            reason=reason,
            actor_user_id=actor_user_id,
            raffles=raffles,
            notify_tag=f'ann:a{award.id}:k{keep}',
            result=result,
            now=now,
        )
    logger.info(
        'Билеты розыгрыша пересчитаны после частичного возврата',
        transaction_id=transaction.id,
        remaining_kopeks=remaining,
        tickets_annulled=result.tickets_annulled,
        winners_revoked=len(result.winners_revoked),
    )
    return result


def _sort_time(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def annul_award_by_admin(
    db: AsyncSession, raffle_id: int, award_id: int, *, actor_user_id: int, reason: str
) -> AnnulResult | None:
    award = await db.scalar(
        select(RafflePaymentAward)
        .where(RafflePaymentAward.id == award_id, RafflePaymentAward.raffle_id == raffle_id)
        .execution_options(populate_existing=True)
    )
    if award is None:
        return None
    raffles = await _lock_raffles(db, {raffle_id})
    return await annul_awards(db, [award], reason=reason, actor_user_id=actor_user_id, raffles=raffles)


async def restore_for_transaction(db: AsyncSession, transaction_id: int, *, reason: str) -> int:
    """Провайдер отменил возврат. Без commit.

    До заморозки начисления снова действуют, а «надгробия» удаляются — сверка
    начислит заново. После заморозки билеты остаются аннулированными, «дыра» в
    номерах и снятая победа не восстанавливаются; событие пишется в журнал.
    Билеты, снятые частичным возвратом с действующего начисления, возвращаются так же.
    """
    transaction = await db.scalar(
        select(Transaction).where(Transaction.id == transaction_id).with_for_update(key_share=True)
    )
    if transaction is None or transaction.disputed_at is not None:
        return 0
    restorable = and_(RafflePaymentAward.status == AWARD_ANNULLED, RafflePaymentAward.annul_reason == reason)
    if reason == ANNUL_PAYMENT_REFUND:
        # Аннулированный билет у действующего начисления бывает только от частичного возврата.
        trimmed = and_(
            RafflePaymentAward.status == AWARD_ACTIVE,
            exists().where(RaffleTicket.award_id == RafflePaymentAward.id, RaffleTicket.status == TICKET_ANNULLED),
        )
        restorable = or_(restorable, trimmed)
    awards = list(
        (
            await db.execute(
                select(RafflePaymentAward)
                .where(RafflePaymentAward.transaction_id == transaction_id, restorable)
                # Advisory-локи лимита берутся по возрастанию розыгрыша, как и строки розыгрышей.
                .order_by(RafflePaymentAward.raffle_id, RafflePaymentAward.id)
            )
        )
        .scalars()
        .all()
    )
    raffles = await _lock_raffles(db, {award.raffle_id for award in awards})
    restored = 0
    now = datetime.now(UTC)
    for award in awards:
        raffle = raffles.get(award.raffle_id)
        if raffle is None:
            continue
        if raffle.status not in (RAFFLE_DRAFT, RAFFLE_ACTIVE):
            await append_event(db, raffle.id, EV_REFUND_RESTORED, details={'award_id': award.id, 'restored': False})
            continue
        if award.status == AWARD_ANNULLED and award.tickets_count == 0:
            await db.execute(delete(RafflePaymentAward).where(RafflePaymentAward.id == award.id))
            restored += 1
            continue
        award.status = AWARD_ACTIVE
        award.annulled_at = None
        award.annul_reason = None
        complete = await profile_service.is_complete_for(db, raffle, award.user_id)
        ticket_ids = list(
            (
                await db.execute(
                    select(RaffleTicket.id)
                    .where(RaffleTicket.award_id == award.id, RaffleTicket.status == TICKET_ANNULLED)
                    .order_by(RaffleTicket.id)
                )
            )
            .scalars()
            .all()
        )
        if raffle.max_tickets_per_user:
            # Лимит на участника: пока билеты были аннулированы, участник мог получить
            # другие. Восстанавливаем только то, что влезает; остальные остаются аннулированы.
            from .accrual import remaining_capacity

            ticket_ids = ticket_ids[: await remaining_capacity(db, raffle, award.user_id, now)]
        if ticket_ids:
            await db.execute(
                update(RaffleTicket)
                .where(RaffleTicket.id.in_(ticket_ids))
                .values(status=profile_service.initial_ticket_status(raffle, complete), status_changed_at=now)
            )
        restored += 1
    await db.flush()
    return restored


ACTION_ANNUL = 'annul'
ACTION_RESTORE = 'restore'
PROCESS_BATCH = 100
ALERT_AFTER_ATTEMPTS = 3
# Обработчик ждёт строки розыгрыша (заморозка держит FOR UPDATE) не дольше этого;
# при таймауте запрос остаётся в очереди и повторяется на следующем тике.
LOCK_TIMEOUT = '5s'


async def _request(db: AsyncSession, transaction_id: int | None, *, reason: str, action: str, failure_key: str) -> None:
    """Пишет запрос в ``raffle_annul_requests`` в транзакции вызывающего. Без commit.

    Платёжный код держит ``User FOR UPDATE``, а заморозка — розыгрыш ``FOR UPDATE``
    и ждёт ``FOR KEY SHARE`` на ``User``. Поэтому строки розыгрышей здесь не
    трогаются: билеты аннулирует ``process_annul_requests`` после commit (сразу
    фоновой задачей и повторно в цикле сервиса), идемпотентно через «надгробия».
    Повторный запрос по тому же платежу и причине перезаписывает действие:
    побеждает последнее намерение (возврат → отмена возврата → возврат).
    """
    if transaction_id is None:
        return
    # Сначала отправить накопленное вызывающим: его ошибка — его, SAVEPOINT ниже
    # не должен её проглотить (и откатить чужие изменения вместе со своими).
    await db.flush()
    now = datetime.now(UTC)
    try:
        async with db.begin_nested():
            insert = dialect_insert(db)
            table = RaffleAnnulRequest.__table__
            statement = insert(table).values(
                transaction_id=transaction_id,
                reason=reason,
                action=action,
                version=1,
                attempts=0,
                requested_at=now,
            )
            statement = statement.on_conflict_do_update(
                index_elements=['transaction_id', 'reason'],
                set_={
                    'action': action,
                    'version': table.c.version + 1,
                    'attempts': 0,
                    'last_error': None,
                    'requested_at': now,
                    'processed_at': None,
                },
            )
            await db.execute(statement)
    except Exception as error:
        logger.warning('Запрос аннулирования билетов не записан', transaction_id=transaction_id, error=str(error))
        _alert_admin(db, failure_key, transaction_id)
        return

    async def kick() -> None:
        await _kick(transaction_id)

    on_commit(db, kick)


async def _kick(transaction_id: int) -> None:
    await process_annul_requests(transaction_id=transaction_id)


def _alert_admin(db: AsyncSession | None, key: str, transaction_id: int) -> None:
    async def effect() -> None:
        from app.config import settings
        from app.localization.texts import get_texts

        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await notify_admin_chat(texts.t(key).format(transaction_id=transaction_id))

    if db is not None:
        on_commit(db, effect)
    else:
        from .side_effects import run_detached

        run_detached([effect])


async def safe_annul_for_transaction(db: AsyncSession, transaction_id: int | None, *, reason: str) -> None:
    """Хук для платёжного кода: ставит аннулирование в очередь в том же commit, что и возврат."""
    await _request(db, transaction_id, reason=reason, action=ACTION_ANNUL, failure_key='RAFFLE_ADMIN_ANNUL_FAILED')


async def safe_restore_for_transaction(db: AsyncSession, transaction_id: int | None, *, reason: str) -> None:
    """Хук для отмены возврата: ставит восстановление в очередь в том же commit."""
    await _request(db, transaction_id, reason=reason, action=ACTION_RESTORE, failure_key='RAFFLE_ADMIN_ANNUL_FAILED')


async def process_annul_request(db: AsyncSession, request_id: int) -> bool:
    """Выполняет один запрос в сессии ``db`` и коммитит. ``True`` — запрос закрыт.

    Порядок блокировок: строка ``transactions`` → розыгрыши ``FOR SHARE`` →
    строка запроса (условный UPDATE по ``version``). ``User`` не блокируется.
    Если за время работы пришёл новый запрос по тому же платежу, ``version``
    не совпадёт и строка останется в очереди до следующего прохода.
    """
    request = await db.get(RaffleAnnulRequest, request_id, populate_existing=True)
    if request is None or request.processed_at is not None:
        return True
    version, action, reason, transaction_id = request.version, request.action, request.reason, request.transaction_id
    try:
        if db.bind.dialect.name == 'postgresql':
            await db.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
        if action == ACTION_RESTORE:
            await restore_for_transaction(db, transaction_id, reason=reason)
        else:
            await annul_for_transaction(db, transaction_id, reason=reason)
        result = await db.execute(
            update(RaffleAnnulRequest)
            .where(
                RaffleAnnulRequest.id == request_id,
                RaffleAnnulRequest.version == version,
                RaffleAnnulRequest.processed_at.is_(None),
            )
            .values(processed_at=datetime.now(UTC), last_error=None)
        )
        await db.commit()
        return (result.rowcount or 0) == 1
    except Exception as error:
        await db.rollback()
        attempts = int(
            await db.scalar(
                update(RaffleAnnulRequest)
                .where(RaffleAnnulRequest.id == request_id, RaffleAnnulRequest.processed_at.is_(None))
                .values(attempts=RaffleAnnulRequest.attempts + 1, last_error=type(error).__name__[:200])
                .returning(RaffleAnnulRequest.attempts)
            )
            or 0
        )
        await db.commit()
        logger.warning(
            'Аннулирование билетов не удалось, повтор в цикле',
            transaction_id=transaction_id,
            action=action,
            attempts=attempts,
            error=str(error),
        )
        if attempts == ALERT_AFTER_ATTEMPTS:
            _alert_admin(None, 'RAFFLE_ADMIN_ANNUL_FAILED', transaction_id)
        return False


async def process_annul_requests(
    *, transaction_id: int | None = None, session_factory=None, limit: int = PROCESS_BATCH
) -> int:
    """Обрабатывает ожидающие запросы, каждый в своей сессии. Возвращает число закрытых."""
    if session_factory is None:
        from app.database.database import AsyncSessionLocal

        session_factory = AsyncSessionLocal
    try:
        async with session_factory() as db:
            query = select(RaffleAnnulRequest.id).where(RaffleAnnulRequest.processed_at.is_(None))
            if transaction_id is not None:
                query = query.where(RaffleAnnulRequest.transaction_id == transaction_id)
            request_ids = list((await db.execute(query.order_by(RaffleAnnulRequest.id).limit(limit))).scalars())
    except Exception as error:
        logger.warning('Очередь аннулирования недоступна', error=str(error))
        return 0
    done = 0
    for request_id in request_ids:
        try:
            async with session_factory() as db:
                done += int(await process_annul_request(db, request_id))
        except Exception as error:
            logger.warning('Запрос аннулирования не обработан', request_id=request_id, error=str(error))
    return done
