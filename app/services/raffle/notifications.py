"""Уведомления участникам: Telegram И email, расписание 5/3/1/0, дедуп и троттлинг.

Очередь — ``raffle_notification_log`` (см. ``queue.py``). Диспетчер берёт строки
``queued``, «застолбляет» их (``claimed``) условным UPDATE и только потом
отправляет, затем ставит ``sent``/``failed``/``skipped``. Повторный запуск
процесса не задваивает. Ретрай ``failed`` — один, через 10 минут. Строка,
оставшаяся ``claimed`` дольше 10 минут (процесс упал), возвращается в очередь.

Тихие часы ``USER_REMINDERS_QUIET_HOURS_*`` здесь не действуют: время
напоминаний задаёт админ. Логи — только ``warning`` (правило пайплайна уведомлений).
"""

from __future__ import annotations

import asyncio
import html
import re
import time as _time
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import (
    Raffle,
    RaffleDrawEntry,
    RaffleNotificationLog,
    RaffleNotificationRule,
    RaffleTicket,
    User,
    UserStatus,
)

from .constants import (
    CHANNEL_EMAIL,
    CHANNEL_TELEGRAM,
    LIVE_TICKET_STATUSES,
    NOTIFY_EVENTS,
    NOTIFY_NUMBERS_ASSIGNED,
    NOTIFY_PROFILE_MISSING,
    NOTIFY_REMINDER,
    RAFFLE_ACTIVE,
    RAFFLE_FROZEN,
    TICKET_ACTIVE,
    TICKET_PENDING_PROFILE,
)
from .i18n import pick_text
from .queue import enqueue


logger = structlog.get_logger(__name__)

REMINDER_WINDOW = timedelta(hours=6)
RETRY_AFTER = timedelta(minutes=10)
MAX_ATTEMPTS = 2
DISPATCH_BATCH = 200
# Один тик цикла рассылает, пока очередь не пуста, но не дольше этого (остальные
# шаги тика не должны ждать); при остатке цикл сервиса начинает следующий тик сразу.
DISPATCH_BUDGET_SECONDS = 50.0
STALE_CLAIM_AFTER = timedelta(minutes=10)
STALE_CLAIM_MAX_ATTEMPTS = 3
TELEGRAM_BATCH = 25
TELEGRAM_PAUSE_SECONDS = 1.0
EMAIL_PER_SECOND = 8
NUMBERS_LIMIT = 50

LOCALE_KEYS = {
    'tickets_accrued': 'RAFFLE_NOTIFY_TICKETS_ACCRUED',
    'reminder': 'RAFFLE_NOTIFY_REMINDER',
    'numbers_assigned': 'RAFFLE_NOTIFY_NUMBERS_ASSIGNED',
    'winner': 'RAFFLE_NOTIFY_WINNER',
    'ticket_annulled': 'RAFFLE_NOTIFY_TICKET_ANNULLED',
    'profile_missing': 'RAFFLE_NOTIFY_PROFILE_MISSING',
}

_TAG_RE = re.compile(r'<[^<>]+>')


class _SafeDict(dict):
    """Неизвестный плейсхолдер остаётся в тексте как есть."""

    def __missing__(self, key: str) -> str:
        return '{' + key + '}'


def _zone(raffle: Raffle) -> ZoneInfo:
    try:
        return ZoneInfo(raffle.timezone or settings.TIMEZONE or 'UTC')
    except Exception:
        return ZoneInfo('UTC')


def reminder_send_at(raffle: Raffle, offset_days: int, send_time: time) -> datetime:
    """``local(draw_at).date - offset_days`` в ``send_time`` по TZ розыгрыша, в UTC (DST учтён)."""
    zone = _zone(raffle)
    local_draw = raffle.draw_at.astimezone(zone)
    day = local_draw.date() - timedelta(days=offset_days)
    return datetime.combine(day, send_time, tzinfo=zone).astimezone(UTC)


def render(template: str, context: dict[str, Any]) -> str:
    return template.format_map(_SafeDict(context))


def rule_template(rule: RaffleNotificationRule | None, event_key: str, lang: str) -> str:
    """Текст админа (язык пользователя → язык по умолчанию), иначе ключ локали."""
    custom = pick_text(rule.text_i18n if rule is not None else None, lang, default_lang=settings.DEFAULT_LANGUAGE)
    if custom:
        return custom
    from app.localization.texts import get_texts

    return get_texts(lang).t(LOCALE_KEYS[event_key])


