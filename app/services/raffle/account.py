"""Хвосты жизненного цикла аккаунта: удаление и слияние (§3.13, §11)."""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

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

    ``raffle_participations`` — дедуп по PK (у основного остаётся его строка,
    согласие с правилами переносится, если у основного его нет). Анкета: если у
    основного нет — переносится, иначе вторичная удаляется. ``unique_user_key``
    побед не меняется: обе победы остаются (факт эфира).
    """
    for model in (RafflePaymentAward, RaffleTicket, RaffleNotificationLog):
        await db.execute(update(model).where(model.user_id == secondary_id).values(user_id=primary_id))
    await db.execute(update(RaffleDrawEntry).where(RaffleDrawEntry.user_id == secondary_id).values(user_id=primary_id))
    await db.execute(update(RaffleWinner).where(RaffleWinner.user_id == secondary_id).values(user_id=primary_id))

    secondary_parts = list(
        (await db.execute(select(RaffleParticipation).where(RaffleParticipation.user_id == secondary_id)))
        .scalars()
        .all()
    )
    for part in secondary_parts:
        primary_part = await db.get(RaffleParticipation, (part.raffle_id, primary_id))
        if primary_part is None:
            db.add(
                RaffleParticipation(
                    raffle_id=part.raffle_id,
                    user_id=primary_id,
                    rules_accepted_at=part.rules_accepted_at,
                    created_at=part.created_at,
                )
            )
        elif primary_part.rules_accepted_at is None and part.rules_accepted_at is not None:
            primary_part.rules_accepted_at = part.rules_accepted_at
    await db.flush()
    await db.execute(delete(RaffleParticipation).where(RaffleParticipation.user_id == secondary_id))

    primary_profile = await db.get(RaffleParticipantProfile, primary_id)
    secondary_profile = await db.get(RaffleParticipantProfile, secondary_id)
    if secondary_profile is not None:
        if primary_profile is None:
            values = {
                column.name: getattr(secondary_profile, column.name)
                for column in RaffleParticipantProfile.__table__.columns
                if column.name != 'user_id'
            }
            await db.delete(secondary_profile)
            await db.flush()
            db.add(RaffleParticipantProfile(user_id=primary_id, **values))
        else:
            await db.delete(secondary_profile)
    await db.flush()
    logger.info('Розыгрыши: данные перенесены при слиянии', primary_id=primary_id, secondary_id=secondary_id)
