"""Automatic subscription purchase from a saved cart after balance top-up."""

from __future__ import annotations

import hashlib
import html
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.subscription import extend_subscription
from app.database.crud.transaction import create_transaction
from app.database.crud.user import subtract_user_balance
from app.database.models import (
    GuestPurchase,
    GuestPurchaseStatus,
    PaymentMethod,
    Subscription,
    SubscriptionStatus,
    TransactionType,
    User,
)
from app.localization.texts import get_texts
from app.services.admin_notification_service import AdminNotificationService
from app.services.autopay_period import resolve_subscription_autopay_period
from app.services.gift_notification_service import (
    resolve_gift_claim_channel,
    send_gift_result_message,
)
from app.services.gift_purchase_service import (
    GiftError,
    GiftFeatureDisabledError,
    GiftInsufficientBalanceError,
    GiftPeriodUnavailableError,
    GiftPriceChangedError,
    GiftPurchaseRestrictedError,
    GiftPurchaseResult,
    GiftTariffUnavailableError,
    purchase_gift_from_balance,
    quote_gift_purchase,
)
from app.services.pricing_engine import PricingEngine, pricing_engine
from app.services.remnawave_retry_queue import finish_paid_sync
from app.services.subscription_checkout_service import clear_subscription_checkout_draft
from app.services.subscription_purchase_service import (
    MiniAppSubscriptionPurchaseService,
    PurchaseBalanceError,
    PurchaseOptionsContext,
    PurchasePricingResult,
    PurchaseSelection,
    PurchaseValidationError,
)
from app.services.subscription_service import SubscriptionService
from app.services.tariff_switch_policy import apply_tariff_traffic_limit
from app.services.traffic_base_grant_service import stage_paid_base_grant
from app.services.traffic_reset_policy import (
    should_reset_traffic_on_daily_charge,
    should_reset_traffic_on_tariff_purchase,
)
from app.services.user_cart_service import cart_saved_at, user_cart_service
from app.utils.formatters import format_days_declension
from app.utils.pricing_utils import format_period_description
from app.utils.subscription_utils import (
    resolve_daily_devices_billing_version,
    resolve_tariff_cart_traffic,
    resolve_tariff_purchase_device_limit,
)
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)


def _format_user_id(user: User) -> str:
    """Format user identifier for logging (supports email-only users)."""
    return str(user.telegram_id) if user.telegram_id else f'email:{user.id}'


async def _notify_email_user_auto_purchase(
    user: User,
    subscription: Subscription | None,
    tariff_name: str | None,
    *,
    renewed: bool,
) -> None:
    """Email/WS-уведомление об автопокупке для юзеров без Telegram (#2952).

    Все user-уведомления в этом сервисе гейтятся ``if bot and user.telegram_id``
    — email-юзеры (авторизация только по email) не узнавали о результате
    автопокупки вообще. Мультиканальный роутер вызываем ТОЛЬКО для юзеров без
    telegram_id: telegram-юзерам сообщение уже отправлено ботом напрямую, а
    роутер сам проверяет email_verified и статус аккаунта. Сбои глотаем —
    подписка уже оформлена, уведомление не должно ронять flow.
    """
    try:
        # Внутри try: чтение атрибута протухшего объекта не должно ронять уже
        # оформленную покупку (#3376).
        if user is None or getattr(user, 'telegram_id', None) or not getattr(user, 'email', None):
            return
        from app.services.notification_delivery_service import (
            NotificationType,
            notification_delivery_service,
        )

        end_date = getattr(subscription, 'end_date', None)
        end_date_str = format_local_datetime(end_date, '%d.%m.%Y') if end_date else ''
        await notification_delivery_service.send_notification(
            user=user,
            notification_type=(
                NotificationType.SUBSCRIPTION_RENEWED if renewed else NotificationType.SUBSCRIPTION_ACTIVATED
            ),
            context={
                'expires_at': end_date_str,
                'new_expires_at': end_date_str,
                'traffic_limit_gb': getattr(subscription, 'traffic_limit_gb', None),
                'device_limit': getattr(subscription, 'device_limit', None),
                'tariff_name': tariff_name or '',
            },
            bot=None,
        )
    except Exception as error:
        logger.error(
            'Не удалось отправить email-уведомление об автопокупке',
            user_id=getattr(user, 'id', None),
            error=error,
        )


@dataclass(slots=True)
class AutoPurchaseContext:
    """Aggregated data prepared for automatic checkout processing."""

    context: PurchaseOptionsContext
    pricing: PurchasePricingResult
    selection: PurchaseSelection
    service: MiniAppSubscriptionPurchaseService


@dataclass(slots=True)
class AutoExtendContext:
    """Data required to automatically extend an existing subscription."""

    subscription: Subscription
    period_days: int
    price_kopeks: int
    description: str
    device_limit: int | None = None
    traffic_limit_gb: int | None = None
    squad_uuid: str | None = None
    consume_promo_offer: bool = False
    tariff_id: int | None = None
    tariff_name: str | None = None
    allowed_squads: list | None = None


async def _prepare_auto_purchase(
    db: AsyncSession,
    user: User,
    cart_data: dict,
) -> AutoPurchaseContext | None:
    """Builds purchase context and pricing for a saved cart."""

    period_days = int(cart_data.get('period_days') or 0)
    if period_days <= 0:
        logger.info(
            '🔁 Автопокупка: у пользователя нет корректного периода в сохранённой корзине',
            format_user_id=_format_user_id(user),
        )
        return None

    # Блокируем user с нужными связями (user_promo_groups) для защиты от TOCTOU,
    # т.к. после db.refresh() в payment-сервисах связи сбрасываются
    from app.database.crud.user import lock_user_for_pricing

    user = await lock_user_for_pricing(db, user.id)

    miniapp_service = MiniAppSubscriptionPurchaseService()
    context = await miniapp_service.build_options(db, user)

    period_config = context.period_map.get(f'days:{period_days}')
    if not period_config:
        logger.warning(
            '🔁 Автопокупка: период дней недоступен для пользователя',
            period_days=period_days,
            format_user_id=_format_user_id(user),
        )
        return None

    traffic_value = cart_data.get('traffic_gb')
    if traffic_value is None:
        traffic_value = (
            period_config.traffic.current_value
            if period_config.traffic.current_value is not None
            else period_config.traffic.default_value or 0
        )
    else:
        traffic_value = int(traffic_value)

    devices = int(cart_data.get('devices') or period_config.devices.current or 1)
    servers = list(cart_data.get('countries') or [])
    if not servers:
        servers = list(period_config.servers.default_selection)

    selection = PurchaseSelection(
        period=period_config,
        traffic_value=traffic_value,
        servers=servers,
        devices=devices,
    )

    pricing = await miniapp_service.calculate_pricing(db, context, selection)
    return AutoPurchaseContext(
        context=context,
        pricing=pricing,
        selection=selection,
        service=miniapp_service,
    )


