"""
Сервис для автоматического списания суточных подписок.
Проверяет подписки с суточным тарифом и списывает плату раз в сутки.
Также сбрасывает докупленный трафик по истечении 30 дней.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import structlog
from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.crud.subscription import (
    get_daily_subscriptions_for_charge,
    get_disabled_daily_subscriptions_for_resume,
    get_expired_daily_subscriptions_for_recovery,
    get_limited_daily_subscriptions_for_recovery,
    suspend_daily_subscription_insufficient_balance,
    update_daily_charge_time,
)
from app.database.crud.transaction import create_transaction
from app.database.crud.user import get_user_by_id, subtract_user_balance
from app.database.database import AsyncSessionLocal
from app.database.models import PaymentMethod, Subscription, SubscriptionStatus, TransactionType, User
from app.localization.texts import get_texts
from app.services.notification_delivery_service import (
    NotificationType,
    notification_delivery_service,
)
from app.services.traffic_reset_policy import lift_panel_traffic_limit, should_reset_traffic_on_daily_charge


logger = structlog.get_logger(__name__)


class DailySubscriptionService:
    """
    Сервис автоматического списания для суточных подписок.
    """

    def __init__(self):
        self._running = False
        self._bot: Bot | None = None
        self._check_interval_minutes = 30  # Проверка каждые 30 минут

    def set_bot(self, bot: Bot):
        """Устанавливает бота для отправки уведомлений."""
        self._bot = bot

    def is_enabled(self) -> bool:
        """Проверяет, включен ли сервис суточных подписок."""
        return getattr(settings, 'DAILY_SUBSCRIPTIONS_ENABLED', True)

    def get_check_interval_minutes(self) -> int:
        """Возвращает интервал проверки в минутах."""
        return getattr(settings, 'DAILY_SUBSCRIPTIONS_CHECK_INTERVAL_MINUTES', 30)

    async def process_daily_charges(self) -> dict:
        """
        Обрабатывает суточные списания.

        Returns:
            dict: Статистика обработки
        """
        stats = {
            'checked': 0,
            'charged': 0,
            'suspended': 0,
            'errors': 0,
        }

        try:
            async with AsyncSessionLocal() as db:
                try:
                    subscriptions = await get_daily_subscriptions_for_charge(db)
                    stats['checked'] = len(subscriptions)

                    # Откат после сбоя одной подписки сбрасывает все строки сессии: идём по id
                    for subscription_id in [item.id for item in subscriptions]:
                        try:
                            subscription = await self._reload_daily_subscription(db, subscription_id)
                            result = await self._process_single_charge(db, subscription)
                            if result == 'charged':
                                stats['charged'] += 1
                            elif result == 'suspended':
                                stats['suspended'] += 1
                            elif result == 'error':
                                stats['errors'] += 1
                        except Exception as e:
                            logger.error(
                                'Ошибка обработки суточной подписки',
                                subscription_id=subscription_id,
                                error=e,
                                exc_info=True,
                            )
                            await db.rollback()
                            stats['errors'] += 1
                except Exception as e:
                    logger.error('Ошибка при обработке подписок', error=e, exc_info=True)
                    await db.rollback()

        except Exception as e:
            logger.error('Ошибка при получении подписок для списания', error=e, exc_info=True)

        return stats

    async def _reload_daily_subscription(self, db, subscription_id: int) -> Subscription:
        """Пере-фетчит суточную подписку с eager-load user+tariff.

        После ``db.commit()`` (expire_on_commit) eager-loaded связи ``user``/``tariff``
        истекают; последующее обращение ``subscription.user``/``.tariff`` в async-сессии
        уходит в lazy-load → ``MissingGreenlet``. Пере-фетч с selectinload восстанавливает
        связи на объекте, чтобы _process_single_charge и его нотификации читали их
        безопасно (см. ERROR REPORT: MissingGreenlet в process_auto_resume).
        """
        result = await db.execute(
            select(Subscription)
            .options(selectinload(Subscription.user), selectinload(Subscription.tariff))
            .where(Subscription.id == subscription_id)
        )
        return result.scalar_one()

    async def _process_single_charge(self, db, subscription) -> str:
        """
        Обрабатывает списание для одной подписки.

        Returns:
            str: "charged", "suspended", "error", "skipped"
        """
        user = subscription.user
        if not user:
            user = await get_user_by_id(db, subscription.user_id)

        if not user:
            logger.warning('Пользователь не найден для подписки', subscription_id=subscription.id)
            return 'error'

        tariff = subscription.tariff
        if not tariff:
            logger.warning('Тариф не найден для подписки', subscription_id=subscription.id)
            return 'error'

        raw_daily_price = tariff.daily_price_kopeks
        if raw_daily_price <= 0:
            logger.warning('Некорректная суточная цена для тарифа', tariff_id=tariff.id)
            return 'error'

        # Lock user row to prevent TOCTOU between discount read and balance charge
        from app.database.crud.user import lock_user_for_pricing

        user = await lock_user_for_pricing(db, user.id)

        from app.services.cispay_recurrent_guard import has_conflicting_cispay

        if await has_conflicting_cispay(db, user_id=user.id, subscription_id=subscription.id):
            await db.commit()
            return 'skipped'

        # Дни могли добавить после выборки планировщика; повторное списание также
        # должно увидеть срок, сохранённый предыдущим обработчиком под блокировкой.
        await db.refresh(subscription, attribute_names=['end_date'], with_for_update=True)
        end_date = subscription.end_date
        if end_date is not None:
            if end_date.tzinfo is None:
                end_date = end_date.replace(tzinfo=UTC)
            if end_date > datetime.now(UTC):
                return 'skipped'

        # Только скидка группы — тот же расчёт, что показывает кабинет (PricingEngine.daily_subscription_price).
        from app.services.pricing_engine import PricingEngine

        daily_price = PricingEngine.daily_subscription_price(subscription, tariff, user)

        # Проверяем баланс (при 100% скидке — пропускаем)
        if daily_price > 0 and user.balance_kopeks < daily_price:
            # Недостаточно средств - приостанавливаем подписку
            await suspend_daily_subscription_insufficient_balance(db, subscription)

            # Уведомляем пользователя (rate-limit: 1 раз в 6 часов)
            if self._bot:
                from app.utils.cache import cache

                cache_key = f'daily_insuf_notify:{subscription.id}'
                try:
                    already_notified = await cache.get(cache_key)
                except Exception:
                    already_notified = None

                if not already_notified:
                    await self._notify_insufficient_balance(user, subscription, daily_price)
                    try:
                        await cache.set(cache_key, '1', expire=21600)  # 6 hours
                    except Exception:
                        pass

            logger.info(
                'Подписка приостановлена: недостаточно средств',
                subscription_id=subscription.id,
                balance_kopeks=user.balance_kopeks,
                daily_price=daily_price,
            )
            return 'suspended'

        # Списываем средства
        description = f'Суточная оплата тарифа «{tariff.name}»'
        charged_subscription_id = subscription.id

        try:
            # commit=False для атомарности: баланс, транзакция и charge_time коммитятся вместе
            deducted = await subtract_user_balance(
                db,
                user,
                daily_price,
                description,
                mark_as_paid_subscription=True,
                commit=False,
            )

            if not deducted:
                await db.rollback()
                logger.warning('Не удалось списать средства для подписки', subscription_id=subscription.id)
                return 'error'

            # Создаём транзакцию (без коммита — часть атомарной операции)
            transaction = await create_transaction(
                db=db,
                user_id=user.id,
                type=TransactionType.SUBSCRIPTION_PAYMENT,
                amount_kopeks=daily_price,
                description=description,
                payment_method=PaymentMethod.BALANCE,
                commit=False,
            )

            # Обновляем время последнего списания и продлеваем подписку (без коммита)
            old_end_date = subscription.end_date
            subscription = await update_daily_charge_time(db, subscription, commit=False)

            from app.services.paid_traffic_reset_service import stage_daily_reset

            reset_traffic = should_reset_traffic_on_daily_charge(tariff)
            reset_intent_id = (
                await stage_daily_reset(db, subscription, transaction, reason='суточное списание')
                if reset_traffic
                else None
            )
            # Атомарный коммит: баланс + транзакция + charge_time + reset intent
            await db.commit()
            await db.refresh(user)

            user_id_display = user.telegram_id or user.email or f'#{user.id}'
            logger.info(
                '✅ Суточное списание: подписка сумма коп., пользователь',
                subscription_id=subscription.id,
                daily_price=daily_price,
                user_id_display=user_id_display,
            )

            # Восстанавливаем connected_squads из тарифа, если очищены деактивацией
            try:
                if not subscription.connected_squads:
                    squads = tariff.allowed_squads or []
                    if not squads:
                        from app.database.crud.server_squad import get_all_server_squads

                        all_servers, _ = await get_all_server_squads(db, available_only=True, limit=10000)
                        squads = [s.squad_uuid for s in all_servers if s.squad_uuid]
                    if squads:
                        subscription.connected_squads = squads
                        _sub_id = subscription.id
                        await db.commit()
                        subscription = await self._reload_daily_subscription(db, _sub_id)
            except Exception as sq_err:
                logger.warning('Не удалось восстановить connected_squads', error=sq_err)

            # Синхронизируем с Remnawave (обновляем срок подписки)
            try:
                from app.services.subscription_service import SubscriptionService

                # Суточное списание — такая же оплата, как продление: обнуление
                # счётчика решает общая политика, а не жёсткая константа. Раньше
                # здесь стояло «никогда», и расход копился через все автосписания.
                reset_reason = 'суточное списание' if reset_traffic else None

                subscription_service = SubscriptionService()
                _has_panel_user = (
                    getattr(subscription, 'remnawave_id', None)
                    if settings.is_multi_tariff_enabled()
                    else getattr(user, 'remnawave_id', None)
                ) is not None
                if _has_panel_user:
                    panel_result = await subscription_service.update_remnawave_user(
                        db,
                        subscription,
                        reset_traffic=False,
                        reset_reason=reset_reason,
                        sync_squads=True,
                    )
                else:
                    panel_result = await subscription_service.create_remnawave_user(
                        db,
                        subscription,
                        reset_traffic=False,
                        reset_reason=reset_reason,
                    )
                    # POST может игнорировать activeInternalSquads — отправляем PATCH
                    await db.refresh(user)
                    _sync_panel_user_id = (
                        getattr(subscription, 'remnawave_id', None)
                        if settings.is_multi_tariff_enabled()
                        else getattr(user, 'remnawave_id', None)
                    )
                    if _sync_panel_user_id is not None and subscription.connected_squads:
                        try:
                            # Досыл сквадов — часть того же события оплаты:
                            # счётчик уже обнулён вызовом выше, второй раз не надо.
                            await subscription_service.update_remnawave_user(
                                db,
                                subscription,
                                reset_traffic=False,
                                sync_squads=True,
                            )
                        except Exception as patch_err:
                            logger.warning('Не удалось синхронизировать сквады после создания', error=patch_err)

                if panel_result is None:
                    raise RuntimeError('Daily canonical panel synchronization was not acknowledged')
                if reset_intent_id is not None:
                    from app.services.paid_traffic_reset_service import deliver_daily_reset

                    await deliver_daily_reset(db, reset_intent_id)
                    await db.refresh(subscription)
                    await db.refresh(user)
            except Exception as e:
                logger.warning('Не удалось обновить Remnawave', error=e)
                from app.services.remnawave_retry_queue import finish_paid_sync

                await finish_paid_sync(db, None, subscription, user)
                # Откат сбросил и связи: уведомления ниже читают тариф
                subscription = await self._reload_daily_subscription(db, charged_subscription_id)

            # Отправляем уведомление администраторам
            try:
                from app.services.subscription_renewal_service import with_admin_notification_service

                await with_admin_notification_service(
                    lambda svc: svc.send_subscription_extension_notification(
                        db,
                        user,
                        subscription,
                        transaction,
                        1,  # 1 день для суточного тарифа
                        old_end_date,
                        new_end_date=subscription.end_date,
                        balance_after=user.balance_kopeks,
                    )
                )
            except Exception as exc:
                logger.warning('Не удалось отправить админ-уведомление о суточном списании', user_id=user.id, exc=exc)

            # Уведомляем пользователя
            if self._bot:
                await self._notify_daily_charge(user, subscription, daily_price)

            return 'charged'

        except BaseException as e:
            await db.rollback()
            if not isinstance(e, Exception):
                raise
            logger.error(
                'Ошибка при списании средств для подписки',
                subscription_id=charged_subscription_id,
                error=e,
                exc_info=True,
            )
            return 'error'

    async def _notify_daily_charge(self, user, subscription, amount_kopeks: int):
        """Уведомляет пользователя о суточном списании."""
        get_texts(getattr(user, 'language', 'ru'))
        amount_rubles = amount_kopeks / 100
        balance_rubles = user.balance_kopeks / 100

        tariff_label = ''
        if settings.is_multi_tariff_enabled() and hasattr(subscription, 'tariff') and subscription.tariff:
            tariff_label = (
                get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
                .t('PAYMENT_NOTICE_010')
                .format(v0=subscription.tariff.name)
            )
        message = (
            get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
            .t('DAILY_NOTICE_000')
            .format(v0=amount_rubles, v1=balance_rubles, v2=tariff_label)
        )

        # Use unified notification delivery service
        try:
            await notification_delivery_service.notify_daily_debit(
                user=user,
                amount_kopeks=amount_kopeks,
                new_balance_kopeks=user.balance_kopeks,
                bot=self._bot,
                telegram_message=message,
            )
        except Exception as e:
            logger.warning('Не удалось отправить уведомление о списании', error=e)

    async def _notify_insufficient_balance(self, user, subscription, required_amount: int):
        """Уведомляет пользователя о недостатке средств."""
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        get_texts(getattr(user, 'language', 'ru'))
        required_rubles = required_amount / 100
        balance_rubles = user.balance_kopeks / 100

        tariff_label = ''
        if settings.is_multi_tariff_enabled() and hasattr(subscription, 'tariff') and subscription.tariff:
            tariff_label = f' «{subscription.tariff.name}»'
        message = (
            get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
            .t('DAILY_NOTICE_001')
            .format(v0=tariff_label, v1=required_rubles, v2=balance_rubles)
        )

        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE).t('BALANCE_TOPUP'),
                        callback_data='menu_balance',
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE).t(
                            'MY_SUBSCRIPTION_BUTTON'
                        ),
                        callback_data='menu_subscription',
                    )
                ],
            ]
        )

        # Use unified notification delivery service
        context = {
            'required_amount': f'{required_rubles:.2f} ₽',
            'current_balance': f'{balance_rubles:.2f} ₽',
        }

        try:
            await notification_delivery_service.send_notification(
                user=user,
                notification_type=NotificationType.DAILY_INSUFFICIENT_FUNDS,
                context=context,
                bot=self._bot,
                telegram_message=message,
                telegram_markup=keyboard,
            )
        except Exception as e:
            logger.warning('Не удалось отправить уведомление о недостатке средств', error=e)

    async def process_traffic_resets(self) -> dict:
        """
        Сбрасывает докупленный трафик у подписок, у которых истёк срок.

        Returns:
            dict: Статистика обработки
        """
        stats = {
            'checked': 0,
            'reset': 0,
            'errors': 0,
        }

        from app.database.models import TrafficPurchase

        try:
            async with AsyncSessionLocal() as db:
                try:
                    # Находим все истекшие докупки
                    now = datetime.now(UTC)
                    query = select(TrafficPurchase).where(TrafficPurchase.expires_at <= now)
                    result = await db.execute(query)
                    expired_purchases = result.scalars().all()
                    stats['checked'] = len(expired_purchases)

                    # Группируем по подпискам для обновления
                    subscriptions_to_update = {}
                    for purchase in expired_purchases:
                        if purchase.subscription_id not in subscriptions_to_update:
                            subscriptions_to_update[purchase.subscription_id] = []
                        subscriptions_to_update[purchase.subscription_id].append(purchase.id)

                    # Удаляем истекшие докупки и обновляем подписки
                    for subscription_id, purchases in subscriptions_to_update.items():
                        try:
                            stats['reset'] += await self._reset_subscription_traffic(db, subscription_id, purchases)
                        except Exception as e:
                            logger.error(
                                'Ошибка сброса трафика подписки',
                                subscription_id=subscription_id,
                                error=e,
                                exc_info=True,
                            )
                            stats['errors'] += 1
                except Exception as e:
                    logger.error('Ошибка при обработке сброса трафика', error=e, exc_info=True)
                    await db.rollback()

        except Exception as e:
            logger.error('Ошибка при получении подписок для сброса трафика', error=e, exc_info=True)

        return stats

    async def _reset_subscription_traffic(
        self, db: AsyncSession, subscription_id: int, expired_purchase_ids: list[int]
    ) -> int:
        """Expire still-due packages and release locks on failure or cancellation."""
        try:
            return await self._expire_traffic_purchases(db, subscription_id, expired_purchase_ids)
        finally:
            # Candidate IDs survive rollback; ORM instances from the batch scan
            # would expire and break processing of the next subscription.
            await db.rollback()

    async def _expire_traffic_purchases(
        self, db: AsyncSession, subscription_id: int, expired_purchase_ids: list[int]
    ) -> int:
        from app.database.models import TrafficPurchase
        from app.services.traffic_accounting import AccountingConflict
        from app.services.traffic_accounting_service import refresh_managed_account

        # Acquire the accounting/grace lease before the subscription row lock.
        # A migrating account must never fall back to legacy destructive resets.
        candidate = await db.get(Subscription, subscription_id)
        mode = getattr(candidate, 'traffic_accounting_mode', None)
        if mode == 'migrating':
            raise AccountingConflict('Traffic accounting migration is not complete')
        managed = mode == 'managed'
        if managed:
            await refresh_managed_account(db, candidate)

        # Получаем подписку вместе с тарифом — тариф нужен для определения
        # стратегии сброса панели (выравнивание докупки)
        subscription_query = (
            select(Subscription)
            .where(Subscription.id == subscription_id)
            .options(selectinload(Subscription.tariff))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        subscription_result = await db.execute(subscription_query)
        subscription = subscription_result.scalar_one_or_none()

        if not subscription:
            return 0

        current_mode = getattr(subscription, 'traffic_accounting_mode', None)
        if current_mode == 'migrating' or (current_mode == 'managed' and not managed):
            # Migration won the race after our initial read. Retry with the proper
            # lease order instead of acquiring grace while holding Subscription.
            raise AccountingConflict('Traffic accounting mode changed during expiry')

        # The scan is only a candidate list. A purchase, renewal or another
        # expiration worker may have changed both the totals and these rows.
        # Serialize with add_subscription_traffic / renewal on Subscription,
        # then recheck ownership, existence, expiry and amount under that lock.
        expired_result = await db.execute(
            select(TrafficPurchase)
            .where(
                TrafficPurchase.id.in_(expired_purchase_ids),
                TrafficPurchase.subscription_id == subscription_id,
                TrafficPurchase.expires_at <= datetime.now(UTC),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        expired_purchases = expired_result.scalars().all()
        if not expired_purchases:
            return 0

        if not subscription.traffic_limit_gb:
            # Безлимитный тариф: пакет ждал возврата на лимитный и истёк. В лимите его
            # не было, менять в подписке и в панели нечего.
            for purchase in expired_purchases:
                await db.delete(purchase)
            await db.commit()
            return len(expired_purchases)

        # Считаем сколько ГБ нужно убрать
        total_expired_gb = sum(p.traffic_gb for p in expired_purchases)
        old_limit = subscription.traffic_limit_gb
        old_purchased = subscription.purchased_traffic_gb or 0

        # КРИТИЧЕСКАЯ ПРОВЕРКА: защита от некорректных данных
        if total_expired_gb > old_purchased:
            logger.error(
                '⚠️ ОШИБКА ДАННЫХ: подписка истекает ГБ, но purchased_traffic_gb ГБ. Сбрасываем только ГБ.',
                subscription_id=subscription.id,
                total_expired_gb=total_expired_gb,
                old_purchased=old_purchased,
                old_purchased_2=old_purchased,
            )
            total_expired_gb = old_purchased

        # Рассчитываем базовый лимит тарифа (без докупок)
        base_limit = old_limit - old_purchased

        # Получаем базовый лимит из тарифа для проверки
        if subscription.tariff_id:
            from app.database.crud.tariff import get_tariff_by_id

            tariff = await get_tariff_by_id(db, subscription.tariff_id)
            if tariff:
                tariff_base_limit = tariff.traffic_limit_gb or 0
                # Проверяем, что базовый лимит не отрицательный
                if base_limit < 0:
                    logger.warning(
                        '⚠️ Базовый лимит отрицательный для подписки ГБ. Используем лимит из тарифа: ГБ',
                        subscription_id=subscription.id,
                        base_limit=base_limit,
                        tariff_base_limit=tariff_base_limit,
                    )
                    base_limit = tariff_base_limit

        # Защита от отрицательного базового лимита
        base_limit = max(0, base_limit)

        # Рассчитываем новый лимит
        new_purchased = old_purchased - total_expired_gb
        new_limit = base_limit + new_purchased

        # Двойная защита: новый лимит не может быть меньше базового
        if new_limit < base_limit:
            logger.error(
                '⚠️ КРИТИЧЕСКАЯ ОШИБКА: новый лимит ( ГБ) меньше базового ( ГБ). Устанавливаем базовый лимит.',
                new_limit=new_limit,
                base_limit=base_limit,
            )
            new_limit = base_limit
            new_purchased = 0

        new_limit = max(0, new_limit)
        new_purchased = max(0, new_purchased)

        # ВЫРАВНИВАНИЕ: не роняем лимит, пока панель сама не обнулит used. Иначе на
        # тарифах с периодическим сбросом панели (MONTH/MONTH_ROLLING/DAY/WEEK) падение
        # лимита докупки попадает в середину цикла, used ещё высокий → панель режет
        # активного юзера. Откладываем понижение до естественного сброса панели — тогда
        # лимит и used обнуляются согласованно, без окна-режа и без лишнего сброса.
        # (Для NO_RESET панель used не сбросит — там лимит роняем сразу, а used добиваем
        # страховкой-clamp ниже.)
        if not managed and await self._should_defer_limit_drop(db, subscription, new_limit, expired_purchases):
            logger.info(
                '⏸️ Понижение лимита докупки отложено: ждём периодический сброс used панелью',
                subscription_id=subscription.id,
                user_id=subscription.user_id,
                new_limit_gb=new_limit,
                current_limit_gb=old_limit,
            )
            return 0

        # Удаляем истекшие записи
        for purchase in expired_purchases:
            await db.delete(purchase)

        # Обновляем подписку
        subscription.traffic_limit_gb = max(0, new_limit)
        subscription.purchased_traffic_gb = max(0, new_purchased)

        # Проверяем, остались ли активные докупки
        now = datetime.now(UTC)
        remaining_query = (
            select(TrafficPurchase)
            .where(TrafficPurchase.subscription_id == subscription_id)
            .where(TrafficPurchase.expires_at > now)
        )
        remaining_result = await db.execute(remaining_query)
        remaining_purchases = remaining_result.scalars().all()

        if not remaining_purchases:
            # Нет больше активных докупок - сбрасываем дату
            subscription.traffic_reset_at = None
        else:
            # Устанавливаем дату сброса по ближайшей истекающей докупке
            next_expiry = min(p.expires_at for p in remaining_purchases)
            subscription.traffic_reset_at = next_expiry

        subscription.updated_at = datetime.now(UTC)

        await db.commit()

        logger.info(
            '🔄 Сброс истекших докупок трафика',
            subscription_id=subscription.id,
            old_limit=old_limit,
            base_limit=base_limit,
            old_purchased=old_purchased,
            traffic_limit_gb=subscription.traffic_limit_gb,
            base_limit_2=base_limit,
            new_purchased=new_purchased,
            total_expired_gb=total_expired_gb,
            expired_purchases_count=len(expired_purchases),
        )

        # Expiry is already committed. Panel errors must retain a retry, even
        # when the panel service returns None after rolling back the session.
        owner_id = subscription.user_id
        retry_needed = False
        reset_required = False
        reset_reason = 'истечение докупленного трафика'
        try:
            from app.services.subscription_service import SubscriptionService

            subscription_service = SubscriptionService()
            updated_user = await subscription_service.update_remnawave_user(db, subscription)
            await db.refresh(subscription)
            if updated_user is None:
                retry_needed = True
            else:
                # Preserve the existing NO_RESET / overdue-package clamp policy.
                # Periodic resets still defer the limit drop above.
                new_limit_gb = subscription.traffic_limit_gb or 0
                if (
                    not managed
                    and new_limit_gb > 0
                    and updated_user.used_traffic_bytes > subscription_service._gb_to_bytes(new_limit_gb)
                ):
                    reset_required = True
                    reset_result = await subscription_service.update_remnawave_user(
                        db, subscription, reset_traffic=True, reset_reason=reset_reason
                    )
                    if reset_result is None:
                        retry_needed = True
                    else:
                        # The panel confirmed the reset. A later local DB error
                        # must not replay it and erase newly consumed traffic.
                        reset_required = False
                        subscription.traffic_used_gb = 0.0
                        await db.commit()
        except Exception as e:
            retry_needed = True
            logger.warning('Не удалось синхронизировать с RemnaWave после сброса трафика', error=e)

        if retry_needed:
            from app.services.remnawave_retry_queue import remnawave_retry_queue

            remnawave_retry_queue.enqueue(
                subscription_id=subscription_id,
                user_id=owner_id,
                action='update',
                reset_traffic=reset_required,
                reset_reason=reset_reason if reset_required else None,
            )
            # Queue the scalar IDs before touching a possibly aborted session.
            await db.rollback()
        await db.refresh(subscription)

        # Уведомляем пользователя
        if self._bot and subscription.user_id:
            user = await get_user_by_id(db, subscription.user_id)
            if user:
                await self._notify_traffic_reset(user, subscription, total_expired_gb)

        return len(expired_purchases)

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        """Гарантирует tz-aware UTC (на случай naive datetime из БД)."""
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    async def _should_defer_limit_drop(
        self,
        db: AsyncSession,
        subscription: Subscription,
        new_limit_gb: int,
        expired_purchases: list,
    ) -> bool:
        """Нужно ли отложить понижение лимита докупки до сброса used панелью.

        True — если падение лимита прямо сейчас загонит активного юзера за лимит
        (used > нового лимита), а панель сама обнулит used позже (MONTH/MONTH_ROLLING/
        DAY/WEEK). Тогда ждём естественного сброса панели: лимит и used обнулятся
        согласованно, без окна-режа и без лишнего сброса посреди цикла.

        False — для NO_RESET (панель used не сбрасывает, это делает бот), для безлимита,
        если used неизвестен, и если докупка просрочена дольше grace (защита от вечного
        откладывания при рассинхроне стратегий бота и панели).
        """
        if new_limit_gb <= 0:
            return False  # безлимит — за лимит не уйти

        from app.services.panel_sync.traffic_strategy import counter_resets_periodically

        # MONTH_PAID_PERIOD: панель держит NO_RESET, но счётчик на границе периода обнуляет бот.
        if not counter_resets_periodically(subscription.tariff):
            return False  # счётчик сам не обнулится — откладывать бессмысленно

        # Защита от вечного откладывания: если докупка просрочена дольше одного
        # цикла сброса (с запасом), не ждём больше — понижаем лимит, used добьёт clamp.
        now = datetime.now(UTC)
        anchors = [self._as_utc(p.expires_at) for p in expired_purchases if getattr(p, 'expires_at', None)]
        if anchors and (now - max(anchors)) > timedelta(days=40):
            logger.warning(
                '⚠️ Докупка просрочена >40д, а used не сброшен панелью — понижаем лимит без откладывания',
                subscription_id=subscription.id,
                user_id=subscription.user_id,
            )
            return False

        used_gb = await self._get_panel_used_gb(db, subscription)
        if used_gb is None:
            return False  # used неизвестен — применяем понижение, страховка-clamp разрулит
        return used_gb > new_limit_gb

    async def _get_panel_used_gb(self, db: AsyncSession, subscription: Subscription) -> float | None:
        """Текущий израсходованный трафик из панели в ГБ. None — если узнать не удалось."""
        from app.services.traffic_package_usage import read_panel_used_gb

        return await read_panel_used_gb(db, subscription)

    async def _notify_traffic_reset(self, user: User, subscription: Subscription, reset_gb: int):
        """Уведомляет пользователя о сбросе докупленного трафика."""
        tariff_label = ''
        if settings.is_multi_tariff_enabled() and hasattr(subscription, 'tariff') and subscription.tariff:
            tariff_label = (
                get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
                .t('PAYMENT_NOTICE_010')
                .format(v0=subscription.tariff.name)
            )
        message = (
            get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
            .t('DAILY_NOTICE_002')
            .format(v0=reset_gb, v1=tariff_label, v2=subscription.traffic_limit_gb)
        )

        context = {
            'reset_gb': reset_gb,
            'current_limit_gb': subscription.traffic_limit_gb,
        }

        # Use unified notification delivery service
        try:
            await notification_delivery_service.send_notification(
                user=user,
                notification_type=NotificationType.TRAFFIC_RESET,
                context=context,
                bot=self._bot,
                telegram_message=message,
            )
        except Exception as e:
            logger.warning('Не удалось отправить уведомление о сбросе трафика', error=e)

    async def _lift_panel_traffic_limit(self, db: AsyncSession, subscription: Subscription) -> None:
        """Снять с аккаунта в панели статус «трафик исчерпан» после оплаты новых суток.

        Правило общее для всех потоков суточной оплаты — см. ``traffic_reset_policy``.
        """
        from app.services.subscription_service import SubscriptionService

        await lift_panel_traffic_limit(db, subscription, service=SubscriptionService())

    async def _can_resume_disabled(self, db, subscription) -> bool:
        """Хватает ли баланса, чтобы возобновить остановленную суточную подписку.

        Выборка пропускает всех с положительным балансом; без этой проверки подписка
        с балансом меньше цены суток на каждом цикле включалась и тут же снова
        выключалась. Пока оплаченные сутки не кончились, возобновление списания не
        требует, поэтому баланс тогда не важен. Цена — та же, что у списания.
        """
        end_date = subscription.end_date
        if end_date is not None:
            if end_date.tzinfo is None:
                end_date = end_date.replace(tzinfo=UTC)
            if end_date > datetime.now(UTC):
                return True

        tariff = subscription.tariff
        if tariff is None:
            return True  # _process_single_charge сообщит об ошибке, как и раньше

        from app.database.models import UserPromoGroup
        from app.services.pricing_engine import PricingEngine

        # Предварительная сверка без блокировки: окончательная — в _process_single_charge
        # под lock_user_for_pricing. Группы загружаются явно: ленивую загрузку в async нельзя.
        user = (
            await db.execute(
                select(User)
                .where(User.id == subscription.user_id)
                .options(
                    selectinload(User.user_promo_groups).selectinload(UserPromoGroup.promo_group),
                    selectinload(User.promo_group),
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if user is None:
            return False
        daily_price = PricingEngine.daily_subscription_price(subscription, tariff, user)
        if daily_price > 0 and user.balance_kopeks < daily_price:
            logger.debug(
                'Суточная подписка не возобновлена: баланса меньше цены суток',
                subscription_id=subscription.id,
                balance_kopeks=user.balance_kopeks,
                daily_price=daily_price,
            )
            return False
        return True

    async def process_auto_resume(self) -> dict:
        """
        Возобновляет DISABLED суточные подписки, у которых появился достаточный баланс.
        Также восстанавливает EXPIRED подписки, ошибочно экспайренные другими системами,
        и LIMITED — те, кого панель зарезала по исчерпанному трафику.
        """
        stats = {'resumed': 0, 'recovered': 0, 'limit_recovered': 0, 'errors': 0}

        try:
            async with AsyncSessionLocal() as db:
                # 1. Возобновление DISABLED подписок (недостаточно средств → баланс пополнен)
                try:
                    disabled_subs = await get_disabled_daily_subscriptions_for_resume(db)
                    for subscription_id in [item.id for item in disabled_subs]:
                        try:
                            subscription = await self._reload_daily_subscription(db, subscription_id)
                            if not await self._can_resume_disabled(db, subscription):
                                continue
                            # Только активируем — НЕ ставим last_daily_charge_at,
                            # чтобы _process_single_charge корректно его обновил при списании.
                            # Если списание упадёт, подписка останется без last_daily_charge_at
                            # и будет подхвачена на следующем цикле.
                            subscription.status = SubscriptionStatus.ACTIVE.value
                            await db.commit()
                            subscription = await self._reload_daily_subscription(db, subscription_id)

                            logger.info(
                                '✅ Суточная подписка возобновлена (DISABLED→ACTIVE, баланс пополнен)',
                                subscription_id=subscription.id,
                                user_id=subscription.user_id,
                            )

                            # Списываем за первые сутки — charge обновит end_date и last_daily_charge_at
                            charge_result = await self._process_single_charge(db, subscription)
                            if charge_result == 'charged':
                                stats['resumed'] += 1
                            elif charge_result == 'error':
                                stats['errors'] += 1
                        except Exception as e:
                            logger.error(
                                'Ошибка возобновления DISABLED подписки',
                                subscription_id=subscription_id,
                                error=e,
                                exc_info=True,
                            )
                            await db.rollback()
                            stats['errors'] += 1
                except Exception as e:
                    logger.error('Ошибка при обработке DISABLED подписок', error=e, exc_info=True)

                # 2. Восстановление EXPIRED подписок (ошибочно экспайрены middleware/CRUD)
                try:
                    expired_subs = await get_expired_daily_subscriptions_for_recovery(db)
                    for subscription_id in [item.id for item in expired_subs]:
                        try:
                            subscription = await self._reload_daily_subscription(db, subscription_id)
                            if not await self._can_resume_disabled(db, subscription):
                                # Синхронизация с панелью пометила остановленную подписку истёкшей.
                                # Возвращаем остановку: включать её до пополнения незачем.
                                subscription.status = SubscriptionStatus.DISABLED.value
                                await db.commit()
                                continue
                            # Восстанавливаем в ACTIVE — charge обновит end_date и last_daily_charge_at
                            subscription.status = SubscriptionStatus.ACTIVE.value
                            await db.commit()
                            subscription = await self._reload_daily_subscription(db, subscription_id)

                            logger.warning(
                                '🔄 Суточная подписка восстановлена (EXPIRED→ACTIVE, ошибочный expire)',
                                subscription_id=subscription.id,
                                user_id=subscription.user_id,
                            )

                            # Списываем за сутки
                            charge_result = await self._process_single_charge(db, subscription)
                            if charge_result == 'charged':
                                stats['recovered'] += 1
                            elif charge_result == 'error':
                                stats['errors'] += 1
                        except Exception as e:
                            logger.error(
                                'Ошибка восстановления EXPIRED подписки',
                                subscription_id=subscription_id,
                                error=e,
                                exc_info=True,
                            )
                            await db.rollback()
                            stats['errors'] += 1
                except Exception as e:
                    logger.error('Ошибка при обработке EXPIRED подписок', error=e, exc_info=True)

                # 3. Возврат LIMITED подписок (панель зарезала по исчерпанному трафику).
                # Оплата за новые сутки обнуляет счётчик — значит, и лимит снимается.
                try:
                    limited_subs = await get_limited_daily_subscriptions_for_recovery(db)
                    for subscription_id in [item.id for item in limited_subs]:
                        try:
                            subscription = await self._reload_daily_subscription(db, subscription_id)
                            if not should_reset_traffic_on_daily_charge(subscription.tariff):
                                # Списание счётчик не обнулит: либо это выключено
                                # настройкой (лимит тарифа задуман накопительным),
                                # либо обнуляет сама панель и снимет лимит без нас.
                                # Брать деньги и оставлять человека в лимите нельзя.
                                continue

                            subscription.status = SubscriptionStatus.ACTIVE.value
                            await db.commit()
                            subscription = await self._reload_daily_subscription(db, subscription_id)

                            logger.info(
                                '🔄 Суточная подписка возвращена из лимита трафика (LIMITED→ACTIVE)',
                                subscription_id=subscription.id,
                                user_id=subscription.user_id,
                            )

                            charge_result = await self._process_single_charge(db, subscription)
                            if charge_result == 'charged':
                                # Durable reset delivery also retries LIMITED activation
                                # after its ACK; an ambiguous reset must not be enabled here.
                                stats['limit_recovered'] += 1
                            elif charge_result == 'error':
                                stats['errors'] += 1
                        except Exception as e:
                            logger.error(
                                'Ошибка возврата LIMITED подписки',
                                subscription_id=subscription_id,
                                error=e,
                                exc_info=True,
                            )
                            await db.rollback()
                            stats['errors'] += 1
                except Exception as e:
                    logger.error('Ошибка при обработке LIMITED подписок', error=e, exc_info=True)

        except Exception as e:
            logger.error('Ошибка в process_auto_resume', error=e, exc_info=True)

        return stats

    async def start_monitoring(self):
        """Запускает периодическую проверку суточных подписок и сброса трафика."""
        self._running = True
        interval_minutes = self.get_check_interval_minutes()

        logger.info('🔄 Запуск сервиса суточных подписок', interval_minutes=interval_minutes)

        while self._running:
            try:
                # Восстановление DISABLED/EXPIRED подписок (до основных списаний!)
                resume_stats = await self.process_auto_resume()
                if resume_stats['resumed'] > 0 or resume_stats['recovered'] > 0 or resume_stats['limit_recovered'] > 0:
                    logger.info(
                        '📊 Авто-возобновление завершено',
                        resumed=resume_stats['resumed'],
                        recovered=resume_stats['recovered'],
                        limit_recovered=resume_stats['limit_recovered'],
                        errors=resume_stats['errors'],
                    )

                # Обработка суточных списаний
                stats = await self.process_daily_charges()

                if stats['charged'] > 0 or stats['suspended'] > 0:
                    logger.info(
                        '📊 Суточные списания завершены',
                        stats=stats['checked'],
                        stats_2=stats['charged'],
                        stats_3=stats['suspended'],
                        stats_4=stats['errors'],
                    )

                # Обработка сброса докупленного трафика
                traffic_stats = await self.process_traffic_resets()
                if traffic_stats['reset'] > 0:
                    logger.info(
                        '📊 Сброс трафика завершён',
                        traffic_stats=traffic_stats['checked'],
                        traffic_stats_2=traffic_stats['reset'],
                        traffic_stats_3=traffic_stats['errors'],
                    )
            except Exception as e:
                logger.error('Ошибка в цикле проверки суточных подписок', error=e, exc_info=True)

            await asyncio.sleep(interval_minutes * 60)

    async def start_traffic_reset_monitoring(self):
        """Периодический сброс истёкших докупок трафика БЕЗ суточных списаний.

        Запускается, когда суточные подписки выключены (DAILY_SUBSCRIPTIONS_ENABLED=
        False). Сброс докупленного трафика — общая механика для ЛЮБОЙ установки,
        продающей пакеты ГБ, и не должен зависеть от суточных тарифов. Без этого
        истёкшая докупка роняет лимит резко мимо защиты _reset_subscription_traffic
        (defer + честный сброс used панелью) → активный юзер уходит в минус по
        трафику (60/50), баг #630055.
        """
        self._running = True
        interval_minutes = self.get_check_interval_minutes()
        logger.info(
            '🔄 Запуск сброса докупок трафика (суточные тарифы выключены)',
            interval_minutes=interval_minutes,
        )

        while self._running:
            try:
                traffic_stats = await self.process_traffic_resets()
                if traffic_stats['reset'] > 0:
                    logger.info(
                        '📊 Сброс трафика завершён',
                        traffic_stats=traffic_stats['checked'],
                        traffic_stats_2=traffic_stats['reset'],
                        traffic_stats_3=traffic_stats['errors'],
                    )
            except Exception as e:
                logger.error('Ошибка в цикле сброса докупок трафика', error=e, exc_info=True)

            await asyncio.sleep(interval_minutes * 60)

    def stop_monitoring(self):
        """Останавливает периодическую проверку."""
        self._running = False
        logger.info('⏹️ Сервис суточных подписок остановлен')


# Глобальный экземпляр сервиса
daily_subscription_service = DailySubscriptionService()


__all__ = ['DailySubscriptionService', 'daily_subscription_service']