async def build_context(db: AsyncSession, raffle: Raffle, user: User, event_key: str, lang: str) -> dict[str, Any]:
    from app.localization.texts import get_texts

    from .views import cabinet_url

    counts = dict(
        (
            await db.execute(
                select(RaffleTicket.status, func.count(RaffleTicket.id))
                .where(RaffleTicket.raffle_id == raffle.id, RaffleTicket.user_id == user.id)
                .group_by(RaffleTicket.status)
            )
        ).all()
    )
    zone = _zone(raffle)
    local_draw = raffle.draw_at.astimezone(zone)
    days_left = max(0, (local_draw.date() - datetime.now(zone).date()).days)
    context: dict[str, Any] = {
        'name': html.escape(user.first_name or user.username or ''),
        'raffle_title': html.escape(pick_text(raffle.title_i18n, lang)),
        'tickets_count': int(counts.get(TICKET_ACTIVE, 0)) + int(counts.get(TICKET_PENDING_PROFILE, 0)),
        'active_tickets_count': int(counts.get(TICKET_ACTIVE, 0)),
        'draw_date': local_draw.strftime('%d.%m.%Y'),
        'draw_time': local_draw.strftime('%H:%M'),
        'days_left': days_left,
        'stream_url': html.escape(raffle.stream_url or ''),
        'raffle_url': cabinet_url(f'/raffles/{raffle.id}'),
        'profile_url': cabinet_url('/raffles/profile'),
        'numbers': '',
    }
    if event_key == NOTIFY_NUMBERS_ASSIGNED:
        numbers = list(
            (
                await db.execute(
                    select(RaffleDrawEntry.live_number)
                    .where(RaffleDrawEntry.raffle_id == raffle.id, RaffleDrawEntry.user_id == user.id)
                    .order_by(RaffleDrawEntry.live_number)
                )
            )
            .scalars()
            .all()
        )
        shown = ', '.join(str(number) for number in numbers[:NUMBERS_LIMIT])
        if len(numbers) > NUMBERS_LIMIT:
            shown += ' ' + get_texts(lang).t('RAFFLE_NOTIFY_NUMBERS_MORE').format(count=len(numbers) - NUMBERS_LIMIT)
        context['numbers'] = shown
    return context


def _plain(text: str) -> str:
    return html.unescape(_TAG_RE.sub('', text))