def _safe_int(value: object | None, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


async def _delete_cart_for_subscription(user_id: int, cart_data: dict) -> bool:
    """Remove only the processed saved revision, preserving newer cart aliases."""
    return await user_cart_service.delete_processed_cart(user_id, cart_data)


async def _prepare_auto_extend_context(
    db: AsyncSession,
    user: User,
    cart_data: dict,
) -> AutoExtendContext | None:
    from app.database.crud.subscription import get_subscription_by_user_id

    saved_subscription_id = cart_data.get('subscription_id')

    if settings.is_multi_tariff_enabled():
        from app.database.crud.subscription import (
            get_active_subscriptions_by_user_id,
            get_subscription_by_id_for_user,
        )

        if saved_subscription_id is not None:
            parsed_sub_id = _safe_int(saved_subscription_id)
            subscription = await get_subscription_by_id_for_user(db, parsed_sub_id, user.id) if parsed_sub_id else None
            if subscription is None and parsed_sub_id:
                logger.warning(
                    'Автопокупка: subscription_id из корзины не найден у пользователя, '
                    'НЕ используем эвристику (cart привязан к конкретной подписке)',
                    saved_subscription_id=parsed_sub_id,
                    user_id=user.id,
                )
                return None
        else:
            active_subs = await get_active_subscriptions_by_user_id(db, user.id)
            if len(active_subs) == 1:
                subscription = active_subs[0]
            elif len(active_subs) > 1:
                # Multi-tariff: process each subscription with autopay independently
                # The calling code iterates subscriptions_needing_topup which already
                # selects the specific subscription. This fallback means we're in a
                # context without explicit subscription — pick the one with autopay enabled.
                autopay_subs = [s for s in active_subs if getattr(s, 'autopay_enabled', False)]
                if len(autopay_subs) == 1:
                    subscription = autopay_subs[0]
                elif autopay_subs:
                    # Multiple with autopay — log and pick most urgent (fewest days left)
                    subscription = min(autopay_subs, key=lambda s: s.days_left)
                    logger.info(
                        'Multi-tariff: multiple autopay subscriptions, processing most urgent',
                        user_id=user.id,
                        selected_sub_id=subscription.id,
                        days_left=subscription.days_left,
                    )
                else:
                    logger.warning(
                        'Multi-tariff: multiple active subscriptions but none with autopay enabled',
                        user_id=user.id,
                        count=len(active_subs),
                    )
                    return None
            else:
                subscription = None
    else:
        subscription = await get_subscription_by_user_id(db, user.id)
        if subscription is not None and saved_subscription_id is not None:
            parsed_sub_id = _safe_int(saved_subscription_id, subscription.id)
            if parsed_sub_id != subscription.id:
                logger.warning(
                    '🔁 Автопокупка: сохранённая подписка не совпадает с текущей у пользователя',
                    saved_subscription_id=parsed_sub_id,
                    subscription_id=subscription.id,
                    format_user_id=_format_user_id(user),
                )
                return None

    if subscription is None:
        logger.info(
            '🔁 Автопокупка: у пользователя нет активной подписки для продления', format_user_id=_format_user_id(user)
        )
        return None

    from sqlalchemy.orm import selectinload

    from app.database.crud.user import lock_user_for_pricing

    user = await lock_user_for_pricing(db, user.id)
    subscription = await db.scalar(
        select(Subscription)
        .where(Subscription.id == subscription.id, Subscription.user_id == user.id)
        .options(selectinload(Subscription.tariff))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if subscription is None or user.restriction_subscription:
        return None
    # Поиск подписки выше мог закоммитить (гасит только что истёкшую) и отпустить кошелёк:
    # параллельный вебхук с этой же корзиной успел бы продлить её между проверками.
    if await _paid_since_cart_saved(db, user, cart_data, 'extend'):
        return None

    # Block auto-renewal of classic subscriptions when tariff mode is enabled
    if settings.is_tariffs_mode() and not subscription.tariff_id:
        logger.info(
            '🔁 Автопокупка: пропускаем классическую подписку без тарифа (режим тарифов включён)',
            format_user_id=_format_user_id(user),
            subscription_id=subscription.id,
        )
        return None

    period_days = _safe_int(cart_data.get('period_days'))

    if period_days <= 0:
        logger.warning(
            '🔁 Автопокупка: некорректное количество дней продления у пользователя',
            period_days=period_days,
            format_user_id=_format_user_id(user),
        )
        return None

    # Fresh pricing via unified PricingEngine (no stale cart prices)
    tariff_id = cart_data.get('tariff_id')
    if tariff_id:
        tariff_id = _safe_int(tariff_id)
        if subscription.tariff_id is not None and subscription.tariff_id != tariff_id:
            logger.warning('Saved renewal tariff no longer matches subscription', subscription_id=subscription.id)
            return None

    # Validate period_days against tariff or global renewal periods
    if tariff_id:
        from app.database.crud.tariff import get_tariff_by_id as _get_tariff

        _tariff = await _get_tariff(db, tariff_id)
        # Operator-deactivated target tariff must not silently keep billing — #595885
        if _tariff is not None and not _tariff.is_active:
            logger.warning(
                '🔁 Автопокупка: целевой тариф отключён администратором — пропускаем',
                tariff_id=tariff_id,
                format_user_id=_format_user_id(user),
            )
            return None
        if _tariff and _tariff.period_prices and not getattr(_tariff, 'is_daily', False):
            available_periods = [int(p) for p in _tariff.period_prices.keys()]
            if period_days not in available_periods:
                logger.warning(
                    '🔁 Автопокупка: period_days из корзины не входит в доступные периоды тарифа',
                    period_days=period_days,
                    available_periods=available_periods,
                    tariff_id=tariff_id,
                    format_user_id=_format_user_id(user),
                )
                return None
    else:
        from app.config import settings as _settings

        available_periods = _settings.get_available_renewal_periods()
        if period_days not in available_periods:
            logger.warning(
                '🔁 Автопокупка: period_days из корзины не входит в доступные периоды продления',
                period_days=period_days,
                available_periods=available_periods,
                format_user_id=_format_user_id(user),
            )
            return None

    from app.services.pricing_engine import pricing_engine as _pricing_engine
    from app.utils.promo_offer import get_user_active_promo_discount_percent

    try:
        pricing = await _pricing_engine.calculate_renewal_price(
            db,
            subscription,
            period_days,
            user=user,
        )
        price_kopeks = pricing.final_total
    except Exception as e:
        logger.error(
            'Автопокупка: ошибка PricingEngine, пропускаем автопродление',
            format_user_id=_format_user_id(user),
            error=str(e),
        )
        return None

    if price_kopeks <= 0 and pricing.original_total <= 0:
        logger.warning(
            '🔁 Автопокупка: некорректная цена продления у пользователя',
            price_kopeks=price_kopeks,
            format_user_id=_format_user_id(user),
        )
        return None

    # Формируем описание с учётом тарифа
    if tariff_id:
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, tariff_id)
        tariff_name = tariff.name if tariff else 'тариф'
        description = (
            cart_data.get('description') or f'Продление тарифа {tariff_name} на {format_days_declension(period_days)}'
        )
    else:
        description = cart_data.get('description') or f'Продление подписки на {format_days_declension(period_days)}'

    device_limit = cart_data.get('device_limit')
    if device_limit is not None:
        device_limit = _safe_int(device_limit, subscription.device_limit)

    traffic_limit_gb = cart_data.get('traffic_limit_gb')
    if traffic_limit_gb is not None:
        traffic_limit_gb = _safe_int(traffic_limit_gb, subscription.traffic_limit_gb or 0)
    if not subscription.is_trial and not tariff_id and 'squad_uuid' not in cart_data:
        # Обычное продление запомнило общий лимит на момент сохранения. С тех пор пакет могли
        # докупить или он истёк: оставляем текущий. Свой пакет заказывает только «простая покупка».
        traffic_limit_gb = None

    squad_uuid = cart_data.get('squad_uuid')
    consume_promo_offer = get_user_active_promo_discount_percent(user) > 0
    allowed_squads = cart_data.get('allowed_squads')

    return AutoExtendContext(
        subscription=subscription,
        period_days=period_days,
        price_kopeks=price_kopeks,
        description=description,
        device_limit=device_limit,
        traffic_limit_gb=traffic_limit_gb,
        squad_uuid=squad_uuid,
        consume_promo_offer=consume_promo_offer,
        tariff_id=tariff_id,
        tariff_name=tariff_name if tariff_id else None,
        allowed_squads=allowed_squads,
    )


def _apply_extension_updates(context: AutoExtendContext) -> None:
    """
    Применяет обновления лимитов подписки (трафик, устройства, серверы, тариф).
    НЕ изменяет is_trial - это делается позже после успешного коммита продления.
    """
    subscription = context.subscription

    # A saved renewal is priced from current paid tariff parameters under lock.
    # Cart snapshots must not restore removed devices or overwrite later topups.
    if not subscription.is_trial and subscription.tariff_id is not None:
        return

    # НЕ обновляем tariff_id здесь — это делает extend_subscription(),
    # чтобы корректно определить is_tariff_change внутри CRUD

    # Обновляем allowed_squads если указаны (заменяем полностью)
    if context.allowed_squads is not None:
        subscription.connected_squads = context.allowed_squads

    # Обновляем лимиты для триальной подписки
    if subscription.is_trial:
        # НЕ удаляем триал здесь! Это будет сделано после успешного extend_subscription()
        # subscription.is_trial = False  # УДАЛЕНО: преждевременное удаление триала
        if context.traffic_limit_gb is not None:
            subscription.traffic_limit_gb = context.traffic_limit_gb
        # При конвертации триала device_limit должен быть не ниже DEFAULT_DEVICE_LIMIT
        if context.device_limit is not None:
            subscription.device_limit = max(
                subscription.device_limit or 0, context.device_limit, settings.DEFAULT_DEVICE_LIMIT
            )
        else:
            subscription.device_limit = max(subscription.device_limit or 0, settings.DEFAULT_DEVICE_LIMIT)
        if context.squad_uuid and context.squad_uuid not in (subscription.connected_squads or []):
            subscription.connected_squads = (subscription.connected_squads or []) + [context.squad_uuid]
    else:
        # Обновляем лимиты для платной подписки
        if context.traffic_limit_gb not in (None, 0):
            # Лимит из корзины — база заказа; докупленные пакеты живут поверх неё.
            subscription.traffic_limit_gb = context.traffic_limit_gb + (subscription.purchased_traffic_gb or 0)
        if context.device_limit is not None and context.device_limit > (subscription.device_limit or 0):
            subscription.device_limit = context.device_limit
        if context.squad_uuid and context.squad_uuid not in (subscription.connected_squads or []):
            subscription.connected_squads = (subscription.connected_squads or []) + [context.squad_uuid]


async def _resolve_extend_traffic_limit_gb(
    db: AsyncSession,
    prepared: AutoExtendContext,
    subscription: Subscription,
    *,
    was_trial: bool,
) -> int | None:
    """Какой traffic_limit_gb передать в extend_subscription при автопродлении.

    Триал→платная: подписка обязана принять лимит трафика ПЛАТНОГО тарифа. Триал нёс
    TRIAL_TRAFFIC_LIMIT_GB, а корзина продления обычно НЕ содержит traffic_limit_gb
    (None), и tariff_id триала часто совпадает с целевым — поэтому без явного
    применения конвертированная платная подписка сохраняла триальный лимит даже на
    безлимитном тарифе (Telegram-репорт #654380: «остаётся 10 ГБ с триала, хотя
    платная безлимит»). Берём лимит из тарифа (в т.ч. 0 = безлимит), но НЕ затираем
    явно заданное в корзине значение (кастомный трафик).
    """
    traffic_limit_gb = prepared.traffic_limit_gb
    if was_trial and traffic_limit_gb is None:
        paid_tariff_id = prepared.tariff_id or subscription.tariff_id
        if paid_tariff_id:
            from app.database.crud.tariff import get_tariff_by_id

            paid_tariff = await get_tariff_by_id(db, paid_tariff_id)
            if paid_tariff is not None:
                traffic_limit_gb = paid_tariff.traffic_limit_gb
    return traffic_limit_gb


async def _reject_unavailable_saved_squads(user: User, squads, bot: Bot | None) -> bool:
    from app.services.checkout_squad_validation import CheckoutSquadsUnavailableError, validate_checkout_squads

    try:
        await validate_checkout_squads(squads)
    except CheckoutSquadsUnavailableError:
        logger.warning('Saved checkout refused because all assigned squads were deleted', user_id=user.id)
        if bot and user.telegram_id:
            try:
                await bot.send_message(
                    chat_id=user.telegram_id,
                    text=get_texts(user.language).t('TARIFF_SERVERS_UNAVAILABLE'),
                )
            except Exception as notification_error:
                logger.warning(
                    'Cannot notify about unavailable checkout squads', error_type=type(notification_error).__name__
                )
        return True
    return False


async def _auto_extend_subscription(
    db: AsyncSession,
    user: User,
    cart_data: dict,
    *,
    bot: Bot | None = None,
) -> bool:
    # Lazy import to avoid circular dependency
    from app.cabinet.routes.websocket import notify_user_subscription_renewed

    try:
        prepared = await _prepare_auto_extend_context(db, user, cart_data)
    except Exception as error:  # pragma: no cover - defensive logging
        logger.error(
            '❌ Автопокупка: ошибка подготовки данных продления для пользователя',
            format_user_id=_format_user_id(user),
            error=error,
            exc_info=True,
        )
        return False

    if prepared is None:
        return False

    if prepared.price_kopeks > 0 and user.balance_kopeks < prepared.price_kopeks:
        logger.info(
            '🔁 Автопокупка: у пользователя недостаточно средств для продления (<)',
            format_user_id=_format_user_id(user),
            balance_kopeks=user.balance_kopeks,
            price_kopeks=prepared.price_kopeks,
        )
        return False

    subscription = prepared.subscription
    from app.services.cispay_recurrent_guard import require_no_cispay

    try:
        await require_no_cispay(db, user_id=user.id, subscription_id=subscription.id)
    except ValueError:
        await db.commit()
        return False
    conversion_terms = {}
    if subscription.is_trial:
        from app.services.trial_conversion_service import paid_trial_renewal_terms

        try:
            conversion_terms = await paid_trial_renewal_terms(db, subscription, tariff_id=prepared.tariff_id)
        except ValueError:
            await db.rollback()
            return False
        prepared.device_limit = conversion_terms.get('device_limit', prepared.device_limit)
        prepared.traffic_limit_gb = conversion_terms.get('traffic_limit_gb', prepared.traffic_limit_gb)
        prepared.allowed_squads = conversion_terms.get('connected_squads', prepared.allowed_squads)
    effective_squads = prepared.allowed_squads if prepared.allowed_squads is not None else subscription.connected_squads
    if await _reject_unavailable_saved_squads(user, effective_squads, bot):
        return False

    old_end_date = subscription.end_date
    was_trial = subscription.is_trial
    old_tariff_id = subscription.tariff_id
    is_tariff_change = prepared.tariff_id is not None and old_tariff_id != prepared.tariff_id
    user_id = user.id

    try:
        deducted = await subtract_user_balance(
            db,
            user,
            prepared.price_kopeks,
            prepared.description,
            consume_promo_offer=prepared.consume_promo_offer,
            mark_as_paid_subscription=True,
            commit=False,
        )
        if not deducted:
            await db.rollback()
            await db.refresh(user)
            return False

        _apply_extension_updates(prepared)
        conversion_traffic_limit_gb = await _resolve_extend_traffic_limit_gb(
            db, prepared, subscription, was_trial=was_trial
        )
        updated_subscription = await extend_subscription(
            db,
            subscription,
            prepared.period_days,
            remember_purchase_period=True,
            tariff_id=(prepared.tariff_id or subscription.tariff_id) if is_tariff_change or was_trial else None,
            traffic_limit_gb=conversion_traffic_limit_gb if is_tariff_change or was_trial else None,
            device_limit=prepared.device_limit if is_tariff_change or was_trial else None,
            connected_squads=prepared.allowed_squads if was_trial else None,
            paid_trial_conversion=was_trial,
            paid_traffic_reset=(
                was_trial
                or (settings.RESET_TRAFFIC_ON_TARIFF_SWITCH if is_tariff_change else settings.RESET_TRAFFIC_ON_PAYMENT)
            ),
            commit=False,
            paid_period=True,
        )
        if was_trial and subscription.is_trial:
            subscription.is_trial = False
            subscription.status = 'active'
        transaction = await create_transaction(
            db=db,
            user_id=user_id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=prepared.price_kopeks,
            description=prepared.description,
            # Время самой оплаты, а не начала транзакции: по нему отсекают повтор этой же корзины.
            created_at=datetime.now(UTC),
            commit=False,
        )
        await db.commit()
    except BaseException as error:
        await db.rollback()
        if not isinstance(error, Exception):
            raise
        logger.error('Saved renewal failed before commit', user_id=user_id, error=error, exc_info=True)
        await db.refresh(user)
        return False

    from app.database.crud.transaction import emit_transaction_side_effects

    await emit_transaction_side_effects(
        db,
        transaction,
        user_id=user_id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        amount_kopeks=prepared.price_kopeks,
        description=prepared.description,
        payment_method=PaymentMethod.BALANCE,
    )

    subscription_service = SubscriptionService()
    # Сброс трафика: при смене тарифа — по RESET_TRAFFIC_ON_TARIFF_SWITCH, при оплате — по RESET_TRAFFIC_ON_PAYMENT
    if was_trial:
        should_reset_traffic = True
    elif is_tariff_change:
        should_reset_traffic = settings.RESET_TRAFFIC_ON_TARIFF_SWITCH
    else:
        should_reset_traffic = settings.RESET_TRAFFIC_ON_PAYMENT
    sync = {
        'reset_traffic': should_reset_traffic,
        'reset_reason': 'смена тарифа' if is_tariff_change else 'продление подписки',
    }
    synced = None
    try:
        synced = await subscription_service.update_remnawave_user(db, updated_subscription, sync_squads=True, **sync)
    except Exception as error:  # pragma: no cover - defensive logging
        logger.error(
            '⚠️ Автопокупка: не удалось обновить RemnaWave пользователя после продления',
            format_user_id=_format_user_id(user),
            error=error,
        )
    await finish_paid_sync(db, synced, updated_subscription, user, **sync)

    await _delete_cart_for_subscription(user.id, cart_data)
    await clear_subscription_checkout_draft(user.id)

    texts = get_texts(getattr(user, 'language', 'ru'))
    period_label = format_period_description(
        prepared.period_days,
        getattr(user, 'language', 'ru'),
    )
    new_end_date = updated_subscription.end_date
    end_date_label = format_local_datetime(new_end_date, '%d.%m.%Y %H:%M')

    # Уведомление администраторам (не зависит от наличия bot)
    try:
        from app.services.subscription_renewal_service import with_admin_notification_service

        await with_admin_notification_service(
            lambda svc: svc.send_subscription_extension_notification(
                db,
                user,
                updated_subscription,
                transaction,
                prepared.period_days,
                old_end_date,
                new_end_date=new_end_date,
                balance_after=user.balance_kopeks,
            )
        )
    except Exception as error:  # pragma: no cover - defensive logging
        logger.error(
            '⚠️ Автопокупка: не удалось уведомить администраторов о продлении пользователя',
            format_user_id=_format_user_id(user),
            error=error,
        )

    # Send user notification only for Telegram users
    if bot and user.telegram_id and settings.is_notifications_enabled():
        try:
            auto_message = texts.t('AUTO_PURCHASE_SUBSCRIPTION_EXTENDED').format(period=period_label)
            if settings.is_multi_tariff_enabled() and prepared.tariff_name:
                auto_message += (
                    get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
                    .t('PAYMENT_NOTICE_010')
                    .format(v0=prepared.tariff_name)
                )
            details_message = texts.t('AUTO_PURCHASE_SUBSCRIPTION_EXTENDED_DETAILS').format(date=end_date_label)
            hint_message = texts.t('AUTO_PURCHASE_SUBSCRIPTION_HINT')

            full_message = '\n\n'.join(
                part.strip() for part in [auto_message, details_message, hint_message] if part and part.strip()
            )

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=texts.t('MY_SUBSCRIPTION_BUTTON'),
                            callback_data='menu_subscription',
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON'),
                            callback_data='back_to_menu',
                        )
                    ],
                ]
            )

            await bot.send_message(
                chat_id=user.telegram_id,
                text=full_message,
                reply_markup=keyboard,
                parse_mode='HTML',
            )
        except Exception as error:  # pragma: no cover - defensive logging
            logger.error(
                '⚠️ Автопокупка: не удалось уведомить пользователя о продлении',
                telegram_id=user.telegram_id or user.id,
                error=error,
            )

    # Конвертация триала в платную — это первая активация, а не продление
    # (email иначе получил бы «Подписка продлена» вместо «активирована», #2952).
    await _notify_email_user_auto_purchase(user, updated_subscription, prepared.tariff_name, renewed=not was_trial)

    logger.info(
        '✅ Автопокупка: подписка продлена на дней для пользователя',
        period_days=prepared.period_days,
        format_user_id=_format_user_id(user),
    )

    # Send WebSocket notification to cabinet frontend
    try:
        await notify_user_subscription_renewed(
            user_id=user.id,
            subscription_id=subscription.id if subscription else None,
            new_expires_at=new_end_date,
            amount_kopeks=prepared.price_kopeks,
        )
    except Exception as ws_error:
        logger.warning(
            '⚠️ Автопокупка: не удалось отправить WS уведомление о продлении',
            format_user_id=_format_user_id(user),
            ws_error=ws_error,
        )

    return True


def _saved_tariff_checkout_external_id(user_id: int, cart_data: dict) -> str:
    checkout_id = cart_data.get('tariff_checkout_id') or {
        key: cart_data.get(key)
        for key in ('tariff_id', 'period_days', 'subscription_id', 'custom_traffic_gb', 'traffic_limit_gb')
    }
    checkout_hash = hashlib.sha256(json.dumps(checkout_id, sort_keys=True).encode()).hexdigest()
    return f'tariff-cart:{user_id}:{checkout_hash}'


async def _tariff_copy_fits_limit(db: AsyncSession, user_id: int, copy_key: str | None) -> bool:
    """Корзина новой копии тарифа — в пределах MAX_ACTIVE_SUBSCRIPTIONS, до списания."""
    if not copy_key:
        return True
    from app.database.crud.subscription import TariffCopyLimitError, ensure_new_tariff_copy_allowed

    try:
        await ensure_new_tariff_copy_allowed(db, user_id, copy_key)
    except TariffCopyLimitError as error:
        logger.warning(
            'Saved tariff copy cart exceeds the subscription limit',
            user_id=user_id,
            max_subscriptions=error.max_subscriptions,
        )
        return False
    return True


async def _settle_packages(db: AsyncSession, user: User, subscription) -> bool | None:
    """Учёт пакетов перед сменой тарифа: True — начать заново, None — отказ до списания."""
    from app.services.traffic_purchase_service import settle_packages_before_switch

    user_id, subscription_id = user.id, subscription.id
    try:
        return await settle_packages_before_switch(db, subscription)
    except Exception as error:
        logger.warning(
            'Автопокупка: учёт докупленного трафика недоступен, покупка отложена',
            user_id=user_id,
            subscription_id=subscription_id,
            error=error,
        )
        return None


