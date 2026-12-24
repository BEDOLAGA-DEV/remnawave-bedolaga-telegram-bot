"""Заморозка: эфирные номера 1..N, публичный хэш снимка, разморозка.

Шаги заморозки — одна транзакция под ``SELECT raffle FOR UPDATE`` (ждёт
текущие начисления ``FOR SHARE``): синхронная сверка, пересчёт
``pending_profile`` ↔ ``active`` по анкетам, раздача номеров в порядке
``issued_at, id``, хэш и запись в журнал. Номера после заморозки не
сдвигаются: исключённый номер остаётся «дырой».
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import (
    Raffle,
    RaffleDrawEntry,
    RaffleDrawEvent,
    RaffleParticipantProfile,
    RaffleParticipation,
    RaffleTicket,
    RaffleWinner,
    User,
    UserRole,
    UserStatus,
)

from . import profile as profile_service
from .accrual import reconcile_raffle
from .audit import append_event
from .codes import snapshot_hash
from .constants import (
    EV_FREEZE,
    EV_LOOKUP,
    EV_UNFREEZE,
    NOTIFY_NUMBERS_ASSIGNED,
    PROFILE_MODE_BEFORE_DRAW,
    RAFFLE_ACTIVE,
    RAFFLE_FROZEN,
    TICKET_ACTIVE,
    TICKET_PENDING_PROFILE,
)
from .errors import RaffleConflict, RaffleNotFound
from .queue import enqueue, get_rule
from .side_effects import escape, notify_admin_chat, on_commit, ws_to_admins


logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class FreezeResult:
    raffle_id: int
    entries_count: int
    snapshot_hash: str
    excluded_users: int
    reconciled: int


async def lock_raffle(db: AsyncSession, raffle_id: int) -> Raffle:
    raffle = await db.scalar(
        select(Raffle).where(Raffle.id == raffle_id).with_for_update().execution_options(populate_existing=True)
    )
    if raffle is None:
        raise RaffleNotFound('raffle_not_found')
    return raffle


def freeze_allowed_at(raffle: Raffle) -> datetime:
    return raffle.accrual_ends_at + timedelta(minutes=max(0, int(settings.RAFFLE_FREEZE_GRACE_MINUTES)))


async def excluded_participant_ids(db: AsyncSession, raffle: Raffle, user_ids: Iterable[int]) -> set[int]:
    """Кто не участвует в эфире: заблокированные и (по настройке) админы (решение владельца №6).

    Админ — по ADMIN_IDS/ADMIN_EMAILS (``is_user_admin_by_env``) или по активной роли RBAC.
    """
    ids = sorted(set(user_ids))
    if not ids:
        return set()
    from app.services.rbac_bootstrap_service import is_user_admin_by_env

    excluded: set[int] = set()
    now = datetime.now(UTC)
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        users = (await db.execute(select(User).where(User.id.in_(chunk)))).scalars().all()
        for user in users:
            if user.status == UserStatus.BLOCKED.value or (
                raffle.exclude_admins and is_user_admin_by_env(user).is_admin
            ):
                excluded.add(user.id)
        if raffle.exclude_admins:
            role_holders = (
                await db.execute(
                    select(UserRole.user_id).where(
                        UserRole.user_id.in_(chunk),
                        UserRole.is_active.is_(True),
                        or_(UserRole.expires_at.is_(None), UserRole.expires_at > now),
                    )
                )
            ).scalars()
            excluded.update(role_holders)
    return excluded


async def promote_pending_tickets(db: AsyncSession, raffle: Raffle) -> int:
    """Вне режима ``before_draw`` анкета не нужна для участия: ``pending_profile`` → ``active``. Без commit."""
    result = await db.execute(
        update(RaffleTicket)
        .where(RaffleTicket.raffle_id == raffle.id, RaffleTicket.status == TICKET_PENDING_PROFILE)
        .values(status=TICKET_ACTIVE, status_changed_at=datetime.now(UTC))
    )
    return result.rowcount or 0


async def _recompute_profile_statuses(db: AsyncSession, raffle: Raffle) -> None:
    if raffle.profile_mode != PROFILE_MODE_BEFORE_DRAW:
        # Режим сменили с before_draw: «ждущие анкету» билеты иначе выпали бы из снимка.
        await promote_pending_tickets(db, raffle)
        return
    user_ids = (
        await db.execute(
            select(RaffleTicket.user_id)
            .where(
                RaffleTicket.raffle_id == raffle.id,
                RaffleTicket.status.in_((TICKET_ACTIVE, TICKET_PENDING_PROFILE)),
            )
            .distinct()
        )
    ).scalars()
    now = datetime.now(UTC)
    for user_id in sorted(set(user_ids)):
        profile = await db.get(RaffleParticipantProfile, user_id)
        participation = await db.get(RaffleParticipation, (raffle.id, user_id))
        complete = profile_service.profile_status(raffle, profile, participation).complete
        source, target = (
            (TICKET_PENDING_PROFILE, TICKET_ACTIVE) if complete else (TICKET_ACTIVE, TICKET_PENDING_PROFILE)
        )
        await db.execute(
            update(RaffleTicket)
            .where(RaffleTicket.raffle_id == raffle.id, RaffleTicket.user_id == user_id, RaffleTicket.status == source)
            .values(status=target, status_changed_at=now)
        )


async def freeze_raffle(
    db: AsyncSession, raffle_id: int, *, actor_user_id: int | None, ip: str | None = None, auto: bool = False
) -> FreezeResult:
    """Заморозка. Без commit (кабинет коммитит явно, цикл сервиса — сам)."""
    raffle = await lock_raffle(db, raffle_id)
    if raffle.status != RAFFLE_ACTIVE:
        raise RaffleConflict('raffle_not_active')
    if not raffle.is_published:
        # Снятый с публикации розыгрыш не сверяется: заморозка потеряла бы платежи
        # окна выключения без решения админа о догонке (решение №17).
        raise RaffleConflict('raffle_unpublished')
    now = datetime.now(UTC)
    if now < freeze_allowed_at(raffle):
        raise RaffleConflict('freeze_too_early', allowed_at=freeze_allowed_at(raffle).isoformat())

    reconciled = await reconcile_raffle(db, raffle, locked=True)
    await _recompute_profile_statuses(db, raffle)
    await db.flush()

    tickets = list(
        (
            await db.execute(
                select(RaffleTicket.id, RaffleTicket.user_id, RaffleTicket.public_code)
                .where(RaffleTicket.raffle_id == raffle.id, RaffleTicket.status == TICKET_ACTIVE)
                .order_by(RaffleTicket.issued_at, RaffleTicket.id)
            )
        ).all()
    )
    excluded = await excluded_participant_ids(db, raffle, (row.user_id for row in tickets))
    admitted = [row for row in tickets if row.user_id not in excluded]
    entries = [
        {
            'raffle_id': raffle.id,
            'live_number': number,
            'ticket_id': row.id,
            'user_id': row.user_id,
            'public_code': row.public_code,
        }
        for number, row in enumerate(admitted, start=1)
    ]
    for start in range(0, len(entries), 1000):
        await db.execute(insert(RaffleDrawEntry), entries[start : start + 1000])
    digest = snapshot_hash((entry['live_number'], entry['public_code']) for entry in entries)

    raffle.status = RAFFLE_FROZEN
    raffle.frozen_at = now
    raffle.frozen_by_user_id = actor_user_id
    raffle.snapshot_hash = digest
    raffle.frozen_entries_count = len(entries)
    raffle.version = (raffle.version or 0) + 1

    rule = await get_rule(db, raffle.id, NOTIFY_NUMBERS_ASSIGNED)
    if rule is not None and rule.enabled:
        for user_id in sorted({entry['user_id'] for entry in entries}):
            await enqueue(db, raffle.id, user_id, NOTIFY_NUMBERS_ASSIGNED, 'num', rule=rule)

    await append_event(
        db,
        raffle.id,
        EV_FREEZE,
        actor_user_id=actor_user_id,
        ip=ip,
        details={
            'entries_count': len(entries),
            'snapshot_hash': digest,
            'excluded_users': len(excluded),
            'reconciled': reconciled,
            'auto': auto,
        },
    )

    title = raffle.title_i18n
    count = len(entries)

    async def effect() -> None:
        from app.localization.texts import get_texts

        from .i18n import pick_text

        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await ws_to_admins({'type': 'raffle.frozen', 'raffle_id': raffle_id, 'entries_count': count})
        await notify_admin_chat(
            texts.t('RAFFLE_ADMIN_FROZEN').format(
                raffle=escape(pick_text(title, settings.DEFAULT_LANGUAGE) or f'#{raffle_id}'),
                count=count,
                hash=digest,
            )
        )

    on_commit(db, effect)
    logger.info('Розыгрыш заморожен', raffle_id=raffle.id, entries_count=count, auto=auto)
    return FreezeResult(raffle.id, count, digest, len(excluded), reconciled)


async def unfreeze_raffle(db: AsyncSession, raffle_id: int, *, actor_user_id: int, ip: str | None = None) -> Raffle:
    """Разморозка: только если после заморозки не было ни одного поиска и победы. Без commit."""
    raffle = await lock_raffle(db, raffle_id)
    if raffle.status != RAFFLE_FROZEN:
        raise RaffleConflict('raffle_not_frozen')
    last_freeze_id = await db.scalar(
        select(func.max(RaffleDrawEvent.id)).where(
            RaffleDrawEvent.raffle_id == raffle.id, RaffleDrawEvent.action == EV_FREEZE
        )
    )
    lookups = await db.scalar(
        select(func.count(RaffleDrawEvent.id)).where(
            RaffleDrawEvent.raffle_id == raffle.id,
            RaffleDrawEvent.action == EV_LOOKUP,
            RaffleDrawEvent.id > (last_freeze_id or 0),
        )
    )
    winners = await db.scalar(select(func.count(RaffleWinner.id)).where(RaffleWinner.raffle_id == raffle.id))
    if lookups or winners:
        raise RaffleConflict('unfreeze_after_lookup')
    await db.execute(delete(RaffleDrawEntry).where(RaffleDrawEntry.raffle_id == raffle.id))
    previous_hash = raffle.snapshot_hash
    raffle.status = RAFFLE_ACTIVE
    raffle.frozen_at = None
    raffle.frozen_by_user_id = None
    raffle.snapshot_hash = None
    raffle.frozen_entries_count = None
    raffle.version = (raffle.version or 0) + 1
    await append_event(
        db, raffle.id, EV_UNFREEZE, actor_user_id=actor_user_id, ip=ip, details={'previous_hash': previous_hash}
    )
    return raffle
