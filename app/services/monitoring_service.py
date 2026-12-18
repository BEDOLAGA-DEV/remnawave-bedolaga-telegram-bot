import asyncio
import html
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.crud.discount_offer import (
    deactivate_expired_offers,
    upsert_discount_offer,
)
from app.database.crud.notification import (
    clear_notification_by_type,
    notification_sent,
    record_notification,
)
from app.database.crud.subscription import (
    deactivate_subscription,
    extend_subscription,
    get_expired_subscriptions,
    get_expiring_subscriptions,
    get_subscriptions_for_autopay,
    reactivate_subscription,
)
from app.database.crud.user import (
    cleanup_expired_promo_offer_discounts,
    delete_user,
    get_inactive_users,
    get_user_by_id,
    subtract_user_balance,
)
from app.database.database import AsyncSessionLocal
from app.database.models import (
    MonitoringLog,
    Subscription,
    SubscriptionStatus,
    Ticket,
    TicketStatus,
    User,
    UserPromoGroup,
    UserStatus,
    WithdrawalRequest,
    WithdrawalRequestStatus,
)
from app.external.remnawave_api import (
    RemnaWaveAPIError,
    RemnaWaveUser,
    is_user_not_found_error,
)
from app.localization.texts import get_texts
from app.services.autopay_guard import lock_autopay_target
from app.services.autopay_period import resolve_autopay_period_candidate
from app.services.grace_access_runtime import update_panel_user_grace_safe
from app.services.notification_delivery_service import (
    NotificationType,
    notification_delivery_service,
)
from app.services.notification_settings_service import NotificationSettingsService
from app.services.panel_sync import (
    GRACE_MARKER_FIELDS,
    PanelAccountOwnedByAnotherUser,
    PanelSnapshot,
    is_subscription_live,
    panel_date_is_grace_overlay,
    panel_date_is_grace_tail,
    project_onto_subscription,
    push_subscription,
    read_panel_user,
    resolve_panel_identity,
)
from app.services.promo_offer_service import promo_offer_service
from app.services.subscription_service import SubscriptionService
from app.utils.cache import cache
from app.utils.formatters import format_username_link
from app.utils.message_patch import caption_exceeds_telegram_limit
from app.utils.miniapp_buttons import build_miniapp_or_callback_button, build_subscription_extend_button
from app.utils.promo_offer import get_user_active_promo_discount_percent
from app.utils.rich_notify import try_send_rich_notification
from app.utils.subscription_time import ends_within_days
from app.utils.timezone import format_local_datetime


@dataclass
class AutopayFailState:
    """Per-(subscription, cycle) state for autopay-failure notifications.

    `cycle` is keyed on the subscription's end_date, so a successful renewal
    (which moves end_date forward) starts a fresh cycle with a fresh count.
    """

    count: int = 0
    last_sent_ts: float = 0.0
    final_sent: bool = False

    def to_dict(self) -> dict:
        return {'count': self.count, 'last_sent_ts': self.last_sent_ts, 'final_sent': self.final_sent}

    @classmethod
    def from_dict(cls, data: dict | None) -> 'AutopayFailState':
        if not data:
            return cls()
        return cls(
            count=int(data.get('count', 0)),
            last_sent_ts=float(data.get('last_sent_ts', 0.0)),
            final_sent=bool(data.get('final_sent', False)),
        )


def decide_autopay_fail_notification(
    state: AutopayFailState,
    hours_left: float,
    now_ts: float,
    *,
    max_notifications: int,
    final_reminder_hours: int,
    repeat_interval_hours: int,
) -> str | None:
    """Decide whether/what to send on a failed-autopay tick.

    Returns 'first' | 'final' | 'repeat' | None. None means stay silent this tick.
    Pure function — no I/O — so the full notification policy is unit-testable.
    """
    if max_notifications <= 0:
        return None

    # The final "subscription is about to be disconnected" reminder is the single
    # most important message, so it must be allowed even when periodic repeats have
    # already hit the per-cycle cap — it fires exactly once (guarded by final_sent).
    # No lower 0-bound on hours_left: if a coarse MONITORING_INTERVAL steps past the
    # window so the tick only lands after end_date, the still-unsent final must go.
    in_final_window = final_reminder_hours > 0 and hours_left <= final_reminder_hours

    if state.count == 0:
        # First failure of the cycle. If it already lands inside the final window,
        # send a single 'final' rather than 'first' then 'final' back-to-back.
        return 'final' if in_final_window else 'first'

    if in_final_window and not state.final_sent:
        return 'final'

    if state.count >= max_notifications:
        return None

    if repeat_interval_hours > 0 and (now_ts - state.last_sent_ts) / 3600.0 >= repeat_interval_hours:
        return 'repeat'

    return None


def apply_autopay_fail_notification(state: AutopayFailState, reason: str, now_ts: float) -> AutopayFailState:
    """Mutate state to record that a notification with `reason` was just sent."""
    state.count += 1
    state.last_sent_ts = now_ts
    if reason == 'final':
        state.final_sent = True
    return state


# Размер батча для проверки подписок на каналы (keyset pagination)
_CHANNEL_CHECK_BATCH_SIZE: int = 100


logger = structlog.get_logger(__name__)


LOGO_PATH = Path(settings.LOGO_FILE)


async def _reload_subscription(db: AsyncSession, subscription_id: int) -> Subscription | None:
    result = await db.execute(
        select(Subscription)
        .options(selectinload(Subscription.user), selectinload(Subscription.tariff))
        .execution_options(populate_existing=True)
        .where(Subscription.id == subscription_id)
    )
    return result.scalar_one_or_none()


def _expires_by_own_date(subscription: Subscription, *, now: datetime) -> bool:
    """Подписка всё ещё та, что попала в выборку истёкших: ACTIVE с прошедшей датой."""
    end_date = subscription.end_date
    if end_date is None or subscription.status != SubscriptionStatus.ACTIVE.value:
        return False
    if end_date.tzinfo is None:
        end_date = end_date.replace(tzinfo=UTC)
    return end_date <= now


DEVICE_OVERFLOW_FIRST_CHECK_DELAY_SECONDS = 10 * 60
DEVICE_OVERFLOW_CHECK_INTERVAL_SECONDS = 24 * 60 * 60