async def _auto_purchase_tariff(
    db: AsyncSession,
    user: User,
    cart_data: dict,
    *,
    bot: Bot | None = None,
    checkout_identity: dict | None = None,
) -> bool:
    """Автоматическая покупка периодного тарифа из сохранённой корзины."""
    # Lazy imports to avoid circular dependency
    from app.cabinet.routes.websocket import (
        notify_user_subscription_activated,
        notify_user_subscription_renewed,
    )
    from app.database.crud.server_squad import get_all_server_squads
    from app.database.crud.subscription import (
        create_paid_subscription,
        extend_subscription,
        get_subscription_by_user_id,
    )
    from app.database.crud.tariff import get_tariff_by_id
    from app.database.crud.transaction import create_transaction
    from app.database.crud.user import subtract_user_balance
    from app.database.models import PaymentMethod, Transaction, TransactionType

    device_checkout = cart_data.get('selected_device_limit') is not None
    if device_checkout and not settings.is_tariffs_mode():
        return False
    tariff_id = _safe_int(cart_data.get('tariff_id'))
    period_days = _safe_int(cart_data.get('period_days'))

    if not tariff_id or period_days <= 0:
        logger.warning(
            '🔁 Автопокупка тарифа: некорректные данные корзины для пользователя',
            format_user_id=_format_user_id(user),
            tariff_id=tariff_id,
            period_days=period_days,
        )
        return False

    tariff = await get_tariff_by_id(db, tariff_id)
    # Capture name before any db.commit() can expire the ORM object
    tariff_name_for_label = tariff.name if tariff else None
    if not tariff or not tariff.is_active:
        logger.warning(
            '🔁 Автопокупка тарифа: тариф недоступен для пользователя',
            tariff_id=tariff_id,
            format_user_id=_format_user_id(user),
        )
        return False

    # Validate period_days against tariff's configured periods (prevent arbitrary periods from saved cart)
    is_daily_tariff = getattr(tariff, 'is_daily', False)
    if not is_daily_tariff:
        if tariff.period_prices:
            available_periods = [int(p) for p in tariff.period_prices.keys()]
        else:
            available_periods = []
        custom_days_allowed = (
            hasattr(tariff, 'can_purchase_custom_days')
            and tariff.can_purchase_custom_days()
            and hasattr(tariff, 'get_price_for_custom_days')
            and tariff.get_price_for_custom_days(period_days) is not None
        )
        if period_days not in available_periods and not custom_days_allowed:
            logger.warning(
                '🔁 Автопокупка тарифа: period_days не входит в доступные периоды тарифа',
                tariff_id=tariff_id,
                period_days=period_days,
                available_periods=available_periods,
                format_user_id=_format_user_id(user),
            )
            return False

    try:
        custom_traffic_gb, traffic_limit_gb = resolve_tariff_cart_traffic(tariff, cart_data)
    except ValueError:
        logger.warning('Saved tariff cart traffic is no longer available', user_id=user.id, tariff_id=tariff_id)
        return False

    # Lock user BEFORE price computation to prevent TOCTOU on promo offer
    from app.database.crud.user import lock_user_for_pricing

    # Resolve the source only after acquiring the wallet lock. A concurrent
    # deletion/ownership change may have invalidated an earlier ORM instance.
    user = await lock_user_for_pricing(db, user.id)
    locked_transaction = db.get_transaction()

    # Покупка ещё одной копии тарифа, который у человека уже живёт: продлевать
    # нечего, живые подписки тарифа — не источник покупки.
    copy_key = cart_data.get('copy_key') if settings.is_multi_tariff_enabled() else None

    if settings.is_multi_tariff_enabled():
        from app.database.crud.subscription import get_active_subscriptions_by_user_id

        active_subs = await get_active_subscriptions_by_user_id(db, user.id)
        _cart_sub_id = cart_data.get('subscription_id')
        if _cart_sub_id:
            existing_subscription = next(
                (s for s in active_subs if s.id == int(_cart_sub_id)),
                None,
            )
        elif copy_key:
            existing_subscription = None
        else:
            existing_subscription = next(
                (s for s in active_subs if s.tariff_id == tariff_id),
                None,
            )
    else:
        existing_subscription = await get_subscription_by_user_id(db, user.id)

    if settings.is_multi_tariff_enabled() and existing_subscription is None and not is_daily_tariff:
        from app.database.crud.subscription import get_subscription_by_id_for_user, get_subscription_by_user_and_tariff

        if _cart_sub_id:
            existing_subscription = await get_subscription_by_id_for_user(db, int(_cart_sub_id), user.id)
            if existing_subscription is None:
                logger.warning(
                    'Автопокупка: выбранная подписка не найдена', user_id=user.id, subscription_id=_cart_sub_id
                )
                return False
        elif not copy_key:
            existing_subscription = await get_subscription_by_user_and_tariff(
                db, user.id, tariff_id, include_inactive=True
            )

    if db.get_transaction() is not locked_transaction:
        # Поиск подписки погасил только что истёкшую, закоммитил и отпустил кошелёк: ищем заново под блокировкой.
        return await _auto_purchase_tariff(db, user, cart_data, bot=bot, checkout_identity=checkout_identity)
    if existing_subscription is not None and existing_subscription.tariff_id != tariff_id:
        settled = await _settle_packages(db, user, existing_subscription)
        if settled is None:
            return False
        if settled:
            return await _auto_purchase_tariff(db, user, cart_data, bot=bot, checkout_identity=checkout_identity)

    if copy_key and existing_subscription is not None and not existing_subscription.is_trial:
        # Источник копии — только конвертируемый триал. Живая платная подписка
        # здесь значит устаревшую корзину: продлить её вместо новой копии нельзя.
        logger.warning(
            'Покупка копии тарифа указывает на платную подписку — отказ',
            user_id=user.id,
            subscription_id=existing_subscription.id,
        )
        return False

    if existing_subscription is not None:
        from app.services.cispay_recurrent_guard import require_no_cispay

        try:
            await require_no_cispay(db, user_id=user.id, subscription_id=existing_subscription.id)
        except ValueError:
            await db.commit()
            return False

    if (
        settings.is_multi_tariff_enabled()
        and existing_subscription is not None
        and existing_subscription.tariff_id not in (None, tariff_id)
        and not (device_checkout and existing_subscription.is_trial)
    ):
        logger.warning(
            'Saved checkout source tariff changed; refusing stale purchase',
            user_id=user.id,
            subscription_id=existing_subscription.id,
        )
        return False

    purchase_user_id = user.id
    checkout_external_id = _saved_tariff_checkout_external_id(
        user.id, checkout_identity if checkout_identity is not None else cart_data
    )
    previous = await db.scalar(
        select(Transaction.id).where(
            Transaction.external_id == checkout_external_id,
            Transaction.payment_method == PaymentMethod.BALANCE.value,
        )
    )
    if previous is not None:
        return False

    # The partial unique index includes active, trial and limited rows. Check
    # under the wallet lock, before reserving money for a different source.
    from app.database.crud.subscription import find_tariff_purchase_conflict

    if await find_tariff_purchase_conflict(db, user.id, tariff_id, existing_subscription, as_copy=copy_key is not None):
        logger.warning(
            'Tariff purchase conflicts with another owned subscription', user_id=user.id, tariff_id=tariff_id
        )
        return False
    if not await _tariff_copy_fits_limit(db, user.id, copy_key):
        return False

    from app.services.tariff_switch_policy import paid_to_free_switch_blocked_for

    if await paid_to_free_switch_blocked_for(db, existing_subscription, tariff):
        logger.warning(
            'Free tariff purchase over an active paid subscription refused',
            user_id=user.id,
            subscription_id=existing_subscription.id,
            tariff_id=tariff_id,
        )
        return False

    if device_checkout:
        from types import SimpleNamespace

        from app.database.models import TariffPurchaseIntent
        from app.services.tariff_purchase_devices import DeviceSelectionError
        from app.services.tariff_purchase_quote import (
            PurchaseQuoteError,
            calculate_purchase_quote,
            purchase_fingerprint,
            purchase_quote_terms,
        )

        await db.refresh(tariff, with_for_update={'read': True})
        if not tariff.is_active:
            return False
        parameters = cart_data.get('device_parameters')
        if not isinstance(parameters, dict) or not cart_data.get('tariff_checkout_id'):
            return False
        if (
            parameters.get('tariff_id') != tariff_id
            or parameters.get('period_days') != period_days
            or parameters.get('selected_device_limit') != cart_data['selected_device_limit']
            or parameters.get('traffic_gb') != custom_traffic_gb
        ):
            return False
        try:
            quote = await calculate_purchase_quote(
                tariff,
                user,
                existing_subscription,
                period_days=period_days,
                selected_device_limit=cart_data['selected_device_limit'],
                traffic_gb=custom_traffic_gb,
            )
            if purchase_quote_terms(SimpleNamespace(**parameters), existing_subscription, quote) != cart_data.get(
                'device_quote_terms'
            ):
                return False
        except (PurchaseQuoteError, DeviceSelectionError):
            return False
        if user.restriction_subscription:
            return False
        group = user.get_primary_promo_group()
        if not tariff.is_available_for_promo_group(group.id if group else None):
            return False
        device_limit = quote.devices.effective_limit
        result = quote.pricing
    else:
        # Calculate price via PricingEngine (single source of truth)
        device_limit = resolve_tariff_purchase_device_limit(tariff, existing_subscription)

        result = await pricing_engine.calculate_tariff_purchase_price(
            tariff,
            period_days,
            device_limit=device_limit,
            custom_traffic_gb=custom_traffic_gb,
            user=user,
            **(
                {'daily_devices_billing_version': 1}
                if resolve_daily_devices_billing_version(tariff, existing_subscription, device_limit)
                else {}
            ),
        )
    final_price = result.final_total
    consume_promo = result.promo_offer_discount > 0

    if final_price > 0 and user.balance_kopeks < final_price:
        logger.info(
            '🔁 Автопокупка тарифа: у пользователя недостаточно средств (<)',
            format_user_id=_format_user_id(user),
            balance_kopeks=user.balance_kopeks,
            final_price=final_price,
        )
        return False

    # Save promo offer state before deduction (for restore on failure)
    saved_promo_percent = int(getattr(user, 'promo_offer_discount_percent', 0) or 0) if consume_promo else 0
    saved_promo_source = getattr(user, 'promo_offer_discount_source', None) if consume_promo else None
    saved_promo_expires = getattr(user, 'promo_offer_discount_expires_at', None) if consume_promo else None

    # Получаем список серверов из тарифа
    squads = tariff.allowed_squads or []
    if not squads:
        all_servers, _ = await get_all_server_squads(db, available_only=True)
        squads = [s.squad_uuid for s in all_servers if s.squad_uuid]

    is_tariff_renewal = existing_subscription is not None and existing_subscription.tariff_id == tariff.id
    reset_used_traffic = not is_tariff_renewal or should_reset_traffic_on_tariff_purchase(
        is_tariff_change=False,
        was_trial=existing_subscription.is_trial,
        paid_kopeks=final_price,
    )

    if await _reject_unavailable_saved_squads(user, squads, bot):
        return False

    managed_purchase = getattr(existing_subscription, 'traffic_accounting_mode', None) in ('managed', 'migrating')
    conversion_candidate = None
    if existing_subscription is None:
        from app.database.crud.subscription import resolve_trial_conversion_candidate

        conversion_candidate = await resolve_trial_conversion_candidate(
            db, user.id, tariff.id, as_copy=copy_key is not None
        )
    atomic_purchase = (
        device_checkout
        or managed_purchase
        or bool((existing_subscription and existing_subscription.is_trial) or conversion_candidate)
    )
    # Списываем баланс
    try:
        description = f'Покупка тарифа {tariff.name} на {format_days_declension(period_days)}'
        success = await subtract_user_balance(
            db,
            user,
            final_price,
            description,
            consume_promo_offer=consume_promo,
            mark_as_paid_subscription=True,
            commit=False,
        )
        if not success:
            logger.warning(
                '❌ Автопокупка тарифа: не удалось списать баланс пользователя', format_user_id=_format_user_id(user)
            )
            return False
        transaction = await create_transaction(
            db=db,
            user_id=purchase_user_id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=final_price,
            description=description,
            payment_method=PaymentMethod.BALANCE,
            external_id=checkout_external_id,
            is_completed=False,
            commit=False,
        )
        if not atomic_purchase:
            await db.commit()
        transaction_id = transaction.id
    except Exception as error:
        logger.error(
            '❌ Автопокупка тарифа: ошибка списания баланса пользователя',
            user_id=purchase_user_id,
            error=error,
            exc_info=True,
        )
        await db.rollback()
        return False

    try:
        if existing_subscription:
            # Продлеваем существующую подписку
            # Сохраняем докупленные устройства при продлении того же тарифа
            effective_device_limit = device_limit
            was_trial_conversion = bool(existing_subscription.is_trial)
            if copy_key:
                # Триал становится копией тарифа: ключ — до записи тарифа.
                existing_subscription.copy_key = copy_key
            subscription = await extend_subscription(
                db,
                existing_subscription,
                remember_purchase_period=True,
                days=period_days,
                tariff_id=tariff.id,
                traffic_limit_gb=traffic_limit_gb,
                device_limit=effective_device_limit,
                connected_squads=squads,
                paid_traffic_reset=False,
                reset_used_traffic=reset_used_traffic,
                **({'commit': False} if atomic_purchase else {}),
                paid_period=True,
            )
            if was_trial_conversion:
                subscription.is_trial = False
                subscription.status = 'active'
                if not atomic_purchase:
                    await db.commit()
        else:
            # Создаём новую подписку
            subscription = await create_paid_subscription(
                remember_purchase_period=True,
                db=db,
                user_id=user.id,
                duration_days=period_days,
                traffic_limit_gb=traffic_limit_gb,
                device_limit=device_limit,
                connected_squads=squads,
                tariff_id=tariff.id,
                conversion_trial=conversion_candidate,
                copy_key=copy_key,
                **({'commit': False} if atomic_purchase else {}),
            )
            was_trial_conversion = bool(getattr(subscription, '_converted_from_trial', False))
    except Exception as error:
        logger.error(
            '❌ Автопокупка тарифа: ошибка создания подписки для пользователя',
            format_user_id=_format_user_id(user),
            error=error,
            exc_info=True,
        )
        await db.rollback()
        if atomic_purchase:
            return False  # Debit, product and intent were rolled back together.
        # Refund and release this checkout only in the same committed transaction.
        try:
            from app.database.crud.transaction import emit_transaction_side_effects
            from app.database.crud.user import add_user_balance, get_user_by_id

            user = await get_user_by_id(db, purchase_user_id)
            if not await add_user_balance(db, user, final_price, create_transaction=False, commit=False):
                raise RuntimeError('Compensating refund failed')
            refund_description = 'Возврат: ошибка автопокупки тарифа'
            refund = await create_transaction(
                db,
                purchase_user_id,
                TransactionType.REFUND,
                final_price,
                refund_description,
                commit=False,
            )
            failed_transaction = await db.get(Transaction, transaction_id)
            failed_transaction.external_id = None
            if consume_promo and saved_promo_percent > 0:
                user.promo_offer_discount_percent = saved_promo_percent
                user.promo_offer_discount_source = saved_promo_source
                user.promo_offer_discount_expires_at = saved_promo_expires
            await db.commit()
            await emit_transaction_side_effects(
                db,
                refund,
                amount_kopeks=final_price,
                user_id=purchase_user_id,
                type=TransactionType.REFUND,
                description=refund_description,
            )
        except Exception as refund_error:
            await db.rollback()
            logger.critical(
                'Saved checkout refund failed; further debit blocked',
                user_id=purchase_user_id,
                price_kopeks=final_price,
                refund_error=refund_error,
            )
        return False

    # Complete the reserved payment only after provisioning has persisted.
    from app.database.crud.transaction import emit_transaction_side_effects

    if device_checkout:
        if tariff.is_daily:
            subscription.daily_devices_billing_version = 1
            subscription.last_daily_charge_at = datetime.now(UTC)
            subscription.is_daily_paused = False
        db.add(
            TariffPurchaseIntent(
                user_id=purchase_user_id,
                checkout_id=cart_data['tariff_checkout_id'],
                fingerprint=purchase_fingerprint(parameters),
                parameters=parameters,
                subscription_id=subscription.id,
                transaction_id=transaction.id,
                charged_kopeks=final_price,
            )
        )
    transaction.is_completed = True
    transaction.completed_at = datetime.now(UTC)
    await db.commit()
    await emit_transaction_side_effects(
        db,
        transaction,
        amount_kopeks=final_price,
        user_id=purchase_user_id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        payment_method=PaymentMethod.BALANCE,
        external_id=checkout_external_id,
        description=description,
    )

    # Обновляем Remnawave
    # При продлении того же тарифа решение совпадает с переданным в CRUD.
    sync = {'reset_traffic': reset_used_traffic, 'reset_reason': 'покупка тарифа'}
    synced = None
    try:
        subscription_service = SubscriptionService()
        synced = await subscription_service.create_remnawave_user(db, subscription, **sync)
    except Exception as error:
        logger.warning(
            '⚠️ Автопокупка тарифа: не удалось обновить Remnawave для пользователя',
            format_user_id=_format_user_id(user),
            error=error,
        )
    await finish_paid_sync(db, synced, subscription, user, **sync)

    # Очищаем корзину (per-subscription if subscription_id is in cart)
    await _delete_cart_for_subscription(user.id, cart_data)
    await clear_subscription_checkout_draft(user.id)

    # Снимаем до уведомлений: они не должны влиять на то, что читается дальше (#3376).
    telegram_id = user.telegram_id

    # Уведомление администраторам (не зависит от наличия bot)
    try:
        from app.services.subscription_renewal_service import with_admin_notification_service

        await with_admin_notification_service(
            lambda svc: svc.send_subscription_purchase_notification(
                db,
                user,
                subscription,
                transaction,
                period_days,
                was_trial_conversion,
                purchase_type='renewal' if existing_subscription else 'first_purchase',
            )
        )
    except Exception as error:
        logger.warning(
            '⚠️ Автопокупка тарифа: не удалось уведомить админов о покупке пользователя',
            format_user_id=_format_user_id(user),
            error=error,
        )

    # Send user notification only for Telegram users
    if bot and telegram_id and settings.is_notifications_enabled():
        try:
            texts = get_texts(getattr(user, 'language', 'ru'))
            period_label = format_period_description(period_days, getattr(user, 'language', 'ru'))

            message = texts.t('AUTO_PURCHASE_SUBSCRIPTION_SUCCESS').format(period=period_label)
            if settings.is_multi_tariff_enabled() and tariff_name_for_label:
                message += (
                    get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
                    .t('PAYMENT_NOTICE_010')
                    .format(v0=tariff_name_for_label)
                )

            hint = texts.t('AUTO_PURCHASE_SUBSCRIPTION_HINT')

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=texts.t('MY_SUBSCRIPTION_BUTTON'),
                            callback_data='menu_subscription',
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON'),
                            callback_data='back_to_menu',
                        )
                    ],
                ]
            )

            await bot.send_message(
                chat_id=telegram_id,
                text=f'{message}\n\n{hint}',
                reply_markup=keyboard,
                parse_mode='HTML',
            )
        except Exception as error:
            logger.warning(
                '⚠️ Автопокупка тарифа: не удалось уведомить пользователя',
                telegram_id=telegram_id,
                error=error,
            )

    # Триал→платный = первая активация, не продление (иначе email врёт «продлена»).
    await _notify_email_user_auto_purchase(
        user, subscription, tariff_name_for_label, renewed=bool(existing_subscription) and not was_trial_conversion
    )

    logger.info(
        '✅ Автопокупка тарифа: подписка на тариф (дней) оформлена для пользователя',
        tariff_name=tariff.name,
        period_days=period_days,
        format_user_id=_format_user_id(user),
    )

    # Send WebSocket notification to cabinet frontend
    try:
        if existing_subscription:
            # Renewal of existing subscription
            await notify_user_subscription_renewed(
                user_id=user.id,
                subscription_id=subscription.id if subscription else None,
                new_expires_at=subscription.end_date,
                amount_kopeks=final_price,
            )
        else:
            # New subscription activation
            await notify_user_subscription_activated(
                user_id=user.id,
                subscription_id=subscription.id if subscription else None,
                expires_at=subscription.end_date,
                tariff_name=tariff.name,
            )
    except Exception as ws_error:
        logger.warning(
            '⚠️ Автопокупка тарифа: не удалось отправить WS уведомление',
            format_user_id=_format_user_id(user),
            ws_error=ws_error,
        )

    return True


