"""Админские операции: создание и правка, переходы статусов, пороги, призы, правила
уведомлений, завершение с переносом и отмена. Все функции — без commit.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.transaction import REAL_PAYMENT_METHODS
from app.database.models import (
    Raffle,
    RaffleNotificationRule,
    RafflePaymentAward,
    RafflePrize,
    RaffleThreshold,
    RaffleTicket,
    RaffleWinner,
)

from . import profile as profile_service
from .audit import append_event
from .constants import (
    CARRY_CARRY,
    CARRY_MODES,
    DEFAULT_EXCLUDED_PAYMENT_METHODS,
    DEFAULT_PROFILE_FIELDS,
    EV_CANCEL,
    EV_COMPLETE,
    LIVE_TICKET_STATUSES,
    NOTIFY_EVENTS,
    NOTIFY_REMINDER,
    PROFILE_MODE_BEFORE_DRAW,
    PROFILE_MODES,
    RAFFLE_ACTIVE,
    RAFFLE_CANCELLED,
    RAFFLE_COMPLETED,
    RAFFLE_DRAFT,
    RAFFLE_FROZEN,
    REMINDER_OFFSETS,
    TICKET_BURNED,
    TICKET_WON,
    WINNER_CONFIRMED,
)
from .errors import RaffleConflict, RaffleNotFound, RaffleValidation
from .freeze import lock_raffle, promote_pending_tickets
from .i18n import clean_i18n
from .profile import ProfileValidationError, validate_profile_fields_config
from .queue import default_rules


logger = structlog.get_logger(__name__)

_TEXT_FIELDS = ('title_i18n', 'description_i18n', 'rules_i18n')
# Что можно менять в замороженном розыгрыше: тексты, баннер, трансляция.
_FROZEN_EDITABLE = {*_TEXT_FIELDS, 'banner_media_path', 'stream_url'}
_EDITABLE = {
    *_FROZEN_EDITABLE,
    'accrual_starts_at',
    'accrual_ends_at',
    'draw_at',
    'timezone',
    'profile_mode',
    'profile_fields',
    'one_prize_per_user',
    'carry_over_mode',
    'winner_carry_over_mode',
    'carry_over_target_id',
    'excluded_payment_methods',
    'exclude_admins',
    'auto_freeze_minutes_before_draw',
    'publish_numbers_after_draw',
    'count_recurrent_payments',
    'max_tickets_per_user',
}
MAX_TICKETS_PER_USER_LIMIT = 1_000_000


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def validate_timezone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise RaffleValidation('invalid_timezone') from error
    return name


def _validate_url(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    value = value.strip()
    if not value.startswith('https://') or len(value) > 500:
        raise RaffleValidation('stream_url_must_be_https')
    return value


def _clean_value(field: str, value: Any) -> Any:
    try:
        if field == 'title_i18n':
            cleaned = clean_i18n(value, max_length=200)
            if not cleaned:
                raise RaffleValidation('title_required')
            return cleaned
        if field in ('description_i18n', 'rules_i18n'):
            return clean_i18n(value, max_length=20000, html=True) or None
    except ValueError as error:
        raise RaffleValidation(str(error), field=field) from error
    if field == 'stream_url':
        return _validate_url(value)
    if field == 'banner_media_path':
        if value is None or value == '':
            return None
        if not isinstance(value, str) or len(value) > 500 or '..' in value:
            raise RaffleValidation('invalid_banner_path')
        return value
    if field in ('accrual_starts_at', 'accrual_ends_at', 'draw_at'):
        if not isinstance(value, datetime):
            raise RaffleValidation('invalid_datetime', field=field)
        return _aware(value).astimezone(UTC)
    if field == 'timezone':
        return validate_timezone(value)
    if field == 'profile_mode':
        if value not in PROFILE_MODES:
            raise RaffleValidation('invalid_profile_mode')
        return value
    if field == 'profile_fields':
        try:
            return validate_profile_fields_config(value)
        except ProfileValidationError as error:
            raise RaffleValidation('invalid_profile_fields', field=error.field) from error
    if field in ('carry_over_mode', 'winner_carry_over_mode'):
        if value not in CARRY_MODES:
            raise RaffleValidation('invalid_carry_over_mode', field=field)
        return value
    if field == 'excluded_payment_methods':
        methods = list(dict.fromkeys(value or []))
        unknown = [m for m in methods if m not in REAL_PAYMENT_METHODS]
        if unknown:
            raise RaffleValidation('unknown_payment_method', methods=unknown)
        return methods
    if field == 'auto_freeze_minutes_before_draw':
        if value is None:
            return None
        if not isinstance(value, int) or not 0 <= value <= 7 * 24 * 60:
            raise RaffleValidation('invalid_auto_freeze_minutes')
        return value
    if field in ('one_prize_per_user', 'exclude_admins', 'publish_numbers_after_draw', 'count_recurrent_payments'):
        return bool(value)
    if field == 'max_tickets_per_user':
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TICKETS_PER_USER_LIMIT:
            raise RaffleValidation('invalid_max_tickets_per_user')
        return value
    if field == 'carry_over_target_id':
        return int(value) if value is not None else None
    raise RaffleValidation('unknown_field', field=field)


def _check_dates(raffle: Raffle) -> None:
    if raffle.accrual_ends_at <= raffle.accrual_starts_at:
        raise RaffleValidation('accrual_window_invalid')
    if raffle.draw_at < raffle.accrual_ends_at:
        raise RaffleValidation('draw_before_accrual_end')


async def create_raffle(db: AsyncSession, data: Mapping[str, Any], *, actor_user_id: int) -> Raffle:
    unknown = set(data) - _EDITABLE
    if unknown:
        raise RaffleValidation('unknown_field', field=min(unknown))
    for required in ('title_i18n', 'accrual_starts_at', 'accrual_ends_at', 'draw_at'):
        if data.get(required) in (None, {}):
            raise RaffleValidation('field_required', field=required)
    raffle = Raffle(
        status=RAFFLE_DRAFT,
        is_published=False,
        timezone=settings.TIMEZONE or 'UTC',
        profile_mode='none',
        profile_fields={field: dict(value) for field, value in DEFAULT_PROFILE_FIELDS.items()},
        excluded_payment_methods=list(DEFAULT_EXCLUDED_PAYMENT_METHODS),
        auto_freeze_minutes_before_draw=30,
        created_by_user_id=actor_user_id,
        version=1,
    )
    for field, value in data.items():
        setattr(raffle, field, _clean_value(field, value))
    raffle.timezone = validate_timezone(raffle.timezone or 'UTC')
    _check_dates(raffle)
    db.add(raffle)
    await db.flush()
    if raffle.carry_over_target_id == raffle.id:
        raise RaffleValidation('carry_over_target_self')
    db.add_all(default_rules(raffle.id))
    await db.flush()
    logger.info('Создан розыгрыш', raffle_id=raffle.id, actor_user_id=actor_user_id)
    return raffle


async def get_raffle(db: AsyncSession, raffle_id: int) -> Raffle:
    raffle = await db.get(Raffle, raffle_id)
    if raffle is None:
        raise RaffleNotFound('raffle_not_found')
    return raffle


async def _has_awards(db: AsyncSession, raffle_id: int) -> bool:
    return (
        await db.scalar(select(RafflePaymentAward.id).where(RafflePaymentAward.raffle_id == raffle_id).limit(1))
    ) is not None


async def update_raffle(
    db: AsyncSession, raffle_id: int, data: Mapping[str, Any], *, version: int, actor_user_id: int
) -> Raffle:
    """PATCH с оптимистичной блокировкой по ``version``. Ограничения по статусу — §5.1."""
    raffle = await lock_raffle(db, raffle_id)
    if raffle.version != version:
        raise RaffleConflict('version_mismatch', current_version=raffle.version)
    unknown = set(data) - _EDITABLE
    if unknown:
        raise RaffleValidation('unknown_field', field=min(unknown))
    if raffle.status in (RAFFLE_COMPLETED, RAFFLE_CANCELLED):
        allowed = set(_TEXT_FIELDS) | {'banner_media_path', 'stream_url'}
    elif raffle.status == RAFFLE_FROZEN:
        allowed = _FROZEN_EDITABLE
    else:
        allowed = _EDITABLE
    blocked = set(data) - allowed
    if blocked:
        raise RaffleConflict('field_locked_in_status', field=min(blocked), status=raffle.status)

    cleaned = {field: _clean_value(field, value) for field, value in data.items()}
    if raffle.status == RAFFLE_ACTIVE:
        if 'accrual_starts_at' in cleaned and cleaned['accrual_starts_at'] != raffle.accrual_starts_at:
            if await _has_awards(db, raffle.id):
                raise RaffleConflict('accrual_start_locked')
        for field in ('accrual_ends_at', 'draw_at'):
            # Даты активного розыгрыша двигаются только вперёд.
            if field in cleaned and cleaned[field] < getattr(raffle, field):
                raise RaffleConflict('date_only_forward', field=field)
    if cleaned.get('carry_over_target_id') == raffle.id:
        raise RaffleValidation('carry_over_target_self')
    previous_mode = raffle.profile_mode
    for field, value in cleaned.items():
        setattr(raffle, field, value)
    _check_dates(raffle)
    if raffle.profile_mode != previous_mode and raffle.profile_mode != PROFILE_MODE_BEFORE_DRAW:
        await promote_pending_tickets(db, raffle)
    raffle.version = (raffle.version or 0) + 1
    await db.flush()
    logger.info('Розыгрыш изменён', raffle_id=raffle.id, fields=sorted(cleaned), actor_user_id=actor_user_id)
    return raffle


def paused_window(raffle: Raffle, now: datetime) -> tuple[datetime, datetime] | None:
    """Часть периода начисления, пока розыгрыш был снят с публикации (или ``None``)."""
    if raffle.unpublished_at is None or raffle.status != RAFFLE_ACTIVE:
        return None
    start = max(raffle.unpublished_at, raffle.accrual_starts_at)
    end = min(now, raffle.accrual_ends_at)
    return (start, end) if end > start else None


async def set_published(
    db: AsyncSession, raffle_id: int, published: bool, *, catch_up_missed: bool | None = None
) -> Raffle:
    """Публикация и снятие. Обратная публикация в период начисления — с выбором догонки (№17).

    Снятие запоминает ``unpublished_at``. При обратной публикации активного
    розыгрыша платежи окна выключения: ``catch_up_missed=True`` — догонит сверка,
    ``False`` — окно пишется в ``accrual_gaps`` и билетов за него не будет.
    Без выбора: если пропущенных платежей нет — публикуется без догонки (окно
    записывается), иначе 409 ``catch_up_choice_required`` с их числом.
    """
    raffle = await lock_raffle(db, raffle_id)
    if raffle.status == RAFFLE_CANCELLED and published:
        raise RaffleConflict('raffle_cancelled')
    now = datetime.now(UTC)
    if published:
        window = paused_window(raffle, now) if not raffle.is_published else None
        if window is not None:
            if catch_up_missed is None:
                from .accrual import count_missed_payments

                missed = await count_missed_payments(db, raffle, *window)
                if missed:
                    raise RaffleConflict(
                        'catch_up_choice_required',
                        missed_payments=missed,
                        paused_from=window[0].isoformat(),
                        paused_until=window[1].isoformat(),
                    )
                # Пропущенных нет — окно всё равно закрываем: поздний вебхук с оплатой
                # внутри окна выключения иначе дал бы билеты без решения админа.
                catch_up_missed = False
            if not catch_up_missed:
                raffle.accrual_gaps = [*(raffle.accrual_gaps or []), [window[0].isoformat(), window[1].isoformat()]]
            logger.info(
                'Розыгрыш снова опубликован',
                raffle_id=raffle.id,
                catch_up_missed=catch_up_missed,
                gap_recorded=catch_up_missed is False,
            )
        raffle.unpublished_at = None
    elif raffle.is_published:
        raffle.unpublished_at = now
    raffle.is_published = published
    raffle.version = (raffle.version or 0) + 1
    await db.flush()
    from .accrual import set_accruing_cache

    set_accruing_cache(True)  # сбросить «нечего начислять» до следующей проверки
    return raffle


async def activate(db: AsyncSession, raffle_id: int) -> Raffle:
    raffle = await lock_raffle(db, raffle_id)
    if raffle.status != RAFFLE_DRAFT:
        raise RaffleConflict('raffle_not_draft')
    thresholds = await db.scalar(select(func.count(RaffleThreshold.id)).where(RaffleThreshold.raffle_id == raffle.id))
    if not thresholds:
        raise RaffleConflict('thresholds_required')
    raffle.status = RAFFLE_ACTIVE
    raffle.version = (raffle.version or 0) + 1
    await db.flush()
    from .accrual import set_accruing_cache

    set_accruing_cache(True)
    return raffle


async def replace_thresholds(
    db: AsyncSession, raffle_id: int, items: Sequence[Mapping[str, Any]]
) -> list[RaffleThreshold]:
    raffle = await lock_raffle(db, raffle_id)
    if raffle.status not in (RAFFLE_DRAFT, RAFFLE_ACTIVE):
        raise RaffleConflict('thresholds_locked')
    parsed: list[tuple[int, int]] = []
    for item in items:
        amount = item.get('min_amount_kopeks')
        tickets = item.get('tickets')
        if not isinstance(amount, int) or not isinstance(tickets, int) or amount <= 0 or tickets <= 0:
            raise RaffleValidation('invalid_threshold')
        if tickets > 10000:
            raise RaffleValidation('too_many_tickets')
        parsed.append((amount, tickets))
    if len({amount for amount, _ in parsed}) != len(parsed):
        raise RaffleValidation('duplicate_threshold_amount')
    if len(parsed) > 50:
        raise RaffleValidation('too_many_thresholds')
    await db.execute(delete(RaffleThreshold).where(RaffleThreshold.raffle_id == raffle.id))
    rows = [
        RaffleThreshold(raffle_id=raffle.id, min_amount_kopeks=amount, tickets_count=tickets)
        for amount, tickets in sorted(parsed)
    ]
    db.add_all(rows)
    raffle.version = (raffle.version or 0) + 1
    await db.flush()
    return rows


async def replace_prizes(db: AsyncSession, raffle_id: int, items: Sequence[Mapping[str, Any]]) -> list[RafflePrize]:
    """Заменяет набор призов. Призы с ``id`` обновляются, без ``id`` — создаются, остальные удаляются.

    После заморозки нельзя удалить приз с победами и уменьшить ``quantity``
    ниже уже занятых слотов. В завершённом и отменённом — только тексты.
    """
    raffle = await lock_raffle(db, raffle_id)
    existing = {
        prize.id: prize
        for prize in (await db.execute(select(RafflePrize).where(RafflePrize.raffle_id == raffle.id))).scalars().all()
    }
    winner_slots: dict[int, int] = {}
    for prize_id, max_slot in (
        await db.execute(
            select(RaffleWinner.prize_id, func.max(RaffleWinner.slot_no))
            .where(RaffleWinner.raffle_id == raffle.id)
            .group_by(RaffleWinner.prize_id)
        )
    ).all():
        winner_slots[prize_id] = int(max_slot or 0)
    texts_only = raffle.status in (RAFFLE_COMPLETED, RAFFLE_CANCELLED)
    keep: set[int] = set()
    result: list[RafflePrize] = []
    for position, item in enumerate(items):
        try:
            title = clean_i18n(item.get('title_i18n'), max_length=200)
            description = clean_i18n(item.get('description_i18n'), max_length=2000) or None
        except ValueError as error:
            raise RaffleValidation(str(error)) from error
        if not title:
            raise RaffleValidation('prize_title_required')
        quantity = item.get('quantity', 1)
        if not isinstance(quantity, int) or not 1 <= quantity <= 1000:
            raise RaffleValidation('invalid_prize_quantity')
        prize_id = item.get('id')
        if prize_id is not None:
            prize = existing.get(prize_id)
            if prize is None:
                raise RaffleNotFound('prize_not_found')
            if quantity < winner_slots.get(prize.id, 0):
                raise RaffleConflict('prize_quantity_below_taken_slots')
            if texts_only and quantity != prize.quantity:
                raise RaffleConflict('prizes_locked')
            keep.add(prize.id)
        else:
            if texts_only:
                raise RaffleConflict('prizes_locked')
            prize = RafflePrize(raffle_id=raffle.id)
            db.add(prize)
        prize.position = position
        prize.title_i18n = title
        prize.description_i18n = description
        prize.quantity = quantity
        result.append(prize)
    for prize_id, prize in existing.items():
        if prize_id in keep:
            continue
        if prize_id in winner_slots or texts_only:
            raise RaffleConflict('prize_has_winners')
        await db.delete(prize)
    raffle.version = (raffle.version or 0) + 1
    await db.flush()
    return result


def _parse_time(value: Any) -> time | None:
    if value is None or isinstance(value, time):
        return value
    if isinstance(value, str):
        try:
            return time.fromisoformat(value)
        except ValueError as error:
            raise RaffleValidation('invalid_send_time') from error
    raise RaffleValidation('invalid_send_time')


async def replace_notification_rules(
    db: AsyncSession, raffle_id: int, items: Sequence[Mapping[str, Any]]
) -> list[RaffleNotificationRule]:
    """Правила уведомлений (§3.10). Ключ правила — (event_key, offset_days)."""
    raffle = await lock_raffle(db, raffle_id)
    current = {
        (rule.event_key, rule.offset_days): rule
        for rule in (
            await db.execute(select(RaffleNotificationRule).where(RaffleNotificationRule.raffle_id == raffle.id))
        )
        .scalars()
        .all()
    }
    seen: set[tuple[str, int]] = set()
    result = []
    for item in items:
        event_key = item.get('event_key')
        if event_key not in NOTIFY_EVENTS:
            raise RaffleValidation('invalid_event_key')
        offset = item.get('offset_days', 0) or 0
        if event_key == NOTIFY_REMINDER:
            if offset not in REMINDER_OFFSETS:
                raise RaffleValidation('invalid_reminder_offset')
        else:
            offset = 0
        key = (event_key, offset)
        if key in seen:
            raise RaffleValidation('duplicate_rule')
        seen.add(key)
        send_time = _parse_time(item.get('send_time')) if event_key == NOTIFY_REMINDER else None
        if event_key == NOTIFY_REMINDER and send_time is None:
            send_time = time(12, 0)
        try:
            text_i18n = clean_i18n(item.get('text_i18n'), max_length=3500) or None
        except ValueError as error:
            raise RaffleValidation(str(error)) from error
        rule = current.get(key)
        if rule is None:
            rule = RaffleNotificationRule(raffle_id=raffle.id, event_key=event_key, offset_days=offset)
            db.add(rule)
        rule.enabled = bool(item.get('enabled', True))
        rule.channel_telegram = bool(item.get('channel_telegram', True))
        rule.channel_email = bool(item.get('channel_email', True))
        rule.send_time = send_time
        rule.text_i18n = text_i18n
        result.append(rule)
    if event_reminder_d0_too_late(raffle, result):
        raise RaffleValidation('reminder_d0_after_draw')
    raffle.version = (raffle.version or 0) + 1
    await db.flush()
    return result


def event_reminder_d0_too_late(raffle: Raffle, rules: Sequence[RaffleNotificationRule]) -> bool:
    """Для D-0 время отправки не позже ``draw_at - 1 ч`` (в TZ розыгрыша)."""
    from .notifications import reminder_send_at

    for rule in rules:
        if rule.event_key == NOTIFY_REMINDER and rule.offset_days == 0 and rule.enabled and rule.send_time:
            send_at = reminder_send_at(raffle, 0, rule.send_time)
            if (raffle.draw_at - send_at).total_seconds() < 3600:
                return True
    return False


async def complete(
    db: AsyncSession,
    raffle_id: int,
    *,
    actor_user_id: int,
    carry_over_target_id: int | None = None,
    ip: str | None = None,
) -> dict[str, int]:
    """Завершение: перенос или сгорание билетов (решение владельца №8).

    Перенос — только в явно указанный розыгрыш (в запросе или поле
    ``carry_over_target_id``) в статусе ``draft``/``active``. Не указан — сгорают;
    выигравший билет, если не переносится, остаётся ``won``.
    """
    raffle_check = await get_raffle(db, raffle_id)
    target_id = carry_over_target_id if carry_over_target_id is not None else raffle_check.carry_over_target_id
    if target_id == raffle_id:
        raise RaffleValidation('carry_over_target_self')
    # Обе строки блокируются по возрастанию id.
    locked: dict[int, Raffle] = {}
    for rid in sorted({raffle_id, *([target_id] if target_id else [])}):
        locked[rid] = await lock_raffle(db, rid)
    raffle = locked[raffle_id]
    if raffle.status != RAFFLE_FROZEN:
        raise RaffleConflict('raffle_not_frozen')
    target = locked.get(target_id) if target_id else None
    if target is not None and target.status not in (RAFFLE_DRAFT, RAFFLE_ACTIVE):
        raise RaffleConflict('carry_over_target_invalid')

    now = datetime.now(UTC)
    moved = burned = over_cap = 0
    # Лимит цели (решение №18): переносится не больше остатка лимита участника,
    # лишнее сгорает (в журнале — burned_over_cap). Остаток — под advisory-локом
    # (раффл, участник) после FOR UPDATE обеих строк розыгрышей.
    capacity: dict[int, int] = {}
    groups = (
        (LIVE_TICKET_STATUSES, raffle.carry_over_mode == CARRY_CARRY),
        ((TICKET_WON,), raffle.winner_carry_over_mode == CARRY_CARRY),
    )
    for statuses, carry in groups:
        tickets = (
            (
                await db.execute(
                    select(RaffleTicket)
                    .where(RaffleTicket.raffle_id == raffle.id, RaffleTicket.status.in_(statuses))
                    .order_by(RaffleTicket.issued_at, RaffleTicket.id)
                )
            )
            .scalars()
            .all()
        )
        if carry and target is not None:
            completeness: dict[int, bool] = {}
            for ticket in tickets:
                if target.max_tickets_per_user:
                    if ticket.user_id not in capacity:
                        from .accrual import remaining_capacity

                        capacity[ticket.user_id] = await remaining_capacity(db, target, ticket.user_id, now)
                    if capacity[ticket.user_id] <= 0:
                        over_cap += 1
                        if ticket.status != TICKET_WON:
                            ticket.status = TICKET_BURNED
                            ticket.status_changed_at = now
                            burned += 1
                        continue
                    capacity[ticket.user_id] -= 1
                if ticket.user_id not in completeness:
                    completeness[ticket.user_id] = await profile_service.is_complete_for(db, target, ticket.user_id)
                ticket.raffle_id = target.id
                ticket.status = profile_service.initial_ticket_status(target, completeness[ticket.user_id])
                ticket.status_changed_at = now
                moved += 1
        elif TICKET_WON not in statuses:
            # Выигравший билет без переноса остаётся «выиграл»: победитель не должен видеть «сгорел».
            for ticket in tickets:
                ticket.status = TICKET_BURNED
                ticket.status_changed_at = now
                burned += 1
    raffle.status = RAFFLE_COMPLETED
    raffle.completed_at = now
    raffle.version = (raffle.version or 0) + 1
    await db.flush()
    await append_event(
        db,
        raffle.id,
        EV_COMPLETE,
        actor_user_id=actor_user_id,
        ip=ip,
        details={
            'moved': moved,
            'burned': burned,
            'burned_over_cap': over_cap,
            'carry_over_target_id': target.id if target else None,
        },
    )
    if over_cap:
        logger.info('Перенос ограничен лимитом цели', raffle_id=raffle.id, burned_over_cap=over_cap)
    return {'moved': moved, 'burned': burned, 'burned_over_cap': over_cap}


async def cancel(db: AsyncSession, raffle_id: int, *, actor_user_id: int, ip: str | None = None) -> Raffle:
    """Отмена: из draft/active/frozen и только без подтверждённых побед. Живые билеты сгорают."""
    raffle = await lock_raffle(db, raffle_id)
    if raffle.status not in (RAFFLE_DRAFT, RAFFLE_ACTIVE, RAFFLE_FROZEN):
        raise RaffleConflict('raffle_not_cancellable')
    winners = await db.scalar(
        select(func.count(RaffleWinner.id)).where(
            RaffleWinner.raffle_id == raffle.id, RaffleWinner.status == WINNER_CONFIRMED
        )
    )
    if winners:
        raise RaffleConflict('raffle_has_winners')
    now = datetime.now(UTC)
    result = await db.execute(
        update(RaffleTicket)
        .where(RaffleTicket.raffle_id == raffle.id, RaffleTicket.status.in_(LIVE_TICKET_STATUSES))
        .values(status=TICKET_BURNED, status_changed_at=now)
    )
    raffle.status = RAFFLE_CANCELLED
    raffle.is_published = False
    raffle.version = (raffle.version or 0) + 1
    await db.flush()
    await append_event(
        db, raffle.id, EV_CANCEL, actor_user_id=actor_user_id, ip=ip, details={'burned': result.rowcount or 0}
    )
    return raffle
