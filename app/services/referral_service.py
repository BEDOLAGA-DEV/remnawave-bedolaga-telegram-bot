import html
import json
from datetime import UTC, datetime, timedelta

import redis.asyncio as aioredis
import structlog
from aiogram import Bot
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.referral import (
    create_referral_earning,
    get_commission_payment_count,
    get_user_campaign_id,
    not_referee_directed,
)
from app.database.crud.user import add_user_balance, get_user_by_id
from app.database.models import ReferralEarning, TransactionType, User
from app.localization.texts import Texts, get_texts
from app.services.notification_delivery_service import (
    NotificationType,
    notification_delivery_service,
)
from app.services.referral_commission_ledger import credit_referral_commission, is_payment_fully_refunded
from app.utils.redis_client import create_redis
from app.utils.user_utils import get_effective_referral_commission_percent


logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Pending referral helpers (Redis)
# ---------------------------------------------------------------------------
_PENDING_REFERRAL_TTL = 7 * 24 * 3600  # 7 days

_redis_client: aioredis.Redis | None = None
_redis_initialized: bool = False


def _get_redis() -> aioredis.Redis | None:
    """Lazy async Redis client for pending referral storage."""
    global _redis_client, _redis_initialized
    if _redis_initialized:
        return _redis_client
    try:
        _redis_client = create_redis()
        _redis_initialized = True
        logger.debug('Redis client for pending referrals initialized')
    except Exception as exc:
        logger.warning('Failed to initialize Redis for pending referrals', error=exc)
        _redis_client = None
        _redis_initialized = True
    return _redis_client


async def save_pending_referral(telegram_id: int, referral_code: str, referrer_id: int) -> bool:
    """Save pending referral to Redis for a not-yet-registered user.

    Called from /start handler immediately after resolving the referral code.
    The pending referral is picked up by create_user() or cabinet auth.
    """
    client = _get_redis()
    if client is None:
        return False
    try:
        key = f'pending_referral:{telegram_id}'
        data = json.dumps({'referral_code': referral_code, 'referrer_id': referrer_id})
        await client.setex(key, _PENDING_REFERRAL_TTL, data)
        logger.info(
            'Saved pending referral to Redis',
            telegram_id=telegram_id,
            referral_code=referral_code,
            referrer_id=referrer_id,
        )
        return True
    except Exception as exc:
        logger.warning('Failed to save pending referral to Redis', error=exc)
        return False


async def get_pending_referral(telegram_id: int) -> dict[str, str | int] | None:
    """Get pending referral from Redis.

    Returns ``{'referral_code': ..., 'referrer_id': ...}`` or ``None``.
    """
    client = _get_redis()
    if client is None:
        return None
    try:
        key = f'pending_referral:{telegram_id}'
        data = await client.get(key)
        if data:
            return json.loads(data)
        return None
    except Exception as exc:
        logger.warning('Failed to get pending referral from Redis', error=exc)
        return None


async def clear_pending_referral(telegram_id: int) -> None:
    """Clear pending referral after successful registration."""
    client = _get_redis()
    if client is None:
        return
    try:
        await client.delete(f'pending_referral:{telegram_id}')
    except Exception:
        pass


def _normalize_percent(percent: int | None, fallback: int) -> int:
    if percent is None:
        percent = fallback
    return max(0, min(100, int(percent)))


def _parse_recurring_commission_tiers(raw_tiers: str | None) -> list[tuple[int, int]]:
    tiers: list[tuple[int, int]] = []
    if not raw_tiers:
        return tiers

    for part in raw_tiers.split(','):
        item = part.strip()
        if not item or ':' not in item:
            continue
        threshold_raw, percent_raw = item.split(':', 1)
        try:
            threshold = max(0, int(threshold_raw.strip()))
            percent = _normalize_percent(int(percent_raw.strip()), settings.REFERRAL_COMMISSION_PERCENT)
        except ValueError:
            logger.warning('Invalid referral recurring commission tier skipped', tier=item)
            continue
        tiers.append((threshold, percent))

    return sorted(tiers, key=lambda tier: tier[0])


async def get_paid_referrals_count(db: AsyncSession, referrer_id: int) -> int:
    result = await db.execute(
        select(func.count(User.id)).where(
            User.referred_by_id == referrer_id,
            User.has_made_first_topup.is_(True),
        )
    )
    return int(result.scalar() or 0)


def _credited(credit, requested_kopeks: int) -> int:
    """Сколько реально зачислено (после частичного возврата — остаток)."""
    return int(getattr(credit, 'credited_kopeks', requested_kopeks))


def _log_commission_not_credited(credit, referrer_id: int, amount_kopeks: int) -> None:
    """Ожидаемый отказ (платёж оспорен или возвращён) — не ошибка; иначе — ошибка."""
    if getattr(credit, 'refused', None):
        logger.info(
            'Комиссия не начислена: платёж-источник оспорен или возвращён',
            referrer_id=referrer_id,
            commission_amount=amount_kopeks,
            refused=credit.refused,
        )
        return
    logger.error(
        'Не удалось начислить комиссию на баланс, ReferralEarning не создан',
        referrer_id=referrer_id,
        commission_amount=amount_kopeks,
    )


async def get_referral_reward_payment_count(db: AsyncSession, referrer_id: int, referral_id: int) -> int:
    from app.database.crud.referral import earning_payment_count

    # Выплаты, а не строки: сторно частичного возврата выделяет строку той же выплаты.
    result = await db.execute(
        select(earning_payment_count()).where(
            ReferralEarning.user_id == referrer_id,
            ReferralEarning.referral_id == referral_id,
            ReferralEarning.reason.in_(['referral_first_topup', 'referral_commission_topup']),
        )
    )
    return int(result.scalar() or 0)


async def calculate_referral_commission_percent(
    db: AsyncSession,
    referrer,
    *,
    is_first_payment: bool,
) -> int:
    base_percent = get_effective_referral_commission_percent(referrer)

    if is_first_payment:
        return _normalize_percent(settings.REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT, base_percent)

    tiers = _parse_recurring_commission_tiers(settings.REFERRAL_RECURRING_COMMISSION_TIERS)
    if not tiers:
        return base_percent

    paid_referrals_count = await get_paid_referrals_count(db, referrer.id)
    selected_percent = base_percent
    for threshold, percent in tiers:
        if paid_referrals_count >= threshold:
            selected_percent = percent
        else:
            break

    logger.debug(
        'Recurring referral commission tier selected',
        referrer_id=referrer.id,
        paid_referrals_count=paid_referrals_count,
        commission_percent=selected_percent,
    )
    return selected_percent