async def _auto_purchase_daily_tariff(
    db: AsyncSession,
    user: User,
    cart_data: dict,
    *,
    bot: Bot | None = None,
) -> bool:
    """Автоматическая покупка суточного тарифа из сохранённой корзины."""

    # Lazy imports to avoid circular dependency
    from app.cabinet.routes.websocket import (
        notify_user_subscription_activated,
        notify_user_subscription_renewed,
    )
    from app.database.crud.server_squad import get_all_server_squads
    from app.database.crud.subscription import create_paid_subscription, get_subscription_by_user_id
    from app.database.crud.tariff import get_tariff_by_id
    from app.database.crud.transaction import create_transaction
    from app.database.crud.user import subtract_user_balance
    from app.database.models import TransactionType

    tariff_id = _safe_int(cart_data.get('tariff_id'))
    if not tariff_id:
        logger.warning(
            '🔁 Автопокупка суточного тарифа: нет tariff_id в корзине пользователя',
            format_user_id=_format_user_id(user),
        )
        return False

    tariff = await get_tariff_by_id(db, tariff_id)
    if not tariff or not tariff.is_active:
        logger.warning(
            '🔁 Автопокупка суточного тарифа: тариф недоступен для пользователя',
            tariff_id=tariff_id,
            format_user_id=_format_user_id(user),
        )
        return False

    if not getattr(tariff, 'is_daily', False):
        logger.warning(
            '🔁 Автопокупка суточного тарифа: тариф не является суточным для пользователя',
            tariff_id=tariff_id,
            format_user_id=_format_user_id(user),
        )
        return False

    daily_price = getattr(tariff, 'daily_price_kopeks', 0)
    if daily_price <= 0:
        logger.warning(
            '🔁 Автопокупка суточного тарифа: некорректная цена тарифа для пользователя',
            tariff_id=tariff_id,
            format_user_id=_format_user_id(user),
        )
        return False

    # Блокируем пользователя и применяем скидки (group + promo-offer)
    from app.database.crud.user import lock_user_for_pricing

    user = await lock_user_for_pricing(db, user.id)
    locked_transaction = db.get_transaction()

    from app.database.crud.subscription import get_subscription_by_id_for_user, get_subscription_by_user_and_tariff

    # Копия суточного тарифа рядом с живой подпиской того же тарифа.
    copy_key = cart_data.get('copy_key') if settings.is_multi_tariff_enabled() else None
    source_id = _safe_int(cart_data.get('subscription_id'))
    if cart_data.get('subscription_id') is not None:
        existing_subscription = await get_subscription_by_id_for_user(db, source_id, user.id) if source_id else None
        if existing_subscription is None:
            logger.warning('Daily purchase: selected subscription not found', user_id=user.id)
            return False
        if copy_key and not existing_subscription.is_trial:
            logger.warning('Daily copy purchase points at a paid subscription', user_id=user.id)
            return False
    elif copy_key:
        existing_subscription = None
    elif settings.is_multi_tariff_enabled():
        existing_subscription = await get_subscription_by_user_and_tariff(db, user.id, tariff_id)
        if existing_subscription is None:
            existing_subscription = await get_subscription_by_user_and_tariff(
                db, user.id, tariff_id, include_inactive=True
            )
    else:
        existing_subscription = await get_subscription_by_user_id(db, user.id)
    if db.get_transaction() is not locked_transaction:
        # Поиск подписки погасил только что истёкшую, закоммитил и отпустил кошелёк: ищем заново под блокировкой.
        return await _auto_purchase_daily_tariff(db, user, cart_data, bot=bot)
    if existing_subscription is not None:
        from app.services.cispay_recurrent_guard import require_no_cispay

        try:
            await require_no_cispay(db, user_id=user.id, subscription_id=existing_subscription.id)
        except ValueError:
            await db.commit()
            return False
        settled = await _settle_packages(db, user, existing_subscription)
        if settled is None:
            return False
        if settled:
            return await _auto_purchase_daily_tariff(db, user, cart_data, bot=bot)

    if (
        settings.is_multi_tariff_enabled()
        and existing_subscription is not None
        and existing_subscription.tariff_id not in (None, tariff_id)
    ):
        logger.warning(
            'Saved daily checkout source tariff changed; refusing stale purchase',
            user_id=user.id,
            subscription_id=existing_subscription.id,
        )
        return False
    if (
        existing_subscription is not None
        and existing_subscription.tariff_id == tariff.id
        and not existing_subscription.is_trial
        and existing_subscription.is_active
        and not existing_subscription.is_daily_paused
    ):
        logger.info(
            'Daily purchase: selected tariff already active', user_id=user.id, subscription_id=existing_subscription.id
        )
        return False
    from app.database.crud.subscription import find_tariff_purchase_conflict

    if await find_tariff_purchase_conflict(db, user.id, tariff_id, existing_subscription, as_copy=copy_key is not None):
        logger.warning('Daily purchase conflicts with another owned subscription', user_id=user.id, tariff_id=tariff_id)
        return False
    if not await _tariff_copy_fits_limit(db, user.id, copy_key):
        return False
    effective_device_limit = resolve_tariff_purchase_device_limit(tariff, existing_subscription)
    devices_billing_version = resolve_daily_devices_billing_version(
        tariff, existing_subscription, effective_device_limit
    )
    pricing_result = await pricing_engine.calculate_tariff_purchase_price(
        tariff,
        period_days=1,
        device_limit=effective_device_limit,
        user=user,
        **({'daily_devices_billing_version': 1} if devices_billing_version else {}),
    )
    final_price = pricing_result.final_total
    consume_promo = pricing_result.promo_offer_discount > 0

    if final_price > 0 and user.balance_kopeks < final_price:
        logger.info(
            '🔁 Автопокупка суточного тарифа: у пользователя недостаточно средств (<)',
            format_user_id=_format_user_id(user),
            balance_kopeks=user.balance_kopeks,
            final_price=final_price,
        )
        return False

    # Resolve external inputs before staging money. Retain the user lock until
    # the activation and its ledger entry are committed with the wallet change.
    squads = tariff.allowed_squads or []
    if not squads:
        all_servers, _ = await get_all_server_squads(db, available_only=True)
        squads = [s.squad_uuid for s in all_servers if s.squad_uuid]
    if await _reject_unavailable_saved_squads(user, squads, bot):
        return False

    purchase_user_id = user.id
    description = f'Активация суточного тарифа {tariff.name}'
    try:
        if not await subtract_user_balance(
            db,
            user,
            final_price,
            description,
            consume_promo_offer=consume_promo,
            mark_as_paid_subscription=True,
            commit=False,
        ):
            await db.rollback()
            return False
        if existing_subscription:
            subscription = existing_subscription
            was_trial_conversion = bool(subscription.is_trial)
            if copy_key:
                subscription.copy_key = copy_key
            subscription.daily_devices_billing_version = devices_billing_version
            subscription.tariff_id = tariff.id
            await apply_tariff_traffic_limit(db, subscription, tariff)
            subscription.device_limit = effective_device_limit
            subscription.connected_squads = squads
            subscription.status = 'active'
            if subscription.is_trial:
                from app.database.crud.subscription import apply_trial_conversion_defaults

                apply_trial_conversion_defaults(subscription)
            subscription.is_trial = False
            subscription.traffic_used_gb = 0.0
            subscription.end_date = datetime.now(UTC) + timedelta(days=1)
            subscription.pending_panel_expire_at = subscription.end_date
        else:
            subscription = await create_paid_subscription(
                db=db,
                user_id=purchase_user_id,
                duration_days=1,
                traffic_limit_gb=tariff.traffic_limit_gb,
                device_limit=effective_device_limit,
                connected_squads=squads,
                tariff_id=tariff.id,
                commit=False,
                copy_key=copy_key,
            )
            was_trial_conversion = bool(getattr(subscription, '_converted_from_trial', False))
        subscription.last_daily_charge_at = datetime.now(UTC)
        subscription.is_daily_paused = False
        transaction = await create_transaction(
            db=db,
            user_id=purchase_user_id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=final_price,
            description=description,
            commit=False,
        )
        await stage_paid_base_grant(db, subscription, operation_key=f'daily-purchase:{transaction.id}')
        await db.commit()
    except Exception as error:
        await db.rollback()
        # Nothing was committed: a compensating credit would create free money.
        logger.error(
            'Daily auto activation rolled back with its debit and ledger',
            user_id=purchase_user_id,
            error=error,
            exc_info=True,
        )
        return False

    from app.database.crud.transaction import emit_transaction_side_effects
    from app.database.models import PaymentMethod

    await emit_transaction_side_effects(
        db,
        transaction,
        amount_kopeks=final_price,
        user_id=purchase_user_id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        payment_method=PaymentMethod.BALANCE,
        description=description,
    )

    # Обновляем Remnawave
    # При покупке тарифа ВСЕГДА сбрасываем трафик в панели
    try:
        subscription_service = SubscriptionService()
        await subscription_service.create_remnawave_user(
            db,
            subscription,
            reset_traffic=True,
            reset_reason='активация суточного тарифа',
        )
    except Exception as error:
        logger.warning(
            '⚠️ Автопокупка суточного тарифа: не удалось обновить Remnawave для пользователя',
            format_user_id=_format_user_id(user),
            error=error,
        )
        from app.services.remnawave_retry_queue import remnawave_retry_queue

        if hasattr(subscription, 'id') and hasattr(subscription, 'user_id'):
            remnawave_retry_queue.enqueue(
                subscription_id=subscription.id,
                user_id=subscription.user_id,
                action='create',
            )

    # Очищаем корзину (per-subscription if subscription_id is in cart)
    await _delete_cart_for_subscription(user.id, cart_data)
    await clear_subscription_checkout_draft(user.id)

    # Уведомление администраторам (не зависит от наличия bot)
    try:
        from app.services.subscription_renewal_service import with_admin_notification_service

        await with_admin_notification_service(
            lambda svc: svc.send_subscription_purchase_notification(
                db,
                user,
                subscription,
                transaction,
                1,
                was_trial_conversion,
                purchase_type='renewal',
            )
        )
    except Exception as error:
        logger.warning(
            '⚠️ Автопокупка суточного тарифа: не удалось уведомить админов о покупке пользователя',
            format_user_id=_format_user_id(user),
            error=error,
        )

    # Send user notification only for Telegram users
    if bot and user.telegram_id and settings.is_notifications_enabled():
        try:
            texts = get_texts(getattr(user, 'language', 'ru'))

            message = (
                get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
                .t('DAILY_NOTICE_006')
                .format(v0=html.escape(tariff.name), v1=final_price / 100)
            )

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=texts.t('MY_SUBSCRIPTION_BUTTON'),
                            callback_data='menu_subscription',
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON'),
                            callback_data='back_to_menu',
                        )
                    ],
                ]
            )

            await bot.send_message(
                chat_id=user.telegram_id,
                text=message,
                reply_markup=keyboard,
                parse_mode='HTML',
            )
        except Exception as error:
            logger.warning(
                '⚠️ Автопокупка суточного тарифа: не удалось уведомить пользователя',
                telegram_id=user.telegram_id or user.id,
                error=error,
            )

    # Триал→платный = первая активация, не продление (иначе email врёт «продлена»).
    await _notify_email_user_auto_purchase(
        user, subscription, tariff.name, renewed=bool(existing_subscription) and not was_trial_conversion
    )

    logger.info(
        '✅ Автопокупка суточного тарифа: тариф активирован для пользователя',
        tariff_name=tariff.name,
        format_user_id=_format_user_id(user),
    )

    # Send WebSocket notification to cabinet frontend
    try:
        if existing_subscription:
            # Renewal/upgrade of existing subscription
            await notify_user_subscription_renewed(
                user_id=user.id,
                subscription_id=subscription.id if subscription else None,
                new_expires_at=subscription.end_date,
                amount_kopeks=final_price,
            )
        else:
            # New subscription activation
            await notify_user_subscription_activated(
                user_id=user.id,
                subscription_id=subscription.id if subscription else None,
                expires_at=subscription.end_date,
                tariff_name=tariff.name,
            )
    except Exception as ws_error:
        logger.warning(
            '⚠️ Автопокупка суточного тарифа: не удалось отправить WS уведомление',
            format_user_id=_format_user_id(user),
            ws_error=ws_error,
        )

    return True