class MonitoringService:
    def __init__(self, bot=None):
        self.is_running = False
        self.subscription_service = SubscriptionService()
        self.bot = bot
        self._notified_users: set[str] = set()
        self._last_cleanup = datetime.now(UTC)
        self._sla_task = None
        self._withdrawal_reminder_task = None
        self._user_reminder_task = None
        self._device_overflow_task = None
        self._live_menu_task = None
        # In-memory fallback состояния уведомлений об ошибке автоплатежа (на случай
        # недоступности Redis). Ключ — (subscription_id, cycle_token=int(end_date.timestamp())).
        self._autopay_fail_state: dict[tuple[int, int], dict] = {}

    async def _send_message_with_logo(
        self,
        chat_id: int | None,
        text: str,
        reply_markup=None,
        parse_mode: str | None = 'HTML',
        user: User | None = None,
    ):
        """Отправляет сообщение, добавляя логотип при необходимости."""
        if not self.bot:
            raise RuntimeError('Bot instance is not available')

        # Skip email-only users (no telegram_id)
        if not chat_id:
            logger.debug('Пропуск уведомления: chat_id не указан (email-пользователь)')
            return None

        # Skip blocked/deleted users to save Telegram rate limits
        if user and user.status in (UserStatus.BLOCKED.value, UserStatus.DELETED.value):
            logger.debug('Пропуск уведомления: пользователь недоступен', user_id=user.id, status=user.status)
            return None

        # Rich-путь идёт первым, чтобы уведомления мониторинга выглядели так же, как
        # меню. Логотип не теряется: в rich он вставляется публичной ссылкой в <img>,
        # тем же способом, что и в шапке rich-меню. Таймаут тот же, что у классических
        # отправок ниже, и попытка ровно одна — иначе бюджет цикла на получателя
        # удвоился бы, а его как раз и ограничивали, чтобы цикл не залипал.
        try:
            sent_rich = await try_send_rich_notification(
                self.bot,
                chat_id,
                text,
                keyboard=reply_markup,
                with_logo=settings.ENABLE_LOGO_MODE,
                timeout=settings.MONITORING_NOTIFICATION_SEND_TIMEOUT,
            )
        except TimeoutError:
            logger.warning(
                'rich-уведомление зависло дольше таймаута — пропускаем получателя, цикл продолжается',
                chat_id=chat_id,
                timeout=settings.MONITORING_NOTIFICATION_SEND_TIMEOUT,
            )
            return None
        if sent_rich:
            return None

        if (
            settings.ENABLE_LOGO_MODE
            and await asyncio.to_thread(LOGO_PATH.exists)
            and not caption_exceeds_telegram_limit(text)
        ):
            try:
                from app.utils.message_patch import _cache_logo_file_id, get_logo_media

                # Жёсткий per-send таймаут: без него залипший send_photo (на медленном
                # канале это особенно вероятно на ПЕРВОЙ отправке цикла, где грузится
                # файл логотипа ~700КБ — file_id кешируется только после успеха) держит
                # await до session timeout (60s) на каждого получателя и блокирует хвост
                # цикла мониторинга. На TimeoutError пропускаем получателя.
                result = await asyncio.wait_for(
                    self.bot.send_photo(
                        chat_id=chat_id,
                        photo=get_logo_media(),
                        caption=text,
                        reply_markup=reply_markup,
                        parse_mode=parse_mode,
                    ),
                    timeout=settings.MONITORING_NOTIFICATION_SEND_TIMEOUT,
                )
                _cache_logo_file_id(result)
                return result
            except TimeoutError:
                logger.warning(
                    'send_photo завис дольше таймаута — пропускаем получателя, цикл продолжается',
                    chat_id=chat_id,
                    timeout=settings.MONITORING_NOTIFICATION_SEND_TIMEOUT,
                )
                return None
            except TelegramBadRequest as exc:
                logger.warning(
                    'Не удалось отправить сообщение с логотипом, отправляем текстовое сообщение',
                    chat_id=chat_id,
                    exc=exc,
                )

        try:
            return await asyncio.wait_for(
                self.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                ),
                timeout=settings.MONITORING_NOTIFICATION_SEND_TIMEOUT,
            )
        except TimeoutError:
            logger.warning(
                'send_message завис дольше таймаута — пропускаем получателя, цикл продолжается',
                chat_id=chat_id,
                timeout=settings.MONITORING_NOTIFICATION_SEND_TIMEOUT,
            )
            return None

    @staticmethod
    def _is_unreachable_error(error: TelegramBadRequest) -> bool:
        message = str(error).lower()
        unreachable_markers = (
            'chat not found',
            'user is deactivated',
            'bot was blocked by the user',
            "bot can't initiate conversation",
            "can't initiate conversation",
            'user not found',
            'peer id invalid',
        )
        return any(marker in message for marker in unreachable_markers)

    async def _handle_unreachable_user(self, user: User, error: Exception, context: str) -> bool:
        if isinstance(error, TelegramForbiddenError):
            logger.warning('⚠️ Пользователь недоступен: бот заблокирован', telegram_id=user.telegram_id, context=context)
            return True

        if isinstance(error, TelegramBadRequest) and self._is_unreachable_error(error):
            logger.warning('⚠️ Пользователь недоступен', telegram_id=user.telegram_id, context=context, error=error)
            return True

        return False

    async def start_monitoring(self):
        if self.is_running:
            logger.warning('Мониторинг уже запущен')
            return

        self.is_running = True
        logger.info('🔄 Запуск службы мониторинга')
        # Start dedicated SLA loop with its own interval for timely 5-min checks
        try:
            if not self._sla_task or self._sla_task.done():
                self._sla_task = asyncio.create_task(self._sla_loop())
        except Exception as e:
            logger.error('Не удалось запустить SLA-мониторинг', error=e)
        # Напоминания о заявках на вывод без решения — та же схема, что SLA тикетов
        try:
            if not self._withdrawal_reminder_task or self._withdrawal_reminder_task.done():
                self._withdrawal_reminder_task = asyncio.create_task(self._withdrawal_reminder_loop())
        except Exception as e:
            logger.error('Не удалось запустить напоминания о заявках на вывод', error=e)
        # Напоминания пользователям (раздел «Напоминания» в кабинете)
        try:
            if not self._user_reminder_task or self._user_reminder_task.done():
                self._user_reminder_task = asyncio.create_task(self._user_reminder_loop())
        except Exception as e:
            logger.error('Не удалось запустить напоминания пользователям', error=e)
        # Устройства сверх лимита подписки — раз в сутки, сводка админам
        try:
            if not self._device_overflow_task or self._device_overflow_task.done():
                self._device_overflow_task = asyncio.create_task(self._device_overflow_loop())
        except Exception as e:
            logger.error('Не удалось запустить проверку превышения лимита устройств', error=e)
        try:
            if not self._live_menu_task or self._live_menu_task.done():
                from app.services.live_menu_service import live_menu_loop

                self._live_menu_task = asyncio.create_task(live_menu_loop(self))
        except Exception as e:
            logger.error('Не удалось запустить живое меню', error=e)

        while self.is_running:
            try:
                await self._monitoring_cycle()
                await asyncio.sleep(settings.MONITORING_INTERVAL * 60)

            except Exception as e:
                logger.error('Ошибка в цикле мониторинга', error=e)
                await asyncio.sleep(60)

    def stop_monitoring(self):
        self.is_running = False
        logger.info('ℹ️ Мониторинг остановлен')
        try:
            if self._sla_task and not self._sla_task.done():
                self._sla_task.cancel()
        except Exception:
            pass
        if self._withdrawal_reminder_task and not self._withdrawal_reminder_task.done():
            self._withdrawal_reminder_task.cancel()
        if self._user_reminder_task and not self._user_reminder_task.done():
            self._user_reminder_task.cancel()
        if self._device_overflow_task and not self._device_overflow_task.done():
            self._device_overflow_task.cancel()
        if self._live_menu_task and not self._live_menu_task.done():
            self._live_menu_task.cancel()

    async def _monitoring_cycle(self):
        async with AsyncSessionLocal() as db:
            try:
                await self._cleanup_notification_cache()

                expired_offers = await deactivate_expired_offers(db)
                if expired_offers:
                    logger.info('🧹 Деактивировано просроченных скидочных предложений', expired_offers=expired_offers)

                expired_active_discounts = await cleanup_expired_promo_offer_discounts(db)
                if expired_active_discounts:
                    logger.info(
                        '🧹 Сброшено активных скидок промо-предложений с истекшим сроком',
                        expired_active_discounts=expired_active_discounts,
                    )

                cleaned_test_access = await promo_offer_service.cleanup_expired_test_access(db)
                if cleaned_test_access:
                    logger.info(
                        '🧹 Отозвано истекших тестовых доступов к сквадам', cleaned_test_access=cleaned_test_access
                    )

                # ВАЖНО: autopay ПЕРЕД check_expired — иначе подписки с автоплатой
                # экспайрятся до того, как autopay успеет их продлить
                # Продление с баланса работает всегда, если у подписки autopay_enabled=True
                await self._process_autopayments(db)
                # Рекуррентные автоплатежи с карты: требуют ENABLE_AUTOPAY + YOOKASSA_RECURRENT_ENABLED
                if settings.ENABLE_AUTOPAY and settings.YOOKASSA_RECURRENT_ENABLED:
                    try:
                        from app.services.recurrent_payment_service import process_recurrent_payments

                        await process_recurrent_payments(db=db, bot=self.bot)
                    except Exception as recurrent_error:
                        logger.error(
                            'Ошибка рекуррентных автоплатежей',
                            error=recurrent_error,
                            exc_info=True,
                        )
                # Реконсилиация Platega SBP-подписок: страховка на случай потерянных
                # коллбеков / зависших PENDING. Гейт внутри метода (PLATEGA_RECURRENT_ENABLED).
                await self._reconcile_platega_subscriptions(db)

                # Реконсилиация рекуррентных подписок Lava: та же страховка на
                # случай потерянных вебхуков / недошедших отмен.
                await self._reconcile_lava_subscriptions(db)

                # Реконсилиация подписок Cashera + доначисление пропущенных списаний.
                await self._reconcile_cashera_subscriptions(db)
                try:
                    from app.services.cispay_recurrent_service import reconcile_cispay_agreements

                    await reconcile_cispay_agreements(db, bot=self.bot)
                except Exception:
                    await db.rollback()
                    logger.warning('CisPay recurring reconciliation unavailable')
                await self._reconcile_payhot_subscriptions(db)
                await self._check_expired_subscriptions(db)
                await self._check_expiring_subscriptions(db)
                await self._check_trial_expiring_soon(db)
                # Channel checks use their own batch sessions and may wait on
                # Telegram for minutes. Release the completed outer transaction
                # so PostgreSQL does not terminate it while it sits idle.
                await db.commit()
                await self._check_trial_channel_subscriptions(db)
                await self._check_expired_subscription_followups(db)
                await self._check_traffic_warnings(db)
                await self._check_low_balance_alerts(db)
                await self._retry_stuck_guest_purchases(db)
                await self._cleanup_expired_refresh_tokens(db)
                await self._cleanup_button_click_logs(db)
                await self._cleanup_inactive_users(db)
                await self._sync_with_remnawave(db)

                await self._log_monitoring_event(
                    db,
                    'monitoring_cycle_completed',
                    'Цикл мониторинга успешно завершен',
                    {'timestamp': datetime.now(UTC).isoformat()},
                )
                await db.commit()

            except Exception as e:
                logger.error('Ошибка в цикле мониторинга', error=e)
                try:
                    await self._log_monitoring_event(
                        db,
                        'monitoring_cycle_error',
                        f'Ошибка в цикле мониторинга: {e!s}',
                        {'error': str(e)},
                        is_success=False,
                    )
                except Exception:
                    pass
                await db.rollback()

    async def _cleanup_notification_cache(self):
        current_time = datetime.now(UTC)

        if (current_time - self._last_cleanup).total_seconds() >= 3600:
            old_count = len(self._notified_users)
            self._notified_users.clear()

            # Чистим состояние autopay-fail по протухшим циклам (end_date в прошлом > 72ч)
            cutoff_ts = (current_time - timedelta(hours=72)).timestamp()
            expired_keys = [key for key in self._autopay_fail_state if key[1] < cutoff_ts]
            for key in expired_keys:
                del self._autopay_fail_state[key]

            self._last_cleanup = current_time
            logger.info(
                '🧹 Очищен кеш уведомлений',
                old_count=old_count,
                autopay_state_evicted=len(expired_keys),
                autopay_state_remaining=len(self._autopay_fail_state),
            )

    async def _load_autopay_fail_state(self, subscription_id: int, cycle_token: int) -> AutopayFailState:
        """Load per-cycle autopay-fail state. In-memory first (current within process),
        Redis as cross-restart source of truth."""
        mem = self._autopay_fail_state.get((subscription_id, cycle_token))
        if mem is not None:
            return AutopayFailState.from_dict(mem)
        try:
            data = await cache.get(f'autopay_fail:{subscription_id}:{cycle_token}')
            if data:
                return AutopayFailState.from_dict(data)
        except Exception as redis_err:
            logger.warning(
                'Ошибка чтения состояния autopay-fail из Redis, in-memory fallback',
                subscription_id=subscription_id,
                redis_err=redis_err,
            )
        return AutopayFailState()

    async def _save_autopay_fail_state(
        self, subscription_id: int, cycle_token: int, state: AutopayFailState, ttl_seconds: int
    ) -> None:
        """Persist state to in-memory (always) and Redis (best effort)."""
        self._autopay_fail_state[(subscription_id, cycle_token)] = state.to_dict()
        try:
            await cache.set(
                f'autopay_fail:{subscription_id}:{cycle_token}',
                state.to_dict(),
                expire=max(ttl_seconds, 60),
            )
        except Exception as redis_err:
            logger.warning(
                'Не удалось сохранить состояние autopay-fail в Redis, in-memory fallback активен',
                subscription_id=subscription_id,
                redis_err=redis_err,
            )

    async def _maybe_notify_autopay_failure(
        self,
        user,
        charge_amount: int,
        subscription,
        current_time: datetime,
        *,
        cause: str = 'insufficient_balance',
    ) -> None:
        """Send an autopay-failure notification iff policy allows it this tick, then
        record state. Policy = decide_autopay_fail_notification() + AUTOPAY_FAIL_* config.

        `cause` ('charge_error' | 'insufficient_balance') selects the email/non-Telegram
        reason wording so a non-balance charge failure isn't mislabelled as low balance."""
        if not NotificationSettingsService.are_notifications_globally_enabled():
            return

        cycle_token = int(subscription.end_date.timestamp())
        now_ts = current_time.timestamp()
        hours_left = (subscription.end_date - current_time).total_seconds() / 3600.0

        state = await self._load_autopay_fail_state(subscription.id, cycle_token)
        reason = decide_autopay_fail_notification(
            state,
            hours_left,
            now_ts,
            max_notifications=settings.AUTOPAY_FAIL_MAX_NOTIFICATIONS,
            final_reminder_hours=settings.AUTOPAY_FAIL_FINAL_REMINDER_HOURS,
            repeat_interval_hours=settings.AUTOPAY_FAIL_REPEAT_INTERVAL_HOURS,
        )
        if reason is None:
            return

        is_final = reason == 'final'
        if user.telegram_id and self.bot:
            await self._send_autopay_failed_notification(
                user, user.balance_kopeks, charge_amount, subscription=subscription, is_final=is_final
            )
        elif not user.telegram_id:
            texts = get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
            if is_final:
                reason_text = texts.t('MONITOR_AUTOPAY_FINAL_REASON', '')
            elif cause == 'charge_error':
                reason_text = texts.t('MONITOR_AUTOPAY_CHARGE_REASON', '')
            else:
                reason_text = texts.t('MONITOR_AUTOPAY_BALANCE_REASON', '')
            await notification_delivery_service.notify_autopay_failed(user=user, reason=reason_text)

        apply_autopay_fail_notification(state, reason, now_ts)
        ttl_seconds = int(max(0.0, hours_left) * 3600) + 72 * 3600
        await self._save_autopay_fail_state(subscription.id, cycle_token, state, ttl_seconds)

    async def _check_expired_subscriptions(self, db: AsyncSession):
        try:
            expired_subscriptions = await get_expired_subscriptions(db)

            rolled_back = False
            # Идентификаторы — заранее: после отката обращение к объектам из списка
            # полезло бы в базу ленивой подгрузкой.
            listed_pairs = [(listed.id, listed) for listed in expired_subscriptions]
            for subscription_id, listed in listed_pairs:
                try:
                    subscription = listed
                    if rolled_back:
                        # Откат сбросил загруженное: перечитываем подписку со связями,
                        # иначе ленивая подгрузка в асинхронном коде уронит и её.
                        subscription = await _reload_subscription(db, subscription_id)
                        if subscription is None:
                            continue
                    await self._expire_if_due(db, subscription)
                except Exception:
                    # Одна подписка (удалили во время прохода, панель ответила мусором) не
                    # должна останавливать гашение всех остальных.
                    logger.exception('Не удалось обработать истёкшую подписку', subscription_id=subscription_id)
                    await db.rollback()
                    rolled_back = True

            if expired_subscriptions:
                await self._log_monitoring_event(
                    db,
                    'expired_subscriptions_processed',
                    f'Обработано {len(expired_subscriptions)} истёкших подписок',
                    {'count': len(expired_subscriptions)},
                )

        except Exception as e:
            logger.error('Ошибка проверки истёкших подписок', error=e)

    async def _expire_if_due(self, db: AsyncSession, subscription: Subscription) -> None:
        """Погасить одну подписку из выборки истёкших, если её не продлили ни в панели, ни в боте."""
        from app.database.crud.subscription import is_recently_updated_by_webhook

        if is_recently_updated_by_webhook(subscription):
            logger.debug('Пропуск expire подписки : обновлена вебхуком недавно', subscription_id=subscription.id)
            return

        # Панель — истина по сроку: продлили руками в панели, а бот ещё не читал —
        # забираем дату оттуда и не гасим.
        if await self._panel_keeps_alive(db, subscription):
            return

        from app.database.crud.subscription import expire_subscription_if_still_due

        # Capture tariff name before the expiry's db.refresh() expires the relationship
        _tariff_name = subscription.tariff.name if getattr(subscription, 'tariff', None) else None

        if not await expire_subscription_if_still_due(db, subscription):
            # Продлили в последний момент — между проверкой и записью.
            logger.info('Подписку продлили, пока её гасили, — оставляем', subscription_id=subscription.id)
            return

        user = await get_user_by_id(db, subscription.user_id)
        if user and self.bot:
            from app.utils.notification_prefs import is_subscription_expiry_enabled

            # Skip notification if user has another ACTIVE subscription (multi-tariff)
            skip_notify = (
                not NotificationSettingsService.are_notifications_globally_enabled()
                or not is_subscription_expiry_enabled(user)
            )
            if settings.is_multi_tariff_enabled():
                other_active = await db.execute(
                    select(Subscription.id)
                    .where(
                        Subscription.user_id == user.id,
                        Subscription.id != subscription.id,
                        Subscription.status == SubscriptionStatus.ACTIVE.value,
                        Subscription.end_date > datetime.now(UTC),
                    )
                    .limit(1)
                )
                skip_notify = skip_notify or other_active.scalar_one_or_none() is not None
            if not skip_notify:
                await self._send_subscription_expired_notification(user, subscription, tariff_name=_tariff_name)

        logger.info("🔴 Подписка пользователя истекла и статус изменен на 'expired'", user_id=subscription.user_id)

    async def _panel_keeps_alive(self, db: AsyncSession, subscription: Subscription) -> bool:
        """Спросить панель перед гашением по своей дате.

        Панель — истина (владелец, 2026-09-11): если аккаунт там активен и дата в
        будущем, срок продлили в обход бота (руками в панели, вебхуков нет,
        расписание раз в сутки) — берём дату и статус оттуда и подписку не гасим.
        Панель молчит, аккаунта нет или он истёк — гасим по своей дате, как раньше.

        Во время грейса (и в его хвосте) ACTIVE в панели — это оверлей грейса, а не
        продление: его дата, сквад и лимит в бота не переносятся, подписка гасится
        по своей дате. 2026-09-15 мониторинг принял оверлей за продление, и воркер
        закрыл грейс «человек продлил», оставив аккаунт в скваде грейса.

        Подписку перечитываем из базы ПОСЛЕ снимка панели. Список истёкших взят в
        начале прохода, а проход идёт с запросом в панель на каждую подписку: за это
        время воркер успевает выдать грейс, а человек — продлить. Хранилище сессий
        фиксирует признак грейса до того, как оверлей уходит в панель, поэтому
        признак, прочитанный после снимка, видит любой грейс, который снимок мог
        показать. Без этого на стенде (волна истечения, 2026-09-15) оверлей
        переносился в подписку у 5% людей, а только что продлённая подписка гасилась.
        """
        snapshot = await self._read_panel_before_expiry(db, subscription)
        # Всё, на чём стоит решение гасить: свой срок и признаки грейса.
        await db.refresh(subscription, ['status', 'end_date', *GRACE_MARKER_FIELDS])
        now = datetime.now(UTC)
        if not _expires_by_own_date(subscription, now=now):
            logger.info(
                'Подписку изменили, пока мониторинг шёл по списку, — не гасим',
                subscription_id=subscription.id,
                status=subscription.status,
            )
            return True
        if getattr(subscription, 'grace_session_open', False):
            logger.info(
                'Открыт грейс — ACTIVE в панели это его оверлей, гасим по своей дате',
                subscription_id=subscription.id,
            )
            return False
        if snapshot is None or snapshot.status != 'ACTIVE' or snapshot.expire_at is None or snapshot.expire_at <= now:
            return False
        if panel_date_is_grace_tail(subscription, snapshot) or panel_date_is_grace_overlay(subscription, snapshot):
            # Хвост грейса (панель ещё несколько минут ACTIVE с погашенной датой) или
            # снимок оверлея, снятый до досрочного закрытия грейса, — не продление.
            return False
        from app.database.crud.transaction import get_last_subscription_payment_at

        paid_at = await get_last_subscription_payment_at(db, subscription.user_id)
        changed = project_onto_subscription(subscription, snapshot, now=now, paid_at=paid_at)
        if changed:
            await db.commit()
        logger.info(
            'Подписка жива в панели — срок взят оттуда, не гасим',
            subscription_id=subscription.id,
            panel_expire_at=snapshot.expire_at.isoformat(),
            changed=sorted(changed),
        )
        return True

    async def _read_panel_before_expiry(self, db: AsyncSession, subscription: Subscription) -> PanelSnapshot | None:
        """Снимок аккаунта подписки в панели; ``None`` — панель молчит или аккаунта нет."""
        service = getattr(self, 'subscription_service', None)
        if service is None or not getattr(service, 'is_configured', False):
            return None
        user = getattr(subscription, 'user', None) or await get_user_by_id(db, subscription.user_id)
        if user is None:
            return None
        try:
            async with service.get_api_client() as api:
                # С базой: аккаунт другого человека (та же почта у второй записи,
                # #3245) не наш — его оплаченный срок себе не забираем.
                identity = await resolve_panel_identity(
                    api, user, subscription, multi_tariff=settings.is_multi_tariff_enabled(), db=db
                )
        except Exception as error:
            logger.warning(
                'Панель не ответила перед гашением подписки — гасим по своей дате',
                subscription_id=subscription.id,
                error=str(error)[:200],
            )
            return None
        if identity.panel_user is None:
            return None
        return read_panel_user(identity.panel_user)

    async def update_remnawave_user(self, db: AsyncSession, subscription: Subscription) -> RemnaWaveUser | None:
        try:
            from app.database.crud.subscription import is_recently_updated_by_webhook

            if is_recently_updated_by_webhook(subscription):
                logger.debug(
                    'Пропуск RemnaWave обновления подписки : обновлена вебхуком недавно',
                    subscription_id=subscription.id,
                )
                return None

            user = await get_user_by_id(db, subscription.user_id)
            panel_user_id = (
                subscription.remnawave_id
                if settings.is_multi_tariff_enabled() and getattr(subscription, 'remnawave_id', None) is not None
                else user.remnawave_id
                if user
                else None
            )
            if not user or panel_user_id is None:
                logger.error('RemnaWave id не найден для пользователя', user_id=subscription.user_id)
                return None

            # Обновляем subscription в сессии, чтобы избежать detached instance
            # Загружаем tariff для определения внешнего сквада
            try:
                await db.refresh(subscription, ['tariff'])
            except Exception:
                pass

            # Re-check guard after refresh (webhook could have committed between first check and refresh)
            if is_recently_updated_by_webhook(subscription):
                logger.debug(
                    'Пропуск RemnaWave обновления подписки : обновлена вебхуком недавно (после refresh)',
                    subscription_id=subscription.id,
                )
                return None

            current_time = datetime.now(UTC)
            is_active = is_subscription_live(user, subscription, now=current_time)

            if subscription.status == SubscriptionStatus.ACTIVE.value and subscription.end_date <= current_time:
                # Суточные подписки управляются DailySubscriptionService — не экспайрим
                tariff = getattr(subscription, 'tariff', None)
                is_active_daily = (
                    tariff is not None
                    and getattr(tariff, 'is_daily', False)
                    and not getattr(subscription, 'is_daily_paused', False)
                )
                if is_active_daily:
                    logger.debug(
                        'update_remnawave_user: пропуск expire для суточной подписки',
                        subscription_id=subscription.id,
                    )
                else:
                    subscription.status = SubscriptionStatus.EXPIRED.value
                    await db.commit()
                    is_active = False
                    logger.info("📝 Статус подписки обновлен на 'expired'", subscription_id=subscription.id)

            if not self.subscription_service.is_configured:
                logger.warning(
                    'RemnaWave API не настроен. Пропускаем обновление пользователя', user_id=subscription.user_id
                )
                return None

            async with self.subscription_service.get_api_client() as api:
                # Сквады и внешний сквад в рутинном проходе НЕ пересылаем:
                # устаревший UUID даёт FK violation (A039), а назначаются они при
                # создании подписки. Отсюда узкий набор полей.
                result = await push_subscription(
                    api,
                    user,
                    subscription,
                    db=db,
                    only_fields={
                        'status',
                        'expire_at',
                        'traffic_limit_bytes',
                        'traffic_limit_strategy',
                        'description',
                        'hwid_device_limit',
                    },
                    verify_recorded_id=False,
                    create_if_missing=False,
                    # «Пользователя нет» разбирает ветка ниже: у неё своя проверка,
                    # что подписку вообще стоит воскрешать.
                    recreate_on_missing=False,
                    update_call=lambda **kwargs: update_panel_user_grace_safe(api, subscription.id, **kwargs),
                    now=current_time,
                )
                updated_user = result.panel_user

                await db.commit()

                status_text = 'активным' if is_active else 'истёкшим'
                logger.info(
                    '✅ Обновлен RemnaWave пользователь со статусом',
                    remnawave_id=panel_user_id,
                    status_text=status_text,
                )
                return updated_user

        except RemnaWaveAPIError as e:
            if is_user_not_found_error(e):
                # Пользователя удалили из панели при живой подписке в боте —
                # пересоздаём (create-флоу сохранит новый id панели и ссылки в подписку).
                # RemnaWaveInvalidUserIdError сюда намеренно не попадает: битый
                # локальный идентификатор — баг в данных бота, а не «юзера нет»,
                # и уход в пересоздание плодил бы дубли в панели.
                return await self.subscription_service.recreate_deleted_panel_user(db, subscription, user=user)
            logger.error('Ошибка обновления RemnaWave пользователя', error=e)
            return None
        except PanelAccountOwnedByAnotherUser as e:
            # Две записи одного человека (#3245) — не сбой панели; оператор видит
            # предупреждение поиска, а чужой аккаунт остаётся нетронутым.
            logger.warning(
                'Аккаунт панели закреплён за другим пользователем бота — не трогаем',
                subscription_id=subscription.id,
                panel_user_id=e.panel_user_id,
                owner_user_id=e.owner_user_id,
            )
            return None
        except Exception as e:
            logger.error('Ошибка обновления RemnaWave пользователя', error=e)
            return None

    async def _check_expiring_subscriptions(self, db: AsyncSession):
        if not NotificationSettingsService.are_notifications_globally_enabled():
            return

        try:
            warning_days = settings.get_autopay_warning_days()
            all_processed_users = set()

            for days in warning_days:
                expiring_subscriptions = await self._get_expiring_paid_subscriptions(db, days)
                sent_count = 0

                # Batch-запрос: собираем user_id с autopay и проверяем наличие карт одним запросом
                users_with_cards: set[int] = set()
                if settings.ENABLE_AUTOPAY and settings.YOOKASSA_RECURRENT_ENABLED:
                    autopay_user_ids = [s.user_id for s in expiring_subscriptions if s.autopay_enabled]
                    if autopay_user_ids:
                        from app.database.crud.saved_payment_method import get_user_ids_with_active_payment_methods

                        users_with_cards = await get_user_ids_with_active_payment_methods(db, autopay_user_ids)

                from app.utils.notification_prefs import (
                    get_subscription_expiry_days,
                    is_subscription_expiry_enabled,
                )

                for subscription in expiring_subscriptions:
                    user = await get_user_by_id(db, subscription.user_id)
                    if not user:
                        continue

                    # Respect user notification preferences
                    if not is_subscription_expiry_enabled(user):
                        continue

                    # Check if user's preferred days threshold matches this check
                    user_expiry_days = get_subscription_expiry_days(user)
                    if days > user_expiry_days:
                        continue

                    # Use user.id + subscription.id for key to support multiple subscriptions per user
                    sub_key = f'user_{user.id}_sub_{subscription.id}_today'
                    user_identifier = user.telegram_id or f'email:{user.id}'

                    if (
                        await notification_sent(db, user.id, subscription.id, 'expiring', days)
                        or sub_key in all_processed_users
                    ):
                        logger.debug(
                            'Уведомление уже отправлено, пропускаем',
                            user_identifier=user_identifier,
                            days=days,
                        )
                        continue

                    has_saved_card = subscription.autopay_enabled and user.id in users_with_cards

                    should_send = True
                    for other_days in warning_days:
                        if other_days < days:
                            other_subs = await self._get_expiring_paid_subscriptions(db, other_days)
                            if any(s.id == subscription.id for s in other_subs):
                                should_send = False
                                logger.debug(
                                    '🎯 Пропускаем уведомление на дней для пользователя есть более срочное на дней',
                                    days=days,
                                    user_identifier=user_identifier,
                                    other_days=other_days,
                                )
                                break

                    if not should_send:
                        continue

                    # Handle email-only users via notification delivery service
                    if not user.telegram_id:
                        success = await notification_delivery_service.notify_subscription_expiring(
                            user=user,
                            days_left=days,
                            expires_at=subscription.end_date,
                        )
                        if success:
                            await record_notification(db, user.id, subscription.id, 'expiring', days)
                            all_processed_users.add(sub_key)
                            sent_count += 1
                            logger.info(
                                '✅ Email-пользователю отправлено уведомление об истечении подписки через дней',
                                user_id=user.id,
                                days=days,
                            )
                        continue

                    if self.bot:
                        success = await self._send_subscription_expiring_notification(
                            user, subscription, days, has_saved_card=has_saved_card
                        )
                        if success:
                            await record_notification(db, user.id, subscription.id, 'expiring', days)
                            all_processed_users.add(sub_key)
                            sent_count += 1
                            logger.info(
                                '✅ Пользователю отправлено уведомление об истечении подписки через дней',
                                telegram_id=user.telegram_id,
                                days=days,
                            )
                        else:
                            logger.warning(
                                '❌ Не удалось отправить уведомление пользователю', telegram_id=user.telegram_id
                            )

                if sent_count > 0:
                    await self._log_monitoring_event(
                        db,
                        'expiring_notifications_sent',
                        f'Отправлено {sent_count} уведомлений об истечении через {days} дней',
                        {'days': days, 'count': sent_count},
                    )

        except Exception as e:
            logger.error('Ошибка проверки истекающих подписок', error=e)

    async def _check_trial_expiring_soon(self, db: AsyncSession):
        if not NotificationSettingsService.are_notifications_globally_enabled():
            return

        try:
            warning_hours = settings.get_trial_warning_hours()
            now = datetime.now(UTC)
            threshold_time = now + timedelta(hours=warning_hours)

            result = await db.execute(
                select(Subscription)
                .join(Subscription.user)
                .options(
                    selectinload(Subscription.tariff),
                    selectinload(Subscription.user).selectinload(User.promo_group),
                    selectinload(Subscription.user)
                    .selectinload(User.user_promo_groups)
                    .selectinload(UserPromoGroup.promo_group),
                )
                .where(
                    and_(
                        Subscription.status == SubscriptionStatus.ACTIVE.value,
                        Subscription.is_trial == True,
                        Subscription.end_date <= threshold_time,
                        Subscription.end_date > now,
                        User.status == UserStatus.ACTIVE.value,
                    )
                )
            )
            trial_expiring = result.scalars().all()

            for subscription in trial_expiring:
                user = subscription.user
                if not user:
                    continue

                from app.utils.notification_prefs import is_subscription_expiry_enabled

                if not is_subscription_expiry_enabled(user):
                    continue

                # Keep the historical key: changing the warning window must not resend it.
                if await notification_sent(db, user.id, subscription.id, 'trial_2h'):
                    continue

                if self.bot:
                    success = await self._send_trial_ending_notification(user, subscription)
                    if success:
                        await record_notification(db, user.id, subscription.id, 'trial_2h')
                        logger.info(
                            '🎁 Пользователю отправлено уведомление о скором окончании тестовой подписки',
                            warning_hours=warning_hours,
                            telegram_id=user.telegram_id,
                        )

            if trial_expiring:
                await self._log_monitoring_event(
                    db,
                    'trial_expiring_notifications_sent',
                    f'Отправлено {len(trial_expiring)} уведомлений об окончании тестовых подписок',
                    {'count': len(trial_expiring)},
                )

        except Exception as e:
            logger.error('Ошибка проверки истекающих тестовых подписок', error=e)

    async def _check_trial_channel_subscriptions(self, db: AsyncSession):
        """Background reconciliation of channel subscriptions (rate-limited).

        Processes subscriptions in batches using keyset pagination to avoid
        loading all trial subscriptions into memory at once. Each batch gets
        a fresh DB session to avoid holding a connection pool slot for hours.

        When CHANNEL_REQUIRED_FOR_ALL is True, checks ALL active subscriptions
        (not just trials). Otherwise only checks trial subscriptions.
        """
        from app.database.crud.subscription import is_recently_updated_by_webhook

        if not settings.CHANNEL_IS_REQUIRED_SUB:
            return

        if not self.bot:
            logger.debug('Skipping channel subscription check - bot unavailable')
            return

        from app.database.crud.required_channel import upsert_user_channel_sub
        from app.services.channel_subscription_service import channel_subscription_service
        from app.utils.cache import ChannelSubCache

        channels = await channel_subscription_service.get_required_channels()
        if not channels:
            return

        # When no channel has any disable-on-leave rule, skip deactivation but
        # still run reactivation to restore orphaned DISABLED subscriptions
        # (e.g., admin turned off disable flags after subscriptions were already disabled).
        has_any_disable_rule = any(
            ch.get('disable_trial_on_leave', True) or ch.get('disable_paid_on_leave', False) for ch in channels
        )
        skip_deactivation = not has_any_disable_rule and not settings.CHANNEL_REQUIRED_FOR_ALL

        # Ensure bot is set on service
        if not channel_subscription_service.bot:
            channel_subscription_service.bot = self.bot

        try:
            now = datetime.now(UTC)
            notifications_allowed = (
                NotificationSettingsService.are_notifications_globally_enabled()
                and NotificationSettingsService.is_trial_channel_unsubscribed_enabled()
            )

            disabled_count = 0
            restored_count = 0
            checked_count = 0
            last_id = 0

            # Build the trial/all filter based on CHANNEL_REQUIRED_FOR_ALL setting
            # Also include paid subs if any channel has disable_paid_on_leave=True,
            # so monitoring can reconcile missed real-time events for paid users.
            from sqlalchemy import true as sa_true

            has_paid_disable_rule = any(ch.get('disable_paid_on_leave', False) for ch in channels)
            include_all = settings.CHANNEL_REQUIRED_FOR_ALL or has_paid_disable_rule
            is_trial_filter = sa_true() if include_all else Subscription.is_trial.is_(True)

            while True:
                # Fresh session per batch to avoid long-running connections
                async with AsyncSessionLocal() as batch_db:
                    result = await batch_db.execute(
                        select(Subscription)
                        .join(Subscription.user)
                        .options(
                            selectinload(Subscription.user),
                            selectinload(Subscription.tariff),
                        )
                        .where(
                            and_(
                                Subscription.id > last_id,
                                is_trial_filter,
                                Subscription.end_date > now,
                                Subscription.status.in_(
                                    [
                                        SubscriptionStatus.ACTIVE.value,
                                        SubscriptionStatus.DISABLED.value,
                                    ]
                                ),
                                User.status == UserStatus.ACTIVE.value,
                            )
                        )
                        .order_by(Subscription.id)
                        .limit(_CHANNEL_CHECK_BATCH_SIZE)
                    )

                    subscriptions = result.scalars().all()
                    if not subscriptions:
                        break

                    last_id = subscriptions[-1].id

                    for subscription in subscriptions:
                        user = subscription.user
                        if not user or not user.telegram_id:
                            continue

                        # Skip admins -- consistent with channel_member.py and channel_checker.py
                        if settings.is_admin(user.telegram_id):
                            continue

                        # Existing guard: skip if recently updated by webhook
                        if is_recently_updated_by_webhook(subscription):
                            logger.debug(
                                'Skipping subscription: recently updated by webhook',
                                subscription_id=subscription.id,
                            )
                            continue

                        checked_count += 1

                        # Rate-limited check for ALL channels.
                        # _rate_limited_check returns Optional[bool] — None means
                        # "could not determine" (network blip, double rate-limit,
                        # generic exception). Treat None as "keep the last known
                        # value" and never feed it into the deactivation path —
                        # closes the same regression #313502 covered for the
                        # request-time middleware. This background reconciler
                        # would otherwise still flip annual paid subs to DISABLED
                        # on the very next monitoring tick after a transient
                        # Telegram API hiccup.
                        all_subscribed = True
                        unsubscribed_channels: list[dict] = []
                        for ch in channels:
                            check_result = await channel_subscription_service._rate_limited_check(
                                user.telegram_id, ch['channel_id']
                            )
                            if check_result is None:
                                # Skip DB/cache writes and don't mark as unsubscribed —
                                # the next reconciler tick (or the next user
                                # interaction in the request path) will retry.
                                continue
                            is_member = check_result
                            # Update DB + cache only when we have a definitive answer
                            await upsert_user_channel_sub(batch_db, user.telegram_id, ch['channel_id'], is_member)
                            await ChannelSubCache.set_sub_status(user.telegram_id, ch['channel_id'], is_member)

                            if not is_member:
                                all_subscribed = False
                                unsubscribed_channels.append(ch)

                        # DEACTIVATE: was active, now not subscribed to all
                        if subscription.status == SubscriptionStatus.ACTIVE.value and not all_subscribed:
                            if skip_deactivation:
                                continue

                            # Respect per-channel disable_trial_on_leave / disable_paid_on_leave settings
                            should_disable = any(
                                channel_subscription_service.should_disable_subscription(ch, subscription.is_trial)
                                for ch in unsubscribed_channels
                            )
                            if not should_disable:
                                continue

                            subscription = await deactivate_subscription(batch_db, subscription, commit=False)
                            disabled_count += 1
                            logger.info(
                                'Subscription deactivated (channel unsubscribe)',
                                telegram_id=user.telegram_id,
                                subscription_id=subscription.id,
                                is_trial=subscription.is_trial,
                            )

                            panel_user_id = (
                                subscription.remnawave_id
                                if settings.is_multi_tariff_enabled() and subscription.remnawave_id is not None
                                else user.remnawave_id
                            )
                            if panel_user_id is not None:
                                try:
                                    await self.subscription_service.disable_remnawave_user(panel_user_id)
                                except Exception as api_error:
                                    logger.error(
                                        'Failed to disable RemnaWave user',
                                        remnawave_id=panel_user_id,
                                        api_error=api_error,
                                    )

                            if notifications_allowed:
                                if not await notification_sent(
                                    batch_db,
                                    user.id,
                                    subscription.id,
                                    'trial_channel_unsubscribed',
                                ):
                                    sent = await self._send_trial_channel_unsubscribed_notification(user)
                                    if sent:
                                        await record_notification(
                                            batch_db,
                                            user.id,
                                            subscription.id,
                                            'trial_channel_unsubscribed',
                                            commit=False,
                                        )

                        # REACTIVATE: was disabled, now subscribed to all
                        elif subscription.status == SubscriptionStatus.DISABLED.value and all_subscribed:
                            # Guard: traffic limit exhausted
                            if (
                                subscription.traffic_limit_gb
                                and subscription.traffic_used_gb is not None
                                and subscription.traffic_used_gb >= subscription.traffic_limit_gb
                            ):
                                logger.debug(
                                    'Skipping reactivation: traffic exhausted',
                                    subscription_id=subscription.id,
                                    traffic_used=subscription.traffic_used_gb,
                                    traffic_limit=subscription.traffic_limit_gb,
                                )
                                continue

                            # Guard: disabled by webhook, not by monitoring
                            if (
                                subscription.last_webhook_update_at
                                and subscription.updated_at
                                and subscription.last_webhook_update_at
                                >= subscription.updated_at - timedelta(seconds=10)
                            ):
                                logger.debug(
                                    'Skipping reactivation: disabled by RemnaWave panel',
                                    subscription_id=subscription.id,
                                    last_webhook_at=subscription.last_webhook_update_at,
                                    updated_at=subscription.updated_at,
                                )
                                continue

                            subscription = await reactivate_subscription(batch_db, subscription, commit=False)
                            if subscription.status != SubscriptionStatus.ACTIVE.value:
                                # reactivate_subscription silently skipped (expired or wrong status)
                                continue

                            restored_count += 1
                            logger.info(
                                'Subscription restored (channel resubscribe)',
                                telegram_id=user.telegram_id,
                                subscription_id=subscription.id,
                                is_trial=subscription.is_trial,
                            )

                            try:
                                if settings.is_multi_tariff_enabled():
                                    _should_create = subscription.remnawave_id is None
                                else:
                                    _should_create = getattr(user, 'remnawave_id', None) is None

                                if _should_create:
                                    # create_remnawave_user calls db.commit() internally --
                                    # flush accumulated batch state first to preserve atomicity.
                                    await batch_db.commit()
                                    await self.subscription_service.create_remnawave_user(batch_db, subscription)
                                else:
                                    _enable_panel_user_id = (
                                        subscription.remnawave_id
                                        if settings.is_multi_tariff_enabled()
                                        else user.remnawave_id
                                    )
                                    if _enable_panel_user_id is not None:
                                        await self.subscription_service.enable_remnawave_user(_enable_panel_user_id)
                            except Exception as api_error:
                                logger.error(
                                    'Failed to update RemnaWave user',
                                    telegram_id=user.telegram_id,
                                    api_error=api_error,
                                )

                            await clear_notification_by_type(
                                batch_db,
                                subscription.id,
                                'trial_channel_unsubscribed',
                                commit=False,
                            )

                    # Commit all changes for this batch
                    await batch_db.commit()

            if disabled_count or restored_count:
                check_scope = 'all' if settings.CHANNEL_REQUIRED_FOR_ALL else 'trial'
                await self._log_monitoring_event(
                    db,
                    'trial_channel_subscription_check',
                    (
                        f'Checked {checked_count} {check_scope} subscriptions: '
                        f'disabled {disabled_count}, restored {restored_count}'
                    ),
                    {
                        'checked': checked_count,
                        'disabled': disabled_count,
                        'restored': restored_count,
                        'scope': check_scope,
                    },
                )

        except Exception as error:
            logger.error('Error checking channel subscriptions', error=error)

    async def _check_expired_subscription_followups(self, db: AsyncSession):
        if not NotificationSettingsService.are_notifications_globally_enabled():
            return
        if not self.bot:
            return
        # Переключатели читаются живьём из settings (база), не из файла: выключили — этот цикл уже видит.
        if not (
            NotificationSettingsService.is_expired_1d_enabled()
            or NotificationSettingsService.is_second_wave_enabled()
            or NotificationSettingsService.is_third_wave_enabled()
        ):
            return

        try:
            now = datetime.now(UTC)

            # Include the entire configured third-wave day (settings allow up to 60 days).
            lookback_days = 30
            if NotificationSettingsService.is_third_wave_enabled():
                lookback_days = max(lookback_days, NotificationSettingsService.get_third_wave_trigger_days() + 1)
            lookback = now - timedelta(days=lookback_days)

            result = await db.execute(
                select(Subscription)
                .join(User, Subscription.user_id == User.id)
                .options(
                    selectinload(Subscription.user),
                    selectinload(Subscription.tariff),
                )
                .where(
                    and_(
                        Subscription.is_trial == False,
                        Subscription.status == SubscriptionStatus.EXPIRED.value,
                        Subscription.end_date <= now,
                        Subscription.end_date >= lookback,
                        User.status == UserStatus.ACTIVE.value,
                    )
                )
            )

            all_subscriptions = result.scalars().all()

            # Исключаем суточные тарифы - для них отдельная логика
            subscriptions = [
                sub for sub in all_subscriptions if not (sub.tariff and getattr(sub.tariff, 'is_daily', False))
            ]

            sent_day1 = 0
            sent_wave2 = 0
            sent_wave3 = 0

            for subscription in subscriptions:
                user = subscription.user
                if not user:
                    continue

                from app.utils.notification_prefs import is_subscription_expiry_enabled

                if not is_subscription_expiry_enabled(user):
                    continue

                if subscription.end_date is None:
                    continue

                # Skip if user has another ACTIVE subscription — they still have service
                if settings.is_multi_tariff_enabled():
                    other_active = await db.execute(
                        select(Subscription.id)
                        .where(
                            Subscription.user_id == user.id,
                            Subscription.id != subscription.id,
                            Subscription.status == SubscriptionStatus.ACTIVE.value,
                            Subscription.end_date > now,
                        )
                        .limit(1)
                    )
                    if other_active.scalar_one_or_none() is not None:
                        continue

                time_since_end = now - subscription.end_date
                if time_since_end.total_seconds() < 0:
                    continue

                days_since = time_since_end.total_seconds() / 86400

                # Day 1 reminder
                if NotificationSettingsService.is_expired_1d_enabled() and 1 <= days_since < 2:
                    if not await notification_sent(db, user.id, subscription.id, 'expired_1d'):
                        success = await self._send_expired_day1_notification(db, user, subscription)
                        if success:
                            await record_notification(db, user.id, subscription.id, 'expired_1d')
                            sent_day1 += 1

                # Second wave (2-3 days) discount
                if NotificationSettingsService.is_second_wave_enabled() and 2 <= days_since < 4:
                    if not await notification_sent(db, user.id, subscription.id, 'expired_discount_wave2'):
                        percent = NotificationSettingsService.get_second_wave_discount_percent()
                        valid_hours = NotificationSettingsService.get_second_wave_valid_hours()
                        offer = await upsert_discount_offer(
                            db,
                            user_id=user.id,
                            subscription_id=subscription.id,
                            notification_type='expired_discount_wave2',
                            discount_percent=percent,
                            bonus_amount_kopeks=0,
                            valid_hours=valid_hours,
                            effect_type='percent_discount',
                        )
                        success = await self._send_expired_discount_notification(
                            user,
                            subscription,
                            percent,
                            offer.expires_at,
                            offer.id,
                            'second',
                        )
                        if success:
                            await record_notification(db, user.id, subscription.id, 'expired_discount_wave2')
                            sent_wave2 += 1

                # Third wave (N days) discount
                if NotificationSettingsService.is_third_wave_enabled():
                    trigger_days = NotificationSettingsService.get_third_wave_trigger_days()
                    if trigger_days <= days_since < trigger_days + 1:
                        if not await notification_sent(db, user.id, subscription.id, 'expired_discount_wave3'):
                            percent = NotificationSettingsService.get_third_wave_discount_percent()
                            valid_hours = NotificationSettingsService.get_third_wave_valid_hours()
                            offer = await upsert_discount_offer(
                                db,
                                user_id=user.id,
                                subscription_id=subscription.id,
                                notification_type='expired_discount_wave3',
                                discount_percent=percent,
                                bonus_amount_kopeks=0,
                                valid_hours=valid_hours,
                                effect_type='percent_discount',
                            )
                            success = await self._send_expired_discount_notification(
                                user,
                                subscription,
                                percent,
                                offer.expires_at,
                                offer.id,
                                'third',
                                trigger_days=trigger_days,
                            )
                            if success:
                                await record_notification(db, user.id, subscription.id, 'expired_discount_wave3')
                                sent_wave3 += 1

            if sent_day1 or sent_wave2 or sent_wave3:
                await self._log_monitoring_event(
                    db,
                    'expired_followups_sent',
                    (f'Follow-ups: 1д={sent_day1}, скидка 2-3д={sent_wave2}, скидка N={sent_wave3}'),
                    {
                        'day1': sent_day1,
                        'wave2': sent_wave2,
                        'wave3': sent_wave3,
                    },
                )

        except Exception as e:
            logger.error('Ошибка проверки напоминаний об истекшей подписке', error=e)

    async def _get_expiring_paid_subscriptions(self, db: AsyncSession, days_before: int) -> list[Subscription]:
        current_time = datetime.now(UTC)
        threshold_date = current_time + timedelta(days=days_before)

        result = await db.execute(
            select(Subscription)
            .join(User, Subscription.user_id == User.id)
            .options(
                selectinload(Subscription.user),
                selectinload(Subscription.tariff),
            )
            .where(
                and_(
                    Subscription.status == SubscriptionStatus.ACTIVE.value,
                    Subscription.is_trial == False,
                    Subscription.end_date > current_time,
                    Subscription.end_date <= threshold_date,
                    User.status == UserStatus.ACTIVE.value,
                )
            )
        )

        logger.debug('🔍 Поиск платных подписок, истекающих в ближайшие дней', days_before=days_before)
        logger.debug('📅 Текущее время', current_time=current_time)
        logger.debug('📅 Пороговая дата', threshold_date=threshold_date)

        all_subscriptions = result.scalars().all()

        # Исключаем суточные тарифы - для них отдельная логика списания
        subscriptions = [
            sub for sub in all_subscriptions if not (sub.tariff and getattr(sub.tariff, 'is_daily', False))
        ]

        excluded_count = len(all_subscriptions) - len(subscriptions)
        if excluded_count > 0:
            logger.debug('🔄 Исключено суточных подписок из уведомлений', excluded_count=excluded_count)

        logger.info('📊 Найдено платных подписок для уведомлений', subscriptions_count=len(subscriptions))

        return subscriptions

    async def _process_autopayments(self, db: AsyncSession):
        try:
            current_time = datetime.now(UTC)

            # Берём ACTIVE + недавно EXPIRED (middleware или check_and_update могли
            # экспайрить до того, как monitoring успел запустить autopay)
            recently_expired_threshold = current_time - timedelta(hours=2)
            result = await db.execute(
                select(Subscription)
                .options(
                    selectinload(Subscription.user).options(
                        selectinload(User.promo_group),
                        selectinload(User.user_promo_groups).selectinload(UserPromoGroup.promo_group),
                    ),
                    selectinload(Subscription.tariff),
                )
                .where(
                    and_(
                        or_(
                            Subscription.status == SubscriptionStatus.ACTIVE.value,
                            # Подписки, которые были экспайрены middleware/CRUD
                            # недавно (в пределах 2ч) — autopay может их восстановить
                            and_(
                                Subscription.status == SubscriptionStatus.EXPIRED.value,
                                Subscription.end_date >= recently_expired_threshold,
                            ),
                        ),
                        Subscription.autopay_enabled == True,
                        Subscription.is_trial == False,
                    )
                )
            )
            all_autopay_subscriptions = result.scalars().all()

            autopay_subscriptions = []
            for sub in all_autopay_subscriptions:
                # Суточные подписки имеют свой собственный механизм продления
                # (DailySubscriptionService), глобальный autopay на них не распространяется
                if sub.tariff and getattr(sub.tariff, 'is_daily', False):
                    logger.debug(
                        'Пропускаем суточную подписку (тариф) в глобальном autopay', sub_id=sub.id, name=sub.tariff.name
                    )
                    continue

                # Skip classic subscriptions (tariff_id=NULL) when tariff mode is active
                if settings.is_tariffs_mode() and not sub.tariff_id:
                    logger.debug(
                        'Пропускаем классическую подписку без тарифа в autopay (tariff mode)',
                        sub_id=sub.id,
                        user_id=sub.user_id,
                    )
                    # Notify user once that autopay won't work without a tariff
                    autopay_legacy_key = f'autopay_legacy_notified:{sub.user_id}'
                    try:
                        if not await cache.exists(autopay_legacy_key):
                            user = sub.user
                            if (
                                user
                                and user.telegram_id
                                and self.bot
                                and NotificationSettingsService.are_notifications_globally_enabled()
                            ):
                                await self.bot.send_message(
                                    chat_id=user.telegram_id,
                                    text=get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE).t(
                                        'MONITOR_LEGACY_AUTOPAY_NOTICE', ''
                                    ),
                                    parse_mode='HTML',
                                )
                            await cache.set(autopay_legacy_key, 1, expire=86400 * 7)
                    except Exception as notify_err:
                        logger.debug('Не удалось уведомить о пропуске autopay для legacy подписки', error=notify_err)
                    continue

                if ends_within_days(sub.end_date, min(sub.autopay_days_before or 3, 3), current_time):
                    autopay_subscriptions.append(sub)

            processed_count = 0
            failed_count = 0

            # Захватываем (sub_id, user_id) ДО цикла, пока сессия ещё свежая.
            # В цикле каждую итерацию делаем refetch subscription+user через
            # async-запрос: это единственный безопасный способ избежать
            # MissingGreenlet при sync-lazy-load, который SQLAlchemy 2.0 async
            # session не поддерживает (напр. lock_user_for_pricing c
            # populate_existing=True разгружает Subscription.user backref).
            autopay_pairs = [(s.id, s.user_id, s.end_date) for s in autopay_subscriptions]

            for sub_id_local, sub_user_id_local, expected_end_date in autopay_pairs:
                try:
                    target = await lock_autopay_target(
                        db, sub_user_id_local, sub_id_local, expected_end_date=expected_end_date
                    )
                    if target is None:
                        continue
                    user, subscription = target

                    from app.database.crud.subscription import is_recently_updated_by_webhook

                    if is_recently_updated_by_webhook(subscription):
                        logger.debug(
                            'Пропуск автоплатежа подписки : обновлена вебхуком недавно',
                            subscription_id=subscription.id,
                        )
                        continue

                    user_identifier = user.telegram_id or f'email:{user.id}'

                    # Период продления выбирается с такой иерархией:
                    #   1. subscription.autopay_period_days — выбор пользователя/админа
                    #   2. settings.DEFAULT_AUTOPAY_PERIOD_DAYS — глобальный дефолт из .env
                    #   3. tariff.get_shortest_period() — самый дешёвый период тарифа (legacy)
                    #   4. 30 — финальный fallback, если тарифа нет
                    # resolve_autopay_period_candidate работает fail-closed: пропускает только
                    # значения из tariff.get_available_periods() или (для классических подписок
                    # без тарифа) settings.get_available_renewal_periods().
                    tariff = getattr(subscription, 'tariff', None)

                    autopay_period = (
                        resolve_autopay_period_candidate(getattr(subscription, 'autopay_period_days', None), tariff)
                        or resolve_autopay_period_candidate(getattr(settings, 'DEFAULT_AUTOPAY_PERIOD_DAYS', 0), tariff)
                        or (tariff.get_shortest_period() if tariff else None)
                        or 30
                    )

                    try:
                        from app.services.pricing_engine import pricing_engine

                        pricing = await pricing_engine.calculate_renewal_price(
                            db,
                            subscription,
                            autopay_period,
                            user=user,
                        )
                        renewal_cost = pricing.final_total
                    except Exception as e:
                        logger.error(
                            'Ошибка расчёта стоимости автопродления, пропускаем',
                            subscription_id=subscription.id,
                            user_id=user.id,
                            error=str(e),
                        )
                        failed_count += 1
                        continue

                    # Ноль сам по себе не повод отказать: бесплатный период —
                    # штатная настройка тарифа, и подписку на нём покупают как
                    # любую другую. Отказ остаётся для случая, ради которого
                    # проверка и появилась, — цена периода не проставлена вовсе.
                    autopay_period_is_priced = bool(tariff and tariff.has_configured_price_for_period(autopay_period))
                    if renewal_cost <= 0 and not autopay_period_is_priced:
                        logger.warning(
                            'Нулевая стоимость автопродления, пропускаем',
                            subscription_id=subscription.id,
                            user_id=user.id,
                            renewal_cost=renewal_cost,
                        )
                        failed_count += 1
                        continue

                    # calculate_renewal_price уже включает promo_group + promo_offer скидки.
                    # Не применяем promo_offer повторно — только consume-им при успешной оплате.
                    charge_amount = renewal_cost
                    promo_discount_percent = get_user_active_promo_discount_percent(user)

                    autopay_key = f'autopay_{user.id}_{subscription.id}'
                    if autopay_key in self._notified_users:
                        continue

                    if user.balance_kopeks >= charge_amount:
                        success = await subtract_user_balance(
                            db,
                            user,
                            charge_amount,
                            'Автопродление подписки',
                            consume_promo_offer=promo_discount_percent > 0,
                            mark_as_paid_subscription=True,
                            commit=False,
                        )

                        if success:
                            from app.database.crud.transaction import create_transaction, emit_transaction_side_effects
                            from app.database.models import PaymentMethod, TransactionType

                            old_end_date = subscription.end_date
                            await extend_subscription(
                                db,
                                subscription,
                                autopay_period,
                                paid_traffic_reset=settings.RESET_TRAFFIC_ON_PAYMENT,
                                commit=False,
                            )
                            description = f'Автопродление подписки на {autopay_period} дней'
                            transaction = await create_transaction(
                                db=db,
                                user_id=user.id,
                                type=TransactionType.SUBSCRIPTION_PAYMENT,
                                amount_kopeks=charge_amount,
                                description=description,
                                payment_method=PaymentMethod.BALANCE,
                                commit=False,
                            )
                            # Debit, expiry and ledger become durable together. No
                            # other worker can charge this due cycle in between.
                            await db.commit()
                            await emit_transaction_side_effects(
                                db,
                                transaction,
                                amount_kopeks=charge_amount,
                                user_id=sub_user_id_local,
                                type=TransactionType.SUBSCRIPTION_PAYMENT,
                                payment_method=PaymentMethod.BALANCE,
                                description=description,
                            )
                            try:
                                from app.services.payment.lava import shift_lava_next_charge_after_manual_extension

                                await shift_lava_next_charge_after_manual_extension(db, sub_id_local, autopay_period)
                            except Exception as lava_error:
                                logger.warning('Could not shift Lava charge after autopay', error=lava_error)

                            await db.refresh(user)
                            await db.refresh(subscription)
                            try:
                                result = await self.subscription_service.update_remnawave_user(
                                    db,
                                    subscription,
                                    reset_traffic=settings.RESET_TRAFFIC_ON_PAYMENT,
                                    reset_reason='автопродление подписки',
                                )
                            except Exception as sync_exc:
                                result = None
                                logger.error(
                                    'Autopay panel sync failed after commit',
                                    subscription_id=sub_id_local,
                                    error=sync_exc,
                                )
                            # Panel service may rollback and expire ORM even when
                            # returning None. Money and ledger were committed above.
                            await db.refresh(user)
                            await db.refresh(subscription)
                            await db.refresh(transaction)
                            if result is None:
                                from app.services.remnawave_retry_queue import remnawave_retry_queue

                                remnawave_retry_queue.enqueue(
                                    subscription_id=sub_id_local,
                                    user_id=sub_user_id_local,
                                    action='update',
                                    reset_traffic=settings.RESET_TRAFFIC_ON_PAYMENT,
                                    reset_reason='автопродление подписки',
                                )

                            # Отправляем уведомление администраторам
                            try:
                                from app.services.subscription_renewal_service import with_admin_notification_service

                                if transaction:
                                    await with_admin_notification_service(
                                        lambda svc: svc.send_subscription_extension_notification(
                                            db,
                                            user,
                                            subscription,
                                            transaction,
                                            autopay_period,
                                            old_end_date,
                                            new_end_date=subscription.end_date,
                                            balance_after=user.balance_kopeks,
                                        )
                                    )
                            except Exception as exc:
                                logger.warning(
                                    'Не удалось отправить админ-уведомление об автопродлении', user_id=user.id, exc=exc
                                )

                            # Send notification via appropriate channel
                            if (
                                user.telegram_id
                                and self.bot
                                and NotificationSettingsService.are_notifications_globally_enabled()
                            ):
                                await self._send_autopay_success_notification(
                                    user, charge_amount, autopay_period, subscription=subscription
                                )
                            elif not user.telegram_id:
                                # Email-only user - use notification delivery service
                                await notification_delivery_service.notify_autopay_success(
                                    user=user,
                                    amount_kopeks=charge_amount,
                                    new_expires_at=subscription.end_date,
                                )

                            processed_count += 1
                            self._notified_users.add(autopay_key)
                            logger.info(
                                '💳 Автопродление подписки прошло успешно',
                                user_identifier=user_identifier,
                                charge_amount=charge_amount,
                                promo_discount_percent=promo_discount_percent,
                            )
                        else:
                            failed_count += 1
                            await self._maybe_notify_autopay_failure(
                                user, charge_amount, subscription, current_time, cause='charge_error'
                            )
                            logger.warning(
                                '💳 Ошибка списания средств для автопродления пользователя',
                                user_identifier=user_identifier,
                            )
                    else:
                        failed_count += 1
                        await self._maybe_notify_autopay_failure(user, charge_amount, subscription, current_time)
                        logger.warning(
                            '💳 Недостаточно средств для автопродления у пользователя',
                            user_identifier=user_identifier,
                        )
                except Exception as sub_error:
                    failed_count += 1
                    # Используем локально захваченные id — subscription-объект
                    # может быть expired после чужого rollback'а.
                    logger.error(
                        'Ошибка автопродления отдельной подписки',
                        subscription_id=sub_id_local,
                        user_id=sub_user_id_local,
                        error=sub_error,
                        exc_info=True,
                    )
                    # Сессия могла остаться с aborted-транзакцией — откатываем,
                    # чтобы следующая итерация начала refetch на чистой сессии.
                    try:
                        await db.rollback()
                    except Exception as rollback_error:
                        logger.warning(
                            'Не удалось сделать rollback сессии после ошибки автопродления',
                            rollback_error=rollback_error,
                        )
                    continue
                finally:
                    # Also release locks on eligibility/price/balance early exits.
                    await db.rollback()

            if processed_count > 0 or failed_count > 0:
                await self._log_monitoring_event(
                    db,
                    'autopayments_processed',
                    f'Автоплатежи: успешно {processed_count}, неудачно {failed_count}',
                    {'processed': processed_count, 'failed': failed_count},
                )

        except Exception as e:
            logger.error('Ошибка обработки автоплатежей', error=e, exc_info=True)

    async def _send_subscription_expired_notification(
        self, user: User, subscription: Subscription, *, tariff_name: str | None = None
    ) -> bool:
        try:
            if not user.telegram_id:
                return await notification_delivery_service.send_notification(
                    user=user,
                    notification_type=NotificationType.SUBSCRIPTION_EXPIRED,
                    context={'tariff_name': tariff_name or ''},
                )
            texts = get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
            tariff_label = ''
            if settings.is_multi_tariff_enabled():
                if tariff_name:
                    tariff_label = f' «{html.escape(tariff_name)}»'
                elif hasattr(subscription, 'tariff') and subscription.tariff:
                    tariff_label = f' «{html.escape(subscription.tariff.name)}»'
            message = texts.t('MONITOR_SUBSCRIPTION_EXPIRED', '').format(tariff_label=tariff_label)

            from aiogram.types import InlineKeyboardMarkup

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [build_subscription_extend_button(texts.t('SUBSCRIPTION_EXTEND', ''), subscription.id)],
                    [
                        build_miniapp_or_callback_button(
                            text=texts.t('BALANCE_TOPUP', ''), callback_data='balance_topup'
                        )
                    ],
                ]
            )

            await self._send_message_with_logo(
                chat_id=user.telegram_id,
                text=message,
                parse_mode='HTML',
                reply_markup=keyboard,
            )
            return True

        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if await self._handle_unreachable_user(user, exc, 'уведомление об истечении подписки'):
                return True
            logger.error(
                'Ошибка Telegram API при отправке уведомления об истечении подписки пользователю',
                telegram_id=user.telegram_id,
                exc=exc,
            )
            return False
        except Exception as e:
            logger.error(
                'Ошибка отправки уведомления об истечении подписки пользователю', telegram_id=user.telegram_id, e=e
            )
            return False

    async def _send_subscription_expiring_notification(
        self, user: User, subscription: Subscription, days: int, *, has_saved_card: bool = False
    ) -> bool:
        try:
            from app.utils.formatters import format_days_declension

            texts = get_texts(user.language)
            days_text = format_days_declension(days, user.language)

            if subscription.autopay_enabled and has_saved_card:
                autopay_status = texts.t(
                    'AUTOPAY_STATUS_CARD_ACTIVE',
                    '✅ Включен — будет автоматическое списание с карты',
                )
                action_text = texts.t(
                    'AUTOPAY_ACTION_CHECK_BALANCE',
                    '💰 Убедитесь, что на балансе достаточно средств: {balance}',
                ).format(balance=texts.format_price(user.balance_kopeks))
            elif subscription.autopay_enabled:
                autopay_status = texts.t(
                    'AUTOPAY_STATUS_NO_CARD',
                    '✅ Включен — подписка продлится автоматически',
                )
                action_text = texts.t(
                    'AUTOPAY_ACTION_CHECK_BALANCE',
                    '💰 Убедитесь, что на балансе достаточно средств: {balance}',
                ).format(balance=texts.format_price(user.balance_kopeks))
            else:
                autopay_status = texts.t(
                    'AUTOPAY_STATUS_OFF',
                    '❌ Отключен — не забудьте продлить вручную!',
                )
                if settings.ENABLE_AUTOPAY:
                    action_text = texts.t(
                        'AUTOPAY_ACTION_ENABLE',
                        '💡 Включите автоплатеж или продлите подписку вручную',
                    )
                else:
                    action_text = texts.t(
                        'AUTOPAY_ACTION_RENEW',
                        '💡 Продлите подписку вручную',
                    )

            end_date = format_local_datetime(subscription.end_date, '%d.%m.%Y %H:%M')
            # Add tariff name for multi-subscription clarity
            tariff_label = ''
            if settings.is_multi_tariff_enabled() and hasattr(subscription, 'tariff') and subscription.tariff:
                tariff_label = f' «{subscription.tariff.name}»'
            message = texts.t(
                'SUBSCRIPTION_EXPIRING_PAID',
                '\n⚠️ <b>Подписка{tariff_label} истекает через {days_text}!</b>\n\n'
                'Ваша платная подписка истекает {end_date}.\n\n'
                '💳 <b>Автоплатеж:</b> {autopay_status}\n\n'
                '{action_text}\n',
            ).format(
                # Кастомные/старые локали используют {days} вместо {days_text} —
                # передаём оба, иначе .format() падает с KeyError('days') (#2737).
                days=days,
                days_text=days_text,
                end_date=end_date,
                autopay_status=autopay_status,
                action_text=action_text,
                tariff_label=tariff_label,
            )

            from aiogram.types import InlineKeyboardMarkup

            sub_btn_text = texts.t(
                'BTN_MY_SUBSCRIPTIONS' if settings.is_multi_tariff_enabled() else 'BTN_MY_SUBSCRIPTION',
                '📱 Мои подписки' if settings.is_multi_tariff_enabled() else '📱 Моя подписка',
            )
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        build_subscription_extend_button(
                            texts.t('BTN_RENEW_SUBSCRIPTION', '⏰ Продлить подписку'),
                            subscription.id,
                        )
                    ],
                    [
                        build_miniapp_or_callback_button(
                            text=texts.t('BTN_TOPUP_BALANCE', '💳 Пополнить баланс'),
                            callback_data='balance_topup',
                        )
                    ],
                    [build_miniapp_or_callback_button(text=sub_btn_text, callback_data='menu_subscription')],
                ]
            )

            await self._send_message_with_logo(
                chat_id=user.telegram_id,
                text=message,
                parse_mode='HTML',
                reply_markup=keyboard,
            )
            return True

        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if await self._handle_unreachable_user(user, exc, 'уведомление об истекающей подписке'):
                return True
            logger.error(
                'Ошибка Telegram API при отправке уведомления об истечении подписки пользователю',
                telegram_id=user.telegram_id,
                exc=exc,
            )
            return False
        except TelegramNetworkError as e:
            logger.warning(
                'Таймаут отправки уведомления об истечении подписки пользователю', telegram_id=user.telegram_id, e=e
            )
            return False
        except Exception as e:
            logger.error(
                'Ошибка отправки уведомления об истечении подписки пользователю', telegram_id=user.telegram_id, e=e
            )
            return False

    async def _send_trial_ending_notification(self, user: User, subscription: Subscription) -> bool:
        try:
            if not user.telegram_id:
                return await notification_delivery_service.send_notification(
                    user=user,
                    notification_type=NotificationType.WINBACK_TRIAL_ENDING,
                    context={},
                )
            texts = get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)

            tariff_label = ''
            if settings.is_multi_tariff_enabled() and hasattr(subscription, 'tariff') and subscription.tariff:
                tariff_label = f' «{html.escape(subscription.tariff.name)}»'
            message = texts.t('MONITOR_TRIAL_ENDING', '').format(
                tariff_label=tariff_label, hours=settings.get_trial_warning_hours()
            )

            from aiogram.types import InlineKeyboardMarkup

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        build_miniapp_or_callback_button(
                            text=texts.t('MENU_BUY_SUBSCRIPTION', ''), callback_data='menu_buy'
                        )
                    ],
                    [
                        build_miniapp_or_callback_button(
                            text=texts.t('BALANCE_TOPUP', ''), callback_data='balance_topup'
                        )
                    ],
                ]
            )

            await self._send_message_with_logo(
                chat_id=user.telegram_id,
                text=message,
                parse_mode='HTML',
                reply_markup=keyboard,
                user=user,
            )
            return True

        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if await self._handle_unreachable_user(user, exc, 'уведомление о завершении тестовой подписки'):
                return True
            logger.error(
                'Ошибка Telegram API при отправке уведомления о завершении тестовой подписки пользователю',
                telegram_id=user.telegram_id,
                exc=exc,
            )
            return False
        except TelegramNetworkError as e:
            logger.warning(
                'Таймаут отправки уведомления об окончании тестовой подписки пользователю',
                telegram_id=user.telegram_id,
                e=e,
            )
            return False
        except Exception as e:
            logger.error(
                'Ошибка отправки уведомления об окончании тестовой подписки пользователю',
                telegram_id=user.telegram_id,
                e=e,
            )
            return False

    async def _send_trial_channel_unsubscribed_notification(self, user: User) -> bool:
        try:
            texts = get_texts(user.language)
            template = texts.get(
                'TRIAL_CHANNEL_UNSUBSCRIBED',
                (
                    '🚫 <b>Доступ приостановлен</b>\n\n'
                    'Мы не нашли вашу подписку на наш канал, поэтому тестовая подписка отключена.\n\n'
                    'Подпишитесь на канал и нажмите «{check_button}», чтобы вернуть доступ.'
                ),
            )

            check_button = texts.t('CHANNEL_CHECK_BUTTON', '✅ Я подписался')
            message = template.format(check_button=check_button)

            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

            from app.services.channel_subscription_service import channel_subscription_service

            unsubscribed = await channel_subscription_service.get_unsubscribed_channels(user.telegram_id)

            buttons = []
            for ch in unsubscribed:
                link = ch.get('channel_link')
                if link:
                    title = ch.get('title') or texts.t('CHANNEL_SUBSCRIBE_BUTTON', '🔗 Подписаться')
                    buttons.append([InlineKeyboardButton(text=f'🔗 {title}', url=link)])
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=check_button,
                        callback_data='sub_channel_check',
                    )
                ]
            )

            keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)

            await self._send_message_with_logo(
                chat_id=user.telegram_id,
                text=message,
                parse_mode='HTML',
                reply_markup=keyboard,
                user=user,
            )
            return True

        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if await self._handle_unreachable_user(user, exc, 'уведомление об отписке от канала'):
                return True
            logger.error(
                'Ошибка Telegram API при отправке уведомления об отписке от канала пользователю',
                telegram_id=user.telegram_id,
                exc=exc,
            )
            return False
        except TelegramNetworkError as error:
            logger.warning(
                'Таймаут отправки уведомления об отписке от канала пользователю',
                telegram_id=user.telegram_id,
                error=error,
            )
            return False
        except Exception as error:
            logger.error(
                'Ошибка отправки уведомления об отписке от канала пользователю',
                telegram_id=user.telegram_id,
                error=error,
            )
            return False

    async def _send_expired_day1_notification(self, db: AsyncSession, user: User, subscription: Subscription) -> bool:
        try:
            if not user.telegram_id:
                return await notification_delivery_service.send_notification(
                    user=user,
                    notification_type=NotificationType.WINBACK_EXPIRED_1D,
                    context={'end_date': format_local_datetime(subscription.end_date, '%d.%m.%Y %H:%M')},
                )
            texts = get_texts(user.language)
            tariff = getattr(subscription, 'tariff', None)
            tariff_label = ''
            if settings.is_multi_tariff_enabled() and tariff:
                tariff_label = f' «{tariff.name}»'

            renewal_period = (tariff.get_shortest_period() if tariff else None) or 30
            try:
                from app.services.pricing_engine import pricing_engine

                pricing = await pricing_engine.calculate_renewal_price(db, subscription, renewal_period, user=user)
                renewal_price_kopeks = pricing.final_total
            except Exception as price_error:
                logger.warning(
                    'Не удалось рассчитать цену продления для уведомления expired_1d, используем PRICE_30_DAYS',
                    subscription_id=subscription.id,
                    user_id=user.id,
                    error=str(price_error),
                )
                renewal_price_kopeks = settings.PRICE_30_DAYS

            template = texts.get(
                'SUBSCRIPTION_EXPIRED_1D',
                (
                    '⛔ <b>Подписка{tariff_label} закончилась</b>\n\n'
                    'Доступ был отключён {end_date}. Продлите подписку, чтобы вернуться в сервис.'
                ),
            )
            message = template.format(
                end_date=format_local_datetime(subscription.end_date, '%d.%m.%Y %H:%M'),
                price=settings.format_price(renewal_price_kopeks),
                tariff_label=tariff_label,
            )

            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        build_subscription_extend_button(
                            texts.t('SUBSCRIPTION_EXTEND', '💎 Продлить подписку'),
                            subscription.id,
                        )
                    ],
                    [
                        build_miniapp_or_callback_button(
                            text=texts.t('BALANCE_TOPUP', '💳 Пополнить баланс'),
                            callback_data='balance_topup',
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=texts.t('SUPPORT_BUTTON', '🆘 Поддержка'), callback_data='menu_support'
                        )
                    ],
                ]
            )

            await self._send_message_with_logo(
                chat_id=user.telegram_id,
                text=message,
                parse_mode='HTML',
                reply_markup=keyboard,
            )
            return True

        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if await self._handle_unreachable_user(user, exc, 'напоминание об истекшей подписке'):
                return True
            logger.error(
                'Ошибка Telegram API при отправке напоминания об истекшей подписке пользователю',
                telegram_id=user.telegram_id,
                exc=exc,
            )
            return False
        except TelegramNetworkError as e:
            logger.warning(
                'Таймаут отправки напоминания об истекшей подписке пользователю', telegram_id=user.telegram_id, e=e
            )
            return False
        except Exception as e:
            logger.error(
                'Ошибка отправки напоминания об истекшей подписке пользователю', telegram_id=user.telegram_id, e=e
            )
            return False

    async def _send_expired_discount_notification(
        self,
        user: User,
        subscription: Subscription,
        percent: int,
        expires_at: datetime,
        offer_id: int,
        wave: str,
        trigger_days: int = None,
    ) -> bool:
        try:
            if not user.telegram_id:
                return await notification_delivery_service.send_notification(
                    user=user,
                    notification_type=NotificationType.WINBACK_DISCOUNT,
                    context={
                        'percent': percent,
                        'expires_at': format_local_datetime(expires_at, '%d.%m.%Y %H:%M'),
                        'trigger_days': trigger_days or '',
                    },
                )
            texts = get_texts(user.language)

            tariff_label = ''
            if settings.is_multi_tariff_enabled() and hasattr(subscription, 'tariff') and subscription.tariff:
                tariff_label = f' «{subscription.tariff.name}»'

            if wave == 'second':
                template = texts.get(
                    'SUBSCRIPTION_EXPIRED_SECOND_WAVE',
                    (
                        '🔥 <b>Скидка {percent}% на продление{tariff_label}</b>\n\n'
                        'Активируйте предложение, чтобы получить дополнительную скидку. '
                        'Она суммируется с вашей промогруппой и действует до {expires_at}.'
                    ),
                )
            else:
                template = texts.get(
                    'SUBSCRIPTION_EXPIRED_THIRD_WAVE',
                    (
                        '🎁 <b>Индивидуальная скидка {percent}%{tariff_label}</b>\n\n'
                        'Прошло {trigger_days} дней без подписки — возвращайтесь и активируйте дополнительную скидку. '
                        'Она суммируется с промогруппой и действует до {expires_at}.'
                    ),
                )

            message = template.format(
                percent=percent,
                expires_at=format_local_datetime(expires_at, '%d.%m.%Y %H:%M'),
                trigger_days=trigger_days or '',
                tariff_label=tariff_label,
            )

            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        build_miniapp_or_callback_button(
                            text=texts.t('ADMIN_MONITORING_UI_BUILD_NOTIFICATION_PREVIEW_MESSAGE_019', ''),
                            callback_data=f'claim_discount_{offer_id}',
                        )
                    ],
                    [
                        build_subscription_extend_button(
                            texts.t('SUBSCRIPTION_EXTEND', '💎 Продлить подписку'),
                            subscription.id,
                        )
                    ],
                    [
                        build_miniapp_or_callback_button(
                            text=texts.t('BALANCE_TOPUP', '💳 Пополнить баланс'),
                            callback_data='balance_topup',
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=texts.t('SUPPORT_BUTTON', '🆘 Поддержка'), callback_data='menu_support'
                        )
                    ],
                ]
            )

            await self._send_message_with_logo(
                chat_id=user.telegram_id,
                text=message,
                parse_mode='HTML',
                reply_markup=keyboard,
            )
            return True

        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if await self._handle_unreachable_user(user, exc, 'скидочное уведомление'):
                return True
            logger.error(
                'Ошибка Telegram API при отправке скидочного уведомления пользователю',
                telegram_id=user.telegram_id,
                exc=exc,
            )
            return False
        except TelegramNetworkError as e:
            logger.warning('Таймаут отправки скидочного уведомления пользователю', telegram_id=user.telegram_id, e=e)
            return False
        except Exception as e:
            logger.error('Ошибка отправки скидочного уведомления пользователю', telegram_id=user.telegram_id, e=e)
            return False

    async def _send_autopay_success_notification(
        self, user: User, amount: int, days: int, *, subscription: Subscription | None = None
    ):
        try:
            texts = get_texts(user.language)
            tariff_label = ''
            if (
                settings.is_multi_tariff_enabled()
                and subscription
                and hasattr(subscription, 'tariff')
                and subscription.tariff
            ):
                tariff_label = f' «{html.escape(subscription.tariff.name)}»'
            message = texts.AUTOPAY_SUCCESS.format(days=days, amount=settings.format_price(amount))
            if tariff_label:
                message += texts.t('MONITOR_TARIFF_LINE', '').format(tariff_label=tariff_label)
            await self._send_message_with_logo(
                chat_id=user.telegram_id,
                text=message,
                parse_mode='HTML',
            )
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if not await self._handle_unreachable_user(user, exc, 'уведомление об успешном автоплатеже'):
                logger.error(
                    'Ошибка Telegram API при отправке уведомления об автоплатеже пользователю',
                    telegram_id=user.telegram_id,
                    exc=exc,
                )
        except TelegramNetworkError as e:
            logger.warning(
                'Таймаут отправки уведомления об автоплатеже пользователю', telegram_id=user.telegram_id, e=e
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления об автоплатеже пользователю', telegram_id=user.telegram_id, e=e)

    async def _send_autopay_failed_notification(
        self,
        user: User,
        balance: int,
        required: int,
        *,
        subscription: Subscription | None = None,
        is_final: bool = False,
    ):
        try:
            texts = get_texts(user.language)
            if is_final:
                template = texts.t(
                    'AUTOPAY_FAILED_FINAL',
                    '\n⏰ <b>Последнее напоминание</b>\n\n'
                    'Подписка скоро отключится — автоплатёж не прошёл из-за нехватки средств.\n'
                    'Баланс: {balance}\nТребуется: {required}\n\n'
                    'Пополните баланс сейчас, чтобы не потерять доступ.\n',
                )
            else:
                template = texts.AUTOPAY_FAILED
            message = template.format(balance=settings.format_price(balance), required=settings.format_price(required))
            if (
                settings.is_multi_tariff_enabled()
                and subscription
                and hasattr(subscription, 'tariff')
                and subscription.tariff
            ):
                message += texts.t('MONITOR_TARIFF_LINE', '').format(
                    tariff_label=f' «{html.escape(subscription.tariff.name)}»'
                )

            from aiogram.types import InlineKeyboardMarkup

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        build_miniapp_or_callback_button(
                            text=texts.t('BALANCE_TOPUP', ''), callback_data='balance_topup'
                        )
                    ],
                    [
                        build_miniapp_or_callback_button(
                            text=texts.t('MY_SUBSCRIPTION_BUTTON', ''), callback_data='menu_subscription'
                        )
                    ],
                ]
            )

            await self._send_message_with_logo(
                chat_id=user.telegram_id,
                text=message,
                parse_mode='HTML',
                reply_markup=keyboard,
            )

        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if not await self._handle_unreachable_user(user, exc, 'уведомление о неудачном автоплатеже'):
                logger.error(
                    'Ошибка Telegram API при отправке уведомления о неудачном автоплатеже пользователю',
                    telegram_id=user.telegram_id,
                    exc=exc,
                )
        except TelegramNetworkError as e:
            logger.warning(
                'Таймаут отправки уведомления о неудачном автоплатеже пользователю', telegram_id=user.telegram_id, e=e
            )
        except Exception as e:
            logger.error(
                'Ошибка отправки уведомления о неудачном автоплатеже пользователю', telegram_id=user.telegram_id, e=e
            )

    async def _retry_stuck_guest_purchases(self, db: AsyncSession):
        from app.services.guest_purchase_service import (
            recover_stuck_pending_purchases,
            retry_stuck_paid_purchases,
            retry_stuck_pending_activation,
        )

        # Phase 1: Recover PENDING purchases where provider payment already succeeded
        try:
            recovered = await recover_stuck_pending_purchases(db, stale_minutes=10, limit=10)
            if recovered:
                logger.info('Recovered stuck PENDING purchases', recovered=recovered)
        except Exception:
            logger.error('Error recovering stuck PENDING guest purchases', exc_info=True)

        # Phase 2: Retry fulfillment for purchases in PAID status
        try:
            retried = await retry_stuck_paid_purchases(db, stale_minutes=5, limit=10)
            if retried:
                logger.info('Retried stuck guest purchases', retried=retried)
        except Exception:
            logger.error('Error retrying stuck PAID guest purchases', exc_info=True)

        # Phase 3: Retry activation for purchases in PENDING_ACTIVATION status
        try:
            retried_pa = await retry_stuck_pending_activation(db, stale_minutes=10, limit=10)
            if retried_pa:
                logger.info('Retried stuck pending_activation purchases', retried=retried_pa)
        except Exception:
            logger.error('Error retrying stuck PENDING_ACTIVATION guest purchases', exc_info=True)

    async def _check_traffic_warnings(self, db: AsyncSession):
        """Check subscriptions approaching traffic limit and notify users."""
        if not self.bot or not NotificationSettingsService.are_notifications_globally_enabled():
            return

        try:
            from sqlalchemy import select
            from sqlalchemy.orm import selectinload

            from app.database.models import Subscription
            from app.utils.notification_prefs import get_traffic_warning_percent, is_traffic_warning_enabled

            # Get active subscriptions with traffic limits (not unlimited)
            result = await db.execute(
                select(Subscription)
                .options(selectinload(Subscription.user))
                .where(
                    Subscription.status.in_(['active', 'trial']),
                    Subscription.traffic_limit_gb > 0,
                )
            )
            subscriptions = result.scalars().all()

            sent_count = 0
            for subscription in subscriptions:
                user = subscription.user
                if not user or not user.telegram_id:
                    continue

                if not is_traffic_warning_enabled(user):
                    continue

                traffic_limit = subscription.traffic_limit_gb or 0
                traffic_used = subscription.traffic_used_gb or 0.0

                if traffic_limit <= 0:
                    continue

                current_percent = (traffic_used / traffic_limit) * 100
                user_threshold = get_traffic_warning_percent(user)

                if current_percent < user_threshold:
                    continue

                # Rate-limit: 1 notification per subscription per 24 hours
                cache_key_str = f'traffic_warn:{subscription.id}'
                try:
                    already_sent = await cache.get(cache_key_str)
                    if already_sent:
                        continue
                except Exception:
                    pass

                try:
                    language = getattr(user, 'language', 'ru') or 'ru'
                    texts = get_texts(language)
                    message = texts.get(
                        'TRAFFIC_WARNING_ALERT',
                        '⚠️ <b>Предупреждение о трафике</b>\n\n'
                        'Использовано: {used:.1f} / {limit} ГБ ({percent:.0f}%)\n\n'
                        'Ваш лимит трафика почти исчерпан.',
                    )
                    message = message.format(
                        used=traffic_used,
                        limit=traffic_limit,
                        percent=current_percent,
                    )
                    await self.bot.send_message(
                        user.telegram_id,
                        message,
                        parse_mode='HTML',
                    )
                    try:
                        await cache.set(cache_key_str, '1', expire=86400)
                    except Exception:
                        pass
                    sent_count += 1
                except Exception as send_error:
                    logger.debug(
                        'Failed to send traffic warning',
                        user_id=user.id,
                        subscription_id=subscription.id,
                        error=send_error,
                    )

            if sent_count > 0:
                logger.info('Traffic warnings sent', sent_count=sent_count)

        except Exception as error:
            logger.error('Error checking traffic warnings', error=error)

    async def _check_low_balance_alerts(self, db: AsyncSession):
        """Check users with autopay enabled who have low balance and notify them.

        Guards:
        - Disabled by default; users opt-in via cabinet notification settings
        - Only alerts when subscription expires within LOW_BALANCE_ALERT_EXPIRY_DAYS (default 3)
        - Quiet hours: skips sending between 22:00 and 09:00 server time
        - Rate-limited: max 1 alert per 24 hours per user
        """
        if not self.bot or not NotificationSettingsService.are_notifications_globally_enabled():
            return

        try:
            from datetime import UTC, datetime, timedelta

            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
            from sqlalchemy import select

            from app.database.models import Subscription, User
            from app.utils.notification_prefs import get_balance_low_threshold, is_balance_low_enabled

            # Quiet hours: don't disturb users at night (22:00-09:00 UTC)
            current_hour = datetime.now(UTC).hour
            if current_hour >= 22 or current_hour < 9:
                return

            # Only alert for subscriptions expiring soon (default 3 days)
            expiry_days = getattr(settings, 'LOW_BALANCE_ALERT_EXPIRY_DAYS', 3)
            expiry_threshold = datetime.now(UTC) + timedelta(days=expiry_days)

            result = await db.execute(
                select(User)
                .join(Subscription, Subscription.user_id == User.id)
                .where(
                    Subscription.status.in_(['active', 'trial']),
                    Subscription.autopay_enabled.is_(True),
                    Subscription.end_date.isnot(None),
                    Subscription.end_date <= expiry_threshold,
                    User.telegram_id.isnot(None),
                )
                .distinct()
            )
            users = result.scalars().all()

            sent_count = 0
            for user in users:
                if not is_balance_low_enabled(user):
                    continue

                threshold = get_balance_low_threshold(user)
                balance = int(getattr(user, 'balance_kopeks', 0) or 0)

                if balance >= threshold:
                    continue

                # Rate-limit via Redis: max 1 notification per 24 hours per user
                cache_key_str = f'low_balance_alert:{user.id}'
                try:
                    already_sent = await cache.get(cache_key_str)
                    if already_sent:
                        continue
                except Exception:
                    pass

                try:
                    language = getattr(user, 'language', 'ru') or 'ru'
                    texts = get_texts(language)
                    threshold_rub = threshold / 100
                    balance_rub = balance / 100
                    message = texts.get(
                        'LOW_BALANCE_ALERT',
                        '⚠️ <b>Низкий баланс</b>\n\n'
                        'Ваш баланс: {balance} ₽\n'
                        'Порог уведомления: {threshold} ₽\n\n'
                        'Пополните баланс, чтобы автопродление подписки прошло успешно.',
                    )
                    message = message.format(
                        balance=f'{balance_rub:.0f}',
                        threshold=f'{threshold_rub:.0f}',
                    )

                    # Build inline keyboard with cabinet top-up button
                    keyboard = None
                    miniapp_url = settings.get_main_menu_miniapp_url()
                    if miniapp_url:
                        topup_label = texts.get('LOW_BALANCE_TOPUP_BUTTON', '💳 Пополнить баланс')
                        keyboard = InlineKeyboardMarkup(
                            inline_keyboard=[
                                [
                                    InlineKeyboardButton(
                                        text=topup_label,
                                        web_app=WebAppInfo(url=miniapp_url),
                                    )
                                ]
                            ]
                        )

                    await self.bot.send_message(
                        user.telegram_id,
                        message,
                        parse_mode='HTML',
                        reply_markup=keyboard,
                    )
                    # Mark as sent for 24 hours
                    try:
                        await cache.set(cache_key_str, '1', expire=86400)
                    except Exception:
                        pass
                    sent_count += 1
                except Exception as send_error:
                    logger.debug('Failed to send low balance alert', user_id=user.id, error=send_error)

            if sent_count > 0:
                logger.info('Low balance alerts sent', sent_count=sent_count)

        except Exception as error:
            logger.error('Error checking low balance alerts', error=error)

    async def _cleanup_expired_refresh_tokens(self, db: AsyncSession):
        """Delete expired and revoked refresh tokens to prevent table bloat."""
        try:
            from sqlalchemy import delete

            from app.database.models import CabinetRefreshToken

            now = datetime.now(UTC)
            # Delete tokens that are either expired or revoked more than 24h ago
            stmt = delete(CabinetRefreshToken).where(
                (CabinetRefreshToken.expires_at < now) | (CabinetRefreshToken.revoked_at < now - timedelta(hours=24))
            )
            result = await db.execute(stmt)
            deleted = result.rowcount
            if deleted > 0:
                await db.commit()
                logger.info('Cleaned up expired/revoked refresh tokens', deleted_count=deleted)
        except Exception as error:
            logger.error('Error cleaning up refresh tokens', error=error)
            try:
                await db.rollback()
            except Exception:
                pass

    async def _cleanup_button_click_logs(self, db: AsyncSession):
        """Чистит старые записи лога действий юзеров (USER_ACTION_LOG_RETENTION_DAYS)."""
        try:
            retention_days = settings.USER_ACTION_LOG_RETENTION_DAYS
            if retention_days <= 0:
                return

            now = datetime.now(UTC)
            if now.hour != 4:
                return

            from sqlalchemy import delete

            from app.database.models import ButtonClickLog

            stmt = delete(ButtonClickLog).where(ButtonClickLog.clicked_at < now - timedelta(days=retention_days))
            result = await db.execute(stmt)
            deleted = result.rowcount
            if deleted > 0:
                await db.commit()
                logger.info('Очищены старые записи лога действий', deleted_count=deleted)
        except Exception as error:
            logger.error('Ошибка очистки лога действий', error=error)
            try:
                await db.rollback()
            except Exception:
                pass

    async def _cleanup_inactive_users(self, db: AsyncSession):
        try:
            now = datetime.now(UTC)
            if now.hour != 3:
                return

            inactive_users = await get_inactive_users(db, settings.INACTIVE_USER_DELETE_MONTHS)
            deleted_count = 0

            for user in inactive_users:
                # Check if user has ANY active subscription (multi-tariff aware)
                has_active = any(sub.is_active for sub in (getattr(user, 'subscriptions', None) or []))
                if not has_active:
                    success = await delete_user(db, user)
                    if success:
                        deleted_count += 1

            if deleted_count > 0:
                await self._log_monitoring_event(
                    db,
                    'inactive_users_cleanup',
                    f'Удалено {deleted_count} неактивных пользователей',
                    {'deleted_count': deleted_count},
                )
                logger.info('🗑️ Удалено неактивных пользователей', deleted_count=deleted_count)

        except Exception as e:
            logger.error('Ошибка очистки неактивных пользователей', error=e)

    async def _sync_with_remnawave(self, db: AsyncSession):
        try:
            now = datetime.now(UTC)
            if now.minute != 0:
                return

            if not self.subscription_service.is_configured:
                logger.warning('RemnaWave API не настроен. Пропускаем синхронизацию')
                return

            async with self.subscription_service.get_api_client() as api:
                system_stats = await api.get_system_stats()

                await self._log_monitoring_event(
                    db, 'remnawave_sync', 'Синхронизация с RemnaWave завершена', {'stats': system_stats}
                )

        except Exception as e:
            logger.error('Ошибка синхронизации с RemnaWave', error=e)
            await self._log_monitoring_event(
                db,
                'remnawave_sync_error',
                f'Ошибка синхронизации с RemnaWave: {e!s}',
                {'error': str(e)},
                is_success=False,
            )

    async def _reconcile_payhot_subscriptions(self, db):
        # Disabled enrollment must not stop cancellation or already accepted delivery.
        from app.services.payhot_recurrent_service import reconcile_payhot_agreements

        try:
            await reconcile_payhot_agreements(db, bot=self.bot)
        except Exception:
            await db.rollback()
            logger.warning('HOT Pay recurring reconciliation unavailable')

    async def _reconcile_platega_subscriptions(self, db: AsyncSession):
        """Safety net for Platega SBP-подписок: сверяет локальный статус с
        Platega, если коллбек потерялся или запись зависла в PENDING; добивает
        недошедшие отмены и доначисляет пропущенные списания.
        Best-effort — ошибки (общие и по отдельной записи) никогда не
        прерывают цикл мониторинга.

        НЕ гейтится PLATEGA_RECURRENT_ENABLED намеренно: выключение фичи не
        останавливает существующие привязки — Platega продолжает списывать и
        слать коллбеки, а cancel-операции разгейчены на всех поверхностях.
        Гейт здесь заморозил бы ретраи недошедших отмен (cancelled-свип) и
        доначисление пропущенных списаний ровно тогда, когда они нужнее всего.
        Без живых записей проход стоит один дешёвый SELECT; неконфигурированный
        Platega отсекается ниже по is_configured.
        """
        try:
            import time

            from app.database.crud import platega_subscription as sub_crud
            from app.services.platega_recurrent import platega_reconcile_decision
            from app.services.platega_service import PlategaService

            service = PlategaService()
            if not service.is_configured:
                return
            # Фоновая сверка не утраивает таймауты: неудавшийся вызов повторит следующий тик.
            service._max_retries = 1

            checked_at: dict[int, float] = getattr(self, '_platega_sub_checked_at', None)
            if checked_at is None:
                checked_at = {}
                self._platega_sub_checked_at = checked_at
            cancelled_checked_at: dict[int, float] = getattr(self, '_platega_cancelled_checked_at', None)
            if cancelled_checked_at is None:
                cancelled_checked_at = {}
                self._platega_cancelled_checked_at = cancelled_checked_at

            min_interval_by_status = {'PENDING': 0.0, 'PAST_DUE': 900.0, 'ACTIVE': 1800.0}
            cancelled_recheck_sec = 21600.0
            max_active_http_per_tick = 15
            max_cancelled_http_per_tick = 10
            inter_request_delay_sec = 0.25
            http_calls = 0
            consecutive_timeouts = 0

            records = await sub_crud.list_platega_subscriptions_by_statuses(db, ['PENDING', 'ACTIVE', 'PAST_DUE'])
            live_active_ids = {rec.id for rec in records}
            for stale_id in list(checked_at):
                if stale_id not in live_active_ids:
                    checked_at.pop(stale_id, None)
            now_mono = time.monotonic()
            now_utc = datetime.now(UTC)

            def _reconcile_priority(rec) -> tuple[int, float]:
                # Под лимитом вызовов на тик первыми идут записи, где потерянный
                # коллбек бьёт по доступу: PENDING и наступивший next_charge_at
                # (при потерянном CONFIRMED поле остаётся старым).
                next_charge = rec.next_charge_at
                if next_charge is not None and next_charge.tzinfo is None:
                    next_charge = next_charge.replace(tzinfo=UTC)
                urgent = rec.status == 'PENDING' or (next_charge is not None and next_charge <= now_utc)
                return (0 if urgent else 1, checked_at.get(rec.id, 0.0))

            due_ids: list[int] = []
            for rec in sorted(records, key=_reconcile_priority):
                if not rec.platega_subscription_id:
                    due_ids.append(rec.id)
                    continue
                min_gap = min_interval_by_status.get(rec.status or '', 900.0)
                if now_mono - checked_at.get(rec.id, -1e9) >= min_gap:
                    due_ids.append(rec.id)

            active_http_done = 0
            for record_id in due_ids:
                if consecutive_timeouts >= 2:
                    logger.warning(
                        'Прерван обход Platega-подписок до следующего цикла из-за таймаутов API',
                        consecutive_timeouts=consecutive_timeouts,
                    )
                    break
                try:
                    record = await sub_crud.get_platega_subscription_by_id(db, record_id)
                    if record is None:
                        continue
                    platega_sub_id = record.platega_subscription_id
                    http_status: int | None = None
                    if platega_sub_id:
                        if active_http_done >= max_active_http_per_tick:
                            continue
                        if http_calls > 0:
                            await asyncio.sleep(inter_request_delay_sec)
                        http_calls += 1
                        active_http_done += 1
                        remote, http_status = await service.get_subscription_status(platega_sub_id)
                        if http_status is None:
                            consecutive_timeouts += 1
                        else:
                            consecutive_timeouts = 0
                        # 404 = провайдер достоверно не знает подписку; None-статус =
                        # транспортный сбой — зависший PENDING хоронить рано.
                        remote_missing = http_status == 404
                    else:
                        remote, remote_missing = None, True
                    remote_status = (
                        str(remote.get('status')).strip().lower()
                        if remote and remote.get('status') is not None
                        else None
                    )
                    age_minutes = (
                        (datetime.now(UTC) - record.created_at).total_seconds() / 60
                        if record.created_at is not None
                        else 0.0
                    )

                    # Перечитываем строку под блокировкой после сетевого GET:
                    # пока ждали ответ провайдера, пользователь мог отменить привязку.
                    record = await sub_crud.get_platega_subscription_by_id_for_update(db, record_id)
                    if record is None:
                        await db.rollback()
                        continue
                    # Снимаем скаляр до commit/replay: синк панели внутри replay при ошибке
                    # делает db.rollback(), экспайря атрибуты record (MissingGreenlet).
                    platega_sub_id = record.platega_subscription_id
                    new_status = platega_reconcile_decision(
                        record.status, remote_status, age_minutes, remote_missing=remote_missing
                    )
                    if new_status and new_status != record.status:
                        previous_status = record.status
                        await sub_crud.update_platega_subscription(db, record, status=new_status)
                        logger.info(
                            'Platega-подписка реконсилирована',
                            local_id=record_id,
                            platega_subscription_id=platega_sub_id,
                            old_status=previous_status,
                            new_status=new_status,
                            remote_status=remote_status,
                        )
                    else:
                        await db.commit()

                    # Потерянный CONFIRMED при живом remote: статус чинится выше,
                    # а деньги — здесь. Порядок важен: сначала статус-решение
                    # (remote cancelled → локально CANCELLED), потом replay —
                    # тогда доначисление по отменённой записи пройдёт через
                    # was_cancelled-ветку коллбека (продлить, не воскрешая).
                    if remote is not None:
                        from app.services.payment.platega import replay_missed_platega_charges

                        await replay_missed_platega_charges(db, record, remote)
                    if platega_sub_id and http_status is not None:
                        checked_at[record_id] = time.monotonic()
                except Exception as record_error:
                    await db.rollback()
                    logger.warning(
                        'Не удалось реконсилировать Platega-подписку',
                        local_id=record_id,
                        error=record_error,
                    )

            # Контрольный свип недавних отмен: локальный CANCELLED мог не дойти
            # до Platega (сеть при cancel-запросе) — тогда провайдер продолжит
            # списывать. Сверяем remote-статус и добиваем отмену повторно.
            cancelled_records = await sub_crud.list_recently_cancelled_platega_subscriptions(
                db, datetime.now(UTC) - timedelta(days=30)
            )
            live_cancelled_ids = {rec.id for rec in cancelled_records}
            for stale_id in list(cancelled_checked_at):
                if stale_id not in live_cancelled_ids:
                    cancelled_checked_at.pop(stale_id, None)
            now_mono = time.monotonic()
            cancelled_ids = [
                rec.id
                for rec in sorted(cancelled_records, key=lambda r: cancelled_checked_at.get(r.id, 0.0))
                if not rec.platega_subscription_id
                or now_mono - cancelled_checked_at.get(rec.id, -1e9) >= cancelled_recheck_sec
            ]
            cancelled_http_done = 0
            for record_id in cancelled_ids:
                if consecutive_timeouts >= 2 or cancelled_http_done >= max_cancelled_http_per_tick:
                    break
                try:
                    record = await sub_crud.get_platega_subscription_by_id(db, record_id)
                    if record is None or record.status != 'CANCELLED':
                        continue
                    platega_id = record.platega_subscription_id
                    remote = None
                    http_status: int | None = None
                    if platega_id:
                        if http_calls > 0:
                            await asyncio.sleep(inter_request_delay_sec)
                        http_calls += 1
                        cancelled_http_done += 1
                        remote, http_status = await service.get_subscription_status(platega_id)
                        # Таймаут — только транспортный сбой; 4xx (например, 404 по
                        # неоплаченной привязке) — ответ провайдера, свип не прерывает.
                        if http_status is None:
                            consecutive_timeouts += 1
                        else:
                            consecutive_timeouts = 0
                        if http_status is None or http_status >= 400:
                            remote = None
                    remote_status = (
                        str(remote.get('status')).strip().lower()
                        if remote and remote.get('status') is not None
                        else None
                    )
                    cancel_ok = True
                    if remote_status not in (None, 'cancelled', 'canceled', 'failed', 'expired'):
                        if http_calls > 0:
                            await asyncio.sleep(inter_request_delay_sec)
                        http_calls += 1
                        cancel_result = await service.cancel_subscription(platega_id)
                        cancel_ok = cancel_result is not None
                        logger.warning(
                            'Platega-подписка осталась активной после локальной отмены — повторил отмену',
                            local_id=record_id,
                            platega_subscription_id=platega_id,
                            remote_status=remote_status,
                            cancel_confirmed=cancel_ok,
                        )
                    if remote is not None:
                        from app.services.payment.platega import replay_missed_platega_charges

                        await replay_missed_platega_charges(db, record, remote)
                    # Любой ответ провайдера (и 4xx тоже) штампует запись: она уходит
                    # на перепроверку через cancelled_recheck_sec и не стоит первой в
                    # очереди каждый тик, вытесняя остальные отмены.
                    if http_status is not None and cancel_ok:
                        cancelled_checked_at[record_id] = time.monotonic()
                except Exception as record_error:
                    await db.rollback()
                    logger.warning(
                        'Не удалось досверить отменённую Platega-подписку',
                        local_id=record_id,
                        error=record_error,
                    )
        except Exception as e:
            logger.warning('Ошибка реконсиляции Platega-подписок', error=e)

    async def _reconcile_lava_subscriptions(self, db: AsyncSession):
        """Safety net для рекуррентных подписок Lava — зеркало Platega-реконсиляции.

        Сверяет локальный статус со статусом Lava (потерянные вебхуки, зависший
        PENDING) и добивает недошедшие отмены. Доначисления пропущенных списаний
        здесь нет: у Lava нет истории чарджей по подписке (``subscription/status``
        отдаёт только текущее состояние), поэтому восстановить конкретные
        invoice_id для идемпотентного продления невозможно — ретраи вебхуков Lava
        (5 попыток раз в 150с) остаются единственным механизмом доставки.

        НЕ гейтится LAVA_RECURRENT_ENABLED намеренно: выключение фичи не
        останавливает существующие привязки, а отмены разгейчены на всех
        поверхностях.
        """
        try:
            from app.database.crud import lava_subscription as sub_crud
            from app.services.lava_recurrent import lava_reconcile_decision, normalize_remote_status
            from app.services.lava_service import LavaAPIError, lava_service

            if not settings.is_lava_enabled():
                return

            def _remote_status(payload: dict | None) -> str | None:
                data = (payload or {}).get('data') or {}
                return normalize_remote_status(data.get('status'))

            records = await sub_crud.list_lava_subscriptions_by_statuses(db, ['PENDING', 'ACTIVE', 'PAST_DUE'])

            for record in records:
                try:
                    # Нет ни одного идентификатора — провайдер о подписке точно
                    # не знает (subscribe не дошёл).
                    remote_missing = True
                    remote_status = None
                    if record.lava_subscription_id or record.order_id:
                        try:
                            payload = await lava_service.get_recurrent_subscription_status(
                                subscription_id=record.lava_subscription_id,
                                order_id=None if record.lava_subscription_id else record.order_id,
                            )
                            remote_status = _remote_status(payload)
                            remote_missing = remote_status is None
                        except LavaAPIError as api_error:
                            # 404/422 = провайдер ДОСТОВЕРНО не знает подписку;
                            # прочие коды и транспортные сбои — временная
                            # недоступность, зависший PENDING хоронить рано.
                            # Без этого разделения _post поднимал исключение на
                            # ЛЮБОЙ 4xx, remote_missing навсегда оставался False,
                            # и правило «PENDING старше 30 мин → FAILED» было
                            # недостижимо: запись висела вечно, а partial unique
                            # не давал пользователю включить автопродление снова.
                            remote_missing = api_error.status_code in (404, 422)
                        except Exception:
                            remote_missing = False

                    age_minutes = (
                        (datetime.now(UTC) - record.created_at).total_seconds() / 60
                        if record.created_at is not None
                        else 0.0
                    )

                    new_status = lava_reconcile_decision(
                        record.status, remote_status, age_minutes, remote_missing=remote_missing
                    )
                    if new_status and new_status != record.status:
                        previous_status = record.status
                        await sub_crud.update_lava_subscription(db, record, status=new_status)
                        logger.info(
                            'Lava-подписка реконсилирована',
                            local_id=record.id,
                            lava_subscription_id=record.lava_subscription_id,
                            old_status=previous_status,
                            new_status=new_status,
                            remote_status=remote_status,
                        )
                except Exception as record_error:
                    logger.warning(
                        'Не удалось реконсилировать Lava-подписку',
                        local_id=getattr(record, 'id', None),
                        error=record_error,
                    )

            # Контрольный свип недавних отмен: локальный CANCELLED мог не дойти
            # до Lava — тогда провайдер продолжит списывать.
            cancelled_records = await sub_crud.list_recently_cancelled_lava_subscriptions(
                db, datetime.now(UTC) - timedelta(days=30)
            )
            for record in cancelled_records:
                try:
                    payload = await lava_service.get_recurrent_subscription_status(
                        subscription_id=record.lava_subscription_id,
                    )
                    remote_status = _remote_status(payload)
                    if remote_status in (None, 'cancelled', 'failed', 'expired'):
                        continue
                    await lava_service.unsubscribe_recurrent(subscription_id=record.lava_subscription_id)
                    logger.warning(
                        'Lava-подписка осталась активной после локальной отмены — повторил отмену',
                        local_id=record.id,
                        lava_subscription_id=record.lava_subscription_id,
                        remote_status=remote_status,
                    )
                except Exception as record_error:
                    logger.warning(
                        'Не удалось досверить отменённую Lava-подписку',
                        local_id=getattr(record, 'id', None),
                        error=record_error,
                    )
        except Exception as e:
            logger.warning('Ошибка реконсиляции Lava-подписок', error=e)

    async def _reconcile_cashera_subscriptions(self, db: AsyncSession):
        """Safety net для подписок Cashera — зеркало Platega/Lava-реконсиляции.

        Сверяет локальный статус со статусом Cashera (потерянные вебхуки, зависший
        PENDING), доначисляет оплаченные списания, чей вебхук не дошёл (у Cashera
        есть история /charges — в отличие от Lava), и добивает недошедшие отмены.

        НЕ гейтится CASHERA_RECURRENT_ENABLED намеренно: выключение фичи не
        останавливает существующие привязки.
        """
        try:
            if not settings.is_cashera_enabled():
                return

            from app.database.crud import cashera_subscription as sub_crud
            from app.services.cashera_recurrent import cashera_reconcile_decision, normalize_remote_status
            from app.services.cashera_service import CasheraAPIError, cashera_service
            from app.services.payment.cashera import _CasheraRecurrentAgent

            agent = _CasheraRecurrentAgent(self.bot)
            records = await sub_crud.list_cashera_subscriptions_by_statuses(db, ['PENDING', 'ACTIVE', 'PAST_DUE'])

            for record in records:
                try:
                    remote_missing = True
                    remote_status = None
                    if record.cashera_subscription_uuid:
                        try:
                            payload = await cashera_service.get_subscription(record.cashera_subscription_uuid)
                            remote_status = normalize_remote_status(payload.get('status'))
                            remote_missing = remote_status is None
                        except CasheraAPIError as api_error:
                            # 404 = провайдер достоверно не знает подписку; прочее — временно.
                            remote_missing = api_error.status_code == 404
                        except Exception:
                            remote_missing = False

                    if record.status in ('ACTIVE', 'PAST_DUE'):
                        await agent.replay_missed_cashera_charges(db, record.id)
                        await db.refresh(record)

                    age_minutes = (
                        (datetime.now(UTC) - record.created_at).total_seconds() / 60
                        if record.created_at is not None
                        else 0.0
                    )
                    new_status = cashera_reconcile_decision(
                        record.status, remote_status, age_minutes, remote_missing=remote_missing
                    )
                    if new_status and new_status != record.status:
                        previous_status = record.status
                        await sub_crud.update_cashera_subscription(
                            db, record, status=new_status, remote_status=remote_status
                        )
                        logger.info(
                            'Подписка Cashera реконсилирована',
                            local_id=record.id,
                            cashera_uuid=record.cashera_subscription_uuid,
                            old_status=previous_status,
                            new_status=new_status,
                            remote_status=remote_status,
                        )
                        if new_status == 'FAILED' and record.cashera_subscription_uuid:
                            # Не дождались подтверждения — гасим и у провайдера, чтобы
                            # поздно подтверждённая ссылка не начала списывать.
                            try:
                                await cashera_service.cancel_subscription(record.cashera_subscription_uuid)
                            except Exception as cancel_error:
                                logger.warning(
                                    'Cashera: не удалось отменить неподтверждённую подписку у провайдера',
                                    record_id=record.id,
                                    error=cancel_error,
                                )
                except Exception as record_error:
                    logger.warning(
                        'Не удалось реконсилировать подписку Cashera',
                        local_id=getattr(record, 'id', None),
                        error=record_error,
                    )

            # Свип недавних отмен: локальный CANCELLED мог не дойти до Cashera.
            cancelled_records = await sub_crud.list_recently_cancelled_cashera_subscriptions(
                db, datetime.now(UTC) - timedelta(days=30)
            )
            for record in cancelled_records:
                try:
                    payload = await cashera_service.get_subscription(record.cashera_subscription_uuid)
                    remote_status = normalize_remote_status(payload.get('status'))
                    if remote_status in (None, 'cancelled', 'failed'):
                        continue
                    await cashera_service.cancel_subscription(record.cashera_subscription_uuid)
                    logger.warning(
                        'Подписка Cashera осталась активной после локальной отмены — повторил отмену',
                        local_id=record.id,
                        remote_status=remote_status,
                    )
                except Exception as record_error:
                    logger.warning(
                        'Не удалось досверить отменённую подписку Cashera',
                        local_id=getattr(record, 'id', None),
                        error=record_error,
                    )
        except Exception as e:
            logger.warning('Ошибка реконсиляции подписок Cashera', error=e)

    async def _check_ticket_sla(self, db: AsyncSession):
        try:
            # Quick guards
            # Allow runtime toggle from SupportSettingsService
            try:
                from app.services.support_settings_service import SupportSettingsService

                sla_enabled_runtime = SupportSettingsService.get_sla_enabled()
            except Exception:
                sla_enabled_runtime = getattr(settings, 'SUPPORT_TICKET_SLA_ENABLED', False)
            if not sla_enabled_runtime:
                return
            if not self.bot:
                return
            if not settings.is_admin_notifications_enabled():
                return

            try:
                from app.services.support_settings_service import SupportSettingsService

                sla_minutes = max(1, int(SupportSettingsService.get_sla_minutes()))
            except Exception:
                sla_minutes = max(1, int(getattr(settings, 'SUPPORT_TICKET_SLA_MINUTES', 60)))
            cooldown_minutes = max(1, int(getattr(settings, 'SUPPORT_TICKET_SLA_REMINDER_COOLDOWN_MINUTES', 30)))
            now = datetime.now(UTC)
            stale_before = now - timedelta(minutes=sla_minutes)
            cooldown_before = now - timedelta(minutes=cooldown_minutes)

            # Tickets to remind: open, no admin reply yet after user's last message (status OPEN), stale by SLA,
            # and either never reminded or cooldown passed
            result = await db.execute(
                select(Ticket)
                .options(selectinload(Ticket.user))
                .where(
                    and_(
                        Ticket.status == TicketStatus.OPEN.value,
                        Ticket.updated_at <= stale_before,
                        or_(Ticket.last_sla_reminder_at.is_(None), Ticket.last_sla_reminder_at <= cooldown_before),
                    )
                )
            )
            tickets = result.scalars().all()
            if not tickets:
                return

            from app.services.admin_notification_service import AdminNotificationService

            reminders_sent = 0
            service = AdminNotificationService(self.bot)

            for ticket in tickets:
                try:
                    waited_minutes = max(0, int((now - ticket.updated_at).total_seconds() // 60))
                    title = (ticket.title or '').strip()
                    if len(title) > 60:
                        title = title[:57] + '...'

                    # Детали пользователя: имя, Telegram ID и username
                    full_name = html.escape(ticket.user.full_name or '') if ticket.user else 'Unknown'
                    telegram_id_display = ticket.user.telegram_id if ticket.user else '—'
                    username_display = format_username_link(
                        ticket.user.username if ticket.user else None, 'отсутствует'
                    )
                    safe_title = html.escape(title) if title else '—'

                    text = (
                        f'⏰ <b>Ожидание ответа на тикет превышено</b>\n\n'
                        f'🆔 <b>ID:</b> <code>{ticket.id}</code>\n'
                        f'👤 <b>Пользователь:</b> {full_name}\n'
                        f'🆔 <b>Telegram ID:</b> <code>{telegram_id_display}</code>\n'
                        f'📱 <b>Username:</b> {username_display}\n'
                        f'📝 <b>Заголовок:</b> {safe_title}\n'
                        f'⏱️ <b>Ожидает ответа:</b> {waited_minutes} мин\n'
                    )

                    sent = await service.send_ticket_event_notification(text)
                    if sent:
                        ticket.last_sla_reminder_at = now
                        reminders_sent += 1
                        # commit after each to persist timestamp and avoid duplicate reminders on crash
                        await db.commit()
                except Exception as notify_error:
                    logger.error(
                        'Ошибка отправки SLA-уведомления по тикету', ticket_id=ticket.id, notify_error=notify_error
                    )

            if reminders_sent > 0:
                await self._log_monitoring_event(
                    db,
                    'ticket_sla_reminders_sent',
                    f'Отправлено {reminders_sent} SLA-напоминаний по тикетам',
                    {'count': reminders_sent},
                )
        except Exception as e:
            logger.error('Ошибка проверки SLA тикетов', error=e)

    async def _sla_loop(self):
        try:
            interval_seconds = max(10, int(getattr(settings, 'SUPPORT_TICKET_SLA_CHECK_INTERVAL_SECONDS', 300)))
        except Exception:
            interval_seconds = 60
        while self.is_running:
            try:
                async with AsyncSessionLocal() as db:
                    try:
                        await self._check_ticket_sla(db)
                        await db.commit()
                    except Exception as e:
                        logger.error('Ошибка в SLA-проверке', error=e)
                        await db.rollback()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error('Ошибка в SLA-цикле', error=e)
            await asyncio.sleep(interval_seconds)

    async def _check_withdrawal_reminders(self, db: AsyncSession) -> int:
        """Напоминает админам о заявках на вывод, которые ждут решения дольше лимита.

        Механика повторяет SLA тикетов (_check_ticket_sla): заявка в статусе pending
        старше REFERRAL_WITHDRAWAL_REMINDER_MINUTES получает напоминание, следующее —
        не раньше чем через REFERRAL_WITHDRAWAL_REMINDER_COOLDOWN_MINUTES. Решение по
        заявке меняет статус, и напоминания прекращаются сами. Возвращает число
        отправленных напоминаний.
        """
        try:
            if not settings.REFERRAL_WITHDRAWAL_REMINDER_ENABLED:
                return 0
            if not self.bot:
                return 0
            if not settings.is_admin_notifications_enabled():
                return 0

            wait_minutes = max(1, int(settings.REFERRAL_WITHDRAWAL_REMINDER_MINUTES))
            cooldown_minutes = max(1, int(settings.REFERRAL_WITHDRAWAL_REMINDER_COOLDOWN_MINUTES))
            now = datetime.now(UTC)
            stale_before = now - timedelta(minutes=wait_minutes)
            cooldown_before = now - timedelta(minutes=cooldown_minutes)

            result = await db.execute(
                select(WithdrawalRequest)
                .options(selectinload(WithdrawalRequest.user))
                .where(
                    and_(
                        WithdrawalRequest.status == WithdrawalRequestStatus.PENDING.value,
                        WithdrawalRequest.created_at <= stale_before,
                        or_(
                            WithdrawalRequest.last_reminder_at.is_(None),
                            WithdrawalRequest.last_reminder_at <= cooldown_before,
                        ),
                    )
                )
                .order_by(WithdrawalRequest.created_at.asc())
            )
            requests = result.scalars().all()
            if not requests:
                return 0

            from app.services.admin_notification_service import AdminNotificationService

            service = AdminNotificationService(self.bot)
            reminders_sent = 0
            for request in requests:
                try:
                    waited_minutes = max(0, int((now - request.created_at).total_seconds() // 60))
                    sent = await service.send_withdrawal_pending_reminder(request, waited_minutes)
                    if sent:
                        request.last_reminder_at = now
                        reminders_sent += 1
                        # commit после каждой, чтобы при падении не задвоить напоминание
                        await db.commit()
                except Exception as notify_error:
                    logger.error(
                        'Ошибка отправки напоминания о заявке на вывод',
                        request_id=request.id,
                        notify_error=notify_error,
                    )

            if reminders_sent > 0:
                await self._log_monitoring_event(
                    db,
                    'withdrawal_reminders_sent',
                    f'Отправлено {reminders_sent} напоминаний о заявках на вывод',
                    {'count': reminders_sent},
                )
            return reminders_sent
        except Exception as e:
            logger.error('Ошибка проверки заявок на вывод без решения', error=e)
            return 0

    async def _withdrawal_reminder_loop(self):
        while self.is_running:
            try:
                async with AsyncSessionLocal() as db:
                    try:
                        await self._check_withdrawal_reminders(db)
                        await db.commit()
                    except Exception as e:
                        logger.error('Ошибка в проверке заявок на вывод', error=e)
                        await db.rollback()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error('Ошибка в цикле напоминаний о заявках на вывод', error=e)
            # Интервал читается на каждом круге: правка из кабинета применяется без перезапуска
            try:
                interval_seconds = max(10, int(settings.REFERRAL_WITHDRAWAL_REMINDER_CHECK_INTERVAL_SECONDS))
            except Exception:
                interval_seconds = 60
            await asyncio.sleep(interval_seconds)

    async def _user_reminder_loop(self):
        from app.services.user_reminders.dispatcher import bot_delivery, run_reminder_pass

        deliver = bot_delivery(notification_delivery_service)
        while self.is_running:
            try:
                if self.bot:
                    async with AsyncSessionLocal() as db:
                        try:
                            await run_reminder_pass(db, self.bot, deliver=deliver)
                        except Exception as e:
                            # warning, не error: сбой одного прохода не повод писать в админ-чат
                            logger.warning('Сбой прохода напоминаний пользователям', error=str(e))
                            await db.rollback()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning('Ошибка в цикле напоминаний пользователям', error=str(e))
            try:
                interval_seconds = max(1, int(settings.USER_REMINDERS_CHECK_INTERVAL_MINUTES)) * 60
            except Exception:
                interval_seconds = 900
            await asyncio.sleep(interval_seconds)

    async def _device_overflow_loop(self):
        from app.services.device_limit_overflow import check_device_limit_overflows

        # Первый проход не сразу после старта: бот поднимается вместе с остальными
        # фоновыми задачами, а сутки ничего не решают.
        await asyncio.sleep(DEVICE_OVERFLOW_FIRST_CHECK_DELAY_SECONDS)
        while self.is_running:
            try:
                async with AsyncSessionLocal() as db:
                    try:
                        await check_device_limit_overflows(db, self.bot)
                    except Exception as e:
                        logger.warning('Сбой проверки превышения лимита устройств', error=str(e))
                        await db.rollback()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning('Ошибка в цикле проверки превышения лимита устройств', error=str(e))
            await asyncio.sleep(DEVICE_OVERFLOW_CHECK_INTERVAL_SECONDS)

    async def _log_monitoring_event(
        self, db: AsyncSession, event_type: str, message: str, data: dict[str, Any] = None, is_success: bool = True
    ):
        try:
            log_entry = MonitoringLog(event_type=event_type, message=message, data=data or {}, is_success=is_success)

            db.add(log_entry)
            await db.commit()

        except Exception as e:
            logger.error('Ошибка логирования события мониторинга', error=e)

    async def get_monitoring_status(self, db: AsyncSession) -> dict[str, Any]:
        try:
            from sqlalchemy import desc, select

            recent_events_result = await db.execute(
                select(MonitoringLog).order_by(desc(MonitoringLog.created_at)).limit(10)
            )
            recent_events = recent_events_result.scalars().all()

            yesterday = datetime.now(UTC) - timedelta(days=1)

            events_24h_result = await db.execute(select(MonitoringLog).where(MonitoringLog.created_at >= yesterday))
            events_24h = events_24h_result.scalars().all()

            successful_events = sum(1 for event in events_24h if event.is_success)
            failed_events = sum(1 for event in events_24h if not event.is_success)

            return {
                'is_running': self.is_running,
                'last_update': datetime.now(UTC),
                'recent_events': [
                    {
                        'type': event.event_type,
                        'message': event.message,
                        'success': event.is_success,
                        'created_at': event.created_at,
                    }
                    for event in recent_events
                ],
                'stats_24h': {
                    'total_events': len(events_24h),
                    'successful': successful_events,
                    'failed': failed_events,
                    'success_rate': round(successful_events / len(events_24h) * 100, 1) if events_24h else 0,
                },
            }

        except Exception as e:
            logger.error('Ошибка получения статуса мониторинга', error=e)
            return {
                'is_running': self.is_running,
                'last_update': datetime.now(UTC),
                'recent_events': [],
                'stats_24h': {'total_events': 0, 'successful': 0, 'failed': 0, 'success_rate': 0},
            }

    async def force_check_subscriptions(self, db: AsyncSession) -> dict[str, int]:
        from app.database.crud.subscription import is_recently_updated_by_webhook

        try:
            expired_subscriptions = await get_expired_subscriptions(db)
            expired_count = 0

            for subscription in expired_subscriptions:
                if is_recently_updated_by_webhook(subscription):
                    logger.debug(
                        'Пропуск force-check подписки : обновлена вебхуком недавно', subscription_id=subscription.id
                    )
                    continue
                await deactivate_subscription(db, subscription)
                expired_count += 1

            expiring_subscriptions = await get_expiring_subscriptions(db, 1)
            expiring_count = len(expiring_subscriptions)

            autopay_subscriptions = await get_subscriptions_for_autopay(db)
            autopay_processed = 0

            for subscription in autopay_subscriptions:
                user = await get_user_by_id(db, subscription.user_id)
                if user and user.balance_kopeks >= settings.PRICE_30_DAYS:
                    autopay_processed += 1

            await self._log_monitoring_event(
                db,
                'manual_check_subscriptions',
                f'Принудительная проверка: истекло {expired_count}, истекает {expiring_count}, автоплатежей {autopay_processed}',
                {'expired': expired_count, 'expiring': expiring_count, 'autopay_ready': autopay_processed},
            )

            return {'expired': expired_count, 'expiring': expiring_count, 'autopay_ready': autopay_processed}

        except Exception as e:
            logger.error('Ошибка принудительной проверки подписок', error=e)
            return {'expired': 0, 'expiring': 0, 'autopay_ready': 0}

    async def get_monitoring_logs(
        self, db: AsyncSession, limit: int = 50, event_type: str | None = None, page: int = 1, per_page: int = 20
    ) -> list[dict[str, Any]]:
        try:
            from sqlalchemy import desc, select

            query = select(MonitoringLog).order_by(desc(MonitoringLog.created_at))

            if event_type:
                query = query.where(MonitoringLog.event_type == event_type)

            if page > 1 or per_page != 20:
                offset = (page - 1) * per_page
                query = query.offset(offset).limit(per_page)
            else:
                query = query.limit(limit)

            result = await db.execute(query)
            logs = result.scalars().all()

            return [
                {
                    'id': log.id,
                    'event_type': log.event_type,
                    'message': log.message,
                    'data': log.data,
                    'is_success': log.is_success,
                    'created_at': log.created_at,
                }
                for log in logs
            ]

        except Exception as e:
            logger.error('Ошибка получения логов мониторинга', error=e)
            return []

    async def get_monitoring_logs_count(self, db: AsyncSession, event_type: str | None = None) -> int:
        try:
            from sqlalchemy import func, select

            query = select(func.count(MonitoringLog.id))

            if event_type:
                query = query.where(MonitoringLog.event_type == event_type)

            result = await db.execute(query)
            count = result.scalar()

            return count or 0

        except Exception as e:
            logger.error('Ошибка получения количества логов', error=e)
            return 0

    async def get_monitoring_event_types(self, db: AsyncSession) -> list[str]:
        try:
            from sqlalchemy import select

            result = await db.execute(
                select(MonitoringLog.event_type)
                .where(MonitoringLog.event_type.isnot(None))
                .distinct()
                .order_by(MonitoringLog.event_type)
            )

            return [row[0] for row in result.fetchall() if row[0]]

        except Exception as e:
            logger.error('Ошибка получения списка типов событий мониторинга', error=e)
            return []

    async def cleanup_old_logs(self, db: AsyncSession, days: int = 30) -> int:
        try:
            from sqlalchemy import delete

            if days == 0:
                result = await db.execute(delete(MonitoringLog))
            else:
                cutoff_date = datetime.now(UTC) - timedelta(days=days)
                result = await db.execute(delete(MonitoringLog).where(MonitoringLog.created_at < cutoff_date))

            deleted_count = result.rowcount
            await db.commit()

            if days == 0:
                logger.info('🗑️ Удалены все логи мониторинга ( записей)', deleted_count=deleted_count)
            else:
                logger.info('🗑️ Удалено старых записей логов (старше дней)', deleted_count=deleted_count, days=days)

            return deleted_count

        except Exception as e:
            logger.error('Ошибка очистки логов', error=e)
            await db.rollback()
            return 0


monitoring_service = MonitoringService()