async def attach_referrer_if_missing(
    db: AsyncSession,
    user: User,
    *,
    referral_code: str | None = None,
    bot: Bot | None = None,
    source: str,
) -> int | None:
    """Eagerly attach a referrer to ``user`` when one isn't already set.

    Resolution order:
      1. Explicit ``referral_code`` argument (from URL state / FSM /
         API request body).
      2. Redis ``pending_referral`` keyed on ``user.telegram_id`` (the
         /start fallback for the race where the miniapp opens BEFORE
         the bot's /start handler has finished processing).

    Idempotent: if ``user.referred_by_id`` is already set, returns
    ``None`` immediately without firing anything. This is the key
    contract — it lets us call the helper from every entry point
    (bot /start, cabinet /telegram, widget, OIDC) without worrying
    about double-firing ``process_referral_registration`` (which would
    duplicate the ``referral_earning`` audit row).

    Self-referral is blocked at both ID and email level (the email
    check mirrors the pre-existing logic in
    ``_process_referral_code``).

    Side effects when the attachment succeeds:
      * Sets ``user.referred_by_id``, commits, refreshes.
      * Fires ``process_referral_registration`` (admin notification +
        ``referral_earning`` row with reason
        ``referral_registration_pending``).
      * Clears any matching Redis ``pending_referral`` entry.

    Args:
        source: short tag for audit logs (``bot_start``,
            ``cabinet_telegram``, ``cabinet_widget``, ``cabinet_oidc``,
            etc.). Keep stable so log queries stay useful.

    Returns:
        The attached ``referrer_id`` on success, ``None`` when nothing
        was attached (either user already had one, or no valid
        candidate was found).
    """
    if user.referred_by_id is not None:
        return None

    # ------------------------------------------------------------------
    # Candidate resolution.
    # ------------------------------------------------------------------
    from app.database.crud.user import get_user_by_referral_code as _resolve_by_code

    referrer: User | None = None

    if referral_code:
        try:
            referrer = await _resolve_by_code(db, referral_code)
        except Exception as exc:
            logger.warning(
                'attach_referrer_if_missing: failed to resolve referral_code',
                referral_code=referral_code,
                source=source,
                error=str(exc),
            )

    if referrer is None and user.telegram_id is not None:
        pending = await get_pending_referral(user.telegram_id)
        if pending and pending.get('referrer_id'):
            try:
                pending_referrer_id = int(pending['referrer_id'])
            except (TypeError, ValueError):
                pending_referrer_id = None
            if pending_referrer_id is not None:
                referrer = await get_user_by_id(db, pending_referrer_id)

    if referrer is None:
        return None

    # ------------------------------------------------------------------
    # Self-referral guards.
    # ------------------------------------------------------------------
    if referrer.id == user.id:
        return None
    if referrer.telegram_id is not None and user.telegram_id is not None and referrer.telegram_id == user.telegram_id:
        return None
    if referrer.email and user.email and referrer.email.lower() == user.email.lower():
        return None

    # ------------------------------------------------------------------
    # Atomic compare-and-set. The in-memory ``referred_by_id is None``
    # check above is per-session, so two concurrent callers (e.g. bot
    # /start AND cabinet /telegram on a delayed initData call, each
    # with its own AsyncSessionLocal) could both pass it and race to
    # write. A naive ``user.referred_by_id = x; await commit()`` would
    # last-write-win and silently flip an already-attached referrer.
    #
    # Use a conditional UPDATE so the DB itself enforces "attach only
    # when still NULL". ``rowcount == 1`` means we won the race; 0
    # means another session attached first — treat as no-op.
    # ------------------------------------------------------------------
    from sqlalchemy import update as _sa_update

    try:
        update_stmt = (
            _sa_update(User).where(User.id == user.id, User.referred_by_id.is_(None)).values(referred_by_id=referrer.id)
        )
        result = await db.execute(update_stmt)
        await db.commit()
    except Exception as exc:
        logger.error(
            'attach_referrer_if_missing: commit failed',
            user_id=user.id,
            referrer_id=referrer.id,
            source=source,
            error=str(exc),
        )
        try:
            await db.rollback()
        except Exception:
            pass
        return None

    # rowcount == 0 means another session beat us to the attach —
    # don't fire the registration event (the winning session already
    # did) and don't pretend we attached.
    if (result.rowcount or 0) == 0:
        logger.info(
            'attach_referrer_if_missing: lost the attach race, another session won',
            user_id=user.id,
            attempted_referrer_id=referrer.id,
            source=source,
        )
        # Refresh the in-memory object so the caller sees the winning referrer.
        try:
            await db.refresh(user)
        except Exception:
            pass
        return None

    # We won. Mirror the write onto the in-memory ORM attribute so the
    # caller sees the same value as the DB (the conditional UPDATE
    # bypasses ORM attribute machinery). Then refresh as a belt-and-
    # suspenders to surface any server-side defaults (updated_at, etc.).
    user.referred_by_id = referrer.id
    try:
        await db.refresh(user)
    except Exception:
        # Refresh failures are non-fatal — the write committed. Worst
        # case the caller's ORM-attached user shows a stale value
        # until next refetch.
        pass

    logger.info(
        'Referrer attached',
        user_id=user.id,
        referrer_id=referrer.id,
        source=source,
        had_explicit_code=referral_code is not None,
    )

    # Best-effort: clear the Redis pending row so a stale entry can't
    # double-attach via another entry point later.
    if user.telegram_id is not None:
        await clear_pending_referral(user.telegram_id)

    # Fire the registration event. We swallow exceptions because the
    # attachment itself is the load-bearing part — losing the
    # notification or the audit row is a softer failure than losing
    # the referrer link, and the audit row can be reconstructed
    # offline from ``users.referred_by_id``.
    #
    # When the caller didn't pass a bot (cabinet/FastAPI routes don't
    # have one in scope), lazy-create one via ``create_bot()`` so the
    # referrer still receives the Telegram notification. Same pattern
    # as ``_process_referral_code`` in app/cabinet/routes/auth.py.
    try:
        if bot is None:
            from app.bot_factory import create_bot

            async with create_bot() as event_bot:
                await process_referral_registration(db, user.id, referrer.id, bot=event_bot)
        else:
            await process_referral_registration(db, user.id, referrer.id, bot=bot)
    except Exception as exc:
        logger.error(
            'attach_referrer_if_missing: process_referral_registration failed (referrer still attached)',
            user_id=user.id,
            referrer_id=referrer.id,
            source=source,
            error=str(exc),
        )

    return referrer.id


# ---------------------------------------------------------------------------
# Pending campaign helpers (Redis)
#
# Mirrors pending_referral: lets us survive the case where /start <campaign>
# stored campaign_id only in FSM, but the user opened the cabinet WebApp before
# completing bot registration. The cabinet auth route reads this as a fallback
# when the HTTP request didn't carry an explicit campaign_slug.
# ---------------------------------------------------------------------------
_PENDING_CAMPAIGN_TTL = 7 * 24 * 3600  # 7 days


