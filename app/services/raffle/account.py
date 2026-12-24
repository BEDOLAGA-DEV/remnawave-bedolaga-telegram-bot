"""Хвосты жизненного цикла аккаунта: удаление и слияние (§3.13, §11)."""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from sqlalchemy import delete, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.database.models import (
    Raffle,
    RaffleDrawEntry,
    RaffleNotificationLog,
    RaffleParticipantProfile,
    RaffleParticipation,
    RafflePaymentAward,
    RaffleTicket,
    RaffleWinner,
)

from .audit import append_event
from .constants import EV_REDRAW_REQUIRED, RAFFLE_COMPLETED, REVOKE_ACCOUNT_DELETED, WINNER_CONFIRMED, WINNER_REVOKED


logger = structlog.get_logger(__name__)


async def revoke_for_deleted_user(db: AsyncSession, user_id: int) -> int:
    """До ``delete(User)``: подтверждённые победы снимаются с ``account_deleted``. Без commit.

    Билеты, начисления и анкета уходят каскадом; строки снимка и побед остаются
    с ``user_id = NULL`` («владелец удалён, выберите новое число»).
    """
    winners = list(
        (
            await db.execute(
                select(RaffleWinner)
                .where(RaffleWinner.user_id == user_id, RaffleWinner.status == WINNER_CONFIRMED)
                .order_by(RaffleWinner.id)
            )
        )
        .scalars()
        .all()
    )
    now = datetime.now(UTC)
    for winner in winners:
        raffle = await db.scalar(select(Raffle).where(Raffle.id == winner.raffle_id).with_for_update(read=True))
        winner.status = WINNER_REVOKED
        winner.revoked_reason = REVOKE_ACCOUNT_DELETED
        winner.revoked_at = now
        winner.needs_redraw = raffle is not None and raffle.status != RAFFLE_COMPLETED
    await db.flush()
    for winner in winners:
        await append_event(
            db,
            winner.raffle_id,
            EV_REDRAW_REQUIRED,
            live_number=winner.live_number,
            winner_id=winner.id,
            prize_id=winner.prize_id,
            result=REVOKE_ACCOUNT_DELETED,
            details={'needs_redraw': winner.needs_redraw},
        )
    return len(winners)


async def merge_accounts(db: AsyncSession, primary_id: int, secondary_id: int) -> None:
    """Шаг слияния аккаунтов: строки розыгрышей вторичного → основной. Без commit.

    Только UPDATE/DELETE, без чтения ORM-объектов. ``raffle_participations`` —
    дедуп по PK: у основного остаётся его строка, согласие с правилами
    переносится, если у основного его не было. Анкета: если у основного нет —
    переносится, иначе вторичная удаляется. ``unique_user_key`` побед не
    меняется: обе победы остаются (факт эфира).
    """
    for model in (RafflePaymentAward, RaffleTicket, RaffleNotificationLog, RaffleDrawEntry, RaffleWinner):
        await db.execute(update(model).where(model.user_id == secondary_id).values(user_id=primary_id))

    secondary_part = aliased(RaffleParticipation)
    await db.execute(
        update(RaffleParticipation)
        .where(RaffleParticipation.user_id == primary_id, RaffleParticipation.rules_accepted_at.is_(None))
        .values(
            rules_accepted_at=select(secondary_part.rules_accepted_at)
            .where(secondary_part.user_id == secondary_id, secondary_part.raffle_id == RaffleParticipation.raffle_id)
            .scalar_subquery()
        )
    )
    primary_raffles = select(RaffleParticipation.raffle_id).where(RaffleParticipation.user_id == primary_id)
    await db.execute(
        delete(RaffleParticipation).where(
            RaffleParticipation.user_id == secondary_id, RaffleParticipation.raffle_id.in_(primary_raffles)
        )
    )
    await db.execute(
        update(RaffleParticipation).where(RaffleParticipation.user_id == secondary_id).values(user_id=primary_id)
    )

    primary_profile = select(RaffleParticipantProfile.user_id).where(RaffleParticipantProfile.user_id == primary_id)
    await db.execute(
        delete(RaffleParticipantProfile).where(
            RaffleParticipantProfile.user_id == secondary_id, exists(primary_profile)
        )
    )
    await db.execute(
        update(RaffleParticipantProfile)
        .where(RaffleParticipantProfile.user_id == secondary_id)
        .values(user_id=primary_id)
    )
    logger.info('Розыгрыши: данные перенесены при слиянии', primary_id=primary_id, secondary_id=secondary_id)
