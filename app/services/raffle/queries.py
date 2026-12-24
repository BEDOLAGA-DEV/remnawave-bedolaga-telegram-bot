"""Админские чтения розыгрыша: список, карточка, участники, начисления, статистика,
победители, история и журнал эфира.

Контакты из анкет (ПДн) попадают в ответ только при ``include_pii=True`` —
вызывающий роут решает это по праву ``raffle:pii``.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.crud.transaction import REAL_PAYMENT_METHODS
from app.database.models import (
    GuestPurchase,
    Raffle,
    RaffleDrawEntry,
    RaffleDrawEvent,
    RaffleNotificationRule,
    RaffleParticipantProfile,
    RafflePaymentAward,
    RafflePrize,
    RaffleThreshold,
    RaffleTicket,
    RaffleWinner,
    Transaction,
    User,
)

from . import pii
from .audit import chain_is_valid
from .classifier import ELIGIBLE_GIFT_STATUSES, ELIGIBLE_TRANSACTION_TYPES, parse_gaps, resolve_gift_method
from .constants import (
    AWARD_ACTIVE,
    AWARD_LATE,
    HANDOVER_HANDED_OVER,
    PROFILE_MODE_AT_HANDOVER,
    RAFFLE_COMPLETED,
    REVOKE_PAYMENT_DISPUTED,
    REVOKE_PAYMENT_REFUND,
    TICKET_STATUSES,
    WINNER_CONFIRMED,
    WINNER_REVOKED,
)
from .errors import RaffleNotFound
from .i18n import pick_text
from .live import contact_links, profile_payload
from .profile import mask_name
from .views import held_total


logger = structlog.get_logger(__name__)


def _page(page: int, limit: int, max_limit: int = 200) -> tuple[int, int, int]:
    page = max(1, int(page or 1))
    limit = max(1, min(int(limit or 50), max_limit))
    return page, limit, (page - 1) * limit


def _tz(raffle: Raffle) -> ZoneInfo:
    try:
        return ZoneInfo(raffle.timezone or 'UTC')
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo('UTC')


async def get_raffle(db: AsyncSession, raffle_id: int) -> Raffle:
    raffle = await db.get(Raffle, raffle_id)
    if raffle is None:
        raise RaffleNotFound('raffle_not_found')
    return raffle


# --- Счётчики ---------------------------------------------------------------------


async def ticket_status_counts(db: AsyncSession, raffle_ids: list[int]) -> dict[int, dict[str, int]]:
    result: dict[int, dict[str, int]] = {rid: dict.fromkeys(TICKET_STATUSES, 0) for rid in raffle_ids}
    if not raffle_ids:
        return result
    rows = await db.execute(
        select(RaffleTicket.raffle_id, RaffleTicket.status, func.count(RaffleTicket.id))
        .where(RaffleTicket.raffle_id.in_(raffle_ids))
        .group_by(RaffleTicket.raffle_id, RaffleTicket.status)
    )
    for raffle_id, status, count in rows.all():
        result[raffle_id][status] = int(count)
    return result


async def participant_counts(db: AsyncSession, raffle_ids: list[int]) -> dict[int, int]:
    if not raffle_ids:
        return {}
    rows = await db.execute(
        select(RaffleTicket.raffle_id, func.count(func.distinct(RaffleTicket.user_id)))
        .where(RaffleTicket.raffle_id.in_(raffle_ids))
        .group_by(RaffleTicket.raffle_id)
    )
    return {raffle_id: int(count) for raffle_id, count in rows.all()}


async def late_award_counts(db: AsyncSession, raffle_ids: list[int]) -> dict[int, int]:
    if not raffle_ids:
        return {}
    rows = await db.execute(
        select(RafflePaymentAward.raffle_id, func.count(RafflePaymentAward.id))
        .where(RafflePaymentAward.raffle_id.in_(raffle_ids), RafflePaymentAward.status == AWARD_LATE)
        .group_by(RafflePaymentAward.raffle_id)
    )
    return {raffle_id: int(count) for raffle_id, count in rows.all()}


async def redraw_counts(db: AsyncSession, raffle_ids: list[int]) -> dict[int, int]:
    if not raffle_ids:
        return {}
    rows = await db.execute(
        select(RaffleWinner.raffle_id, func.count(RaffleWinner.id))
        .where(
            RaffleWinner.raffle_id.in_(raffle_ids),
            RaffleWinner.status == WINNER_REVOKED,
            RaffleWinner.needs_redraw.is_(True),
        )
        .group_by(RaffleWinner.raffle_id)
    )
    return {raffle_id: int(count) for raffle_id, count in rows.all()}


def raffle_brief(raffle: Raffle, lang: str) -> dict[str, Any]:
    return {
        'id': raffle.id,
        'title': pick_text(raffle.title_i18n, lang),
        'status': raffle.status,
        'is_published': raffle.is_published,
        'accrual_starts_at': raffle.accrual_starts_at,
        'accrual_ends_at': raffle.accrual_ends_at,
        'draw_at': raffle.draw_at,
        'timezone': raffle.timezone,
        'frozen_entries_count': raffle.frozen_entries_count,
        'completed_at': raffle.completed_at,
    }


async def list_raffles(
    db: AsyncSession, *, lang: str, status: str | None = None, page: int = 1, limit: int = 50
) -> dict[str, Any]:
    page, limit, offset = _page(page, limit)
    query = select(Raffle)
    count_query = select(func.count(Raffle.id))
    if status:
        query = query.where(Raffle.status == status)
        count_query = count_query.where(Raffle.status == status)
    total = int(await db.scalar(count_query) or 0)
    raffles = list(
        (await db.execute(query.order_by(Raffle.draw_at.desc(), Raffle.id.desc()).offset(offset).limit(limit)))
        .scalars()
        .all()
    )
    ids = [raffle.id for raffle in raffles]
    tickets = await ticket_status_counts(db, ids)
    participants = await participant_counts(db, ids)
    late = await late_award_counts(db, ids)
    redraw = await redraw_counts(db, ids)
    items = []
    for raffle in raffles:
        item = raffle_brief(raffle, lang)
        item['participants_count'] = participants.get(raffle.id, 0)
        item['tickets_by_status'] = tickets.get(raffle.id, {})
        item['tickets_total'] = held_total(tickets.get(raffle.id, {}))
        item['late_awards_count'] = late.get(raffle.id, 0)
        item['needs_redraw_count'] = redraw.get(raffle.id, 0)
        items.append(item)
    return {'items': items, 'total': total, 'page': page, 'limit': limit}


async def _pii_ready(db: AsyncSession) -> bool:
    try:
        await pii.ensure_keyring(db)
    except Exception as error:
        logger.warning('Ключи анкет недоступны', error_type=type(error).__name__)
        return False
    return pii.encryption_ready()


async def _missed_while_unpublished(db: AsyncSession, raffle: Raffle) -> int | None:
    """Сколько платежей пропущено, пока розыгрыш снят с публикации (для диалога «догонять?»)."""
    if raffle.is_published:
        return None
    from .accrual import count_missed_payments
    from .lifecycle import paused_window

    window = paused_window(raffle, datetime.now(UTC))
    if window is None:
        return None
    return await count_missed_payments(db, raffle, *window)


async def raffle_detail(db: AsyncSession, raffle: Raffle, lang: str) -> dict[str, Any]:
    """Полная карточка для админки: все поля, пороги, призы, правила уведомлений."""
    thresholds = (
        (
            await db.execute(
                select(RaffleThreshold)
                .where(RaffleThreshold.raffle_id == raffle.id)
                .order_by(RaffleThreshold.min_amount_kopeks)
            )
        )
        .scalars()
        .all()
    )
    prizes = (
        (
            await db.execute(
                select(RafflePrize)
                .where(RafflePrize.raffle_id == raffle.id)
                .order_by(RafflePrize.position, RafflePrize.id)
            )
        )
        .scalars()
        .all()
    )
    rules = (
        (
            await db.execute(
                select(RaffleNotificationRule)
                .where(RaffleNotificationRule.raffle_id == raffle.id)
                .order_by(RaffleNotificationRule.event_key, RaffleNotificationRule.offset_days.desc())
            )
        )
        .scalars()
        .all()
    )
    ids = [raffle.id]
    tickets = (await ticket_status_counts(db, ids))[raffle.id]
    from .views import banner_url

    return {
        'id': raffle.id,
        'version': raffle.version,
        'status': raffle.status,
        'is_published': raffle.is_published,
        'title': pick_text(raffle.title_i18n, lang),
        'title_i18n': raffle.title_i18n or {},
        'description_i18n': raffle.description_i18n or {},
        'rules_i18n': raffle.rules_i18n or {},
        'banner_media_path': raffle.banner_media_path,
        'banner_url': banner_url(raffle),
        'accrual_starts_at': raffle.accrual_starts_at,
        'accrual_ends_at': raffle.accrual_ends_at,
        'draw_at': raffle.draw_at,
        'stream_url': raffle.stream_url,
        'timezone': raffle.timezone,
        'profile_mode': raffle.profile_mode,
        'profile_fields': raffle.profile_fields or {},
        'one_prize_per_user': raffle.one_prize_per_user,
        'carry_over_mode': raffle.carry_over_mode,
        'winner_carry_over_mode': raffle.winner_carry_over_mode,
        'carry_over_target_id': raffle.carry_over_target_id,
        'excluded_payment_methods': list(raffle.excluded_payment_methods or []),
        'exclude_admins': raffle.exclude_admins,
        'auto_freeze_minutes_before_draw': raffle.auto_freeze_minutes_before_draw,
        'publish_numbers_after_draw': raffle.publish_numbers_after_draw,
        'count_recurrent_payments': raffle.count_recurrent_payments,
        'max_tickets_per_user': raffle.max_tickets_per_user,
        'unpublished_at': raffle.unpublished_at,
        'missed_while_unpublished': await _missed_while_unpublished(db, raffle),
        'accrual_gaps': [{'starts_at': start, 'ends_at': end} for start, end in parse_gaps(raffle.accrual_gaps)],
        'pii_encryption_ready': await _pii_ready(db),
        'frozen_at': raffle.frozen_at,
        'frozen_by_user_id': raffle.frozen_by_user_id,
        'snapshot_hash': raffle.snapshot_hash,
        'frozen_entries_count': raffle.frozen_entries_count,
        'completed_at': raffle.completed_at,
        'created_by_user_id': raffle.created_by_user_id,
        'created_at': raffle.created_at,
        'updated_at': raffle.updated_at,
        'thresholds': [{'min_amount_kopeks': t.min_amount_kopeks, 'tickets': t.tickets_count} for t in thresholds],
        'prizes': [
            {
                'id': p.id,
                'position': p.position,
                'title_i18n': p.title_i18n or {},
                'description_i18n': p.description_i18n or {},
                'quantity': p.quantity,
            }
            for p in prizes
        ],
        'notification_rules': [
            {
                'id': r.id,
                'event_key': r.event_key,
                'offset_days': r.offset_days,
                'send_time': r.send_time.strftime('%H:%M') if r.send_time else None,
                'enabled': r.enabled,
                'channel_telegram': r.channel_telegram,
                'channel_email': r.channel_email,
                'text_i18n': r.text_i18n,
            }
            for r in rules
        ],
        'counters': {
            'participants': (await participant_counts(db, ids)).get(raffle.id, 0),
            'tickets_by_status': tickets,
            'tickets_total': held_total(tickets),
            'late_awards': (await late_award_counts(db, ids)).get(raffle.id, 0),
            'needs_redraw': (await redraw_counts(db, ids)).get(raffle.id, 0),
        },
        'real_payment_methods': list(REAL_PAYMENT_METHODS),
    }


# --- Участники --------------------------------------------------------------------


def _public_nick(user: User | None) -> str | None:
    """Ник без раскрытия: маска (``a****``) — для просмотра без права ``raffle:pii``."""
    if user is None:
        return None
    return mask_name(user.username or user.first_name)


async def participants(
    db: AsyncSession,
    raffle_id: int,
    *,
    include_pii: bool,
    q: str | None = None,
    status: str | None = None,
    has_profile: bool | None = None,
    page: int = 1,
    limit: int = 50,
) -> dict[str, Any]:
    await get_raffle(db, raffle_id)
    if include_pii:
        await pii.ensure_keyring(db)
    page, limit, offset = _page(page, limit)
    counts = [
        func.sum(case((RaffleTicket.status == ticket_status, 1), else_=0)).label(ticket_status)
        for ticket_status in TICKET_STATUSES
    ]
    grouped = (
        select(RaffleTicket.user_id.label('user_id'), func.count(RaffleTicket.id).label('total'), *counts)
        .where(RaffleTicket.raffle_id == raffle_id)
        .group_by(RaffleTicket.user_id)
    )
    if status:
        grouped = grouped.having(func.sum(case((RaffleTicket.status == status, 1), else_=0)) > 0)
    sub = grouped.subquery()
    query = select(sub).outerjoin(RaffleParticipantProfile, RaffleParticipantProfile.user_id == sub.c.user_id)
    if has_profile is True:
        query = query.where(RaffleParticipantProfile.user_id.is_not(None))
    elif has_profile is False:
        query = query.where(RaffleParticipantProfile.user_id.is_(None))
    if q:
        needle = q.strip()
        conditions = []
        if needle.isdigit():
            conditions.append(sub.c.user_id == int(needle))
        code = needle.upper()
        conditions.append(
            sub.c.user_id.in_(
                select(RaffleTicket.user_id).where(
                    RaffleTicket.raffle_id == raffle_id, RaffleTicket.public_code == code
                )
            )
        )
        if include_pii:
            # %, _ и \ из ввода — буквальные символы, а не шаблон LIKE.
            literal = needle.lstrip('@').replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            like = f'%{literal}%'
            conditions.append(sub.c.user_id.in_(select(User.id).where(User.username.ilike(like, escape='\\'))))
            # Анкета зашифрована: по ней только точный поиск — телефон/WhatsApp или фамилия (HMAC).
            pii_conditions = pii.search_conditions(needle)
            if pii_conditions:
                conditions.append(
                    sub.c.user_id.in_(select(RaffleParticipantProfile.user_id).where(or_(*pii_conditions)))
                )
        query = query.where(or_(*conditions))
    total = int(await db.scalar(select(func.count()).select_from(query.subquery())) or 0)
    rows = (await db.execute(query.order_by(sub.c.user_id).offset(offset).limit(limit))).all()
    user_ids = [row.user_id for row in rows]
    users = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(user_ids)))).scalars().all()}
    profiles = {
        p.user_id: p
        for p in (
            await db.execute(select(RaffleParticipantProfile).where(RaffleParticipantProfile.user_id.in_(user_ids)))
        )
        .scalars()
        .all()
    }
    amounts = dict(
        (
            await db.execute(
                select(RafflePaymentAward.user_id, func.coalesce(func.sum(RafflePaymentAward.amount_kopeks), 0))
                .where(
                    RafflePaymentAward.raffle_id == raffle_id,
                    RafflePaymentAward.status == AWARD_ACTIVE,
                    RafflePaymentAward.user_id.in_(user_ids),
                )
                .group_by(RafflePaymentAward.user_id)
            )
        ).all()
    )
    items = []
    for row in rows:
        user = users.get(row.user_id)
        profile = profiles.get(row.user_id)
        by_status = {s: int(getattr(row, s) or 0) for s in TICKET_STATUSES}
        item: dict[str, Any] = {
            'user_id': row.user_id,
            'display_name': _public_nick(user),
            'tickets_total': held_total(by_status),
            'tickets_by_status': by_status,
            'awarded_amount_kopeks': int(amounts.get(row.user_id, 0) or 0),
            'has_profile': profile is not None,
            'profile_url': f'/admin/users/{row.user_id}',
        }
        if include_pii:
            item['username'] = user.username if user is not None else None
            item['profile'] = profile_payload(profile)
            item['contact_links'] = contact_links(profile, user.username if user is not None else None)
        items.append(item)
    return {'items': items, 'total': total, 'page': page, 'limit': limit, 'include_pii': include_pii}


# --- Начисления -------------------------------------------------------------------


def award_payload(award: RafflePaymentAward) -> dict[str, Any]:
    return {
        'id': award.id,
        'user_id': award.user_id,
        'source_kind': award.source_kind,
        'source_key': award.source_key,
        'transaction_id': award.transaction_id,
        'guest_purchase_id': award.guest_purchase_id,
        'payment_method': award.payment_method,
        'amount_kopeks': award.amount_kopeks,
        'paid_at': award.paid_at,
        'threshold_min_kopeks': award.threshold_min_kopeks,
        'tickets_count': award.tickets_count,
        'status': award.status,
        'annulled_at': award.annulled_at,
        'annul_reason': award.annul_reason,
        'created_at': award.created_at,
    }


async def accruals(
    db: AsyncSession,
    raffle_id: int,
    *,
    status: str | None = None,
    user_id: int | None = None,
    page: int = 1,
    limit: int = 50,
) -> dict[str, Any]:
    await get_raffle(db, raffle_id)
    page, limit, offset = _page(page, limit)
    conditions = [RafflePaymentAward.raffle_id == raffle_id]
    if status:
        conditions.append(RafflePaymentAward.status == status)
    if user_id is not None:
        conditions.append(RafflePaymentAward.user_id == user_id)
    total = int(await db.scalar(select(func.count(RafflePaymentAward.id)).where(*conditions)) or 0)
    awards = (
        (
            await db.execute(
                select(RafflePaymentAward)
                .where(*conditions)
                .order_by(RafflePaymentAward.id.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {'items': [award_payload(a) for a in awards], 'total': total, 'page': page, 'limit': limit}


# --- Статистика -------------------------------------------------------------------


async def stats(db: AsyncSession, raffle_id: int) -> dict[str, Any]:
    """§9.4: все реальные поступления периода (включая ниже порога и подарки) и то, что дало билеты.

    Тестовые платежи провайдеров здесь не вычитаются (это проверка на строку).
    """
    raffle = await get_raffle(db, raffle_id)
    excluded = set(raffle.excluded_payment_methods or ())
    allowed = [m for m in REAL_PAYMENT_METHODS if m not in excluded]
    paid_at = func.coalesce(Transaction.completed_at, Transaction.created_at)
    by_method: dict[str, dict[str, int]] = defaultdict(lambda: {'count': 0, 'amount_kopeks': 0})
    rows = await db.execute(
        select(Transaction.payment_method, func.count(Transaction.id), func.sum(func.abs(Transaction.amount_kopeks)))
        .where(
            Transaction.type.in_(ELIGIBLE_TRANSACTION_TYPES),
            Transaction.payment_method.in_(allowed),
            Transaction.is_completed.is_(True),
            paid_at >= raffle.accrual_starts_at,
            paid_at < raffle.accrual_ends_at,
            Transaction.amount_kopeks != 0,
            Transaction.disputed_at.is_(None),
        )
        .group_by(Transaction.payment_method)
    )
    for method, count, amount in rows.all():
        by_method[method]['count'] += int(count)
        by_method[method]['amount_kopeks'] += int(amount or 0)
    gifts = await db.execute(
        select(GuestPurchase.payment_method, GuestPurchase.amount_kopeks).where(
            GuestPurchase.is_gift.is_(True),
            GuestPurchase.buyer_user_id.is_not(None),
            GuestPurchase.status.in_(ELIGIBLE_GIFT_STATUSES),
            GuestPurchase.paid_at >= raffle.accrual_starts_at,
            GuestPurchase.paid_at < raffle.accrual_ends_at,
        )
    )
    for raw_method, amount in gifts.all():
        method = resolve_gift_method(raw_method)
        if method not in allowed:
            continue
        by_method[method]['count'] += 1
        by_method[method]['amount_kopeks'] += abs(int(amount or 0))

    award_rows = await db.execute(
        select(RafflePaymentAward.status, func.count(RafflePaymentAward.id), func.sum(RafflePaymentAward.amount_kopeks))
        .where(RafflePaymentAward.raffle_id == raffle_id)
        .group_by(RafflePaymentAward.status)
    )
    awards_by_status = {status: {'count': int(c), 'amount_kopeks': int(a or 0)} for status, c, a in award_rows.all()}

    tz = _tz(raffle)
    daily: dict[str, dict[str, int]] = defaultdict(lambda: {'awards': 0, 'tickets': 0, 'amount_kopeks': 0})
    for created_at, tickets_count, amount, status in (
        await db.execute(
            select(
                RafflePaymentAward.created_at,
                RafflePaymentAward.tickets_count,
                RafflePaymentAward.amount_kopeks,
                RafflePaymentAward.status,
            ).where(RafflePaymentAward.raffle_id == raffle_id, RafflePaymentAward.status == AWARD_ACTIVE)
        )
    ).all():
        moment = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
        day = moment.astimezone(tz).date().isoformat()
        daily[day]['awards'] += 1
        daily[day]['tickets'] += int(tickets_count or 0)
        daily[day]['amount_kopeks'] += int(amount or 0)

    tickets = (await ticket_status_counts(db, [raffle_id]))[raffle_id]
    return {
        'raffle_id': raffle_id,
        'participants_count': (await participant_counts(db, [raffle_id])).get(raffle_id, 0),
        'tickets_by_status': tickets,
        'tickets_total': held_total(tickets),
        'real_payments_total_kopeks': sum(v['amount_kopeks'] for v in by_method.values()),
        'real_payments_count': sum(v['count'] for v in by_method.values()),
        'awarded_amount_kopeks': awards_by_status.get(AWARD_ACTIVE, {}).get('amount_kopeks', 0),
        'awards_by_status': awards_by_status,
        'by_method': [{'payment_method': m, **v} for m, v in sorted(by_method.items())],
        'daily': [{'date': d, **v} for d, v in sorted(daily.items())],
    }


# --- Победители и история ------------------------------------------------------------


async def winners(db: AsyncSession, raffle_id: int, *, include_pii: bool, lang: str) -> dict[str, Any]:
    raffle = await get_raffle(db, raffle_id)
    if include_pii:
        await pii.ensure_keyring(db)
    rows = (
        (await db.execute(select(RaffleWinner).where(RaffleWinner.raffle_id == raffle_id).order_by(RaffleWinner.id)))
        .scalars()
        .all()
    )
    prizes = {
        p.id: p
        for p in (await db.execute(select(RafflePrize).where(RafflePrize.raffle_id == raffle_id))).scalars().all()
    }
    user_ids = {w.user_id for w in rows if w.user_id is not None}
    profiles = {
        p.user_id: p
        for p in (
            await db.execute(select(RaffleParticipantProfile).where(RaffleParticipantProfile.user_id.in_(user_ids)))
        )
        .scalars()
        .all()
    }
    users = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(user_ids)))).scalars().all()}
    codes = dict(
        (
            await db.execute(
                select(RaffleDrawEntry.live_number, RaffleDrawEntry.public_code).where(
                    RaffleDrawEntry.raffle_id == raffle_id
                )
            )
        ).all()
    )
    items = []
    for winner in rows:
        prize = prizes.get(winner.prize_id)
        profile = profiles.get(winner.user_id) if winner.user_id else None
        user = users.get(winner.user_id) if winner.user_id else None
        refunded = winner.status == WINNER_REVOKED and winner.revoked_reason in (
            REVOKE_PAYMENT_REFUND,
            REVOKE_PAYMENT_DISPUTED,
        )
        item: dict[str, Any] = {
            'id': winner.id,
            'prize_id': winner.prize_id,
            'prize_title': pick_text(prize.title_i18n, lang) if prize else None,
            'slot_no': winner.slot_no,
            'live_number': winner.live_number,
            'public_code': codes.get(winner.live_number),
            'user_id': winner.user_id,
            'display_name': _public_nick(user),
            'status': winner.status,
            'revoked_reason': winner.revoked_reason,
            'needs_redraw': winner.needs_redraw,
            'fixed_at': winner.fixed_at,
            'fixed_by_user_id': winner.fixed_by_user_id,
            'revoked_at': winner.revoked_at,
            'handover_status': winner.handover_status,
            'handover_note': winner.handover_note,
            'handed_over_at': winner.handed_over_at,
            'has_profile': profile is not None,
            'profile_missing': raffle.profile_mode == PROFILE_MODE_AT_HANDOVER
            and winner.status == WINNER_CONFIRMED
            and profile is None,
            # Красная пометка: приз уже вручён, а платёж вернули — ручной разбор.
            'handed_over_but_refunded': refunded and winner.handover_status == HANDOVER_HANDED_OVER,
        }
        if include_pii:
            item['profile'] = profile_payload(profile)
            item['contact_links'] = contact_links(profile, user.username if user is not None else None)
        items.append(item)
    return {'items': items, 'include_pii': include_pii}


async def history(db: AsyncSession, *, lang: str, page: int = 1, limit: int = 20) -> dict[str, Any]:
    page, limit, offset = _page(page, limit, max_limit=100)
    total = int(await db.scalar(select(func.count(Raffle.id)).where(Raffle.status == RAFFLE_COMPLETED)) or 0)
    raffles = (
        (
            await db.execute(
                select(Raffle)
                .where(Raffle.status == RAFFLE_COMPLETED)
                .order_by(Raffle.completed_at.desc(), Raffle.id.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    items = []
    for raffle in raffles:
        prizes = {
            p.id: p
            for p in (await db.execute(select(RafflePrize).where(RafflePrize.raffle_id == raffle.id))).scalars().all()
        }
        winners_rows = (
            (
                await db.execute(
                    select(RaffleWinner)
                    .where(RaffleWinner.raffle_id == raffle.id, RaffleWinner.status == WINNER_CONFIRMED)
                    .order_by(RaffleWinner.prize_id, RaffleWinner.slot_no)
                )
            )
            .scalars()
            .all()
        )
        item = raffle_brief(raffle, lang)
        item['snapshot_hash'] = raffle.snapshot_hash
        item['winners'] = [
            {
                'id': w.id,
                'prize_id': w.prize_id,
                'prize_title': pick_text(prizes[w.prize_id].title_i18n, lang) if w.prize_id in prizes else None,
                'slot_no': w.slot_no,
                'live_number': w.live_number,
                'handover_status': w.handover_status,
            }
            for w in winners_rows
        ]
        items.append(item)
    return {'items': items, 'total': total, 'page': page, 'limit': limit}


# --- Журнал эфира -----------------------------------------------------------------


def event_payload(event: RaffleDrawEvent) -> dict[str, Any]:
    return {
        'id': event.id,
        'actor_user_id': event.actor_user_id,
        'action': event.action,
        'input_raw': event.input_raw,
        'live_number': event.live_number,
        'result': event.result,
        'ticket_id': event.ticket_id,
        'winner_id': event.winner_id,
        'prize_id': event.prize_id,
        'details': event.details,
        'ip': event.ip,
        'created_at': event.created_at,
        'prev_hash': event.prev_hash,
        'hash': event.hash,
    }


async def draw_log(db: AsyncSession, raffle_id: int, *, page: int = 1, limit: int = 100) -> dict[str, Any]:
    await get_raffle(db, raffle_id)
    page, limit, offset = _page(page, limit, max_limit=500)
    total = int(
        await db.scalar(select(func.count(RaffleDrawEvent.id)).where(RaffleDrawEvent.raffle_id == raffle_id)) or 0
    )
    events = (
        (
            await db.execute(
                select(RaffleDrawEvent)
                .where(RaffleDrawEvent.raffle_id == raffle_id)
                .order_by(RaffleDrawEvent.id.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {
        'items': [event_payload(e) for e in events],
        'total': total,
        'page': page,
        'limit': limit,
        'chain_valid': await chain_is_valid(db, raffle_id),
    }


def now_utc() -> datetime:
    return datetime.now(UTC)