async def save_pending_campaign(
    telegram_id: int,
    campaign_slug: str,
    campaign_id: int,
) -> bool | None:
    """Сохранить атрибуцию кампании в Redis для ещё не зарегистрированного пользователя.

    Вызывается из обработчика /start сразу после определения рекламной кампании.
    Считывается маршрутом авторизации кабинета, если пользователь открыл WebApp
    до завершения регистрации через бот.

    Использует SET NX (set-if-not-exists), чтобы первая кампания, по которой
    перешёл пользователь, не перезаписывалась последующими /start-ссылками
    (защита первого касания).

    При пропуске NX обновляет TTL ключа через EXPIRE, чтобы атрибуция
    не протухала, пока пользователь продолжает взаимодействовать с ботом.

    Возвращает:
        ``True``  — ключ успешно записан (кампания сохранена).
        ``False`` — ключ уже существовал, запись пропущена
                    (штатное поведение защиты первого касания).
        ``None``  — ошибка Redis; атрибуция могла не сохраниться.
    """
    client = _get_redis()
    if client is None:
        logger.warning(
            'Redis-клиент недоступен, pending campaign не сохранена',
            telegram_id=telegram_id,
            campaign_id=campaign_id,
        )
        return None
    try:
        key = f'pending_campaign:{telegram_id}'
        data = json.dumps({'campaign_slug': campaign_slug, 'campaign_id': campaign_id})

        # SET NX: ключ записывается только при первом обращении,
        # чтобы первая кампания не перезаписывалась последующей.
        result = await client.set(key, data, ex=_PENDING_CAMPAIGN_TTL, nx=True)
        if result:
            logger.info(
                'Saved pending campaign to Redis',
                telegram_id=telegram_id,
                campaign_slug=campaign_slug,
                campaign_id=campaign_id,
            )
        else:
            # Ключ уже существует — обновляем TTL, чтобы первое касание
            # не протухло, пока пользователь продолжает взаимодействие.
            try:
                await client.expire(key, _PENDING_CAMPAIGN_TTL)
            except Exception as _expire_err:
                logger.warning('Failed to refresh TTL for pending campaign', error=_expire_err)
            logger.info(
                'Campaign is already set in Redis, skipping (first-touch protection)',
                telegram_id=telegram_id,
                skipped_campaign_slug=campaign_slug,
                skipped_campaign_id=campaign_id,
            )
    except Exception as exc:
        logger.warning('Failed to save pending campaign to Redis', error=exc)
        return None
    else:
        return bool(result)


async def get_pending_campaign(telegram_id: int) -> dict[str, str | int] | None:
    """Get pending campaign from Redis.

    Returns ``{'campaign_slug': ..., 'campaign_id': ...}`` or ``None``.
    """
    client = _get_redis()
    if client is None:
        return None
    try:
        key = f'pending_campaign:{telegram_id}'
        data = await client.get(key)
        if data:
            return json.loads(data)
        return None
    except Exception as exc:
        logger.warning('Failed to get pending campaign from Redis', error=exc)
        return None


async def clear_pending_campaign(telegram_id: int) -> None:
    """Clear pending campaign after successful application."""
    client = _get_redis()
    if client is None:
        return
    try:
        await client.delete(f'pending_campaign:{telegram_id}')
    except Exception:
        pass


async def _is_daily_first_topup_bonus_cap_reached(db: AsyncSession, referrer_id: int) -> bool:
    """Per-referrer cap on first-top-up rewards within the last 24 hours.

    Sockpuppet farms (one person, many accounts behind their own link) turn
    every fixed first-top-up bonus into credit worth more than the deposit.
    ``REFERRAL_DAILY_FIRST_TOPUP_BONUS_CAP`` limits how many referees may
    trigger it per referrer per rolling day; 0 disables the cap. Counted from
    the referrer's ``referral_first_topup`` earnings, the record every scheme
    writes for this reward.
    """
    cap = settings.REFERRAL_DAILY_FIRST_TOPUP_BONUS_CAP
    if cap <= 0:
        return False
    since = datetime.now(UTC) - timedelta(days=1)
    awarded = await db.scalar(
        select(func.count(func.distinct(ReferralEarning.referral_id))).where(
            ReferralEarning.user_id == referrer_id,
            ReferralEarning.reason == 'referral_first_topup',
            ReferralEarning.created_at >= since,
            ReferralEarning.level == 1,  # direct referees; deeper levels are not this referrer's farm
            # Mirrored rows (the referrer's own reward as someone's referee) are not their referrals.
            not_referee_directed(),
        )
    )
    if (awarded or 0) < cap:
        return False
    logger.warning(
        'Дневной лимит бонусов за первое пополнение рефералов исчерпан, бонус не начислен',
        referrer_id=referrer_id,
        awarded_last_24h=awarded,
        cap=cap,
    )
    return True


async def _is_commission_limit_reached(db: AsyncSession, referrer_id: int, referral_id: int) -> bool:
    """Проверяет, исчерпан ли лимит комиссионных платежей для пары реферер-реферал."""
    if settings.REFERRAL_MAX_COMMISSION_PAYMENTS <= 0:
        return False
    paid_count = await get_commission_payment_count(db, referrer_id, referral_id)
    if paid_count >= settings.REFERRAL_MAX_COMMISSION_PAYMENTS:
        logger.info(
            'Лимит комиссионных платежей исчерпан',
            referrer_id=referrer_id,
            referral_id=referral_id,
            paid_count=paid_count,
            max_payments=settings.REFERRAL_MAX_COMMISSION_PAYMENTS,
        )
        return True
    return False


REFERRAL_NOTIFICATION_TYPES = frozenset(
    {
        NotificationType.REFERRAL_BONUS,
        NotificationType.REFERRAL_REGISTERED,
        NotificationType.REFERRAL_WELCOME,
    }
)


async def _send_referral_email(
    user: User,
    message: str,
    notification_type: NotificationType,
    *,
    bonus_kopeks: int,
    referral_name: str,
    bonus_days: int,
    tariff_name: str,
    level: int,
    referrer_name: str,
    bonus_promise: str,
) -> bool:
    """Письмо по виду события; Telegram-текст едет рядом для общего роутера."""
    if notification_type is NotificationType.REFERRAL_REGISTERED:
        return await notification_delivery_service.notify_referral_registered(
            user=user,
            referral_name=referral_name,
            telegram_message=message,
        )
    if notification_type is NotificationType.REFERRAL_WELCOME:
        return await notification_delivery_service.notify_referral_welcome(
            user=user,
            referrer_name=referrer_name,
            bonus_promise=bonus_promise,
            telegram_message=message,
        )
    return await notification_delivery_service.notify_referral_bonus(
        user=user,
        bonus_kopeks=bonus_kopeks,
        referral_name=referral_name,
        telegram_message=message,
        bonus_days=bonus_days,
        tariff_name=tariff_name,
        level=level,
    )


