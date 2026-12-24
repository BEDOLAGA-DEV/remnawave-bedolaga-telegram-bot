"""Чтения для пользователя (кабинет и бот): разделы, «Мои билеты», анкета.

Возвращают простые словари — их сериализуют схемы кабинета и экраны бота.
Никаких данных других участников, кроме опубликованного списка «номер → код».
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import (
    Raffle,
    RaffleDrawEntry,
    RaffleParticipation,
    RafflePrize,
    RaffleThreshold,
    RaffleTicket,
    User,
)

from . import consent_page, pii, profile as profile_service
from .constants import (
    CARRY_CARRY,
    LIVE_TICKET_STATUSES,
    PROFILE_MODE_NONE,
    RAFFLE_ACTIVE,
    RAFFLE_COMPLETED,
    RAFFLE_FROZEN,
    TICKET_ACTIVE,
    TICKET_ANNULLED,
    TICKET_PENDING_PROFILE,
    TICKET_STATUSES,
    TICKET_WON,
)
from .i18n import pick_text


COMPLETED_VISIBLE_DAYS = 30


def banner_url(raffle: Raffle) -> str | None:
    path = raffle.banner_media_path
    if not path:
        return None
    if path.startswith(('http://', 'https://', '/')):
        return path
    return f'/uploads/{path}'


def visible_filter(now: datetime | None = None):
    now = now or datetime.now(UTC)
    return (
        Raffle.is_published.is_(True),
        or_(
            Raffle.status.in_((RAFFLE_ACTIVE, RAFFLE_FROZEN)),
            (Raffle.status == RAFFLE_COMPLETED) & (Raffle.completed_at >= now - timedelta(days=COMPLETED_VISIBLE_DAYS)),
        ),
    )


async def list_visible_raffles(db: AsyncSession) -> list[Raffle]:
    result = await db.execute(select(Raffle).where(*visible_filter()).order_by(Raffle.draw_at, Raffle.id))
    return list(result.scalars().all())


async def get_visible_raffle(db: AsyncSession, raffle_id: int) -> Raffle | None:
    return await db.scalar(select(Raffle).where(Raffle.id == raffle_id, *visible_filter()))


async def has_visible_raffle(db: AsyncSession) -> int | None:
    """id первого активного/замороженного опубликованного розыгрыша (для меню и флага)."""
    return await db.scalar(
        select(Raffle.id)
        .where(Raffle.is_published.is_(True), Raffle.status.in_((RAFFLE_ACTIVE, RAFFLE_FROZEN)))
        .order_by(Raffle.draw_at, Raffle.id)
        .limit(1)
    )


async def dashboard_banner(db: AsyncSession, raffle_id: int | None, user: User, lang: str) -> dict[str, Any] | None:
    """Баннер на главной кабинета: ближайший опубликованный активный/замороженный розыгрыш (§9.5)."""
    if raffle_id is None:
        return None
    raffle = await db.get(Raffle, raffle_id)
    if raffle is None or not raffle.is_published or raffle.status not in (RAFFLE_ACTIVE, RAFFLE_FROZEN):
        return None
    return {
        'id': raffle.id,
        'title': pick_text(raffle.title_i18n, lang),
        'status': raffle.status,
        'banner_url': banner_url(raffle),
        'accrual_ends_at': raffle.accrual_ends_at,
        'draw_at': raffle.draw_at,
        'stream_url': raffle.stream_url,
        'my_tickets': summary_from_counts(await ticket_counts(db, raffle.id, user.id)),
    }


async def ticket_counts(db: AsyncSession, raffle_id: int, user_id: int) -> dict[str, int]:
    rows = await db.execute(
        select(RaffleTicket.status, func.count(RaffleTicket.id))
        .where(RaffleTicket.raffle_id == raffle_id, RaffleTicket.user_id == user_id)
        .group_by(RaffleTicket.status)
    )
    counts = Counter(dict.fromkeys(TICKET_STATUSES, 0))
    for status, count in rows.all():
        counts[status] = int(count)
    return dict(counts)


def held_total(counts: dict[str, int]) -> int:
    """Сколько билетов есть на руках: аннулированные (возврат, решение админа) не считаются."""
    return sum(count for status, count in counts.items() if status != TICKET_ANNULLED)


def summary_from_counts(counts: dict[str, int]) -> dict[str, int]:
    return {
        'total': held_total(counts),
        'active': counts.get(TICKET_ACTIVE, 0),
        'pending_profile': counts.get(TICKET_PENDING_PROFILE, 0),
        'won': counts.get(TICKET_WON, 0),
    }


async def thresholds_of(db: AsyncSession, raffle_id: int) -> list[dict[str, int]]:
    rows = await db.execute(
        select(RaffleThreshold.min_amount_kopeks, RaffleThreshold.tickets_count)
        .where(RaffleThreshold.raffle_id == raffle_id)
        .order_by(RaffleThreshold.min_amount_kopeks)
    )
    return [{'min_amount_kopeks': int(amount), 'tickets': int(tickets)} for amount, tickets in rows.all()]


async def prizes_of(db: AsyncSession, raffle_id: int, lang: str) -> list[dict[str, Any]]:
    rows = await db.execute(
        select(RafflePrize).where(RafflePrize.raffle_id == raffle_id).order_by(RafflePrize.position, RafflePrize.id)
    )
    return [
        {
            'title': pick_text(prize.title_i18n, lang),
            'description': pick_text(prize.description_i18n, lang) or None,
            'quantity': prize.quantity,
        }
        for prize in rows.scalars().all()
    ]


async def profile_block(db: AsyncSession, raffle: Raffle, user_id: int) -> dict[str, Any]:
    profile = await profile_service.get_profile(db, user_id)
    participation = await profile_service.get_participation(db, raffle.id, user_id)
    status = profile_service.profile_status(raffle, profile, participation)
    return {
        'mode': raffle.profile_mode,
        'required': raffle.profile_mode != PROFILE_MODE_NONE,
        'complete': status.complete,
        'missing_fields': status.missing_fields,
        'pd_consent': status.pd_consent,
        'rules_accepted': status.rules_accepted,
    }


def list_item(raffle: Raffle, lang: str, counts: dict[str, int]) -> dict[str, Any]:
    return {
        'id': raffle.id,
        'title': pick_text(raffle.title_i18n, lang),
        'status': raffle.status,
        'banner_url': banner_url(raffle),
        'accrual_starts_at': raffle.accrual_starts_at,
        'accrual_ends_at': raffle.accrual_ends_at,
        'draw_at': raffle.draw_at,
        'my_tickets': summary_from_counts(counts),
    }


async def raffle_list(db: AsyncSession, user: User, lang: str) -> list[dict[str, Any]]:
    items = []
    for raffle in await list_visible_raffles(db):
        items.append(list_item(raffle, lang, await ticket_counts(db, raffle.id, user.id)))
    return items


async def raffle_card(db: AsyncSession, raffle: Raffle, user: User, lang: str) -> dict[str, Any]:
    counts = await ticket_counts(db, raffle.id, user.id)
    return {
        'id': raffle.id,
        'title': pick_text(raffle.title_i18n, lang),
        'description_html': pick_text(raffle.description_i18n, lang) or None,
        'rules_html': pick_text(raffle.rules_i18n, lang) or None,
        'banner_url': banner_url(raffle),
        'prizes': await prizes_of(db, raffle.id, lang),
        'thresholds': await thresholds_of(db, raffle.id),
        'max_tickets_per_user': raffle.max_tickets_per_user,
        'accrual_starts_at': raffle.accrual_starts_at,
        'accrual_ends_at': raffle.accrual_ends_at,
        'draw_at': raffle.draw_at,
        'timezone': raffle.timezone,
        'stream_url': raffle.stream_url,
        'status': raffle.status,
        'profile': await profile_block(db, raffle, user.id),
        'snapshot_hash': raffle.snapshot_hash if raffle.status in (RAFFLE_FROZEN, RAFFLE_COMPLETED) else None,
        'frozen_entries_count': raffle.frozen_entries_count,
        'numbers_published': bool(raffle.publish_numbers_after_draw and raffle.status == RAFFLE_COMPLETED),
        'my_tickets_summary': summary_from_counts(counts),
    }


def _carry_over(raffle: Raffle, status: str) -> bool:
    if raffle.carry_over_target_id is None:
        return False
    if status in LIVE_TICKET_STATUSES:
        return raffle.carry_over_mode == CARRY_CARRY
    if status == TICKET_WON:
        return raffle.winner_carry_over_mode == CARRY_CARRY
    return False


async def user_tickets(
    db: AsyncSession, raffle: Raffle, user_id: int, *, page: int = 1, limit: int = 20
) -> dict[str, Any]:
    page = max(1, page)
    limit = max(1, min(limit, 100))
    counts = await ticket_counts(db, raffle.id, user_id)
    rows = await db.execute(
        select(RaffleTicket, RaffleDrawEntry.live_number, RaffleDrawEntry.excluded_at)
        .outerjoin(
            RaffleDrawEntry,
            (RaffleDrawEntry.ticket_id == RaffleTicket.id) & (RaffleDrawEntry.raffle_id == RaffleTicket.raffle_id),
        )
        .where(RaffleTicket.raffle_id == raffle.id, RaffleTicket.user_id == user_id)
        .order_by(RaffleTicket.issued_at, RaffleTicket.id)
        .offset((page - 1) * limit)
        .limit(limit)
    )
    items = []
    for ticket, live_number, excluded_at in rows.all():
        items.append(
            {
                'public_code': ticket.public_code,
                'live_number': live_number if excluded_at is None else None,
                'issued_at': ticket.issued_at,
                'expires_at': raffle.draw_at,
                'carry_over': _carry_over(raffle, ticket.status),
                'status': ticket.status,
            }
        )
    return {
        'total': sum(counts.values()),
        'by_status': counts,
        'page': page,
        'limit': limit,
        'items': items,
        'snapshot_hash': raffle.snapshot_hash,
    }


async def profile_view(db: AsyncSession, user: User, lang: str) -> dict[str, Any]:
    raffles = await profile_service.visible_profile_raffles(db)
    config = profile_service.merged_field_config(raffles)
    profile = await profile_service.get_profile(db, user.id)
    await pii.ensure_keyring(db)
    shown = pii.view(profile)
    values = {field: getattr(shown, field) for field in config} if shown is not None else {}
    # Один текст согласия на все розыгрыши — юридическая страница (решение владельца №12).
    consent_text = await consent_page.consent_html(db, lang)
    rules = []
    for raffle in raffles:
        participation = await db.get(RaffleParticipation, (raffle.id, user.id))
        rules.append(
            {
                'raffle_id': raffle.id,
                'title': pick_text(raffle.title_i18n, lang),
                'accepted_at': participation.rules_accepted_at if participation else None,
                'pd_consent_text': consent_text,
            }
        )
    return {
        'fields_config': config,
        'contact_channels': profile_service.allowed_contact_channels(config),
        'values': values,
        'exists': profile is not None,
        'pd_consent_at': profile.pd_consent_at if profile is not None else None,
        'pd_consent_text': consent_text,
        'raffles_rules': rules,
    }


async def published_numbers(db: AsyncSession, raffle: Raffle) -> list[dict[str, Any]] | None:
    """Список «номер → публичный код» после эфира (решение №13: по переключателю, без ПДн)."""
    if not (raffle.publish_numbers_after_draw and raffle.status == RAFFLE_COMPLETED):
        return None
    rows = await db.execute(
        select(RaffleDrawEntry.live_number, RaffleDrawEntry.public_code, RaffleDrawEntry.excluded_at)
        .where(RaffleDrawEntry.raffle_id == raffle.id)
        .order_by(RaffleDrawEntry.live_number)
    )
    return [
        {'live_number': number, 'public_code': code, 'excluded': excluded_at is not None}
        for number, code, excluded_at in rows.all()
    ]


async def public_numbers_raffle(db: AsyncSession, raffle_id: int) -> Raffle | None:
    """Розыгрыш для публичной страницы номеров: опубликован, завершён, админ включил публикацию.

    Без ограничения «30 дней после завершения» — список нужен для проверки и позже.
    """
    return await db.scalar(
        select(Raffle).where(
            Raffle.id == raffle_id,
            Raffle.is_published.is_(True),
            Raffle.status == RAFFLE_COMPLETED,
            Raffle.publish_numbers_after_draw.is_(True),
        )
    )


def cabinet_url(path: str) -> str:
    base = (getattr(settings, 'CABINET_URL', '') or '').rstrip('/')
    return f'{base}{path}' if base else ''