async def _auto_add_devices(
    db: AsyncSession,
    user: User,
    cart_data: dict,
    *,
    bot: Bot | None = None,
    manual: bool = False,
) -> bool:
    """Auto-purchase devices from saved cart after balance topup."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    from app.database.crud.user import lock_user_for_pricing, subtract_user_balance
    from app.database.models import PaymentMethod
    from app.utils.pricing_utils import apply_percentage_discount

    devices_to_add = _safe_int(cart_data.get('devices_to_add'))
    cart_price_kopeks = _safe_int(cart_data.get('price_kopeks'))

    if devices_to_add <= 0 or cart_price_kopeks <= 0:
        logger.warning(
            '🔁 Автопокупка устройств: некорректные данные корзины для пользователя',
            format_user_id=_format_user_id(user),
            devices_to_add=devices_to_add,
            cart_price_kopeks=cart_price_kopeks,
        )
        return False

    user = await lock_user_for_pricing(db, user.id)

    # Проверяем подписку (with lock to prevent concurrent device modifications)
    _cart_sub_id_devices = _safe_int(cart_data.get('subscription_id'))
    if settings.is_multi_tariff_enabled() and not _cart_sub_id_devices:
        # Legacy carts cannot identify which paid subscription should receive slots.
        await _delete_cart_for_subscription(user.id, cart_data)
        return False
    if settings.is_multi_tariff_enabled() and _cart_sub_id_devices:
        locked_result = await db.execute(
            select(Subscription)
            .where(Subscription.id == _cart_sub_id_devices, Subscription.user_id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    else:
        locked_result = await db.execute(
            select(Subscription)
            .where(Subscription.user_id == user.id)
            .order_by(Subscription.created_at.desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    subscription = locked_result.scalar_one_or_none()
    if not subscription:
        logger.warning('🔁 Автопокупка устройств: у пользователя нет подписки', format_user_id=_format_user_id(user))
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    if subscription.device_limit == 0:
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    if subscription.status not in ('active', 'trial', 'disabled', 'limited', 'ACTIVE', 'TRIAL', 'DISABLED', 'LIMITED'):
        logger.warning(
            '🔁 Автопокупка устройств: подписка пользователя не активна',
            format_user_id=_format_user_id(user),
            subscription_status=subscription.status,
        )
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    # Load tariff for device price and max limit
    tariff = None
    if subscription.tariff_id:
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, subscription.tariff_id)

    if tariff and tariff.device_price_kopeks is not None:
        tariff_device_price = tariff.device_price_kopeks
        tariff_max_device_limit = tariff.max_device_limit
    else:
        tariff_device_price = settings.PRICE_PER_DEVICE
        tariff_max_device_limit = settings.MAX_DEVICES_LIMIT if settings.MAX_DEVICES_LIMIT > 0 else None

    # Block purchase if device price is 0 or negative (purchase unavailable for this tariff)
    if not tariff_device_price or tariff_device_price <= 0:
        logger.warning(
            '🔁 Автопокупка устройств: докупка устройств недоступна для тарифа, корзина удалена',
            format_user_id=_format_user_id(user),
            tariff_id=subscription.tariff_id,
            tariff_device_price=tariff_device_price,
        )
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    # Check max device limit before charging
    old_device_limit = subscription.device_limit or 1
    new_device_limit = old_device_limit + devices_to_add
    if tariff_max_device_limit and new_device_limit > tariff_max_device_limit:
        logger.warning(
            '🔁 Автопокупка устройств: превышен лимит устройств',
            format_user_id=_format_user_id(user),
            current=old_device_limit,
            requested=new_device_limit,
            tariff_max_device_limit=tariff_max_device_limit,
        )
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    # Recompute price fresh under lock (pricing config may have changed since cart was saved)
    devices_price_per_month = devices_to_add * tariff_device_price
    days_left = max(1, math.ceil((subscription.end_date - datetime.now(UTC)).total_seconds() / 86400))
    devices_discount_percent = PricingEngine.get_addon_discount_percent(
        user,
        'devices',
        days_left,
    )
    discounted_per_month, _ = apply_percentage_discount(
        devices_price_per_month,
        devices_discount_percent,
    )
    price_kopeks = int(discounted_per_month * days_left / 30)
    price_kopeks = max(100, price_kopeks)

    if price_kopeks != cart_price_kopeks:
        logger.warning(
            '🔁 Автопокупка устройств: пересчитанная цена отличается от корзины',
            format_user_id=_format_user_id(user),
            cart_price_kopeks=cart_price_kopeks,
            recomputed_price_kopeks=price_kopeks,
            devices_discount_percent=devices_discount_percent,
            days_left=days_left,
        )

    # Проверяем баланс (при 100% скидке — пропускаем)
    if price_kopeks > 0 and user.balance_kopeks < price_kopeks:
        logger.info(
            '🔁 Автопокупка устройств: у пользователя недостаточно средств (<)',
            format_user_id=_format_user_id(user),
            balance_kopeks=user.balance_kopeks,
            price_kopeks=price_kopeks,
        )
        return False

    # Корзину забираем под блокировкой и до списания: второе нажатие её уже не найдёт.
    if not await _delete_cart_for_subscription(user.id, cart_data):
        await db.rollback()
        return False

    # Списываем баланс
    description = f'Покупка {devices_to_add} доп. устройств'
    try:
        success = await subtract_user_balance(
            db,
            user,
            price_kopeks,
            description,
            create_transaction=True,
            payment_method=PaymentMethod.BALANCE,
            transaction_type=TransactionType.SUBSCRIPTION_PAYMENT,
        )
        if not success:
            logger.warning(
                '❌ Автопокупка устройств: не удалось списать баланс пользователя', format_user_id=_format_user_id(user)
            )
            return False
    except Exception as error:
        logger.error(
            '❌ Автопокупка устройств: ошибка списания баланса пользователя',
            format_user_id=_format_user_id(user),
            error=error,
            exc_info=True,
        )
        return False

    # Re-lock subscription after subtract_user_balance committed (released locks)
    user = await lock_user_for_pricing(db, user.id)
    relock_result = await db.execute(
        select(Subscription)
        .where(Subscription.id == subscription.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    subscription = relock_result.scalar_one()

    old_device_limit = subscription.device_limit or 1
    new_device_limit = old_device_limit + devices_to_add

    if subscription.device_limit == 0 or (tariff_max_device_limit and new_device_limit > tariff_max_device_limit):
        # Concurrent modification exceeded limit — refund
        user_refund = await db.execute(
            select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True)
        )
        refund_user = user_refund.scalar_one()
        refund_user.balance_kopeks += price_kopeks
        from app.database.crud.transaction import create_transaction

        await create_transaction(
            db,
            user.id,
            TransactionType.REFUND,
            price_kopeks,
            'Возврат отменённой докупки устройств: условия подписки изменились',
            payment_method=PaymentMethod.BALANCE,
            commit=False,
        )
        await db.commit()
        logger.warning(
            '🔁 Автопокупка устройств: лимит превышен после оплаты, баланс возвращён',
            format_user_id=_format_user_id(user),
        )
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    # Добавляем устройства (under lock)
    subscription.device_limit = new_device_limit

    try:
        await db.commit()
        await db.refresh(subscription)
    except Exception as error:
        logger.error(
            '❌ Автопокупка устройств: ошибка сохранения подписки пользователя',
            format_user_id=_format_user_id(user),
            error=error,
            exc_info=True,
        )
        await db.rollback()
        return False

    # Реактивируем подписку если она была DISABLED/EXPIRED (например, после LIMITED/EXPIRED в RemnaWave)
    from app.database.crud.subscription import reactivate_subscription

    await reactivate_subscription(db, subscription)

    # Синхронизация с RemnaWave
    synced = None
    try:
        subscription_service = SubscriptionService()
        synced = await subscription_service.update_remnawave_user(db, subscription)
        if synced is not None:
            # Явно включаем пользователя на панели (PATCH может не снять LIMITED-статус)
            _panel_user_id = (
                subscription.remnawave_id
                if settings.is_multi_tariff_enabled() and subscription.remnawave_id is not None
                else getattr(user, 'remnawave_id', None)
            )
            if _panel_user_id is not None and subscription.status == 'active':
                await subscription_service.enable_remnawave_user(_panel_user_id)
    except Exception as error:
        logger.warning(
            '⚠️ Автопокупка устройств: не удалось обновить Remnawave для пользователя',
            format_user_id=_format_user_id(user),
            error=error,
        )
    await finish_paid_sync(db, synced, subscription, user)

    logger.info(
        '✅ Автопокупка устройств: пользователь добавил устройства',
        format_user_id=_format_user_id(user),
        devices_to_add=devices_to_add,
        old_device_limit=old_device_limit,
        device_limit=subscription.device_limit,
        price_kopeks=price_kopeks,
    )

    # WebSocket уведомление для кабинета
    try:
        from app.cabinet.routes.websocket import notify_user_devices_purchased

        await notify_user_devices_purchased(
            user_id=user.id,
            devices_added=devices_to_add,
            new_device_limit=subscription.device_limit,
            amount_kopeks=price_kopeks,
        )
    except Exception as ws_error:
        logger.warning('⚠️ Автопокупка устройств: не удалось отправить WebSocket уведомление', ws_error=ws_error)

    # Уведомление пользователю
    if bot and user.telegram_id and settings.is_notifications_enabled():
        texts = get_texts(getattr(user, 'language', 'ru'))
        try:
            message = texts.t(
                'ADDON_PURCHASE_DEVICES_SUCCESS' if manual else 'AUTO_PURCHASE_DEVICES_SUCCESS',
                (
                    (
                        '✅ <b>Устройства добавлены!</b>\n\n'
                        if manual
                        else '✅ <b>Устройства добавлены автоматически!</b>\n\n'
                    )
                    + '📱 Добавлено: {devices_to_add} устройств\n'
                    '📊 Новый лимит: {new_limit} устройств\n'
                    '💰 Списано: {price}'
                ),
            ).format(
                devices_to_add=devices_to_add,
                new_limit=subscription.device_limit,
                price=texts.format_price(price_kopeks),
            )

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=texts.t('MY_SUBSCRIPTION_BUTTON'),
                            callback_data='menu_subscription',
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON'),
                            callback_data='back_to_menu',
                        )
                    ],
                ]
            )

            await bot.send_message(
                chat_id=user.telegram_id,
                text=message,
                reply_markup=keyboard,
                parse_mode='HTML',
            )
        except Exception as error:
            logger.warning(
                '⚠️ Автопокупка устройств: не удалось уведомить пользователя', telegram_id=user.telegram_id, error=error
            )

    # Уведомление админам
    if bot:
        try:
            notification_service = AdminNotificationService(bot)
            await notification_service.send_subscription_update_notification(
                db,
                user,
                subscription,
                'devices',
                old_device_limit,
                subscription.device_limit,
                price_kopeks,
            )
        except Exception as error:
            logger.warning('⚠️ Автопокупка устройств: не удалось уведомить админов', error=error)

    return True


async def _auto_add_traffic(
    db: AsyncSession,
    user: User,
    cart_data: dict,
    *,
    bot: Bot | None = None,
    manual: bool = False,
) -> bool:
    """Auto-purchase traffic from saved cart after balance topup."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    from app.database.crud.subscription import get_subscription_by_user_id
    from app.database.crud.user import lock_user_for_pricing, subtract_user_balance
    from app.database.models import PaymentMethod
    from app.services.traffic_purchase_service import add_subscription_traffic
    from app.utils.pricing_utils import calculate_prorated_price

    traffic_gb = _safe_int(cart_data.get('traffic_gb'))
    cart_price_kopeks = _safe_int(cart_data.get('price_kopeks'))

    if traffic_gb <= 0 or cart_price_kopeks <= 0:
        logger.warning(
            '🔁 Автопокупка трафика: некорректные данные корзины для пользователя',
            format_user_id=_format_user_id(user),
            traffic_gb=traffic_gb,
            cart_price_kopeks=cart_price_kopeks,
        )
        return False

    # Verify subscription
    saved_subscription_id = cart_data.get('subscription_id')

    if settings.is_multi_tariff_enabled():
        from app.database.crud.subscription import get_active_subscriptions_by_user_id

        if saved_subscription_id is not None:
            from app.database.crud.subscription import get_subscription_by_id_for_user

            parsed_sub_id = _safe_int(saved_subscription_id)
            subscription = await get_subscription_by_id_for_user(db, parsed_sub_id, user.id) if parsed_sub_id else None
            if subscription is None and parsed_sub_id:
                logger.warning(
                    'Автопокупка трафика: subscription_id из корзины не найден у пользователя, НЕ используем эвристику',
                    saved_subscription_id=parsed_sub_id,
                    user_id=user.id,
                )
                return False
        else:
            active_subs = await get_active_subscriptions_by_user_id(db, user.id)
            if len(active_subs) == 1:
                subscription = active_subs[0]
            elif len(active_subs) > 1:
                # Autopay preference does not identify the user's traffic checkout.
                logger.warning('Saved traffic cart has no unambiguous subscription', user_id=user.id)
                return False
            else:
                subscription = None
    else:
        subscription = await get_subscription_by_user_id(db, user.id)
    if not subscription:
        logger.warning('🔁 Автопокупка трафика: у пользователя нет подписки', format_user_id=_format_user_id(user))
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    if subscription.status not in ('active', 'trial', 'disabled', 'limited', 'ACTIVE', 'TRIAL', 'DISABLED', 'LIMITED'):
        logger.warning(
            '🔁 Автопокупка трафика: подписка пользователя не активна',
            format_user_id=_format_user_id(user),
            subscription_status=subscription.status,
        )
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    if subscription.is_trial:
        logger.warning('🔁 Автопокупка трафика: у пользователя пробная подписка', format_user_id=_format_user_id(user))
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    if subscription.traffic_limit_gb == 0:
        logger.warning(
            '🔁 Автопокупка трафика: у пользователя уже безлимитный трафик', format_user_id=_format_user_id(user)
        )
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    # Lock user BEFORE price computation to prevent TOCTOU on promo-offer/group discount
    from app.services.traffic_purchase_service import prepare_traffic_purchase

    try:
        subscription, accounting_panel = await prepare_traffic_purchase(db, subscription, requested_gb=traffic_gb)
    except Exception:
        await db.rollback()
        return False

    user = await lock_user_for_pricing(db, user.id)

    # The cart may be older than the current settings: repeat the menu checks and
    # take the price of a currently offered package (never the cart's price).
    from app.database.crud.tariff import get_tariff_by_id
    from app.services.traffic_option_rules import offered_traffic_topup_price, traffic_topup_rejection

    tariff = await get_tariff_by_id(db, subscription.tariff_id) if subscription.tariff_id else None
    rejection = traffic_topup_rejection(subscription, tariff)
    if rejection is not None:
        logger.warning(
            '🔁 Автопокупка трафика: докупка недоступна, корзина удалена',
            format_user_id=_format_user_id(user),
            reason=rejection,
        )
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    base_price = offered_traffic_topup_price(subscription, tariff, traffic_gb)
    if base_price is None:
        logger.warning(
            '🔁 Автопокупка трафика: пакет больше не предлагается, корзина удалена',
            format_user_id=_format_user_id(user),
            traffic_gb=traffic_gb,
        )
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    # Apply traffic discount from promo group
    period_hint_days: int | None = None
    if subscription.end_date:
        days_remaining = (subscription.end_date - datetime.now(UTC)).days
        period_hint_days = days_remaining if days_remaining > 0 else None

    discounted_per_month, _, _ = PricingEngine.calculate_traffic_discount(
        base_price,
        user,
        period_hint_days,
    )

    # Prorate for classic mode (tariff mode uses monthly price as-is)
    is_tariff_mode = settings.is_tariffs_mode() and subscription.tariff_id
    if is_tariff_mode:
        price_kopeks = discounted_per_month
    elif subscription and subscription.end_date:
        price_kopeks, _ = calculate_prorated_price(discounted_per_month, subscription.end_date)
    else:
        price_kopeks = discounted_per_month

    if cart_price_kopeks != price_kopeks:
        logger.warning(
            '🔁 Автопокупка трафика: пересчитанная цена отличается от корзины',
            format_user_id=_format_user_id(user),
            cart_price_kopeks=cart_price_kopeks,
            recomputed_price_kopeks=price_kopeks,
            base_price=base_price,
            discounted_per_month=discounted_per_month,
            period_hint_days=period_hint_days,
        )

    # Verify balance (при 100% скидке — пропускаем)
    if price_kopeks > 0 and user.balance_kopeks < price_kopeks:
        logger.info(
            '🔁 Автопокупка трафика: у пользователя недостаточно средств (<)',
            format_user_id=_format_user_id(user),
            balance_kopeks=user.balance_kopeks,
            price_kopeks=price_kopeks,
        )
        return False

    # Deduct balance
    description = f'Докупка {traffic_gb} ГБ трафика'
    try:
        success = await subtract_user_balance(
            db,
            user,
            price_kopeks,
            description,
            create_transaction=False,
            payment_method=PaymentMethod.BALANCE,
            transaction_type=TransactionType.SUBSCRIPTION_PAYMENT,
            commit=False,
        )
        if not success:
            logger.warning(
                '❌ Автопокупка трафика: не удалось списать баланс пользователя', format_user_id=_format_user_id(user)
            )
            return False
    except Exception as error:
        logger.error(
            '❌ Автопокупка трафика: ошибка списания баланса пользователя',
            format_user_id=_format_user_id(user),
            error=error,
            exc_info=True,
        )
        await db.rollback()
        return False

    # Add traffic
    old_traffic_limit = subscription.traffic_limit_gb or 0
    try:
        await add_subscription_traffic(db, subscription, traffic_gb, panel=accounting_panel, commit=False)
        payment_transaction = await create_transaction(
            db=db,
            user_id=user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=price_kopeks,
            description=description,
            commit=False,
        )
        # Корзину забираем под блокировкой: второе нажатие её уже не найдёт и не спишет.
        if not await _delete_cart_for_subscription(user.id, cart_data):
            await db.rollback()
            return False
        await db.commit()
        await db.refresh(subscription)
    except Exception as error:
        logger.error(
            '❌ Автопокупка трафика: ошибка добавления трафика пользователю',
            format_user_id=_format_user_id(user),
            error=error,
            exc_info=True,
        )
        await db.rollback()

        return False

    from app.services.traffic_purchase_service import finish_traffic_purchase

    await finish_traffic_purchase(db, subscription, payment_transaction)

    # Реактивируем подписку если она была DISABLED/EXPIRED (например, после LIMITED/EXPIRED в RemnaWave)
    from app.database.crud.subscription import reactivate_subscription

    await reactivate_subscription(db, subscription)

    # Sync with RemnaWave
    try:
        subscription_service = SubscriptionService()
        await subscription_service.update_remnawave_user(db, subscription)
        # Явно включаем пользователя на панели (PATCH может не снять LIMITED-статус)
        _panel_user_id = (
            subscription.remnawave_id
            if settings.is_multi_tariff_enabled() and subscription.remnawave_id is not None
            else getattr(user, 'remnawave_id', None)
        )
        if _panel_user_id is not None and subscription.status == 'active':
            await subscription_service.enable_remnawave_user(_panel_user_id)
    except Exception as error:
        logger.warning(
            '⚠️ Автопокупка трафика: не удалось обновить Remnawave для пользователя',
            format_user_id=_format_user_id(user),
            error=error,
        )
        from app.services.remnawave_retry_queue import remnawave_retry_queue

        if hasattr(subscription, 'id') and hasattr(subscription, 'user_id'):
            remnawave_retry_queue.enqueue(
                subscription_id=subscription.id,
                user_id=subscription.user_id,
                action='update',
            )

    logger.info(
        '✅ Автопокупка трафика: пользователь добавил трафик',
        format_user_id=_format_user_id(user),
        traffic_gb=traffic_gb,
        old_traffic_limit=old_traffic_limit,
        traffic_limit_gb=subscription.traffic_limit_gb,
        price_kopeks=price_kopeks,
    )

    # WebSocket notification for cabinet
    try:
        from app.cabinet.routes.websocket import notify_user_traffic_purchased

        await notify_user_traffic_purchased(
            user_id=user.id,
            traffic_gb_added=traffic_gb,
            new_traffic_limit_gb=subscription.traffic_limit_gb or 0,
            amount_kopeks=price_kopeks,
        )
    except Exception as ws_error:
        logger.warning('⚠️ Автопокупка трафика: не удалось отправить WebSocket уведомление', ws_error=ws_error)

    # User notification
    if bot and user.telegram_id and settings.is_notifications_enabled():
        texts = get_texts(getattr(user, 'language', 'ru'))
        try:
            message = texts.t(
                'ADDON_PURCHASE_TRAFFIC_SUCCESS' if manual else 'AUTO_PURCHASE_TRAFFIC_SUCCESS',
                (
                    ('✅ <b>Трафик добавлен!</b>\n\n' if manual else '✅ <b>Трафик добавлен автоматически!</b>\n\n')
                    + '📈 Добавлено: {traffic_gb} ГБ\n'
                    '📊 Новый лимит: {new_limit} ГБ\n'
                    '💰 Списано: {price}'
                ),
            ).format(
                traffic_gb=traffic_gb,
                new_limit=subscription.traffic_limit_gb,
                price=texts.format_price(price_kopeks),
            )

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=texts.t('MY_SUBSCRIPTION_BUTTON'),
                            callback_data='menu_subscription',
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON'),
                            callback_data='back_to_menu',
                        )
                    ],
                ]
            )

            await bot.send_message(
                chat_id=user.telegram_id,
                text=message,
                reply_markup=keyboard,
                parse_mode='HTML',
            )
        except Exception as error:
            logger.warning(
                '⚠️ Автопокупка трафика: не удалось уведомить пользователя', telegram_id=user.telegram_id, error=error
            )

    # Admin notification
    if bot:
        try:
            notification_service = AdminNotificationService(bot)
            await notification_service.send_subscription_update_notification(
                db,
                user,
                subscription,
                'traffic',
                old_traffic_limit,
                subscription.traffic_limit_gb,
                price_kopeks,
            )
        except Exception as error:
            logger.warning('⚠️ Автопокупка трафика: не удалось уведомить админов', error=error)

    return True