async def send_referral_notification(
    bot: Bot,
    telegram_id: int | None,
    message: str,
    user: User | None = None,
    bonus_kopeks: int = 0,
    referral_name: str = '',
    bonus_days: int = 0,
    tariff_name: str = '',
    level: int = 1,
    notification_type: NotificationType = NotificationType.REFERRAL_BONUS,
    referrer_name: str = '',
    bonus_promise: str = '',
):
    """
    Отправляет реферальное уведомление в Telegram или по email.

    Args:
        bot: Telegram Bot instance
        telegram_id: Telegram user ID (может быть None для email-пользователей)
        message: Текст уведомления
        user: User object (для email-only пользователей)
        bonus_kopeks: Сумма бонуса в копейках
        referral_name: Имя реферала
        bonus_days: Начисленные дни подписки
        tariff_name: Тариф, в который легли дни
        level: Уровень цепочки, на котором заработана награда
        notification_type: Событие — награда (по умолчанию), регистрация
            реферала у пригласившего или приветствие самого приглашённого
        referrer_name: Имя пригласившего (только для приветствия)
        bonus_promise: Что обещано приглашённому, фразой (только для приветствия)

    Telegram получает готовый ``message``, а письмо собирается по своему шаблону —
    поэтому вид события обязан приходить явно. Выбор по сумме не годится:
    регистрация и награда днями одинаково дают ноль копеек, и оба события
    уходили как «Реферальный бонус: +0.00 ₽».

    Дни обязаны доехать до email-канала отдельным аргументом: в копейках они
    равны нулю, и без них письмо о выданных семи днях уходит как
    «Реферальный бонус: +0.00 ₽».
    """
    if notification_type not in REFERRAL_NOTIFICATION_TYPES:
        raise ValueError(f'Не реферальный тип уведомления: {notification_type.value}')

    if not settings.is_notifications_enabled():
        logger.debug(
            'Реферальное уведомление подавлено: уведомления пользователям отключены',
            telegram_id=telegram_id,
            user_id=getattr(user, 'id', None),
        )
        return

    if not settings.is_referral_notifications_enabled():
        logger.debug(
            'Реферальное уведомление подавлено: реферальные уведомления отключены',
            telegram_id=telegram_id,
            user_id=getattr(user, 'id', None),
        )
        return

    # Handle email-only users via notification delivery service
    if telegram_id is None:
        if user is not None:
            success = await _send_referral_email(
                user,
                message,
                notification_type,
                bonus_kopeks=bonus_kopeks,
                referral_name=referral_name,
                bonus_days=bonus_days,
                tariff_name=tariff_name,
                level=level,
                referrer_name=referrer_name,
                bonus_promise=bonus_promise,
            )
            if success:
                logger.info('✅ Email уведомление о реферале отправлено пользователю', user_id=user.id)
            else:
                logger.warning('⚠️ Не удалось отправить email уведомление пользователю', user_id=user.id)
        else:
            logger.debug('Пропуск уведомления: пользователь без telegram_id и без User object')
        return

    try:
        await bot.send_message(telegram_id, message, parse_mode='HTML')
        logger.info('✅ Уведомление отправлено пользователю', telegram_id=telegram_id)
    except Exception as e:
        logger.error(
            '❌ Ошибка отправки уведомления пользователю',
            telegram_id=telegram_id,
            username=getattr(user, 'username', None),
            error=e,
        )


