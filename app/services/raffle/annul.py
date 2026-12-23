"""Аннулирование билетов при возврате или оспаривании платежа и отмена возврата.

Вызывается в ТОЙ ЖЕ транзакции, что сторно реферальных комиссий: это только
строки БД, без I/O. Порядок блокировок: строка ``transactions``
(``FOR NO KEY UPDATE``) → розыгрыши ``FOR SHARE`` по возрастанию id → билеты и
победы. Розыгрыш не блокирует ``User``, поэтому цикла с ledger нет.

Для розыгрышей, в которых начисления ещё не было, пишется «надгробное»
аннулированное начисление: иначе сверка выдала бы билеты за уже возвращённый
платёж (возврат Apple/Tribute/Cashera не помечает саму транзакцию).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

import structlog
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    Raffle,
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
    SOURCE_TRANSACTION,
    TICKET_ANNULLED,
    WINNER_CONFIRMED,
    WINNER_REVOKED,
)
from .db import insert_ignore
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
    raffle_ids = {award.raffle_id for award in awards} | {ticket.raffle_id for ticket in tickets}
    if raffles is None:
        raffles = {}
    missing = raffle_ids - set(raffles)
    if missing:
        raffles.update(await _lock_raffles(db, missing))

    now = datetime.now(UTC)
    for award in awards:
        if award.status != AWARD_ANNULLED:
            award.status = AWARD_ANNULLED
            award.annulled_at = now
            award.annul_reason = reason
            result.awards_annulled += 1

    ticket_ids = [ticket.id for ticket in tickets if ticket.status != TICKET_ANNULLED]
    notify_users: dict[tuple[int, int], int] = {}
    for ticket in tickets:
        if ticket.status == TICKET_ANNULLED:
            continue
        ticket.status = TICKET_ANNULLED
        ticket.status_changed_at = now
        result.tickets_annulled += 1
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
        await enqueue(db, raffle_id, user_id, NOTIFY_TICKET_ANNULLED, f'ann:a{min(award_ids)}')
    await db.flush()
    logger.info(
        'Билеты розыгрыша аннулированы',
        award_ids=award_ids,
        reason=reason,
        tickets_annulled=result.tickets_annulled,
        winners_revoked=len(result.winners_revoked),
    )
    return result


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
    """Аннулирует билеты платежа во всех розыгрышах и ставит «надгробия». Без commit."""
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
    """
    transaction = await db.scalar(
        select(Transaction).where(Transaction.id == transaction_id).with_for_update(key_share=True)
    )
    if transaction is None or transaction.disputed_at is not None:
        return 0
    awards = list(
        (
            await db.execute(
                select(RafflePaymentAward).where(
                    RafflePaymentAward.transaction_id == transaction_id,
                    RafflePaymentAward.status == AWARD_ANNULLED,
                    RafflePaymentAward.annul_reason == reason,
                )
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
        if award.tickets_count == 0:
            await db.execute(delete(RafflePaymentAward).where(RafflePaymentAward.id == award.id))
            restored += 1
            continue
        award.status = AWARD_ACTIVE
        award.annulled_at = None
        award.annul_reason = None
        complete = await profile_service.is_complete_for(db, raffle, award.user_id)
        await db.execute(
            update(RaffleTicket)
            .where(RaffleTicket.award_id == award.id, RaffleTicket.status == TICKET_ANNULLED)
            .values(status=profile_service.initial_ticket_status(raffle, complete), status_changed_at=now)
        )
        restored += 1
    await db.flush()
    return restored


async def safe_annul_for_transaction(db: AsyncSession, transaction_id: int | None, *, reason: str) -> None:
    """Хук для платёжного кода: аннулирует в SAVEPOINT, сбой не роняет возврат.

    Ошибка оставляет билеты живыми — админ получит сообщение и может
    аннулировать вручную в кабинете.
    """
    if transaction_id is None:
        return
    try:
        async with db.begin_nested():
            await annul_for_transaction(db, transaction_id, reason=reason)
    except Exception as error:
        logger.warning('Аннулирование билетов не удалось', transaction_id=transaction_id, error=str(error))

        async def effect() -> None:
            from app.config import settings
            from app.localization.texts import get_texts

            texts = get_texts(settings.DEFAULT_LANGUAGE)
            await notify_admin_chat(texts.t('RAFFLE_ADMIN_ANNUL_FAILED').format(transaction_id=transaction_id))

        on_commit(db, effect)


async def safe_restore_for_transaction(db: AsyncSession, transaction_id: int | None, *, reason: str) -> None:
    if transaction_id is None:
        return
    try:
        async with db.begin_nested():
            await restore_for_transaction(db, transaction_id, reason=reason)
    except Exception as error:
        logger.warning('Отмена аннулирования билетов не удалась', transaction_id=transaction_id, error=str(error))
