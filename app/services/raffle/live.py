"""Эфирная панель: поиск номера, фиксация и снятие победителя, контакты, вручение.

Ответы эфира не содержат ПДн и внутренних id: связь «поиск → человек» живёт
только на сервере, по ``lookup_id`` (id события журнала). Каждый поиск, показ
контактов и переход в профиль журналируются.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import (
    Raffle,
    RaffleDrawEntry,
    RaffleDrawEvent,
    RaffleParticipantProfile,
    RafflePrize,
    RaffleTicket,
    RaffleWinner,
    User,
)

from . import pii
from .audit import append_event
from .codes import normalize_lookup_input
from .constants import (
    EV_CONTACTS_SHOWN,
    EV_HANDOVER_CHANGED,
    EV_LOOKUP,
    EV_PROFILE_OPENED,
    EV_WINNER_FIXED,
    EV_WINNER_REVOKED,
    HANDOVER_HANDED_OVER,
    HANDOVER_STATUSES,
    LOOKUP_EXCLUDED,
    LOOKUP_FOUND,
    LOOKUP_NOT_A_NUMBER,
    LOOKUP_NOT_FROZEN,
    LOOKUP_OUT_OF_RANGE,
    LOOKUP_OWNER_ALREADY_WON,
    LOOKUP_OWNER_DELETED,
    LOOKUP_TICKET_ALREADY_WON,
    NOTIFY_WINNER,
    RAFFLE_COMPLETED,
    RAFFLE_FROZEN,
    REVOKE_ADMIN_MISTAKE,
    TICKET_ACTIVE,
    TICKET_WON,
    WINNER_CONFIRMED,
    WINNER_REVOKED,
)
from .errors import RaffleConflict, RaffleNotFound, RaffleValidation
from .freeze import lock_raffle
from .i18n import pick_text
from .queue import enqueue
from .side_effects import on_commit, ws_to_admins


logger = structlog.get_logger(__name__)

# Результаты поиска, при которых у номера есть владелец (окно контактов доступно).
_RESULTS_WITH_OWNER = (LOOKUP_FOUND, LOOKUP_TICKET_ALREADY_WON, LOOKUP_OWNER_ALREADY_WON)


def _lookup_ttl() -> timedelta:
    return timedelta(minutes=max(1, int(settings.RAFFLE_LOOKUP_TTL_MINUTES)))


async def get_raffle(db: AsyncSession, raffle_id: int) -> Raffle:
    raffle = await db.get(Raffle, raffle_id)
    if raffle is None:
        raise RaffleNotFound('raffle_not_found')
    return raffle


async def _confirmed_owner_win(db: AsyncSession, raffle_id: int, user_id: int) -> bool:
    found = await db.scalar(
        select(RaffleWinner.id)
        .where(
            RaffleWinner.raffle_id == raffle_id,
            RaffleWinner.status == WINNER_CONFIRMED,
            (RaffleWinner.user_id == user_id) | (RaffleWinner.unique_user_key == user_id),
        )
        .limit(1)
    )
    return found is not None


async def _confirmed_ticket_win(db: AsyncSession, raffle_id: int, ticket_id: int) -> bool:
    found = await db.scalar(
        select(RaffleWinner.id)
        .where(
            RaffleWinner.raffle_id == raffle_id,
            RaffleWinner.ticket_id == ticket_id,
            RaffleWinner.status == WINNER_CONFIRMED,
        )
        .limit(1)
    )
    return found is not None


async def _classify(db: AsyncSession, raffle: Raffle, number: int | None) -> tuple[str, RaffleDrawEntry | None]:
    if raffle.status != RAFFLE_FROZEN:
        return LOOKUP_NOT_FROZEN, None
    if number is None:
        return LOOKUP_NOT_A_NUMBER, None
    if number < 1 or number > (raffle.frozen_entries_count or 0):
        return LOOKUP_OUT_OF_RANGE, None
    entry = await db.get(RaffleDrawEntry, (raffle.id, number), populate_existing=True)
    if entry is None or entry.excluded_at is not None:
        return LOOKUP_EXCLUDED, entry
    if entry.ticket_id is None or entry.user_id is None:
        return LOOKUP_OWNER_DELETED, entry
    if await _confirmed_ticket_win(db, raffle.id, entry.ticket_id):
        return LOOKUP_TICKET_ALREADY_WON, entry
    ticket = await db.get(RaffleTicket, entry.ticket_id, populate_existing=True)
    if ticket is None or ticket.status != TICKET_ACTIVE:
        return LOOKUP_EXCLUDED, entry
    if raffle.one_prize_per_user and await _confirmed_owner_win(db, raffle.id, entry.user_id):
        return LOOKUP_OWNER_ALREADY_WON, entry
    return LOOKUP_FOUND, entry


async def lookup(
    db: AsyncSession, raffle_id: int, *, actor_user_id: int, input_raw: str, ip: str | None = None
) -> dict[str, Any]:
    """«Найти билет». Журналирует каждый ввод. Без commit."""
    raffle = await get_raffle(db, raffle_id)
    raw = (input_raw or '')[:64]
    number = normalize_lookup_input(raw)
    result, entry = await _classify(db, raffle, number)
    event = await append_event(
        db,
        raffle.id,
        EV_LOOKUP,
        actor_user_id=actor_user_id,
        input_raw=raw,
        live_number=number,
        result=result,
        ticket_id=entry.ticket_id if entry is not None else None,
        ip=ip,
    )
    response: dict[str, Any] = {
        'lookup_id': event.id,
        'input_normalized': str(number) if number is not None else None,
        'live_number': number,
        'result': result,
        'card': None,
    }
    if result == LOOKUP_FOUND and entry is not None:
        response['card'] = {'live_number': entry.live_number, 'public_code': entry.public_code}
    return response


async def _own_lookup(db: AsyncSession, raffle_id: int, lookup_id: int, actor_user_id: int) -> RaffleDrawEvent:
    event = await db.get(RaffleDrawEvent, lookup_id)
    if (
        event is None
        or event.raffle_id != raffle_id
        or event.action != EV_LOOKUP
        or event.actor_user_id != actor_user_id
    ):
        raise RaffleNotFound('lookup_not_found')
    return event


async def _latest_lookup_id(db: AsyncSession, raffle_id: int, actor_user_id: int) -> int | None:
    return await db.scalar(
        select(RaffleDrawEvent.id)
        .where(
            RaffleDrawEvent.raffle_id == raffle_id,
            RaffleDrawEvent.actor_user_id == actor_user_id,
            RaffleDrawEvent.action == EV_LOOKUP,
        )
        .order_by(RaffleDrawEvent.id.desc())
        .limit(1)
    )


def contact_links(
    profile: RaffleParticipantProfile | pii.ProfileView | None, fallback_username: str | None
) -> dict[str, str | None]:
    profile = pii.view(profile)
    username = (profile.telegram_username if profile is not None else None) or fallback_username
    whatsapp = profile.whatsapp if profile is not None else None
    phone = profile.phone if profile is not None else None
    return {
        'telegram': f'https://t.me/{username}' if username else None,
        'whatsapp': f'https://wa.me/{whatsapp.removeprefix("+")}' if whatsapp else None,
        'phone': f'tel:{phone}' if phone else None,
    }


def profile_payload(profile: RaffleParticipantProfile | pii.ProfileView | None) -> dict[str, Any] | None:
    profile = pii.view(profile)
    if profile is None:
        return None
    return {
        'last_name': profile.last_name,
        'first_name': profile.first_name,
        'middle_name': profile.middle_name,
        'phone': profile.phone,
        'telegram_username': profile.telegram_username,
        'whatsapp': profile.whatsapp,
        'preferred_contact': profile.preferred_contact,
        'pd_consent_at': profile.pd_consent_at,
    }


async def lookup_contacts(
    db: AsyncSession, raffle_id: int, lookup_id: int, *, actor_user_id: int, ip: str | None = None
) -> dict[str, Any]:
    """Окно ведущего: контакты владельца номера. Только для ПОСЛЕДНЕГО поиска этого админа."""
    event = await _own_lookup(db, raffle_id, lookup_id, actor_user_id)
    if await _latest_lookup_id(db, raffle_id, actor_user_id) != event.id:
        raise RaffleConflict('lookup_superseded')
    if event.result not in _RESULTS_WITH_OWNER or event.live_number is None:
        raise RaffleConflict('lookup_without_owner')
    entry = await db.get(RaffleDrawEntry, (raffle_id, event.live_number))
    if entry is None or entry.user_id is None:
        raise RaffleConflict('lookup_without_owner')
    user = await db.get(User, entry.user_id)
    profile = await db.get(RaffleParticipantProfile, entry.user_id)
    await pii.ensure_keyring(db)
    await append_event(
        db,
        raffle_id,
        EV_CONTACTS_SHOWN,
        actor_user_id=actor_user_id,
        live_number=event.live_number,
        ticket_id=entry.ticket_id,
        ip=ip,
        details={'lookup_id': event.id, 'has_profile': profile is not None},
    )
    fallback_username = user.username if user is not None else None
    return {
        'lookup_id': event.id,
        'live_number': event.live_number,
        'has_profile': profile is not None,
        'profile': profile_payload(profile),
        'preferred_contact': profile.preferred_contact if profile is not None else None,
        'contact_links': contact_links(profile, fallback_username),
    }


async def lookup_profile_link(
    db: AsyncSession, raffle_id: int, lookup_id: int, *, actor_user_id: int, ip: str | None = None
) -> dict[str, str]:
    event = await _own_lookup(db, raffle_id, lookup_id, actor_user_id)
    if event.live_number is None:
        raise RaffleConflict('lookup_without_owner')
    entry = await db.get(RaffleDrawEntry, (raffle_id, event.live_number))
    if entry is None or entry.user_id is None:
        raise RaffleConflict('lookup_without_owner')
    await append_event(
        db,
        raffle_id,
        EV_PROFILE_OPENED,
        actor_user_id=actor_user_id,
        live_number=event.live_number,
        ip=ip,
        details={'lookup_id': event.id},
    )
    return {'url': f'/admin/users/{entry.user_id}'}


async def _free_slot(db: AsyncSession, prize: RafflePrize) -> int | None:
    taken = set(
        (
            await db.execute(
                select(RaffleWinner.slot_no).where(
                    RaffleWinner.prize_id == prize.id, RaffleWinner.status == WINNER_CONFIRMED
                )
            )
        )
        .scalars()
        .all()
    )
    for slot in range(1, prize.quantity + 1):
        if slot not in taken:
            return slot
    return None


async def fix_winner(
    db: AsyncSession,
    raffle_id: int,
    *,
    actor_user_id: int,
    lookup_id: int,
    prize_id: int,
    slot_no: int | None = None,
    ip: str | None = None,
) -> RaffleWinner:
    """Фиксация победителя. Сериализуется ``FOR UPDATE`` розыгрыша. Без commit.

    Частичные UNIQUE (билет / слот / пользователь среди confirmed) — последняя
    линия защиты: ``IntegrityError`` вызывающий превращает в 409.
    """
    raffle = await lock_raffle(db, raffle_id)
    if raffle.status != RAFFLE_FROZEN:
        raise RaffleConflict('raffle_not_frozen')
    event = await _own_lookup(db, raffle_id, lookup_id, actor_user_id)
    created_at = event.created_at if event.created_at.tzinfo else event.created_at.replace(tzinfo=UTC)
    if datetime.now(UTC) - created_at > _lookup_ttl():
        raise RaffleConflict('lookup_expired')
    if event.live_number is None:
        raise RaffleConflict('lookup_without_owner')

    result, entry = await _classify(db, raffle, event.live_number)
    if result != LOOKUP_FOUND or entry is None:
        # Повторная попытка тоже журналируется.
        await append_event(
            db,
            raffle_id,
            EV_WINNER_FIXED,
            actor_user_id=actor_user_id,
            live_number=event.live_number,
            result=result,
            prize_id=prize_id,
            ip=ip,
            details={'lookup_id': lookup_id, 'rejected': True},
        )
        # persist=True: вызывающий коммитит журнал отказа перед ответом 409.
        raise RaffleConflict(result, persist=True)

    prize = await db.get(RafflePrize, prize_id)
    if prize is None or prize.raffle_id != raffle_id:
        raise RaffleNotFound('prize_not_found')
    if slot_no is None:
        slot_no = await _free_slot(db, prize)
        if slot_no is None:
            raise RaffleConflict('no_free_slot')
    elif not 1 <= slot_no <= prize.quantity:
        raise RaffleValidation('slot_out_of_range')
    else:
        taken = await db.scalar(
            select(RaffleWinner.id).where(
                RaffleWinner.prize_id == prize.id,
                RaffleWinner.slot_no == slot_no,
                RaffleWinner.status == WINNER_CONFIRMED,
            )
        )
        if taken is not None:
            raise RaffleConflict('slot_taken')

    ticket = await db.scalar(
        select(RaffleTicket)
        .where(RaffleTicket.id == entry.ticket_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if ticket is None or ticket.status != TICKET_ACTIVE:
        raise RaffleConflict('ticket_not_active')
    now = datetime.now(UTC)
    winner = RaffleWinner(
        raffle_id=raffle_id,
        prize_id=prize.id,
        slot_no=slot_no,
        live_number=entry.live_number,
        ticket_id=ticket.id,
        user_id=entry.user_id,
        unique_user_key=entry.user_id if raffle.one_prize_per_user else None,
        status=WINNER_CONFIRMED,
        needs_redraw=False,
        lookup_id=event.id,
        fixed_by_user_id=actor_user_id,
        fixed_at=now,
        handover_status='pending',
    )
    db.add(winner)
    ticket.status = TICKET_WON
    ticket.status_changed_at = now
    await db.flush()
    # Слот снова занят: старые снятые победы этого слота больше не требуют переразыгрыша.
    await db.execute(
        update(RaffleWinner)
        .where(
            RaffleWinner.prize_id == prize.id,
            RaffleWinner.slot_no == slot_no,
            RaffleWinner.status == WINNER_REVOKED,
            RaffleWinner.needs_redraw.is_(True),
        )
        .values(needs_redraw=False)
    )
    await enqueue(db, raffle_id, entry.user_id, NOTIFY_WINNER, f'win:w{winner.id}')
    await append_event(
        db,
        raffle_id,
        EV_WINNER_FIXED,
        actor_user_id=actor_user_id,
        live_number=entry.live_number,
        result=LOOKUP_FOUND,
        ticket_id=ticket.id,
        winner_id=winner.id,
        prize_id=prize.id,
        ip=ip,
        details={'lookup_id': event.id, 'slot_no': slot_no},
    )
    _ws_winner_changed(db, raffle_id, prize.id, slot_no)
    return winner


def _ws_winner_changed(db: AsyncSession, raffle_id: int, prize_id: int, slot_no: int) -> None:
    async def effect() -> None:
        await ws_to_admins(
            {'type': 'raffle.winner_changed', 'raffle_id': raffle_id, 'prize_id': prize_id, 'slot_no': slot_no}
        )

    on_commit(db, effect)


async def revoke_winner(
    db: AsyncSession, raffle_id: int, winner_id: int, *, actor_user_id: int, reason: str | None, ip: str | None = None
) -> RaffleWinner:
    """Снятие ошибочной победы ведущим: слот получает ``needs_redraw``, билет снова ``active``."""
    raffle = await lock_raffle(db, raffle_id)
    if raffle.status != RAFFLE_FROZEN:
        raise RaffleConflict('raffle_not_frozen')
    winner = await db.scalar(
        select(RaffleWinner)
        .where(RaffleWinner.id == winner_id, RaffleWinner.raffle_id == raffle_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if winner is None:
        raise RaffleNotFound('winner_not_found')
    if winner.status != WINNER_CONFIRMED:
        raise RaffleConflict('winner_not_confirmed')
    now = datetime.now(UTC)
    winner.status = WINNER_REVOKED
    winner.revoked_reason = REVOKE_ADMIN_MISTAKE
    winner.revoked_at = now
    winner.needs_redraw = True
    if winner.ticket_id is not None:
        await db.execute(
            update(RaffleTicket)
            .where(RaffleTicket.id == winner.ticket_id, RaffleTicket.status == TICKET_WON)
            .values(status=TICKET_ACTIVE, status_changed_at=now)
        )
    await db.flush()
    await append_event(
        db,
        raffle_id,
        EV_WINNER_REVOKED,
        actor_user_id=actor_user_id,
        live_number=winner.live_number,
        winner_id=winner.id,
        prize_id=winner.prize_id,
        result=REVOKE_ADMIN_MISTAKE,
        ip=ip,
        details={'note': (reason or '')[:200]} if reason else None,
    )
    _ws_winner_changed(db, raffle_id, winner.prize_id, winner.slot_no)
    return winner


async def update_handover(
    db: AsyncSession,
    raffle_id: int,
    winner_id: int,
    *,
    actor_user_id: int,
    handover_status: str,
    note: str | None,
    ip: str | None = None,
) -> RaffleWinner:
    if handover_status not in HANDOVER_STATUSES:
        raise RaffleValidation('invalid_handover_status')
    winner = await db.scalar(
        select(RaffleWinner)
        .where(RaffleWinner.id == winner_id, RaffleWinner.raffle_id == raffle_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if winner is None:
        raise RaffleNotFound('winner_not_found')
    now = datetime.now(UTC)
    winner.handover_status = handover_status
    winner.handover_note = (note or '').strip()[:500] or None
    winner.handover_by_user_id = actor_user_id
    winner.handed_over_at = now if handover_status == HANDOVER_HANDED_OVER else None
    await db.flush()
    # Текст заметки может содержать ПДн — в журнал идёт только статус.
    await append_event(
        db,
        raffle_id,
        EV_HANDOVER_CHANGED,
        actor_user_id=actor_user_id,
        winner_id=winner.id,
        prize_id=winner.prize_id,
        result=handover_status,
        ip=ip,
    )
    return winner


# --- Состояние эфирной панели (без ПДн) ----------------------------------------------


async def live_state(db: AsyncSession, raffle_id: int, lang: str) -> dict[str, Any]:
    raffle = await get_raffle(db, raffle_id)
    excluded = (
        await db.execute(
            select(RaffleDrawEntry.live_number)
            .where(RaffleDrawEntry.raffle_id == raffle_id, RaffleDrawEntry.excluded_at.is_not(None))
            .order_by(RaffleDrawEntry.live_number)
        )
    ).scalars()
    prizes = (
        (
            await db.execute(
                select(RafflePrize)
                .where(RafflePrize.raffle_id == raffle_id)
                .order_by(RafflePrize.position, RafflePrize.id)
            )
        )
        .scalars()
        .all()
    )
    winners = (
        (await db.execute(select(RaffleWinner).where(RaffleWinner.raffle_id == raffle_id).order_by(RaffleWinner.id)))
        .scalars()
        .all()
    )
    confirmed = {(w.prize_id, w.slot_no): w for w in winners if w.status == WINNER_CONFIRMED}
    redraw = {(w.prize_id, w.slot_no) for w in winners if w.status == WINNER_REVOKED and w.needs_redraw}
    total = raffle.frozen_entries_count or 0
    return {
        'raffle_id': raffle.id,
        'title': pick_text(raffle.title_i18n, lang),
        'status': raffle.status,
        'draw_at': raffle.draw_at,
        'stream_url': raffle.stream_url,
        'total_entries': total,
        'range': {'min': 1 if total else 0, 'max': total},
        'excluded_numbers': list(excluded),
        'snapshot_hash': raffle.snapshot_hash,
        'one_prize_per_user': raffle.one_prize_per_user,
        'prizes': [
            {
                'id': prize.id,
                'title': pick_text(prize.title_i18n, lang),
                'quantity': prize.quantity,
                'slots': [
                    {
                        'slot_no': slot,
                        'winner_id': confirmed[(prize.id, slot)].id if (prize.id, slot) in confirmed else None,
                        'live_number': confirmed[(prize.id, slot)].live_number
                        if (prize.id, slot) in confirmed
                        else None,
                        'needs_redraw': (prize.id, slot) in redraw and (prize.id, slot) not in confirmed,
                    }
                    for slot in range(1, prize.quantity + 1)
                ],
            }
            for prize in prizes
        ],
    }


def is_closed(raffle: Raffle) -> bool:
    return raffle.status == RAFFLE_COMPLETED