async def process_referral_registration(db: AsyncSession, new_user_id: int, referrer_id: int, bot: Bot = None):
    try:
        if new_user_id == referrer_id:
            logger.warning('Self-referral blocked in process_referral_registration', user_id=new_user_id)
            return False

        new_user = await get_user_by_id(db, new_user_id)
        referrer = await get_user_by_id(db, referrer_id)

        if not new_user or not referrer:
            logger.error('Пользователи не найдены', new_user_id=new_user_id, referrer_id=referrer_id)
            return False

        if new_user.referred_by_id != referrer_id:
            logger.error('Пользователь не привязан к рефереру', new_user_id=new_user_id, referrer_id=referrer_id)
            return False

        # Cross-session de-dup. Bot and cabinet run on separate
        # ``AsyncSessionLocal`` instances; the per-session idempotency
        # guard in ``attach_referrer_if_missing`` is not enough on its
        # own. Two layers protect the audit row:
        #
        #   1. Fast-path SELECT below — handles the common case
        #      cheaply, no exception machinery.
        #   2. Partial UNIQUE index ``uq_referral_earnings_registration_pending``
        #      (Alembic 0085) — catches the sub-millisecond window
        #      where both sessions pass the SELECT before either
        #      INSERT commits. On collision the second INSERT raises
        #      ``IntegrityError``, which we swallow as a duplicate.
        #
        # Only the ``referral_registration_pending`` reason is deduped.
        # Bonus rows (``referral_first_topup_bonus``,
        # ``referral_commission_topup``, etc.) are intentionally
        # allowed to repeat and are protected at their own call sites.
        from sqlalchemy import select as _select
        from sqlalchemy.exc import IntegrityError as _IntegrityError

        existing = await db.execute(
            _select(ReferralEarning.id)
            .where(
                ReferralEarning.user_id == referrer_id,
                ReferralEarning.referral_id == new_user_id,
                ReferralEarning.reason == 'referral_registration_pending',
            )
            .limit(1)
        )
        if existing.scalar_one_or_none() is not None:
            logger.info(
                'Referral registration already recorded, skipping duplicate',
                new_user_id=new_user_id,
                referrer_id=referrer_id,
            )
            return True

        campaign_id = await get_user_campaign_id(db, new_user_id)
        try:
            await create_referral_earning(
                db=db,
                user_id=referrer_id,
                referral_id=new_user_id,
                amount_kopeks=0,
                reason='referral_registration_pending',
                campaign_id=campaign_id,
            )
        except _IntegrityError:
            # Lost the race against a concurrent session AFTER our
            # SELECT but BEFORE our commit — the unique index caught it.
            # Roll back so the session is usable for the notification
            # block below.
            await db.rollback()
            logger.info(
                'Referral registration race caught by unique index, treating as duplicate',
                new_user_id=new_user_id,
                referrer_id=referrer_id,
            )
            return True

        try:
            from app.services.referral_contest_service import referral_contest_service

            await referral_contest_service.on_referral_registration(db, new_user_id)
        except Exception as exc:
            logger.debug('Не удалось записать конкурсную регистрацию', exc=exc)

        if settings.is_referral_levels_scheme():
            from app.services.referral_reward_service import RewardEvent, award_referral_rewards

            try:
                registration_outcomes = await award_referral_rewards(
                    db, new_user, event=RewardEvent.REGISTRATION, bot=bot
                )
                for outcome in registration_outcomes:
                    await _notify_level_outcome(bot, db, new_user, outcome, event=RewardEvent.REGISTRATION)
            except Exception as error:
                # Награда за регистрацию не должна ронять саму регистрацию:
                # привязка реферала уже записана и важнее бонуса.
                logger.error('Ошибка выдачи наград за регистрацию реферала', error=str(error))

        if bot:
            texts = get_texts(getattr(referrer, 'language', None))
            referee_texts = get_texts(getattr(new_user, 'language', None))
            first_payment_commission_percent = await calculate_referral_commission_percent(
                db,
                referrer,
                is_first_payment=True,
            )
            recurring_commission_percent = await calculate_referral_commission_percent(
                db,
                referrer,
                is_first_payment=False,
            )
            referral_notification = referee_texts.t(
                'REFERRAL_GIFT_UI_007',
            ).format(value1=html.escape(referrer.full_name))
            # Обещание приглашённому одной фразой — общее для Telegram и письма.
            referee_promise = ''
            if settings.is_referral_levels_scheme():
                from app.services.referral_reward_service import describe_referee_bonus

                referee_promise = (
                    await describe_referee_bonus(db, referrer=referrer, language=referee_texts.language) or ''
                )
                if referee_promise:
                    referral_notification += referee_texts.t('REFERRAL_GIFT_UI_014').format(value1=referee_promise)
            elif settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS > 0:
                referee_promise = referee_texts.t('REFERRAL_GIFT_UI_015').format(
                    value1=settings.format_price(settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS),
                    value2=settings.format_price(settings.REFERRAL_MINIMUM_TOPUP_KOPEKS),
                )
                referral_notification += referee_texts.t('REFERRAL_GIFT_UI_016').format(
                    value1=settings.format_price(settings.REFERRAL_MINIMUM_TOPUP_KOPEKS),
                    value2=settings.format_price(settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS),
                )
            await send_referral_notification(
                bot,
                new_user.telegram_id,
                referral_notification,
                user=new_user,
                notification_type=NotificationType.REFERRAL_WELCOME,
                referrer_name=referrer.full_name,
                bonus_promise=referee_promise,
            )

            if settings.is_referral_levels_scheme():
                from app.services.referral_reward_service import describe_active_levels

                # Уведомление уходит пригласившему — в списке отмечается ЕГО ранг,
                # иначе вся лестница выглядит как перечень уже причитающихся ему наград.
                level_lines = await describe_active_levels(db, viewer=referrer, language=texts.language)
                inviter_notification = texts.t('REFERRAL_GIFT_UI_011').format(value1=html.escape(new_user.full_name))
                if level_lines:
                    inviter_notification += texts.t('REFERRAL_GIFT_UI_018') + '\n'.join(
                        f'• {line}' for line in level_lines
                    )
                await send_referral_notification(
                    bot,
                    referrer.telegram_id,
                    inviter_notification,
                    user=referrer,
                    referral_name=new_user.full_name,
                    notification_type=NotificationType.REFERRAL_REGISTERED,
                )
                logger.info(
                    '✅ Зарегистрирован реферал (многоуровневая схема)',
                    new_user_id=new_user_id,
                    referrer_id=referrer_id,
                )
                return True

            inviter_notification = texts.t('REFERRAL_GIFT_UI_008').format(
                value1=html.escape(new_user.full_name),
                value2=settings.format_price(settings.REFERRAL_MINIMUM_TOPUP_KOPEKS),
            )
            if settings.REFERRAL_INVITER_BONUS_KOPEKS > 0 and first_payment_commission_percent > 0:
                inviter_notification += texts.t('REFERRAL_GIFT_UI_012').format(
                    value1=settings.format_price(settings.REFERRAL_INVITER_BONUS_KOPEKS),
                    value2=first_payment_commission_percent,
                )
            elif settings.REFERRAL_INVITER_BONUS_KOPEKS > 0:
                inviter_notification += texts.t('REFERRAL_GIFT_UI_017').format(
                    value1=settings.format_price(settings.REFERRAL_INVITER_BONUS_KOPEKS)
                )
            elif first_payment_commission_percent > 0:
                inviter_notification += texts.t('REFERRAL_GIFT_UI_019').format(value1=first_payment_commission_percent)
            else:
                inviter_notification += texts.t('REFERRAL_GIFT_UI_020')
            if recurring_commission_percent > 0:
                inviter_notification += texts.t(
                    'REFERRAL_GIFT_UI_013',
                ).format(value1=recurring_commission_percent)
            await send_referral_notification(
                bot,
                referrer.telegram_id,
                inviter_notification,
                user=referrer,
                referral_name=new_user.full_name,
                notification_type=NotificationType.REFERRAL_REGISTERED,
            )

        logger.info(
            '✅ Зарегистрирован реферал для . Бонусы будут выданы после пополнения.',
            new_user_id=new_user_id,
            referrer_id=referrer_id,
        )
        return True

    except Exception as e:
        logger.error('Ошибка обработки реферальной регистрации', error=e)
        return False


def _format_reward_line(outcome, texts: Texts | None = None) -> str:
    """Одна строка «что получено» для уведомления.

    Дни и деньги называются раздельно и своими словами: обобщать их в «награду»
    нельзя — получатель должен понимать, куда идти смотреть начисленное.
    """
    texts = texts or get_texts('ru')
    parts = []
    if outcome.money_credited > 0:
        parts.append(settings.format_price(outcome.money_credited))
    if outcome.days_credited > 0:
        tariff_suffix = (
            texts.t('REFERRAL_GIFT_UI_009').format(value1=html.escape(outcome.tariff_name))
            if outcome.tariff_name
            else ''
        )
        parts.append(texts.t('REFERRAL_GIFT_UI_010').format(value1=outcome.days_credited, value2=tariff_suffix))
    return ' + '.join(parts)


def _level_event_phrase(event: str, level: int, referee_name: str, texts: Texts | None = None) -> str:
    """Из-за чего пришла награда — своими словами.

    Две вещи, которые нельзя писать наугад. Первое: при триггере «регистрация»
    пополнения не было, и сообщать о нём — прямая ложь в денежном уведомлении.
    Второе: в цепочке на уровне 2+ платит не тот, кого получатель приглашал, а
    реферал его реферала — называть этого человека «вашим рефералом» неверно, да
    и его имени получатель раньше не видел.

    В режиме рангов номер означает не глубину, а ступень самого партнёра, и
    получатель всегда прямой пригласивший. Прежняя проверка ``level > 1`` там
    прятала бы имя собственного реферала у каждого, кто поднялся выше первого
    ранга, и обещала бы «сеть», которой в этом режиме не существует.
    """
    texts = texts or get_texts('ru')
    from app.config import settings
    from app.services.referral_reward_service import RewardEvent

    if level > 1 and not settings.is_referral_tier_levels():
        source = texts.t('REFERRAL_GIFT_UI_001').format(value1=level)
    else:
        source = texts.t('REFERRAL_GIFT_UI_002').format(value1=html.escape(referee_name))

    if event == RewardEvent.REGISTRATION:
        return texts.t('REFERRAL_GIFT_UI_003').format(value1=source)
    if event == RewardEvent.FIRST_TOPUP:
        return texts.t('REFERRAL_GIFT_UI_004').format(value1=source[0].upper(), value2=source[1:])
    return texts.t('REFERRAL_GIFT_UI_000').format(value1=source[0].upper(), value2=source[1:])


