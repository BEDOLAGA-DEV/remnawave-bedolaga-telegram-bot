"""
Unified notification delivery service for all user types.

This service handles notification delivery through appropriate channels:
- Telegram Bot for users with telegram_id
- Email + WebSocket for email-only users
"""

import asyncio
from typing import Any

import structlog
from aiogram import Bot

from app.config import settings
from app.database.models import User, UserStatus
from app.localization.texts import get_texts
from app.services.notification_types import (
    MARKETING_NOTIFICATION_TYPES,
    NotificationType,
)
from app.utils.timezone import format_email_datetime


logger = structlog.get_logger(__name__)


class NotificationDeliveryService:
    """
    Service for delivering notifications to users through appropriate channels.

    For Telegram users: sends via Telegram Bot
    For email-only users: sends via Email and WebSocket (if connected)
    """

    def __init__(self):
        self._email_service = None
        self._email_templates = None
        self._ws_manager = None

    @staticmethod
    def _is_allowed_by_preferences(user: User, notification_type: NotificationType) -> bool:
        """Apply global, category and per-user notification switches centrally."""
        global_switch_exempt_types = {
            # Ответ поддержки — реакция на обращение самого пользователя, а не
            # рассылка: Telegram-канал шлёт его мимо роутера и ENABLE_NOTIFICATIONS
            # не смотрит, гейт у него один — user_ticket_notifications_enabled.
            # Без исключения email-юзер молча остаётся без ответа там, где
            # Telegram-юзер его получает.
            NotificationType.TICKET_REPLY,
            NotificationType.EMAIL_VERIFICATION,
            NotificationType.PASSWORD_RESET,
            NotificationType.EMAIL_CHANGE_CODE,
            NotificationType.GUEST_SUBSCRIPTION_DELIVERED,
            NotificationType.GUEST_ACTIVATION_REQUIRED,
            NotificationType.GUEST_GIFT_RECEIVED,
            NotificationType.GUEST_CABINET_CREDENTIALS,
        }
        if notification_type not in global_switch_exempt_types and not settings.is_notifications_enabled():
            logger.debug(
                'Уведомление отключено глобальным переключателем',
                user_id=user.id,
                notification_type_value=notification_type.value,
            )
            return False

        referral_types = {
            NotificationType.REFERRAL_BONUS,
            NotificationType.REFERRAL_REGISTERED,
            NotificationType.REFERRAL_WELCOME,
        }
        if notification_type in referral_types and not settings.is_referral_notifications_enabled():
            logger.debug(
                'Реферальное уведомление отключено',
                user_id=user.id,
                notification_type_value=notification_type.value,
            )
            return False

        from app.utils.notification_prefs import (
            is_balance_low_enabled,
            is_promo_offers_enabled,
            is_subscription_expiry_enabled,
            is_traffic_warning_enabled,
        )

        expiry_types = {
            NotificationType.SUBSCRIPTION_EXPIRING,
            NotificationType.SUBSCRIPTION_EXPIRED,
            NotificationType.WINBACK_EXPIRED_1D,
            NotificationType.WINBACK_DISCOUNT,
            NotificationType.WINBACK_TRIAL_ENDING,
            NotificationType.WEBHOOK_SUB_EXPIRING,
            NotificationType.WEBHOOK_SUB_EXPIRED,
        }
        if notification_type in expiry_types and not is_subscription_expiry_enabled(user):
            return False
        if notification_type is NotificationType.BALANCE_LOW and not is_balance_low_enabled(user):
            return False
        if notification_type is NotificationType.WEBHOOK_SUB_BANDWIDTH_THRESHOLD and not is_traffic_warning_enabled(
            user
        ):
            return False
        if notification_type is NotificationType.PROMO_OFFER and not is_promo_offers_enabled(user):
            return False

        return True

    @property
    def email_service(self):
        """Lazy load email service."""
        if self._email_service is None:
            from app.cabinet.services.email_service import email_service

            self._email_service = email_service
        return self._email_service

    @property
    def email_templates(self):
        """Lazy load email templates."""
        if self._email_templates is None:
            from app.cabinet.services.email_templates import EmailNotificationTemplates

            self._email_templates = EmailNotificationTemplates()
        return self._email_templates

    @property
    def ws_manager(self):
        """Lazy load WebSocket manager."""
        if self._ws_manager is None:
            from app.cabinet.routes.websocket import cabinet_ws_manager

            self._ws_manager = cabinet_ws_manager
        return self._ws_manager

    async def send_notification(
        self,
        user: User,
        notification_type: NotificationType,
        context: dict[str, Any],
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
        use_websocket: bool = True,
    ) -> bool:
        """
        Send notification to user through appropriate channel.

        Args:
            user: User to notify
            notification_type: Type of notification
            context: Context data for message formatting
            bot: Telegram bot instance (required for Telegram users)
            telegram_message: Pre-formatted Telegram message (optional)
            telegram_markup: Telegram keyboard markup (optional)
            use_websocket: Send the cabinet WebSocket event alongside the email.
                Pass False when the caller already emits its own WebSocket event
                for this notification, to avoid delivering it twice.

        Returns:
            True if notification was sent successfully through at least one channel
        """
        is_deleted = user.status == UserStatus.DELETED.value
        is_blocked_without_ban_notice = (
            user.status == UserStatus.BLOCKED.value and notification_type is not NotificationType.BAN_NOTIFICATION
        )
        if is_deleted or is_blocked_without_ban_notice:
            logger.debug('Пропускаем уведомление для неактивного пользователя', user_id=user.id, status=user.status)
            return False

        if not self._is_allowed_by_preferences(user, notification_type):
            logger.debug(
                'Уведомление отключено настройками пользователя',
                user_id=user.id,
                notification_type_value=notification_type.value,
            )
            return False

        if user.telegram_id:
            # User has Telegram - send via bot
            return await self._send_telegram_notification(
                user=user,
                notification_type=notification_type,
                context=context,
                bot=bot,
                message=telegram_message,
                markup=telegram_markup,
            )
        if user.email and user.email_verified:
            # Email-only user - send via email and WebSocket
            channels = [self._send_email_notification(user, notification_type, context)]
            if use_websocket:
                channels.append(self._send_websocket_notification(user, notification_type, context))

            results = await asyncio.gather(*channels, return_exceptions=True)

            email_sent = results[0] is True
            ws_sent = len(results) > 1 and results[1] is True

            if email_sent or ws_sent:
                logger.info(
                    'Уведомление отправлено email-пользователю',
                    notification_type_value=notification_type.value,
                    user_id=user.id,
                    email_sent=email_sent,
                    ws_sent=ws_sent,
                )
                return True
            from app.cabinet.services.email_type_switch import is_email_type_enabled

            if not is_email_type_enabled(notification_type.value):
                # Письмо выключено админом — это не сбой доставки.
                logger.debug(
                    'Уведомление email-пользователю пропущено: тип письма отключён',
                    notification_type_value=notification_type.value,
                    user_id=user.id,
                )
                return False
            logger.warning(
                'Не удалось отправить уведомление email-пользователю',
                notification_type_value=notification_type.value,
                user_id=user.id,
            )
            return False
        logger.debug('Пользователь не имеет telegram_id или verified email, пропускаем уведомление', user_id=user.id)
        return False

    async def _send_telegram_notification(
        self,
        user: User,
        notification_type: NotificationType,
        context: dict[str, Any],
        bot: Bot | None,
        message: str | None,
        markup: Any | None,
    ) -> bool:
        """Send notification via Telegram bot."""
        if not bot:
            logger.warning('Bot instance not provided for Telegram notification to user', telegram_id=user.telegram_id)
            return False

        if not message:
            logger.warning(
                'No Telegram message provided for notification to user',
                notification_type_value=notification_type.value,
                telegram_id=user.telegram_id,
            )
            return False

        from aiogram.exceptions import (
            TelegramBadRequest,
            TelegramForbiddenError,
            TelegramNetworkError,
            TelegramRetryAfter,
            TelegramServerError,
        )

        # В rich-режиме уведомление отправляется тем же полотном, что и меню, — иначе
        # оно выбивается из общего вида. Ровно одна попытка: любой отказ (включая
        # разметку, которую rich не воспроизводит дословно) отдаёт False, и ниже
        # отрабатывает классический путь со своими ретраями, учётом и метриками.
        from app.utils.rich_notify import try_send_rich_notification

        if await try_send_rich_notification(
            bot, user.telegram_id, message, keyboard=markup, with_logo=settings.ENABLE_LOGO_MODE
        ):
            return True

        # Retry transient Telegram-side ошибки (network/5xx/flood) с экспоненциальным
        # бэк-оффом. До этого ConnectionReset уходил в `except Exception` и логировался
        # как ERROR → летел в админ-чат через TelegramNotifierProcessor каждый раз,
        # хотя это ожидаемая сетевая транзиент-ошибка.
        max_attempts = 3
        last_transient_error: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                await asyncio.wait_for(
                    bot.send_message(
                        chat_id=user.telegram_id,
                        text=message,
                        reply_markup=markup,
                        parse_mode='HTML',
                    ),
                    timeout=15.0,
                )
                return True

            except TimeoutError:
                logger.warning(
                    'Timeout при отправке Telegram уведомления пользователю',
                    telegram_id=user.telegram_id,
                    attempt=attempt,
                )
                last_transient_error = TimeoutError('asyncio.wait_for timeout')
                if attempt < max_attempts:
                    await asyncio.sleep(min(2 ** (attempt - 1), 4))
                    continue
                break  # exhausted retries → summary log ниже

            except TelegramForbiddenError:
                logger.warning('Telegram user заблокировал бота', telegram_id=user.telegram_id)
                return False

            except TelegramBadRequest as e:
                logger.warning(
                    'Ошибка отправки Telegram уведомления пользователю',
                    telegram_id=user.telegram_id,
                    error=str(e),
                )
                return False

            except TelegramRetryAfter as e:
                # Flood control — ждём, потом ретраим. Cap retry_after, чтобы
                # не блочить очередь на минуты.
                retry_after = min(max(1, int(getattr(e, 'retry_after', 1))), 30)
                logger.warning(
                    'Telegram flood control при отправке уведомления',
                    telegram_id=user.telegram_id,
                    retry_after=retry_after,
                    attempt=attempt,
                )
                last_transient_error = e
                if attempt < max_attempts:
                    await asyncio.sleep(retry_after)
                    continue
                break

            except (TelegramNetworkError, TelegramServerError) as e:
                # Транзиентные сетевые/5xx — логируем как warning, не спамим админ-чат
                last_transient_error = e
                logger.warning(
                    'Сетевая ошибка отправки Telegram уведомления (retry)',
                    telegram_id=user.telegram_id,
                    error=str(e)[:200],
                    error_type=type(e).__name__,
                    attempt=attempt,
                )
                if attempt < max_attempts:
                    await asyncio.sleep(min(2 ** (attempt - 1), 4))
                    continue
                break

            except Exception as e:
                logger.error(
                    'Неожиданная ошибка при отправке Telegram уведомления',
                    telegram_id=user.telegram_id,
                    error=str(e),
                    error_type=type(e).__name__,
                )
                return False

        # Все попытки исчерпаны — итоговый warning без error-уровня
        if last_transient_error is not None:
            logger.warning(
                'Не удалось доставить Telegram уведомление после ретраев',
                telegram_id=user.telegram_id,
                attempts=max_attempts,
                final_error=type(last_transient_error).__name__,
            )
        return False

    async def _send_email_notification(
        self,
        user: User,
        notification_type: NotificationType,
        context: dict[str, Any],
    ) -> bool:
        """Send notification via email."""
        if not self.email_service.is_configured():
            logger.debug('SMTP не настроен, пропускаем email уведомление')
            return False

        if not user.email or not user.email_verified:
            logger.debug('У пользователя нет подтверждённого email', user_id=user.id)
            return False

        from app.cabinet.services.email_type_switch import is_email_type_enabled

        if not is_email_type_enabled(notification_type.value):
            logger.debug('Письмо этого типа отключено админом', notification_type=notification_type.value)
            return False

        # Маркетинг уважает отписку; транзакционные письма — нет (иначе человек
        # перестал бы узнавать об оплате и окончании собственной подписки).
        unsubscribe_url = ''
        if notification_type in MARKETING_NOTIFICATION_TYPES:
            from app.utils.notification_prefs import is_promo_offers_enabled

            if not is_promo_offers_enabled(user):
                logger.debug('Пользователь отписан от промо-писем', user_id=user.id)
                return False

            from app.cabinet.services.email_unsubscribe import build_unsubscribe_url

            unsubscribe_url = build_unsubscribe_url(user.id, user.email)

        try:
            # Get email template (check DB override first, then fall back to hardcoded)
            language = user.language or 'ru'

            # Inject common context values used across all email templates
            context = {
                'cabinet_url': getattr(settings, 'CABINET_URL', '') or '',
                'username': user.first_name or user.username or '',
                'email': user.email or '',
                'unsubscribe_url': unsubscribe_url,
                **context,
            }

            # Backwards-compat aliases for DB templates that use shorter
            # placeholder names than the corresponding notify_* method ships.
            # E.g. {amount} vs amount_kopeks, {reason} vs comment, {balance}.
            if 'amount' not in context:
                if context.get('formatted_amount'):
                    context['amount'] = context['formatted_amount']
                elif 'amount_kopeks' in context:
                    context['amount'] = settings.format_price(context['amount_kopeks'])
                elif 'bonus_kopeks' in context:
                    context['amount'] = settings.format_price(context['bonus_kopeks'])
            if 'balance' not in context:
                if context.get('formatted_balance'):
                    context['balance'] = context['formatted_balance']
                elif 'new_balance_kopeks' in context:
                    context['balance'] = settings.format_price(context['new_balance_kopeks'])
            if 'reason' not in context and context.get('comment'):
                context['reason'] = context['comment']

            # Try DB override (get_rendered_override substitutes context vars and wraps in base template)
            template = None
            try:
                from app.cabinet.services.email_template_overrides import get_rendered_override

                rendered = await get_rendered_override(notification_type.value, language, context)
                if rendered:
                    subject, body_html = rendered
                    template = {
                        'subject': subject,
                        'body_html': body_html,
                    }
            except Exception as e:
                logger.debug('Не удалось проверить override шаблона', e=e)

            if not template:
                template = self.email_templates.get_template(notification_type, language, context)

            if not template:
                logger.warning(
                    'Не найден email шаблон для типа уведомления', notification_type_value=notification_type.value
                )
                return False

            # Send email (sync smtplib — run in thread to avoid blocking event loop)
            success = await asyncio.to_thread(
                self.email_service.send_email,
                to_email=user.email,
                subject=template['subject'],
                body_html=template['body_html'],
                body_text=template.get('body_text'),
                unsubscribe_url=unsubscribe_url or None,
            )

            if success:
                logger.info(
                    'Email уведомление отправлено пользователю',
                    notification_type_value=notification_type.value,
                    user_id=user.id,
                    email=user.email,
                )

            return success

        except Exception as e:
            logger.error('Ошибка отправки email уведомления пользователю', user_id=user.id, e=e)
            return False

    async def _send_websocket_notification(
        self,
        user: User,
        notification_type: NotificationType,
        context: dict[str, Any],
    ) -> bool:
        """Send notification via WebSocket to cabinet."""
        try:
            message = {
                'type': f'notification.{notification_type.value}',
                **context,
            }

            await self.ws_manager.send_to_user(user.id, message)
            return True

        except Exception as e:
            logger.debug('WebSocket уведомление не отправлено пользователю', user_id=user.id, e=e)
            return False

    # ============================================================================
    # Convenience methods for common notification types
    # ============================================================================

    async def notify_balance_topup(
        self,
        user: User,
        amount_kopeks: int,
        new_balance_kopeks: int,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Notify user about balance top-up."""
        context = {
            'amount_kopeks': amount_kopeks,
            'amount_rubles': amount_kopeks / 100,
            'new_balance_kopeks': new_balance_kopeks,
            'new_balance_rubles': new_balance_kopeks / 100,
            'formatted_amount': settings.format_price(amount_kopeks),
            'formatted_balance': settings.format_price(new_balance_kopeks),
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.BALANCE_TOPUP,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_subscription_expiring(
        self,
        user: User,
        days_left: int,
        expires_at: Any,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Notify user about expiring subscription."""
        context = {
            'days_left': days_left,
            # Localize + humanize: ``str(datetime)`` used to leak raw
            # ISO with microseconds and tz offset into the rendered
            # template body. See app/utils/timezone.py::format_email_datetime.
            'expires_at': format_email_datetime(expires_at),
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.SUBSCRIPTION_EXPIRING,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_subscription_expired(
        self,
        user: User,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Notify user about expired subscription."""
        return await self.send_notification(
            user=user,
            notification_type=NotificationType.SUBSCRIPTION_EXPIRED,
            context={},
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_autopay_success(
        self,
        user: User,
        amount_kopeks: int,
        new_expires_at: Any,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Notify user about successful autopay."""
        context = {
            'amount_kopeks': amount_kopeks,
            'amount_rubles': amount_kopeks / 100,
            'formatted_amount': settings.format_price(amount_kopeks),
            # Localize + humanize (see expiring branch above).
            'new_expires_at': format_email_datetime(new_expires_at),
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.AUTOPAY_SUCCESS,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_autopay_failed(
        self,
        user: User,
        reason: str,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Notify user about failed autopay."""
        context = {
            'reason': reason,
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.AUTOPAY_FAILED,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_ban(
        self,
        user: User,
        reason: str | None = None,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Notify user about account ban."""
        texts = get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
        context = {
            'reason': reason or texts.t('NOTIFY_DEFAULT_BAN_REASON', ''),
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.BAN_NOTIFICATION,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_unban(
        self,
        user: User,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Notify user about account unban."""
        return await self.send_notification(
            user=user,
            notification_type=NotificationType.UNBAN_NOTIFICATION,
            context={},
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_referral_bonus(
        self,
        user: User,
        bonus_kopeks: int,
        referral_name: str,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
        bonus_days: int = 0,
        tariff_name: str = '',
        level: int = 1,
    ) -> bool:
        """Notify user about referral bonus.

        Награда может быть выдана днями подписки, а не деньгами. Без ``bonus_days``
        такое начисление уходит в письмо как «Реферальный бонус: +0.00 ₽» — сумма
        честно нулевая, потому что дни в неё и не должны попадать, а выданные дни
        назвать нечем. ``formatted_reward`` поэтому описывает награду целиком.
        """
        reward_parts = []
        if bonus_kopeks > 0:
            reward_parts.append(settings.format_price(bonus_kopeks))
        if bonus_days > 0:
            texts = get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
            tariff_suffix = (
                texts.t('NOTIFY_REFERRAL_TARIFF_SUFFIX', '').format(tariff_name=tariff_name) if tariff_name else ''
            )
            reward_parts.append(
                texts.t('NOTIFY_REFERRAL_DAYS', '').format(days=bonus_days, tariff_suffix=tariff_suffix)
            )

        context = {
            'bonus_kopeks': bonus_kopeks,
            'bonus_rubles': bonus_kopeks / 100,
            'formatted_bonus': settings.format_price(bonus_kopeks),
            'bonus_days': bonus_days,
            'tariff_name': tariff_name,
            'level': level,
            # Единственное поле, которое верно и для денег, и для дней, и для обоих.
            'formatted_reward': ' + '.join(reward_parts) or settings.format_price(bonus_kopeks),
            'referral_name': referral_name,
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.REFERRAL_BONUS,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_referral_registered(
        self,
        user: User,
        referral_name: str,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Notify the inviter that a new referral has registered.

        Регистрация — не награда: денег и дней здесь нет, и шаблон бонуса для
        неё не годится (уходило «Реферальный бонус: +0 ₽»).
        """
        return await self.send_notification(
            user=user,
            notification_type=NotificationType.REFERRAL_REGISTERED,
            context={'referral_name': referral_name},
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_referral_welcome(
        self,
        user: User,
        referrer_name: str,
        bonus_promise: str = '',
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Welcome the newcomer who registered by a referral link.

        ``bonus_promise`` — что приглашённому обещано, готовой фразой
        («7 дн. подписки», «100 ₽ при первом пополнении от 500 ₽»);
        пусто — обещать нечего, блок бонуса в письме не показывается.
        """
        return await self.send_notification(
            user=user,
            notification_type=NotificationType.REFERRAL_WELCOME,
            context={'referrer_name': referrer_name, 'bonus_promise': bonus_promise},
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_partner_approved(
        self,
        user: User,
        commission_percent: int,
        comment: str | None = None,
        bot: Bot | None = None,
        telegram_message: str | None = None,
    ) -> bool:
        """Notify user about partner application approval."""
        context = {
            'commission_percent': commission_percent,
            'comment': comment or '',
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.PARTNER_APPLICATION_APPROVED,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
        )

    async def notify_partner_rejected(
        self,
        user: User,
        comment: str | None = None,
        bot: Bot | None = None,
        telegram_message: str | None = None,
    ) -> bool:
        """Notify user about partner application rejection."""
        context = {
            'comment': comment or '',
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.PARTNER_APPLICATION_REJECTED,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
        )

    async def notify_withdrawal_approved(
        self,
        user: User,
        amount_kopeks: int,
        comment: str | None = None,
        bot: Bot | None = None,
        telegram_message: str | None = None,
    ) -> bool:
        """Notify user about withdrawal request approval."""
        context = {
            'amount_kopeks': amount_kopeks,
            'amount_rubles': amount_kopeks / 100,
            'formatted_amount': settings.format_price(amount_kopeks),
            'comment': comment or '',
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.WITHDRAWAL_APPROVED,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
        )

    async def notify_withdrawal_rejected(
        self,
        user: User,
        amount_kopeks: int,
        comment: str | None = None,
        bot: Bot | None = None,
        telegram_message: str | None = None,
    ) -> bool:
        """Notify user about withdrawal request rejection."""
        context = {
            'amount_kopeks': amount_kopeks,
            'amount_rubles': amount_kopeks / 100,
            'formatted_amount': settings.format_price(amount_kopeks),
            'comment': comment or '',
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.WITHDRAWAL_REJECTED,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
        )

    async def notify_daily_debit(
        self,
        user: User,
        amount_kopeks: int,
        new_balance_kopeks: int,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Notify user about daily subscription debit."""
        context = {
            'amount_kopeks': amount_kopeks,
            'amount_rubles': amount_kopeks / 100,
            'formatted_amount': settings.format_price(amount_kopeks),
            'new_balance_kopeks': new_balance_kopeks,
            'new_balance_rubles': new_balance_kopeks / 100,
            'formatted_balance': settings.format_price(new_balance_kopeks),
        }

        return await self.send_notification(
            user=user,
            notification_type=NotificationType.DAILY_DEBIT,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
        )

    async def notify_ticket_reply(
        self,
        user: User,
        ticket_id: int,
        reply_preview: str,
        has_photo: bool = False,
        has_attachment: bool = False,
        bot: Bot | None = None,
        telegram_message: str | None = None,
        telegram_markup: Any | None = None,
    ) -> bool:
        """Notify user about a support reply in their ticket.

        Пользователь без ``telegram_id`` (регистрация по email) иначе узнаёт об
        ответе поддержки, только если сам зайдёт в кабинет.
        """
        context = {
            'ticket_id': ticket_id,
            'reply_preview': reply_preview or '',
            'has_photo': has_photo,
            'has_attachment': has_attachment,
        }

        # WebSocket-событие об ответе кабинет шлёт сам (``ticket.admin_reply``),
        # второе здесь дало бы дубль уведомления в интерфейсе.
        return await self.send_notification(
            user=user,
            notification_type=NotificationType.TICKET_REPLY,
            context=context,
            bot=bot,
            telegram_message=telegram_message,
            telegram_markup=telegram_markup,
            use_websocket=False,
        )


# Singleton instance
notification_delivery_service = NotificationDeliveryService()