async def try_auto_extend_expired_after_topup(
    db: AsyncSession,
    user: User,
    *,
    bot: Bot | None = None,
) -> bool:
    """Renew an opted-in expired subscription; release billing locks on abort."""
    try:
        return await _try_auto_extend_expired_after_topup(db, user, bot=bot)
    except BaseException:
        # Cancellation is not Exception. An interrupted request must not leave
        # a partial debit or locks in the caller's still-open session.
        await db.rollback()
        raise


async def _try_auto_extend_expired_after_topup(
    db: AsyncSession,
    user: User,
    *,
    bot: Bot | None = None,
) -> bool:
    """Try to auto-extend an expired subscription after balance top-up.

    Unlike cart-based auto-purchase, this works without a saved cart.
    It finds the user's expired subscription and attempts to extend it
    with the shortest available period if the balance is sufficient.

    Returns True if the subscription was successfully extended.
    """
    from app.cabinet.routes.websocket import notify_user_subscription_renewed
    from app.database.crud.subscription import get_subscription_by_user_id

    if not user or not getattr(user, 'id', None):
        return False

    if settings.is_multi_tariff_enabled():
        from app.database.crud.subscription import get_all_subscriptions_by_user_id

        all_subs = await get_all_subscriptions_by_user_id(db, user.id)
        expired_subs = [
            s
            for s in all_subs
            if s.status == SubscriptionStatus.EXPIRED.value
            and s.is_trial is False
            and not getattr(s, 'is_daily_tariff', False)
        ]
        if not expired_subs:
            subscription = None
        else:
            # Pick the most recently expired -- most likely what user wants to renew
            subscription = max(expired_subs, key=lambda s: s.end_date or datetime.min.replace(tzinfo=UTC))
    else:
        subscription = await get_subscription_by_user_id(db, user.id)
    if subscription is None:
        logger.debug(
            '🔄 Автопродление expired: у пользователя нет подписки',
            format_user_id=_format_user_id(user),
        )
        return False

    # Only process expired subscriptions (not trial, not disabled)
    # NULL-safe: is_trial can be None in legacy rows — treat as trial
    if subscription.status != SubscriptionStatus.EXPIRED.value:
        return False
    if subscription.is_trial is not False:
        return False
    # Daily charging has its own settings, price and +24h lifecycle. Falling
    # through here after daily resume was disabled must not buy a period instead.
    if getattr(subscription, 'is_daily_tariff', False):
        return False

    # Требуем явное согласие: продлеваем с баланса после пополнения ТОЛЬКО если
    # пользователь сам включил автоплатёж. Иначе пополнение, сделанное под другую
    # цель (например, чтобы купить подарок), молча уходило на продление его же
    # подписки — жалоба пользователя.
    if not bool(getattr(subscription, 'autopay_enabled', False)):
        logger.info(
            '🔄 Автопродление expired: пропуск — автоплатёж пользователем не включён',
            format_user_id=_format_user_id(user),
            subscription_id=getattr(subscription, 'id', None),
        )
        return False

    # Only process subscriptions expired within the last 30 days
    if subscription.end_date is None:
        return False
    expired_delta = datetime.now(UTC) - subscription.end_date
    if expired_delta.days > 30:
        logger.info(
            '🔄 Автопродление expired: подписка истекла более 30 дней назад',
            format_user_id=_format_user_id(user),
            expired_days=expired_delta.days,
        )
        return False

    # Determine renewal period from tariff or default to 30 days
    tariff = getattr(subscription, 'tariff', None)
    # Capture name before any db.commit() can expire the ORM object
    tariff_name_for_label = tariff.name if tariff else None
    # If the operator deactivated the target tariff, don't charge the user for
    # an extension they can't usefully renew on — Telegram bug report #595885
    # (multi-tariff trial on tariff marked `Неактивен` was still being billed).
    if tariff is not None and not tariff.is_active:
        logger.info(
            '🔄 Автопродление expired: тариф отключён администратором — пропускаем',
            format_user_id=_format_user_id(user),
            tariff_id=getattr(tariff, 'id', None),
            tariff_name=tariff_name_for_label,
        )
        return False
    from app.services.autopay_guard import lock_autopay_target

    target = await lock_autopay_target(
        db,
        user.id,
        subscription.id,
        expected_end_date=subscription.end_date,
        expired_only=True,
    )
    if target is None:
        return False
    user, subscription = target

    tariff = subscription.tariff
    tariff_name_for_label = tariff.name if tariff else None
    period_days = resolve_subscription_autopay_period(subscription)

    # Calculate renewal price via PricingEngine
    subscription_service = SubscriptionService()
    try:
        pricing = await pricing_engine.calculate_renewal_price(
            db,
            subscription,
            period_days,
            user=user,
        )
        renewal_cost = pricing.final_total
    except Exception as error:
        logger.error(
            '❌ Автопродление expired: ошибка расчёта стоимости',
            format_user_id=_format_user_id(user),
            error=error,
            exc_info=True,
        )
        await db.commit()
        return False

    logger.info(
        'Расчёт цены автопродления (PricingEngine)',
        user_id=getattr(user, 'id', None),
        period_days=period_days,
        final_total=pricing.final_total,
        is_tariff_mode=pricing.is_tariff_mode,
        breakdown=pricing.breakdown,
    )

    if renewal_cost <= 0 and pricing.original_total <= 0:
        logger.warning(
            '❌ Автопродление expired: некорректная стоимость',
            format_user_id=_format_user_id(user),
            renewal_cost=renewal_cost,
        )
        await db.commit()
        return False

    # Check balance (skip for 100% discount)
    if renewal_cost > 0 and user.balance_kopeks < renewal_cost:
        logger.info(
            '🔄 Автопродление expired: недостаточно средств',
            format_user_id=_format_user_id(user),
            balance_kopeks=user.balance_kopeks,
            renewal_cost=renewal_cost,
        )
        await db.commit()
        return False

    # Derive consume_promo_offer from PricingEngine result (user already locked above)
    consume_promo_offer = pricing.promo_offer_discount > 0

    user_id, subscription_id = user.id, subscription.id
    description = f'Автопродление истёкшей подписки на {format_days_declension(period_days)}'
    old_end_date = subscription.end_date
    try:
        deducted = await subtract_user_balance(
            db,
            user,
            renewal_cost,
            description,
            consume_promo_offer=consume_promo_offer,
            mark_as_paid_subscription=True,
            commit=False,
        )
        if not deducted:
            await db.rollback()
            await db.refresh(user)
            return False
        updated_subscription = await extend_subscription(
            db,
            subscription,
            period_days,
            paid_traffic_reset=settings.RESET_TRAFFIC_ON_PAYMENT,
            commit=False,
            paid_period=True,
        )
        transaction = await create_transaction(
            db=db,
            user_id=user_id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=renewal_cost,
            description=description,
            commit=False,
        )
        await db.commit()
    except Exception as error:
        await db.rollback()
        await db.refresh(user)
        logger.error(
            'Expired autopay rolled back before commit', user_id=user_id, subscription_id=subscription_id, error=error
        )
        return False

    from app.database.crud.transaction import emit_transaction_side_effects
    from app.database.models import PaymentMethod

    await emit_transaction_side_effects(
        db,
        transaction,
        user_id=user_id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        amount_kopeks=renewal_cost,
        payment_method=PaymentMethod.BALANCE,
        description=description,
    )
    try:
        from app.services.payment.lava import shift_lava_next_charge_after_manual_extension

        await shift_lava_next_charge_after_manual_extension(db, subscription_id, period_days)
    except Exception as error:
        logger.warning('Could not shift Lava charge after expired autopay', error=error)
    await db.refresh(user)
    await db.refresh(updated_subscription)

    # Panel failures cannot undo committed billing; pending expiry is durable.
    try:
        panel_result = await subscription_service.update_remnawave_user(
            db,
            updated_subscription,
            reset_traffic=settings.RESET_TRAFFIC_ON_PAYMENT,
            reset_reason='автопродление истёкшей подписки',
        )
    except Exception as error:
        panel_result = None
        logger.error('Expired autopay panel sync failed after commit', user_id=user_id, error=error)
    await db.refresh(user)
    await db.refresh(updated_subscription)
    await db.refresh(transaction)
    if panel_result is None:
        from app.services.remnawave_retry_queue import remnawave_retry_queue

        remnawave_retry_queue.enqueue(
            subscription_id=subscription_id,
            user_id=user_id,
            action='update',
            reset_traffic=settings.RESET_TRAFFIC_ON_PAYMENT,
            reset_reason='автопродление истёкшей подписки',
        )

    texts = get_texts(getattr(user, 'language', 'ru'))
    period_label = format_period_description(period_days, getattr(user, 'language', 'ru'))
    new_end_date = updated_subscription.end_date
    end_date_label = format_local_datetime(new_end_date, '%d.%m.%Y %H:%M')

    # Admin notification
    try:
        from app.services.subscription_renewal_service import with_admin_notification_service

        await with_admin_notification_service(
            lambda svc: svc.send_subscription_extension_notification(
                db,
                user,
                updated_subscription,
                transaction,
                period_days,
                old_end_date,
                new_end_date=new_end_date,
                balance_after=user.balance_kopeks,
            )
        )
    except Exception as error:
        logger.error(
            '⚠️ Автопродление expired: не удалось уведомить администраторов',
            format_user_id=_format_user_id(user),
            error=error,
        )

    # Send user notification (only for Telegram users)
    if bot and user.telegram_id and settings.is_notifications_enabled():
        try:
            auto_message = texts.t('AUTO_PURCHASE_SUBSCRIPTION_EXTENDED').format(period=period_label)
            if settings.is_multi_tariff_enabled() and tariff_name_for_label:
                auto_message += (
                    get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
                    .t('PAYMENT_NOTICE_010')
                    .format(v0=tariff_name_for_label)
                )
            details_message = texts.t('AUTO_PURCHASE_SUBSCRIPTION_EXTENDED_DETAILS').format(date=end_date_label)
            hint_message = texts.t('AUTO_PURCHASE_SUBSCRIPTION_HINT')

            full_message = '\n\n'.join(
                part.strip() for part in [auto_message, details_message, hint_message] if part and part.strip()
            )

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=texts.t('MY_SUBSCRIPTION_BUTTON'),
                            callback_data='menu_subscription',
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON'),
                            callback_data='back_to_menu',
                        )
                    ],
                ]
            )

            await bot.send_message(
                chat_id=user.telegram_id,
                text=full_message,
                reply_markup=keyboard,
                parse_mode='HTML',
            )
        except Exception as error:
            logger.error(
                '⚠️ Автопродление expired: не удалось уведомить пользователя',
                telegram_id=user.telegram_id or user.id,
                error=error,
            )

    await _notify_email_user_auto_purchase(user, updated_subscription, tariff_name_for_label, renewed=True)

    logger.info(
        '✅ Автопродление expired: подписка продлена для пользователя',
        period_days=period_days,
        renewal_cost=renewal_cost,
        format_user_id=_format_user_id(user),
    )

    # Send WebSocket notification
    try:
        await notify_user_subscription_renewed(
            user_id=user.id,
            subscription_id=subscription.id if subscription else None,
            new_expires_at=new_end_date,
            amount_kopeks=renewal_cost,
        )
    except Exception as ws_error:
        logger.warning(
            '⚠️ Автопродление expired: не удалось отправить WS уведомление',
            format_user_id=_format_user_id(user),
            ws_error=ws_error,
        )

    return True