async def _notify_level_outcome(bot, db: AsyncSession, referee, outcome, *, event: str) -> None:
    from app.database.crud.user import get_user_by_id as _get_user

    if not bot or not outcome.granted_anything:
        return

    recipient = (
        referee if outcome.component.recipient_id == referee.id else await _get_user(db, outcome.component.recipient_id)
    )
    if recipient is None:
        return

    texts = get_texts(getattr(recipient, 'language', None))
    reward_line = _format_reward_line(outcome, texts=texts)
    if outcome.component.is_referrer:
        text = texts.t('REFERRAL_GIFT_UI_005').format(
            value1=_level_event_phrase(event, outcome.component.level, referee.full_name, texts=texts),
            value2=reward_line,
        )
    else:
        text = texts.t('REFERRAL_GIFT_UI_006').format(value1=reward_line)

    await send_referral_notification(
        bot,
        recipient.telegram_id,
        text,
        user=recipient,
        bonus_kopeks=outcome.money_credited,
        referral_name=referee.full_name,
        bonus_days=outcome.days_credited,
        tariff_name=outcome.tariff_name or '',
        level=outcome.component.level,
    )


async def _process_topup_levels(
    db: AsyncSession,
    user,
    topup_amount_kopeks: int,
    bot: Bot = None,
    *,
    source_transaction_id: int | None = None,
) -> bool:
    """Пополнение реферала в многоуровневой схеме.

    Порог ``REFERRAL_MINIMUM_TOPUP_KOPEKS`` и флаг ``has_made_first_topup``
    сохраняют прежний смысл намеренно: на этот флаг завязаны подсчёт оплативших
    рефералов, ступени комиссии и партнёрская отчётность. Схема меняет то, ЧТО
    начисляется, а не то, какое пополнение считается первым.
    """
    from app.services.referral_reward_service import RewardEvent, award_referral_rewards

    # Захват «первого пополнения» — атомарный UPDATE с условием, а не проверка
    # атрибута с последующей записью. Два платежа, пришедшие одновременно (два
    # вебхука провайдера, ретрай, оплата с двух устройств), оба увидели бы флаг
    # снятым и оба выдали бы награду за первое пополнение по ВСЕЙ цепочке.
    # Условие в WHERE делает победителя ровно одним: второй апдейт затрагивает
    # ноль строк и уходит в ветку обычного пополнения.
    is_first = False
    if not user.has_made_first_topup and topup_amount_kopeks >= settings.REFERRAL_MINIMUM_TOPUP_KOPEKS:
        from sqlalchemy import update as _update

        claim = await db.execute(
            _update(User)
            .where(User.id == user.id, User.has_made_first_topup.is_(False))
            .values(has_made_first_topup=True)
        )
        is_first = (claim.rowcount or 0) > 0
        if not is_first:
            logger.info(
                'Первое пополнение уже засчитано конкурентным платежом, начисляем как повторное',
                user_id=user.id,
            )

    if is_first:
        user.has_made_first_topup = True
        await db.commit()
        try:
            await db.execute(
                delete(ReferralEarning).where(
                    ReferralEarning.user_id == user.referred_by_id,
                    ReferralEarning.referral_id == user.id,
                    ReferralEarning.reason == 'referral_registration_pending',
                )
            )
            await db.commit()
        except Exception as error:
            logger.error('Ошибка удаления записи ожидания', error=error)

    event = RewardEvent.FIRST_TOPUP if is_first else RewardEvent.REPEAT_TOPUP
    if is_first and user.referred_by_id and await _is_daily_first_topup_bonus_cap_reached(db, user.referred_by_id):
        # Over the daily cap the top-up earns only the every-top-up rewards.
        event = RewardEvent.REPEAT_TOPUP
    outcomes = await award_referral_rewards(
        db,
        user,
        event=event,
        topup_amount_kopeks=topup_amount_kopeks,
        bot=bot,
        source_transaction_id=source_transaction_id,
    )

    for outcome in outcomes:
        try:
            await _notify_level_outcome(bot, db, user, outcome, event=event)
        except Exception as error:
            # Уведомление не должно откатывать уже выданное.
            logger.error('Не удалось уведомить о реферальной награде', error=str(error))

    # Ключ называется reward_event, а не event: 'event' зарезервирован structlog
    # под само сообщение, и вызов с ним падает TypeError — уже ПОСЛЕ того, как
    # награды выданы, то есть теряется и уведомление, и возврат управления.
    logger.info(
        'Многоуровневые реферальные награды выданы',
        user_id=user.id,
        reward_event=event,
        granted=len(outcomes),
    )
    return True


async def _mark_first_topup_without_rewards(db: AsyncSession, user_id: int, topup_amount_kopeks: int) -> None:
    """Реальное первое пополнение реферала при выключенной программе.

    Наград нет, но флаг «первое пополнение» ставится, как и с наградами: иначе после
    включения программы следующее пополнение засчиталось бы первым и принесло бонус
    за то, что уже было. Для нереферала флаг ставят сами платёжные пути.
    """
    if topup_amount_kopeks < settings.REFERRAL_MINIMUM_TOPUP_KOPEKS:
        return
    from sqlalchemy import update as _update

    claim = await db.execute(
        _update(User)
        .where(User.id == user_id, User.referred_by_id.is_not(None), User.has_made_first_topup.is_(False))
        .values(has_made_first_topup=True)
    )
    if (claim.rowcount or 0) > 0:
        await db.commit()