async def _send_telegram(bot, user: User, text: str, raffle_id: int) -> tuple[str, str | None]:
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    from app.localization.texts import get_texts

    if bot is None:
        return 'failed', 'no_bot'
    if not user.telegram_id:
        return 'skipped', 'no_telegram'
    texts = get_texts(user.language or settings.DEFAULT_LANGUAGE)
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=texts.t('RAFFLE_NOTIFY_OPEN_BUTTON'), callback_data=f'rf:v:{raffle_id}')]
        ]
    )
    for attempt in range(2):
        try:
            await bot.send_message(
                chat_id=user.telegram_id,
                text=text,
                parse_mode='HTML',
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            return 'sent', None
        except TelegramRetryAfter as error:
            if attempt:
                return 'failed', 'flood'
            await asyncio.sleep(min(float(error.retry_after), 30.0))
        except TelegramForbiddenError:
            return 'skipped', 'forbidden'
        except TelegramBadRequest:
            # Текст админа с неподдерживаемой разметкой: шлём без HTML.
            try:
                await bot.send_message(chat_id=user.telegram_id, text=_plain(text), reply_markup=markup)
                return 'sent', None
            except Exception as error:
                return 'failed', type(error).__name__[:200]
        except Exception as error:
            return 'failed', type(error).__name__[:200]
    return 'failed', 'unknown'


async def _send_email(user: User, raffle_title: str, text: str) -> tuple[str, str | None]:
    from app.services.notification_delivery_service import notification_delivery_service
    from app.services.notification_types import NotificationType

    if not user.email or not user.email_verified:
        return 'skipped', 'no_email'
    try:
        sent = await notification_delivery_service._send_email_notification(
            user,
            NotificationType.RAFFLE_NOTIFICATION,
            {'raffle_title': _plain(raffle_title), 'message_text': _plain(text)},
        )
    except Exception as error:
        return 'failed', type(error).__name__[:200]
    return ('sent', None) if sent else ('skipped', 'email_unavailable')


async def deliver(db: AsyncSession, row: RaffleNotificationLog, *, bot) -> tuple[str, str | None]:
    raffle = await db.get(Raffle, row.raffle_id)
    user = await db.get(User, row.user_id)
    if raffle is None or user is None:
        return 'skipped', 'gone'
    if user.status != UserStatus.ACTIVE.value:
        # Заблокированные и удалённые не получают уведомлений (билеты при этом есть).
        return 'skipped', 'user_inactive'
    rule = await db.get(RaffleNotificationRule, row.rule_id) if row.rule_id else None
    if rule is not None and not rule.enabled:
        return 'skipped', 'rule_disabled'
    lang = user.language or settings.DEFAULT_LANGUAGE
    context = await build_context(db, raffle, user, row.event_key, lang)
    if row.event_key in (NOTIFY_REMINDER, NOTIFY_PROFILE_MISSING) and context['tickets_count'] == 0:
        return 'skipped', 'no_tickets'
    text = render(rule_template(rule, row.event_key, lang), context)
    if row.channel == CHANNEL_TELEGRAM:
        return await _send_telegram(bot, user, text, raffle.id)
    return await _send_email(user, context['raffle_title'], text)


async def _claim(db: AsyncSession, row_id: int) -> bool:
    result = await db.execute(
        update(RaffleNotificationLog)
        .where(RaffleNotificationLog.id == row_id, RaffleNotificationLog.status == 'queued')
        .values(status='claimed', attempts=RaffleNotificationLog.attempts + 1, claimed_at=datetime.now(UTC))
    )
    await db.commit()
    return (result.rowcount or 0) == 1


async def requeue_failed(db: AsyncSession) -> int:
    """Один повтор неудачных отправок, не раньше чем через 10 минут."""
    result = await db.execute(
        update(RaffleNotificationLog)
        .where(
            RaffleNotificationLog.status == 'failed',
            RaffleNotificationLog.attempts < MAX_ATTEMPTS,
            RaffleNotificationLog.created_at < datetime.now(UTC) - RETRY_AFTER,
        )
        .values(status='queued')
    )
    await db.commit()
    return result.rowcount or 0


async def requeue_stale_claims(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Строки, «застолблённые» больше 10 минут назад (процесс упал до отправки), снова в очередь.

    После ``STALE_CLAIM_MAX_ATTEMPTS`` захватов строка помечается ``failed``,
    чтобы сообщение, на котором процесс падает, не крутилось вечно.
    """
    cutoff = (now or datetime.now(UTC)) - STALE_CLAIM_AFTER
    stale = (
        RaffleNotificationLog.status == 'claimed',
        or_(RaffleNotificationLog.claimed_at.is_(None), RaffleNotificationLog.claimed_at < cutoff),
    )
    requeued = await db.execute(
        update(RaffleNotificationLog)
        .where(*stale, RaffleNotificationLog.attempts < STALE_CLAIM_MAX_ATTEMPTS)
        .values(status='queued', claimed_at=None)
    )
    await db.execute(update(RaffleNotificationLog).where(*stale).values(status='failed', error='stale_claim'))
    await db.commit()
    return requeued.rowcount or 0


async def _next_batch(db: AsyncSession, limit: int) -> list[RaffleNotificationLog]:
    return list(
        (
            await db.execute(
                select(RaffleNotificationLog)
                .where(RaffleNotificationLog.status == 'queued')
                .order_by(RaffleNotificationLog.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )


async def has_backlog(db: AsyncSession) -> bool:
    return (
        await db.scalar(select(RaffleNotificationLog.id).where(RaffleNotificationLog.status == 'queued').limit(1))
    ) is not None


async def dispatch_pending(
    db: AsyncSession, *, bot, limit: int = DISPATCH_BATCH, time_budget: float = DISPATCH_BUDGET_SECONDS
) -> int:
    """Отправляет очередь пачками по ``limit``, пока она не опустеет или не выйдет ``time_budget`` секунд.

    Троттлинг (25 сообщений Telegram в секунду, 8 писем в секунду) общий на все
    пачки. Возвращает число отправленных.
    """
    deadline = _time.monotonic() + max(0.0, time_budget)
    sent = telegram_in_batch = emails_in_second = 0
    while True:
        rows = await _next_batch(db, limit)
        if not rows:
            break
        claimed = 0
        for row in rows:
            if _time.monotonic() >= deadline:
                return sent
            if not await _claim(db, row.id):
                continue
            claimed += 1
            try:
                status, error = await deliver(db, row, bot=bot)
            except Exception as exc:
                status, error = 'failed', type(exc).__name__[:200]
            await db.execute(
                update(RaffleNotificationLog)
                .where(RaffleNotificationLog.id == row.id)
                .values(
                    status=status,
                    error=error,
                    sent_at=datetime.now(UTC) if status == 'sent' else None,
                )
            )
            await db.commit()
            if status == 'sent':
                sent += 1
            if status == 'failed':
                logger.warning('Уведомление розыгрыша не отправлено', log_id=row.id, channel=row.channel, error=error)
            if row.channel == CHANNEL_TELEGRAM:
                telegram_in_batch += 1
                if telegram_in_batch >= TELEGRAM_BATCH:
                    telegram_in_batch = 0
                    await asyncio.sleep(TELEGRAM_PAUSE_SECONDS)
            elif row.channel == CHANNEL_EMAIL:
                emails_in_second += 1
                if emails_in_second >= EMAIL_PER_SECOND:
                    emails_in_second = 0
                    await asyncio.sleep(1.0)
        if not claimed or _time.monotonic() >= deadline:
            # Всё в пачке забрал другой обработчик — не крутиться вхолостую.
            break
    return sent


# --- Расписание напоминаний ---------------------------------------------------------

_scheduled: set[tuple[int, int, int]] = set()


def reminder_due(raffle: Raffle, rule: RaffleNotificationRule, now: datetime) -> bool:
    if rule.send_time is None:
        return False
    send_at = reminder_send_at(raffle, rule.offset_days, rule.send_time)
    return send_at <= now < send_at + REMINDER_WINDOW and now < raffle.draw_at


async def schedule_reminders(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Ставит в очередь напоминания 5/3/1/0 дней, у которых наступило время (окно 6 ч).

    Простой дольше окна — напоминание пропускается, а не уходит с опозданием.
    Участник — пользователь с ≥1 билетом ``active``/``pending_profile``; при
    ``pending_profile`` вместе с напоминанием уходит ``profile_missing``.
    """
    now = now or datetime.now(UTC)
    raffles = (
        (
            await db.execute(
                select(Raffle).where(Raffle.is_published.is_(True), Raffle.status.in_((RAFFLE_ACTIVE, RAFFLE_FROZEN)))
            )
        )
        .scalars()
        .all()
    )
    queued = 0
    for raffle in raffles:
        rules = (
            (
                await db.execute(
                    select(RaffleNotificationRule).where(
                        RaffleNotificationRule.raffle_id == raffle.id,
                        RaffleNotificationRule.event_key == NOTIFY_REMINDER,
                        RaffleNotificationRule.enabled.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        for rule in rules:
            marker = (raffle.id, rule.id, int(reminder_send_at(raffle, rule.offset_days, rule.send_time).timestamp()))
            if marker in _scheduled or not reminder_due(raffle, rule, now):
                continue
            participants = (
                await db.execute(
                    select(RaffleTicket.user_id, RaffleTicket.status)
                    .where(RaffleTicket.raffle_id == raffle.id, RaffleTicket.status.in_(LIVE_TICKET_STATUSES))
                    .distinct()
                )
            ).all()
            pending_users = {user_id for user_id, status in participants if status == TICKET_PENDING_PROFILE}
            missing_rule = None
            if pending_users:
                from .queue import get_rule

                missing_rule = await get_rule(db, raffle.id, NOTIFY_PROFILE_MISSING)
            for user_id in sorted({user_id for user_id, _ in participants}):
                queued += await enqueue(
                    db,
                    raffle.id,
                    user_id,
                    NOTIFY_REMINDER,
                    f'rem{rule.offset_days}',
                    offset_days=rule.offset_days,
                    rule=rule,
                )
                if user_id in pending_users and missing_rule is not None:
                    await enqueue(
                        db, raffle.id, user_id, NOTIFY_PROFILE_MISSING, f'pm:rem{rule.offset_days}', rule=missing_rule
                    )
            await db.commit()
            _scheduled.add(marker)
    return queued


async def send_test_notification(
    db: AsyncSession, raffle_id: int, *, event_key: str, offset_days: int, user: User
) -> dict[str, str]:
    """«Отправить тест себе»: рендер правила для админа по обоим каналам, без очереди и дедупа."""
    from .errors import RaffleNotFound, RaffleValidation
    from .queue import get_rule
    from .service import raffle_service

    if event_key not in NOTIFY_EVENTS:
        raise RaffleValidation('invalid_event_key')
    raffle = await db.get(Raffle, raffle_id)
    if raffle is None:
        raise RaffleNotFound('raffle_not_found')
    rule = await get_rule(db, raffle_id, event_key, offset_days if event_key == NOTIFY_REMINDER else 0)
    lang = user.language or settings.DEFAULT_LANGUAGE
    context = await build_context(db, raffle, user, event_key, lang)
    text = render(rule_template(rule, event_key, lang), context)
    telegram_status, _ = await _send_telegram(raffle_service.bot, user, text, raffle.id)
    email_status, _ = await _send_email(user, context['raffle_title'], text)
    return {'telegram': telegram_status, 'email': email_status, 'preview': text}