async def try_resume_disabled_daily_after_topup(
    db: AsyncSession,
    user: User,
    *,
    bot: Bot | None = None,
) -> bool:
    """Resume a DISABLED daily subscription immediately after balance top-up.

    Daily subscriptions get DISABLED when balance is insufficient.
    The DailySubscriptionService loop picks them up every 30 minutes,
    but this function provides instant resumption right when the user tops up.

    Returns True if the subscription was successfully resumed and charged.
    """
    from app.cabinet.routes.websocket import notify_user_subscription_renewed
    from app.database.crud.subscription import (
        get_channel_paused_subscription_ids,
        get_subscription_by_user_id,
        update_daily_charge_time,
    )
    from app.database.crud.user import lock_user_for_pricing

    if not user or not getattr(user, 'id', None):
        return False
    if not settings.is_auto_purchase_after_topup_enabled() or not settings.DAILY_SUBSCRIPTIONS_ENABLED:
        return False

    # Serialize callbacks before reading eligibility. Keep this lock until the
    # balance, activation, payment record and charge time are committed together.
    user = await lock_user_for_pricing(db, user.id)

    if settings.is_multi_tariff_enabled():
        from app.database.crud.subscription import get_all_subscriptions_by_user_id

        _target_statuses = (
            SubscriptionStatus.DISABLED.value,
            SubscriptionStatus.EXPIRED.value,
            SubscriptionStatus.LIMITED.value,
        )
        all_subs = await get_all_subscriptions_by_user_id(db, user.id)
        disabled_daily = [
            s
            for s in all_subs
            if s.status in _target_statuses
            and getattr(s, 'is_daily_tariff', False)
            and not s.is_trial
            and not getattr(s, 'is_daily_paused', False)
            and getattr(s, 'panel_disabled_at', None) is None
        ]
        if any(getattr(s, 'channel_paused_at', None) for s in disabled_daily):
            held = await get_channel_paused_subscription_ids(db, user.id)
            disabled_daily = [s for s in disabled_daily if s.id not in held]
        if not disabled_daily:
            subscription = None
        else:
            # get_all orders active first then newest; pick first matching candidate
            subscription = disabled_daily[0]
    else:
        subscription = await get_subscription_by_user_id(db, user.id)
    if subscription is None:
        return False

    # Only handle DISABLED/LIMITED (or EXPIRED) daily tariff subscriptions
    if subscription.status not in (
        SubscriptionStatus.DISABLED.value,
        SubscriptionStatus.EXPIRED.value,
        SubscriptionStatus.LIMITED.value,
    ):
        return False
    if not getattr(subscription, 'is_daily_tariff', False):
        return False
    if subscription.is_trial:
        return False
    # Skip user-paused subscriptions — they chose to pause, don't auto-resume
    if getattr(subscription, 'is_daily_paused', False):
        return False
    # Отключённую из панели пополнение не включит — и списывать за неё нельзя.
    if getattr(subscription, 'panel_disabled_at', None) is not None:
        return False
    # Вышедшему из обязательного канала подписку вернёт возвращение в канал, а не оплата.
    if getattr(subscription, 'channel_paused_at', None) and subscription.id in (
        await get_channel_paused_subscription_ids(db, user.id)
    ):
        return False

    tariff = getattr(subscription, 'tariff', None)
    if not tariff:
        return False

    raw_daily_price = getattr(tariff, 'daily_price_kopeks', 0)
    if raw_daily_price <= 0:
        return False

    # Суточное списание — такая же оплата, как продление: обнуление счётчика
    # решает общая политика, а не жёсткая константа. Раньше здесь стояло
    # «никогда», и расход копился через все возобновления после пополнения.
    reset_traffic = should_reset_traffic_on_daily_charge(tariff)
    if subscription.status == SubscriptionStatus.LIMITED.value and not reset_traffic:
        # Списание счётчик не обнулит: либо это выключено настройкой, либо
        # обнуляет сама панель и снимет лимит без нас. Брать деньги и оставлять
        # человека в лимите нельзя — то же правило, что у планировщика.
        logger.info(
            '🔄 Авто-возобновление daily: подписка в лимите трафика, списание счётчик не обнулит — пропуск',
            format_user_id=_format_user_id(user),
            subscription_id=subscription.id,
        )
        return False

    # Apply group discount to daily price (consistent with PricingEngine._calculate_switch_to_daily)
    from app.services.pricing_engine import PricingEngine

    daily_price = PricingEngine.daily_subscription_price(subscription, tariff, user)

    # Check balance (при 100% скидке — пропускаем)
    if daily_price > 0 and user.balance_kopeks < daily_price:
        logger.info(
            '🔄 Авто-возобновление daily: недостаточно средств',
            format_user_id=_format_user_id(user),
            balance_kopeks=user.balance_kopeks,
            daily_price=daily_price,
        )
        return False

    # Race condition guard (per-subscription): skip if THIS daily subscription
    # was modified in the last 60 seconds (indicates a concurrent charge just landed).
    try:
        await db.refresh(subscription, attribute_names=['updated_at'])
        if subscription.updated_at and (datetime.now(UTC) - subscription.updated_at) < timedelta(seconds=60):
            logger.info(
                '🔄 Авто-возобновление daily: пропуск — подписка обновлена секунд назад',
                format_user_id=_format_user_id(user),
                subscription_id=subscription.id,
                total_seconds=(datetime.now(UTC) - subscription.updated_at).total_seconds(),
            )
            return False
    except Exception as check_error:
        logger.warning(
            '🔄 Авто-возобновление daily: ошибка проверки updated_at подписки',
            format_user_id=_format_user_id(user),
            check_error=check_error,
        )

    from app.services.cispay_recurrent_guard import require_no_cispay

    try:
        await require_no_cispay(db, user_id=user.id, subscription_id=subscription.id)
    except ValueError:
        await db.commit()
        return False

    # Charge, activate and record the paid day in one transaction. No committed
    # debit can escape on activation/ledger failure or expose a second callback.
    old_end_date = subscription.end_date
    description = f'Суточная оплата тарифа «{tariff.name}» (авто-возобновление)'
    try:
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
            return False

        subscription.status = SubscriptionStatus.ACTIVE.value
        transaction = await create_transaction(
            db=db,
            user_id=user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=daily_price,
            description=description,
            commit=False,
        )
        subscription = await update_daily_charge_time(db, subscription, commit=False)
        from app.services.paid_traffic_reset_service import stage_daily_reset

        reset_intent_id = (
            await stage_daily_reset(db, subscription, transaction, reason='суточное списание (авто-возобновление)')
            if reset_traffic
            else None
        )
        charged_subscription_id, charged_user_id = subscription.id, user.id
        await db.commit()
    except BaseException as error:
        await db.rollback()
        if not isinstance(error, Exception):
            raise
        logger.error(
            '❌ Авто-возобновление daily: ошибка оплаты и активации подписки',
            error=error,
            exc_info=True,
        )
        await db.rollback()
        return False

    await db.refresh(subscription)
    # create_transaction(commit=False) defers these until the payment is durable.
    from app.database.crud.transaction import emit_transaction_side_effects
    from app.database.models import PaymentMethod

    await emit_transaction_side_effects(
        db,
        transaction,
        amount_kopeks=daily_price,
        user_id=user.id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        payment_method=PaymentMethod.BALANCE,
        description=description,
    )

    # Restore connected_squads from tariff if cleared by deactivation sync
    try:
        if not subscription.connected_squads:
            squads = tariff.allowed_squads or []
            if not squads:
                from app.database.crud.server_squad import get_all_server_squads

                all_servers, _ = await get_all_server_squads(db, available_only=True, limit=10000)
                squads = [s.squad_uuid for s in all_servers if s.squad_uuid]
            if squads:
                subscription.connected_squads = squads
                await db.commit()
                await db.refresh(subscription)
    except Exception as error:
        logger.warning(
            '⚠️ Авто-возобновление daily: не удалось восстановить connected_squads',
            format_user_id=_format_user_id(user),
            error=error,
        )

    # Sync with RemnaWave
    reset_reason = 'суточное списание (авто-возобновление)' if reset_traffic else None
    try:
        subscription_service = SubscriptionService()
        # Multi-tariff keeps panel identity on the subscription, not the user —
        # gating on the user column alone made every daily resume take the
        # create branch and spawn a duplicate panel account.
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
            # POST may ignore activeInternalSquads — follow up with PATCH
            await db.refresh(user)
            _synced_panel_user_id = (
                getattr(subscription, 'remnawave_id', None)
                if settings.is_multi_tariff_enabled()
                else getattr(user, 'remnawave_id', None)
            )
            if _synced_panel_user_id is not None and subscription.connected_squads:
                try:
                    # Досыл сквадов — часть того же события оплаты: счётчик уже
                    # обнулён вызовом выше, второй раз не надо.
                    await subscription_service.update_remnawave_user(
                        db,
                        subscription,
                        reset_traffic=False,
                        sync_squads=True,
                    )
                except Exception as patch_err:
                    logger.warning(
                        '⚠️ Авто-возобновление daily: не удалось синхронизировать сквады',
                        format_user_id=_format_user_id(user),
                        error=patch_err,
                    )

        if panel_result is None:
            raise RuntimeError('Daily canonical panel synchronization was not acknowledged')
        if reset_intent_id is not None:
            from app.services.paid_traffic_reset_service import deliver_daily_reset

            await deliver_daily_reset(db, reset_intent_id)
            await db.refresh(subscription)
            await db.refresh(user)
    except Exception as error:
        logger.error(
            '⚠️ Авто-возобновление daily: не удалось обновить RemnaWave',
            user_id=charged_user_id,
            error=error,
        )
        from app.services.remnawave_retry_queue import remnawave_retry_queue

        await db.rollback()
        remnawave_retry_queue.enqueue(
            subscription_id=charged_subscription_id,
            user_id=charged_user_id,
            action='update',
        )
        await db.refresh(subscription)
        await db.refresh(user)

    # Admin notification
    try:
        from app.services.subscription_renewal_service import with_admin_notification_service

        await with_admin_notification_service(
            lambda svc: svc.send_subscription_extension_notification(
                db,
                user,
                subscription,
                transaction,
                1,
                old_end_date,
                new_end_date=subscription.end_date,
                balance_after=user.balance_kopeks,
            )
        )
    except Exception as error:
        logger.error(
            '⚠️ Авто-возобновление daily: не удалось уведомить администраторов',
            format_user_id=_format_user_id(user),
            error=error,
        )

    # User notification
    if bot and user.telegram_id and settings.is_notifications_enabled():
        try:
            texts = get_texts(getattr(user, 'language', 'ru'))

            message = texts.t('DAILY_SUBSCRIPTION_RESUMED_AFTER_TOPUP').format(
                tariff_name=html.escape(tariff.name),
                amount=settings.format_price(daily_price),
                balance=settings.format_price(user.balance_kopeks),
            )

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=texts.t('MY_SUBSCRIPTION_BUTTON'),
                            callback_data='menu_subscription',
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON'),
                            callback_data='back_to_menu',
                        )
                    ],
                ]
            )

            await bot.send_message(
                chat_id=user.telegram_id,
                text=message,
                reply_markup=keyboard,
                parse_mode='HTML',
            )
        except Exception as error:
            logger.error(
                '⚠️ Авто-возобновление daily: не удалось уведомить пользователя',
                telegram_id=user.telegram_id or user.id,
                error=error,
            )

    await _notify_email_user_auto_purchase(user, subscription, tariff.name, renewed=True)

    logger.info(
        '✅ Авто-возобновление daily: подписка возобновлена для пользователя',
        format_user_id=_format_user_id(user),
        daily_price=daily_price,
        tariff_name=tariff.name,
    )

    # WebSocket notification
    try:
        await notify_user_subscription_renewed(
            user_id=user.id,
            subscription_id=subscription.id if subscription else None,
            new_expires_at=subscription.end_date,
            amount_kopeks=daily_price,
        )
    except Exception as ws_error:
        logger.warning(
            '⚠️ Авто-возобновление daily: не удалось отправить WS уведомление',
            format_user_id=_format_user_id(user),
            ws_error=ws_error,
        )

    return True


async def _is_subscription_disabled(
    db: AsyncSession,
    user: User,
    subscription_id: int | None,
) -> bool:
    """Check whether the target subscription is DISABLED.

    When *subscription_id* is given, only that subscription is checked.
    Otherwise falls back to heuristic selection (single-tariff or best
    active subscription).
    """
    from app.database.crud.subscription import get_subscription_by_user_id as _get_sub

    if subscription_id:
        from app.database.crud.subscription import get_subscription_by_id_for_user

        sub = await get_subscription_by_id_for_user(db, subscription_id, user.id)
        return sub is not None and sub.status == SubscriptionStatus.DISABLED.value

    if settings.is_multi_tariff_enabled():
        from app.database.crud.subscription import get_active_subscriptions_by_user_id

        _active_subs = await get_active_subscriptions_by_user_id(db, user.id)
        if len(_active_subs) == 1:
            _existing_sub = _active_subs[0]
        elif _active_subs:
            _non_daily = [s for s in _active_subs if not getattr(s, 'is_daily_tariff', False)]
            _pool = _non_daily or _active_subs
            _existing_sub = max(_pool, key=lambda s: s.days_left)
        else:
            _existing_sub = None
    else:
        _existing_sub = await _get_sub(db, user.id)

    return _existing_sub is not None and _existing_sub.status == SubscriptionStatus.DISABLED.value


async def _paid_since_cart_saved(db: AsyncSession, user: User, cart_data: dict, cart_mode: str) -> bool:
    """Оплачена ли подписка после сохранения этой корзины. Вызывать под блокировкой кошелька."""
    from app.database.crud.subscription import get_subscription_by_id_for_user
    from app.database.crud.transaction import get_user_transactions

    saved_at = cart_saved_at(cart_data)
    subscription_id = _safe_int(cart_data.get('subscription_id'))
    now = datetime.now(UTC)
    if subscription_id:
        target = await get_subscription_by_id_for_user(db, subscription_id, user.id)
        if target is None or not target.updated_at or now - target.updated_at >= timedelta(seconds=60):
            return False
        limit = 10  # top-up webhook may have just inserted a deposit as the newest row
    elif cart_mode == 'extend':
        # Покупку тарифа без подписки от повтора защищает её собственный номер
        # (external_id), суточную — проверка уже активного тарифа; продление — только это.
        # Корзина без отметки времени: как раньше, только самая новая операция.
        limit = 1 if saved_at is None else 10
    else:
        return False
    for tx in await get_user_transactions(db, user.id, limit=limit):
        if (
            tx.type == TransactionType.SUBSCRIPTION_PAYMENT.value
            and tx.created_at is not None
            and now - tx.created_at < timedelta(seconds=60)
            and (saved_at is None or tx.created_at >= saved_at)
        ):
            logger.info(
                'Автопокупка: пропускаем -- подписка уже оплачена после сохранения корзины',
                format_user_id=_format_user_id(user),
                subscription_id=subscription_id or None,
                payment_seconds=(now - tx.created_at).total_seconds(),
            )
            return True
    return False


async def _process_single_cart(
    db: AsyncSession,
    user: User,
    cart_data: dict,
    *,
    bot: Bot | None = None,
    manual: bool = False,
) -> bool:
    """Process a single cart entry.  Returns True if purchase succeeded."""
    cart_mode = cart_data.get('cart_mode') or cart_data.get('mode')
    cart_sub_id = _safe_int(cart_data.get('subscription_id'))
    if cart_mode == 'extend' and cart_data.get('source') == 'cabinet' and not cart_data.get('renewal_operation_id'):
        # Pre-upgrade carts have no consent snapshot: never guess an operation identity.
        logger.info('Legacy cabinet renewal requires fresh confirmation', user_id=user.id)
        return False
    if cart_mode == 'extend' and cart_data.get('renewal_operation_id'):
        # Cabinet retries and top-up recovery share the same durable operation.
        from fastapi import HTTPException

        from app.cabinet.routes.subscription_modules.renewal import renew_subscription
        from app.cabinet.schemas.subscription import RenewalRequest

        try:
            request = RenewalRequest(
                operation_id=cart_data['renewal_operation_id'],
                expected_end_date=cart_data.get('renewal_expected_end_date'),
                subscription_id=cart_sub_id,
                period_days=cart_data.get('period_days'),
            )
            await renew_subscription(request, user=user, db=db, subscription_id=cart_sub_id)
        except (HTTPException, ValueError) as error:
            await db.rollback()
            logger.info('Saved cabinet renewal not applied', reason=type(error).__name__)
            return False
        await _delete_cart_for_subscription(user.id, cart_data)
        return True

    if cart_mode in ('tariff_purchase', 'daily_tariff_purchase') and cart_data.get('selected_device_limit') is not None:
        # This contract validates the exact target and consent under the wallet
        # lock, with a durable checkout identity. Legacy time/status heuristics
        # would incorrectly discard an explicitly purchased trial conversion.
        return await _auto_purchase_tariff(db, user, cart_data, bot=bot)

    # Guard: DISABLED subscription -- stale cart
    if await _is_subscription_disabled(db, user, cart_sub_id or None):
        logger.warning(
            'Автопокупка: пропускаем -- подписка DISABLED, корзина устарела',
            format_user_id=_format_user_id(user),
            subscription_id=cart_sub_id,
        )
        await _delete_cart_for_subscription(user.id, cart_data)
        await clear_subscription_checkout_draft(user.id)
        return False

    # Race condition guard (per-subscription): skip if THIS subscription was
    # modified in the last 60 seconds AND a SUBSCRIPTION_PAYMENT exists in the
    # same window (indicates a concurrent purchase just landed).
    # updated_at alone is insufficient: Column(onupdate=func.now()) bumps it on
    # any row UPDATE (e.g. traffic sync when opening menu_subscription), which
    # caused false skips after top-up. Requiring a recent payment narrows the
    # condition so traffic-only bumps no longer block auto-purchase.
    # When cart_sub_id is unavailable, fall back to the legacy user-global check.
    # A payment made BEFORE the cart was saved is not a concurrent purchase of this
    # cart: the user paid, saved a new cart and was promised its auto-purchase.
    # The wallet lock makes the check final: a parallel webhook holding the same cart
    # waits here and then sees the payment the first one committed.
    if cart_mode in ('extend', 'tariff_purchase', 'daily_tariff_purchase'):
        try:
            from app.database.crud.user import lock_user_for_pricing

            await lock_user_for_pricing(db, user.id)
            if await _paid_since_cart_saved(db, user, cart_data, cart_mode):
                await db.commit()  # отпустить кошелёк
                return False
        except Exception as check_error:
            logger.warning(
                'Автопокупка: ошибка проверки последней транзакции',
                format_user_id=_format_user_id(user),
                check_error=check_error,
            )

    if cart_mode == 'extend':
        return await _auto_extend_subscription(db, user, cart_data, bot=bot)
    if cart_mode == 'tariff_purchase':
        return await _auto_purchase_tariff(db, user, cart_data, bot=bot)
    if cart_mode == 'daily_tariff_purchase':
        return await _auto_purchase_daily_tariff(db, user, cart_data, bot=bot)
    if cart_mode == 'add_devices':
        return await _auto_add_devices(db, user, cart_data, bot=bot, manual=manual)
    if cart_mode == 'add_traffic':
        return await _auto_add_traffic(db, user, cart_data, bot=bot, manual=manual)

    logger.warning(
        'Автопокупка: неизвестный cart_mode, пропускаем',
        format_user_id=_format_user_id(user),
        cart_mode=cart_mode,
    )
    return False


async def _deliver_auto_purchased_gift(
    *,
    bot: Bot,
    user: User,
    purchase_result: GiftPurchaseResult,
    bot_username: str | None,
    cabinet_url: str | None,
    checkout_id: str,
) -> bool:
    """Deliver a committed gift result without discarding retry state on failure."""
    try:
        sent_msg = await send_gift_result_message(
            bot=bot,
            user=user,
            purchase_result=purchase_result,
            bot_username=bot_username,
            cabinet_url=cabinet_url,
        )
    except Exception as notify_err:
        logger.error('Автопокупка подарка: ошибка отправки результата пользователю', error=str(notify_err))
        sent_msg = None

    if sent_msg is None:
        logger.warning(
            'Автопокупка подарка: подарок создан, но сообщение с ссылкой не доставлено; корзина сохранена для повтора',
            format_user_id=_format_user_id(user),
            checkout_id=checkout_id,
        )
        return False

    return True