async def process_referral_topup(
    db: AsyncSession,
    user_id: int,
    topup_amount_kopeks: int,
    bot: Bot = None,
    *,
    source_transaction_id: int | None = None,
    is_test_payment: bool = False,
):
    """Реферальные награды с пополнения ``user_id``.

    ``source_transaction_id`` — транзакция этого внешнего платежа (DEPOSIT, а у прямой
    покупки подписки через провайдера — SUBSCRIPTION_PAYMENT): начисления ссылаются
    на неё, и по ней комиссия сторнируется при возврате или оспаривании платежа.
    ``is_test_payment`` — провайдер пометил платёж тестовым: наград нет.
    При выключенной реферальной программе награды тоже не начисляются, как и с
    платежа, который админ уже пометил оспоренным.
    """
    try:
        if is_test_payment or not settings.is_referral_program_enabled():
            logger.info(
                'Реферальные награды с пополнения не начисляются',
                user_id=user_id,
                source_transaction_id=source_transaction_id,
                is_test_payment=is_test_payment,
                referral_program_enabled=settings.is_referral_program_enabled(),
            )
            if not is_test_payment:
                await _mark_first_topup_without_rewards(db, user_id, topup_amount_kopeks)
            return True

        from app.services.referral_commission_ledger import is_payment_disputed

        if await is_payment_disputed(db, source_transaction_id):
            logger.warning(
                'Платёж оспорен, реферальные награды не начисляются',
                user_id=user_id,
                source_transaction_id=source_transaction_id,
            )
            return True

        user = await get_user_by_id(db, user_id)
        if not user or not user.referred_by_id:
            logger.debug('Пользователь не является рефералом, пропуск комиссии', user_id=user_id)
            return True

        referrer = await get_user_by_id(db, user.referred_by_id)
        # Отказ в зачислении откатывает сессию и истекает объекты: id — заранее.
        referrer_pk = referrer.id if referrer else None
        if not referrer:
            logger.error(
                'Реферер не найден, комиссия не начислена', referred_by_id=user.referred_by_id, user_id=user_id
            )
            return False

        texts = get_texts(getattr(referrer, 'language', None))
        referee_texts = get_texts(getattr(user, 'language', None))

        if settings.is_referral_levels_scheme():
            return await _process_topup_levels(
                db, user, topup_amount_kopeks, bot, source_transaction_id=source_transaction_id
            )

        campaign_id = await get_user_campaign_id(db, user.id)
        prior_reward_payments = await get_referral_reward_payment_count(db, referrer.id, user.id)
        commission_percent = await calculate_referral_commission_percent(
            db,
            referrer,
            is_first_payment=prior_reward_payments == 0,
        )

        logger.info(
            'Обработка реферального пополнения',
            user_id=user_id,
            referrer_id=referrer.id,
            topup_amount_kopeks=topup_amount_kopeks,
            campaign_id=campaign_id,
            commission_percent=commission_percent,
            has_made_first_topup=user.has_made_first_topup,
        )
        qualifies_for_first_bonus = topup_amount_kopeks >= settings.REFERRAL_MINIMUM_TOPUP_KOPEKS
        commission_amount = 0
        if commission_percent > 0:
            commission_amount = int(topup_amount_kopeks * commission_percent / 100)

        pay_first_topup_bonus = False
        if not user.has_made_first_topup:
            if not qualifies_for_first_bonus:
                logger.info(
                    'Пополнение на ₽ меньше минимума для первого бонуса, но комиссия будет начислена',
                    user_id=user_id,
                    topup_amount_kopeks=topup_amount_kopeks / 100,
                )

                if commission_amount > 0 and await _is_commission_limit_reached(db, referrer.id, user.id):
                    return True

                if commission_amount > 0:
                    balance_ok = await credit_referral_commission(
                        db,
                        recipient=referrer,
                        referral_id=user.id,
                        amount_kopeks=commission_amount,
                        description=f'Комиссия {commission_percent}% с пополнения {user.full_name}',
                        reason='referral_commission_topup',
                        campaign_id=campaign_id,
                        source_transaction_id=source_transaction_id,
                    )

                    if balance_ok:
                        # После частичного возврата зачислен только остаток — о нём и сообщаем.
                        commission_amount = _credited(balance_ok, commission_amount)
                        logger.info(
                            '💰 Комиссия с пополнения: получил ₽ (до первого бонуса)',
                            telegram_id=referrer.telegram_id,
                            commission_amount=commission_amount / 100,
                        )

                        if bot:
                            commission_notification = texts.t('REFERRAL_GIFT_UI_026').format(
                                value1=html.escape(user.full_name),
                                value2=settings.format_price(topup_amount_kopeks),
                                value3=commission_percent,
                                value4=settings.format_price(commission_amount),
                            )
                            await send_referral_notification(
                                bot,
                                referrer.telegram_id,
                                commission_notification,
                                user=referrer,
                                bonus_kopeks=commission_amount,
                                referral_name=user.full_name,
                            )
                    else:
                        _log_commission_not_credited(balance_ok, referrer_pk, commission_amount)

                return True

            user.has_made_first_topup = True
            await db.commit()

            try:
                await db.execute(
                    delete(ReferralEarning).where(
                        ReferralEarning.user_id == referrer.id,
                        ReferralEarning.referral_id == user.id,
                        ReferralEarning.reason == 'referral_registration_pending',
                    )
                )
                await db.commit()
                logger.info("🗑️ Удалена запись 'ожидание пополнения' для реферала", user_id=user.id)
            except Exception as e:
                logger.error('Ошибка удаления записи ожидания', error=e)

            # Over the per-referrer daily cap the first top-up still counts as
            # first (has_made_first_topup), but only the commission is paid.
            pay_first_topup_bonus = not await _is_daily_first_topup_bonus_cap_reached(db, referrer.id)

        if pay_first_topup_bonus and await is_payment_fully_refunded(db, source_transaction_id):
            # Пополнение уже возвращено целиком: бонуса приглашённому за него нет.
            logger.info('Первое пополнение возвращено, бонус приглашённому не начислен', user_id=user.id)
            pay_first_topup_bonus = False

        if pay_first_topup_bonus:
            if settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS > 0:
                bonus_ok = await add_user_balance(
                    db,
                    user,
                    settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS,
                    'Бонус за первое пополнение по реферальной программе',
                    transaction_type=TransactionType.REFERRAL_REWARD,
                    bot=bot,
                )
                if bonus_ok:
                    logger.info(
                        '💰 Реферал получил бонус ₽',
                        user_id=user.id,
                        REFERRAL_FIRST_TOPUP_BONUS_KOPEKS=settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS / 100,
                    )

                    if bot:
                        bonus_notification = referee_texts.t('REFERRAL_GIFT_UI_022').format(
                            value1=settings.format_price(settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS)
                        )
                        await send_referral_notification(
                            bot,
                            user.telegram_id,
                            bonus_notification,
                            user=user,
                            bonus_kopeks=settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS,
                        )
                else:
                    logger.error(
                        'Не удалось начислить бонус за первое пополнение',
                        user_id=user.id,
                        bonus_kopeks=settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS,
                    )

            commission_amount = int(topup_amount_kopeks * commission_percent / 100)
            inviter_bonus = settings.REFERRAL_INVITER_BONUS_KOPEKS + commission_amount

            if inviter_bonus > 0:
                balance_ok = await credit_referral_commission(
                    db,
                    recipient=referrer,
                    referral_id=user.id,
                    amount_kopeks=inviter_bonus,
                    description=f'Бонус за первое пополнение реферала {user.full_name}',
                    reason='referral_first_topup',
                    campaign_id=campaign_id,
                    source_transaction_id=source_transaction_id,
                )

                if balance_ok:
                    # После частичного возврата зачислен остаток: разбивка «бонус + комиссия»
                    # к нему не подходит, сообщаем зачисленную сумму.
                    reduced = _credited(balance_ok, inviter_bonus) != inviter_bonus
                    inviter_bonus = _credited(balance_ok, inviter_bonus)
                    referrer_id = referrer.telegram_id or referrer.email or f'user#{referrer.id}'
                    logger.info(
                        '💰 Реферер получил бонус ₽', referrer_id=referrer_id, inviter_bonus=inviter_bonus / 100
                    )

                    if bot:
                        bonus_parts = []
                        if reduced:
                            bonus_parts.append(settings.format_price(inviter_bonus))
                        elif settings.REFERRAL_INVITER_BONUS_KOPEKS > 0:
                            bonus_parts.append(
                                texts.t('REFERRAL_GIFT_UI_028').format(
                                    value1=settings.format_price(settings.REFERRAL_INVITER_BONUS_KOPEKS)
                                )
                            )
                        if commission_amount > 0 and not reduced:
                            bonus_parts.append(
                                texts.t('REFERRAL_GIFT_UI_029').format(
                                    value1=commission_percent, value2=settings.format_price(commission_amount)
                                )
                            )
                        bonus_breakdown = ' + '.join(bonus_parts)
                        inviter_bonus_notification = texts.t('REFERRAL_GIFT_UI_024').format(
                            value1=html.escape(user.full_name),
                            value2=settings.format_price(topup_amount_kopeks),
                            value3=settings.format_price(inviter_bonus),
                            value4=bonus_breakdown,
                        )
                        recurring_commission_percent = await calculate_referral_commission_percent(
                            db,
                            referrer,
                            is_first_payment=False,
                        )
                        if recurring_commission_percent > 0:
                            inviter_bonus_notification += texts.t(
                                'REFERRAL_GIFT_UI_027',
                            ).format(value1=recurring_commission_percent)
                        await send_referral_notification(
                            bot,
                            referrer.telegram_id,
                            inviter_bonus_notification,
                            user=referrer,
                            bonus_kopeks=inviter_bonus,
                            referral_name=user.full_name,
                        )
                else:
                    _log_commission_not_credited(balance_ok, referrer_pk, inviter_bonus)

        elif commission_amount > 0:
            if await _is_commission_limit_reached(db, referrer.id, user.id):
                return True

            balance_ok = await credit_referral_commission(
                db,
                recipient=referrer,
                referral_id=user.id,
                amount_kopeks=commission_amount,
                description=f'Комиссия {commission_percent}% с пополнения {user.full_name}',
                reason='referral_commission_topup',
                campaign_id=campaign_id,
                source_transaction_id=source_transaction_id,
            )

            if balance_ok:
                commission_amount = _credited(balance_ok, commission_amount)
                referrer_id = referrer.telegram_id or referrer.email or f'user#{referrer.id}'
                logger.info(
                    '💰 Комиссия с пополнения: получил ₽',
                    referrer_id=referrer_id,
                    commission_amount=commission_amount / 100,
                )

                if bot:
                    commission_notification = texts.t('REFERRAL_GIFT_UI_026').format(
                        value1=html.escape(user.full_name),
                        value2=settings.format_price(topup_amount_kopeks),
                        value3=commission_percent,
                        value4=settings.format_price(commission_amount),
                    )
                    await send_referral_notification(
                        bot,
                        referrer.telegram_id,
                        commission_notification,
                        user=referrer,
                        bonus_kopeks=commission_amount,
                        referral_name=user.full_name,
                    )
            else:
                _log_commission_not_credited(balance_ok, referrer_pk, commission_amount)

        return True

    except Exception as e:
        logger.error('Ошибка обработки пополнения реферала', error=e)
        return False


async def process_referral_purchase(
    db: AsyncSession, user_id: int, purchase_amount_kopeks: int, transaction_id: int = None, bot: Bot = None
):
    """Process referral commission for balance-based subscription purchases.

    INTENTIONALLY UNUSED. This function is NOT called from subscription purchase flows.
    Commission is only earned when referred users make actual payments through payment
    providers (via process_referral_topup). Balance-based subscription purchases
    (from admin credits, campaign bonuses, or promo codes) do NOT trigger commission,
    because the partner already received commission at the time the user topped up
    their balance. Calling this would cause double-commission.

    Kept for potential future use cases where balance-independent purchase tracking
    is needed (e.g. audit trail records with zero commission).
    """
    try:
        user = await get_user_by_id(db, user_id)
        if not user or not user.referred_by_id:
            return True

        referrer = await get_user_by_id(db, user.referred_by_id)
        if not referrer:
            logger.error('Реферер не найден', referred_by_id=user.referred_by_id)
            return False

        commission_percent = get_effective_referral_commission_percent(referrer)

        commission_amount = int(purchase_amount_kopeks * commission_percent / 100)

        if commission_amount > 0:
            await add_user_balance(
                db, referrer, commission_amount, f'Комиссия {commission_percent}% с покупки {user.full_name}', bot=bot
            )

            campaign_id = await get_user_campaign_id(db, user.id)
            await create_referral_earning(
                db=db,
                user_id=referrer.id,
                referral_id=user.id,
                amount_kopeks=commission_amount,
                reason='referral_commission',
                referral_transaction_id=transaction_id,
                campaign_id=campaign_id,
            )

            referrer_id = referrer.telegram_id or referrer.email or f'user#{referrer.id}'
            logger.info(
                '💰 Комиссия с покупки: получил ₽', referrer_id=referrer_id, commission_amount=commission_amount / 100
            )

            if bot:
                texts = get_texts(getattr(referrer, 'language', None))
                purchase_commission_notification = texts.t('REFERRAL_GIFT_UI_035').format(
                    value1=html.escape(user.full_name),
                    value2=settings.format_price(purchase_amount_kopeks),
                    value3=commission_percent,
                    value4=settings.format_price(commission_amount),
                )
                await send_referral_notification(
                    bot,
                    referrer.telegram_id,
                    purchase_commission_notification,
                    user=referrer,
                    bonus_kopeks=commission_amount,
                    referral_name=user.full_name,
                )

        if not user.has_had_paid_subscription:
            user.has_had_paid_subscription = True
            await db.commit()
            logger.info('✅ Пользователь отмечен как имевший платную подписку', user_id=user_id)

        return True

    except Exception as e:
        logger.error('Ошибка обработки покупки реферала', error=e)
        import traceback

        logger.error('Полный traceback', format_exc=traceback.format_exc())
        return False