async def _auto_purchase_gift(
    db: AsyncSession,
    user: User,
    cart_data: dict,
    *,
    bot: Bot | None = None,
) -> bool:
    """Automatically execute gift purchase from saved cart after top-up."""
    tariff_id = cart_data.get('tariff_id')
    period_days = cart_data.get('period_days')
    saved_expected_price = cart_data.get('total_price')
    checkout_id = cart_data.get('gift_checkout_id') or cart_data.get('idempotency_key')

    if not tariff_id or not period_days or saved_expected_price is None or not checkout_id:
        logger.warning(
            'Автопокупка подарка: некорректные или неполные данные корзины',
            format_user_id=_format_user_id(user),
            cart_data=cart_data,
        )
        await user_cart_service.delete_processed_cart(user.id, cart_data)
        return False

    # If bot is None, delivery of claim link cannot be confirmed safely
    if not bot:
        logger.warning(
            'Автопокупка подарка: бот недоступен, выдача ссылки невозможна',
            format_user_id=_format_user_id(user),
        )
        return False

    # Delivery retry must win over repricing. A committed purchase may have
    # consumed a one-time promo, so recalculating first would make the same gift
    # look more expensive and incorrectly block idempotent link delivery.
    existing_stmt = select(GuestPurchase.id).where(
        GuestPurchase.idempotency_key == checkout_id,
        GuestPurchase.buyer_user_id == user.id,
        GuestPurchase.tariff_id == tariff_id,
        GuestPurchase.period_days == period_days,
        GuestPurchase.status.in_(
            (
                GuestPurchaseStatus.PAID.value,
                GuestPurchaseStatus.DELIVERED.value,
            )
        ),
    )
    existing_res = await db.execute(existing_stmt)
    if existing_res.scalar_one_or_none() is not None:
        bot_username, cabinet_url = await resolve_gift_claim_channel(bot=bot)
        if not bot_username and not cabinet_url:
            logger.warning(
                'Автопокупка подарка: каналы повторной выдачи ссылки недоступны',
                format_user_id=_format_user_id(user),
            )
            return False

        try:
            replay_result = await purchase_gift_from_balance(
                db=db,
                buyer_id=user.id,
                tariff_id=tariff_id,
                period_days=period_days,
                expected_price_kopeks=saved_expected_price,
                idempotency_key=checkout_id,
                source='bot',
            )
        except Exception as replay_err:
            logger.error(
                'Автопокупка подарка: не удалось загрузить результат для повторной выдачи',
                error=str(replay_err),
                exc_info=True,
            )
            return False

        delivered = await _deliver_auto_purchased_gift(
            bot=bot,
            user=user,
            purchase_result=replay_result,
            bot_username=bot_username,
            cabinet_url=cabinet_url,
            checkout_id=checkout_id,
        )
        if delivered:
            logger.info(
                'Автопокупка подарка: ссылка на ранее созданный подарок выдана повторно',
                format_user_id=_format_user_id(user),
                tariff_id=tariff_id,
                period_days=period_days,
            )
        return delivered

    texts = get_texts(getattr(user, 'language', 'ru'))

    # Requote to ensure current availability and pricing
    try:
        quote = await quote_gift_purchase(db, buyer=user, tariff_id=tariff_id, period_days=period_days)
    except (
        GiftFeatureDisabledError,
        GiftTariffUnavailableError,
        GiftPeriodUnavailableError,
        GiftPurchaseRestrictedError,
    ) as term_err:
        logger.warning(
            'Автопокупка подарка: услуга или тариф более недоступны (терминальная ошибка)',
            format_user_id=_format_user_id(user),
            error=str(term_err),
        )
        await user_cart_service.delete_processed_cart(user.id, cart_data)
        if bot and getattr(user, 'telegram_id', None) and settings.is_notifications_enabled():
            try:
                err_msg = texts.t('GIFT_AUTO_PURCHASE_FAILED')
                await bot.send_message(chat_id=user.telegram_id, text=err_msg)
            except Exception as notify_err:
                logger.warning('Не удалось уведомить пользователя о сбое автопокупки подарка', error=str(notify_err))
        return False
    except GiftError as err:
        logger.error('Автопокупка подарка: ошибка расчета котировки', error=str(err))
        return False

    # Check if price changed
    if quote.final_price_kopeks != saved_expected_price:
        logger.info(
            'Автопокупка подарка: цена изменилась, требуется повторное подтверждение пользователем',
            format_user_id=_format_user_id(user),
            saved_price=saved_expected_price,
            fresh_price=quote.final_price_kopeks,
        )
        await user_cart_service.update_processed_global_cart(
            user.id,
            cart_data,
            {
                'total_price': quote.final_price_kopeks,
                'missing_amount': max(0, quote.final_price_kopeks - user.balance_kopeks),
            },
            revoke_intent=True,
        )
        return False

    # Check if balance is still insufficient (partial top-up)
    if user.balance_kopeks < saved_expected_price:
        logger.info(
            'Автопокупка подарка: баланса все еще недостаточно (частичное пополнение)',
            format_user_id=_format_user_id(user),
            balance=user.balance_kopeks,
            required=saved_expected_price,
        )
        await user_cart_service.update_processed_global_cart(
            user.id, cart_data, {'missing_amount': saved_expected_price - user.balance_kopeks}
        )
        return False

    # Preflight claim channels before debiting
    bot_username, cabinet_url = await resolve_gift_claim_channel(bot=bot)
    if not bot_username and not cabinet_url:
        logger.warning(
            'Автопокупка подарка: каналы выдачи ссылки недоступны (транзиентная ошибка)',
            format_user_id=_format_user_id(user),
        )
        return False

    try:
        purchase_result = await purchase_gift_from_balance(
            db=db,
            buyer_id=user.id,
            tariff_id=tariff_id,
            period_days=period_days,
            expected_price_kopeks=saved_expected_price,
            idempotency_key=checkout_id,
            source='bot',
        )
    except GiftInsufficientBalanceError:
        return False
    except GiftPriceChangedError as err:
        await user_cart_service.update_processed_global_cart(
            user.id,
            cart_data,
            {
                'total_price': err.fresh_quote.final_price_kopeks,
                'missing_amount': max(0, err.fresh_quote.final_price_kopeks - user.balance_kopeks),
            },
            revoke_intent=True,
        )
        return False
    except (
        GiftFeatureDisabledError,
        GiftTariffUnavailableError,
        GiftPeriodUnavailableError,
        GiftPurchaseRestrictedError,
    ):
        await user_cart_service.delete_processed_cart(user.id, cart_data)
        return False
    except Exception as err:
        logger.error('Автопокупка подарка: неожиданная ошибка покупки', error=str(err), exc_info=True)
        return False

    if not await _deliver_auto_purchased_gift(
        bot=bot,
        user=user,
        purchase_result=purchase_result,
        bot_username=bot_username,
        cabinet_url=cabinet_url,
        checkout_id=checkout_id,
    ):
        return False

    logger.info(
        'Автопокупка подарка: подарок успешно оформлен и доставлен после пополнения',
        format_user_id=_format_user_id(user),
        tariff_id=tariff_id,
        period_days=period_days,
        total_price=saved_expected_price,
    )
    return True


ADDON_CART_MODES = frozenset({'add_traffic', 'add_devices'})


async def resume_addon_cart(
    db: AsyncSession,
    user: User,
    cart_data: dict,
    *,
    bot: Bot | None = None,
) -> bool:
    """Докупка трафика/устройств из сохранённой корзины по явному нажатию.

    Тот же путь, что и тихая автопокупка после пополнения (списание, начисление,
    синхронизация с панелью, уведомления), но в обход её «тихих» гейтов —
    глобального выключателя и TTL метки намерения: человек нажал кнопку сам.
    """
    if (cart_data.get('cart_mode') or cart_data.get('mode')) not in ADDON_CART_MODES:
        return False
    return await _process_single_cart(db, user, cart_data, bot=bot, manual=True)


async def auto_purchase_saved_cart_after_topup(
    db: AsyncSession,
    user: User,
    *,
    bot: Bot | None = None,
) -> bool:
    """Attempts to automatically purchase subscriptions from saved carts.

    Supports both per-subscription carts (``user_cart:{user_id}:sub:{sub_id}``)
    and the legacy global cart (``user_cart:{user_id}``).  When multiple
    per-subscription carts exist (multi-tariff mode), each is processed
    independently so that one subscription's cart cannot shadow another's.
    """

    if not settings.is_auto_purchase_after_topup_enabled():
        return False

    if not user or not getattr(user, 'id', None):
        return False

    # Check for explicit global gift_purchase cart first (isolated from subscription carts)
    global_cart = await user_cart_service.get_user_cart(user.id)
    if global_cart and (global_cart.get('cart_mode') == 'gift_purchase' or global_cart.get('mode') == 'gift_purchase'):
        has_fresh_intent = await user_cart_service.has_topup_intent(user.id, global_cart)
        if not has_fresh_intent:
            logger.info(
                'Автопокупка подарка: пропуск — нет свежего намерения пополнить ради корзины',
                format_user_id=_format_user_id(user),
            )
            return False

        succeeded = await _auto_purchase_gift(db, user, global_cart, bot=bot)
        if succeeded:
            await user_cart_service.delete_processed_cart(user.id, global_cart)
        return succeeded

    # Collect all carts: per-subscription + global (deduplicated)
    carts_to_process: list[dict] = []
    seen_subscription_ids: set[int] = set()

    # 1. Per-subscription carts (multi-tariff safe)
    per_sub_carts = await user_cart_service.get_all_subscription_carts(user.id)
    for cart in per_sub_carts:
        sub_id = _safe_int(cart.get('subscription_id'))
        if sub_id:
            seen_subscription_ids.add(sub_id)
        carts_to_process.append(cart)

    # 2. Global cart (backward compat): only add if its subscription_id
    #    is not already covered by a per-subscription cart.
    if global_cart:
        global_sub_id = _safe_int(global_cart.get('subscription_id'))
        if global_sub_id and global_sub_id in seen_subscription_ids:
            pass  # Already covered by per-subscription cart
        else:
            carts_to_process.append(global_cart)

    if not carts_to_process:
        return False

    # «Свежее намерение»: тихо списать баланс на подписку из корзины можно ТОЛЬКО
    # если пользователь недавно (в пределах окна) явно вошёл в поток «недостаточно
    # средств → корзина сохранена → выбрать оплату». Метку ставит user_cart_service
    # при сохранении корзины с return_to_cart=True. Проверяем без удаления: метку
    # гасим только при УСПЕШНОЙ покупке (ниже), чтобы частичное пополнение могло
    # до-сработать со следующего пополнения. Нет метки — пополнение было ради
    # другого (подарок, просто деньги, забытая корзина): корзину НЕ трогаем.
    has_fresh_intent = await user_cart_service.has_topup_intent(user.id)
    if not has_fresh_intent:
        logger.info(
            'Автопокупка: пропуск — нет свежего намерения пополнить ради корзины',
            format_user_id=_format_user_id(user),
            cart_count=len(carts_to_process),
        )
        return False

    logger.info(
        'Автопокупка: обнаружено корзин у пользователя',
        format_user_id=_format_user_id(user),
        cart_count=len(carts_to_process),
    )

    any_succeeded = False
    for cart_data in carts_to_process:
        if not await user_cart_service.has_topup_intent(user.id, cart_data):
            continue
        cart_mode = cart_data.get('cart_mode') or cart_data.get('mode')

        # For non-mode carts (legacy generic purchase), handle separately below
        if cart_mode:
            result = await _process_single_cart(db, user, cart_data, bot=bot)
            if result:
                any_succeeded = True
            continue

        # Legacy generic purchase flow (no cart_mode -- old-style cart from FSM state)
        result = await _process_legacy_generic_cart(db, user, cart_data, bot=bot)
        if result:
            any_succeeded = True

    # Each successful flow clears only its own cart revision and intent.
    # A new cart can be saved while processing; never clear its intent here.

    return any_succeeded


async def _process_legacy_generic_cart(
    db: AsyncSession,
    user: User,
    cart_data: dict,
    *,
    bot: Bot | None = None,
) -> bool:
    """Handle old-style carts without an explicit cart_mode (generic FSM carts)."""
    # Lazy imports to avoid circular dependency
    from app.cabinet.routes.websocket import (
        notify_user_subscription_activated,
        notify_user_subscription_renewed,
    )

    try:
        prepared = await _prepare_auto_purchase(db, user, cart_data)
    except PurchaseValidationError as error:
        logger.error(
            'Автопокупка: ошибка валидации корзины пользователя', format_user_id=_format_user_id(user), error=error
        )
        return False
    except Exception as error:  # pragma: no cover - defensive logging
        logger.error(
            'Автопокупка: непредвиденная ошибка при подготовке корзины',
            format_user_id=_format_user_id(user),
            error=error,
            exc_info=True,
        )
        return False

    if prepared is None:
        return False

    pricing = prepared.pricing
    selection = prepared.selection

    if pricing.final_total <= 0 and pricing.base_original_total <= 0:
        logger.warning(
            'Автопокупка: итоговая сумма для пользователя некорректна',
            format_user_id=_format_user_id(user),
            final_total=pricing.final_total,
        )
        return False

    if pricing.final_total > 0 and user.balance_kopeks < pricing.final_total:
        logger.info(
            'Автопокупка: у пользователя недостаточно средств',
            format_user_id=_format_user_id(user),
            balance_kopeks=user.balance_kopeks,
            final_total=pricing.final_total,
        )
        return False

    purchase_service = prepared.service

    try:
        purchase_result = await purchase_service.submit_purchase(
            db,
            prepared.context,
            pricing,
        )
    except PurchaseBalanceError:
        logger.info(
            'Автопокупка: баланс пользователя изменился и стал недостаточным', format_user_id=_format_user_id(user)
        )
        return False
    except PurchaseValidationError as error:
        logger.error(
            'Автопокупка: не удалось подтвердить корзину пользователя',
            format_user_id=_format_user_id(user),
            error=error,
        )
        return False
    except Exception as error:  # pragma: no cover - defensive logging
        logger.error(
            'Автопокупка: ошибка оформления подписки для пользователя',
            format_user_id=_format_user_id(user),
            error=error,
            exc_info=True,
        )
        return False

    await _delete_cart_for_subscription(user.id, cart_data)
    await clear_subscription_checkout_draft(user.id)

    subscription = purchase_result.get('subscription')
    transaction = purchase_result.get('transaction')
    was_trial_conversion = purchase_result.get('was_trial_conversion', False)
    texts = get_texts(getattr(user, 'language', 'ru'))

    if bot:
        try:
            notification_service = AdminNotificationService(bot)
            await notification_service.send_subscription_purchase_notification(
                db,
                user,
                subscription,
                transaction,
                selection.period.days,
                was_trial_conversion,
                purchase_type='renewal',
            )
        except Exception as error:  # pragma: no cover - defensive logging
            logger.error(
                'Автопокупка: не удалось отправить уведомление админам',
                format_user_id=_format_user_id(user),
                error=error,
            )

        # Send user notification only for Telegram users
        if user.telegram_id and settings.is_notifications_enabled():
            try:
                period_label = format_period_description(
                    selection.period.days,
                    getattr(user, 'language', 'ru'),
                )
                auto_message = texts.t('AUTO_PURCHASE_SUBSCRIPTION_SUCCESS').format(period=period_label)
                if settings.is_multi_tariff_enabled() and subscription and getattr(subscription, 'tariff_id', None):
                    try:
                        from app.database.crud.tariff import get_tariff_by_id as _get_tariff_label

                        _t = await _get_tariff_label(db, subscription.tariff_id)
                        if _t:
                            auto_message += (
                                get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
                                .t('PAYMENT_NOTICE_010')
                                .format(v0=_t.name)
                            )
                    except Exception:
                        pass

                hint_message = texts.t('AUTO_PURCHASE_SUBSCRIPTION_HINT')

                purchase_message = purchase_result.get('message', '')
                full_message = '\n\n'.join(
                    part.strip() for part in [auto_message, purchase_message, hint_message] if part and part.strip()
                )

                keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('MY_SUBSCRIPTION_BUTTON'),
                                callback_data='menu_subscription',
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('BACK_TO_MAIN_MENU_BUTTON'),
                                callback_data='back_to_menu',
                            )
                        ],
                    ]
                )

                await bot.send_message(
                    chat_id=user.telegram_id,
                    text=full_message,
                    reply_markup=keyboard,
                    parse_mode='HTML',
                )
            except Exception as error:  # pragma: no cover - defensive logging
                logger.error(
                    'Автопокупка: не удалось уведомить пользователя',
                    telegram_id=user.telegram_id or user.id,
                    error=error,
                )

    logger.info(
        'Автопокупка: подписка оформлена для пользователя',
        days=selection.period.days,
        format_user_id=_format_user_id(user),
    )

    # Send WebSocket notification to cabinet frontend
    try:
        if was_trial_conversion:
            # Trial conversion = activation
            await notify_user_subscription_activated(
                user_id=user.id,
                subscription_id=subscription.id if subscription else None,
                expires_at=subscription.end_date if subscription else None,
                tariff_name='',
            )
        else:
            # Regular purchase = renewal or new activation
            await notify_user_subscription_renewed(
                user_id=user.id,
                subscription_id=subscription.id if subscription else None,
                new_expires_at=subscription.end_date if subscription else None,
                amount_kopeks=pricing.final_total,
            )
    except Exception as ws_error:
        logger.warning(
            'Автопокупка: не удалось отправить WS уведомление',
            format_user_id=_format_user_id(user),
            ws_error=ws_error,
        )

    return True


__all__ = ['ADDON_CART_MODES', 'auto_purchase_saved_cart_after_topup', 'resume_addon_cart']
