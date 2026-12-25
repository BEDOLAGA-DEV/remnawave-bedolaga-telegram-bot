"""Purchase-related endpoints.

GET /subscription/purchase-options
POST /subscription/purchase-preview
POST /subscription/purchase
POST /subscription/purchase-tariff
GET /subscription/trial
POST /subscription/trial
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.server_squad import get_server_squad_by_uuid
from app.database.crud.subscription import (
    create_paid_subscription,
    create_trial_subscription,
    decrement_subscription_server_counts,
    extend_subscription,
    get_subscription_by_id_for_user,
    get_subscription_by_user_id,
    should_carry_trial_remaining_days,
)
from app.database.crud.tariff import get_tariff_by_id, get_tariffs_for_user
from app.database.crud.transaction import create_transaction, emit_transaction_side_effects
from app.database.crud.user import add_user_balance, get_user_by_id, subtract_user_balance
from app.database.database import AsyncSessionLocal
from app.database.models import PaymentMethod, Subscription, Tariff, Transaction, TransactionType, User
from app.localization.texts import get_texts
from app.services.cispay_recurrent import get_cispay_recurrent_policy
from app.services.notification_delivery_service import (
    NotificationType,
    notification_delivery_service,
)
from app.services.panel_sync import should_create_panel_account
from app.services.pricing_engine import PricingEngine, pricing_engine
from app.services.remnawave_retry_queue import finish_paid_sync
from app.services.subscription_purchase_service import (
    MiniAppSubscriptionPurchaseService,
    PurchaseBalanceError,
    PurchaseValidationError,
)
from app.services.subscription_service import SubscriptionService
from app.services.tariff_period_validation import (
    TariffPeriodError,
    ensure_tariff_total_payable,
    resolve_tariff_purchase_period,
)
from app.services.tariff_switch_policy import (
    paid_to_free_switch_blocked_for,
    paid_to_free_switch_error,
    switch_remaining_days,
)
from app.services.traffic_reset_policy import should_reset_traffic_on_tariff_purchase
from app.services.user_cart_service import user_cart_service
from app.utils.pricing_utils import (
    calculate_months_from_days,
    calculate_period_device_cost,
    calculate_price_per_month,
    format_period_description,
)
from app.utils.subscription_utils import (
    resolve_daily_devices_billing_version,
    resolve_tariff_purchase_device_limit,
)
from app.utils.timezone import format_local_datetime

from ...dependencies import get_cabinet_db, get_current_cabinet_user
from ...schemas.subscription import (
    PurchasePreviewRequest,
    SubscriptionResponse,
    TariffCheckoutRequest,
    TariffPurchasePreviewRequest,
    TariffPurchaseRequest,
    TrialActivateRequest,
    TrialInfoResponse,
)
from .helpers import _subscription_to_response


logger = structlog.get_logger(__name__)

# Cap inline RemnaWave panel sync on user-facing cabinet requests. The product is
# committed before the sync, so a slow/unavailable panel must not hold the HTTP
# response open (the cabinet pay button is bound to the request and would spin
# after delivery). Past this budget the sync is deferred to remnawave_retry_queue.
REMNAWAVE_SYNC_TIMEOUT = 10.0

router = APIRouter()


async def _persist_failed_refund(user_id: int, amount_kopeks: int, reason: str, error: Exception | str) -> None:
    """Record a refund that could not be applied, via a fresh session, for later retry.

    The caller's session may be broken (post-rollback / connection error), so a
    dedicated session is used. Mirrors the bot-handler compensation path so an
    unapplied refund is never lost silently (#3031).
    """
    try:
        async with AsyncSessionLocal() as session:
            record = Transaction(
                user_id=user_id,
                type=TransactionType.FAILED_REFUND.value,
                amount_kopeks=amount_kopeks,
                description=f'{reason} | error: {error}',
                is_completed=False,
                created_at=datetime.now(UTC),
            )
            session.add(record)
            await session.commit()
            logger.warning(
                'Cabinet purchase: записан failed_refund для последующей обработки',
                user_id=user_id,
                amount_kopeks=amount_kopeks,
                transaction_id=record.id,
            )
    except Exception as persist_error:
        logger.critical(
            'CRITICAL: невозможно сохранить failed_refund в кабинете — требуется ручное вмешательство',
            user_id=user_id,
            amount_kopeks=amount_kopeks,
            reason=reason,
            original_error=str(error),
            persist_error=persist_error,
        )


# ============ Full Purchase Flow (like MiniApp) ============

purchase_service = MiniAppSubscriptionPurchaseService()


def _is_copy_purchase(request) -> bool:
    """Покупка ещё одной копии тарифа (только мультитариф)."""
    return settings.is_multi_tariff_enabled() and getattr(request, 'as_copy', False) is True


async def _ensure_tariff_copy_allowed(db: AsyncSession, user_id: int) -> None:
    """Ещё одна копия тарифа — в пределах MAX_ACTIVE_SUBSCRIPTIONS, до списания и в предпросмотре."""
    from app.database.crud.subscription import TariffCopyLimitError, ensure_tariff_copy_allowed

    try:
        await ensure_tariff_copy_allowed(db, user_id)
    except TariffCopyLimitError as error:
        raise HTTPException(status_code=409, detail=error.as_detail()) from error


async def _ensure_tariff_not_already_active(db: AsyncSession, user_id: int, tariff_id: int) -> None:
    """Отказ, если у человека уже есть живая подписка этого тарифа.

    Нужен там, где покупка переводит на тариф другую строку (старую подписку без
    тарифа): частичный уникальный индекс «одна живая подписка на тариф» иначе
    сработал бы уже после списания денег.
    """
    from app.database.crud.subscription import get_subscription_by_user_and_tariff

    if await get_subscription_by_user_and_tariff(db, user_id, tariff_id) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='You already have an active subscription for this tariff',
        )


async def _build_tariff_response(
    db: AsyncSession,
    tariff: Tariff,
    current_tariff_id: int | None = None,
    language: str = 'ru',
    user: User | None = None,
    subscription: Subscription | None = None,
) -> dict[str, Any]:
    """Build tariff model for API response with promo group discounts applied."""
    servers = []
    servers_count = 0

    if tariff.allowed_squads:
        servers_count = len(tariff.allowed_squads)
        for squad_uuid in tariff.allowed_squads[:5]:  # Limit for preview
            server = await get_server_squad_by_uuid(db, squad_uuid)
            if server:
                servers.append(
                    {
                        'uuid': squad_uuid,
                        'name': server.display_name or squad_uuid[:8],
                    }
                )

    # Get promo group for discount calculation
    # Use get_primary_promo_group() for correct promo group resolution
    promo_group = user.get_primary_promo_group() if user and hasattr(user, 'get_primary_promo_group') else None
    if promo_group is None and user:
        # Fallback to legacy promo_group attribute
        promo_group = getattr(user, 'promo_group', None)
    promo_group_name = promo_group.name if promo_group else None

    # Вычисляем доп. устройства для текущего тарифа (при продлении)
    extra_devices_count = 0
    extra_device_price_per_month = 0
    actual_device_limit = resolve_tariff_purchase_device_limit(tariff, subscription)
    if tariff.device_limit != 0:
        extra_devices_count = max(0, actual_device_limit - (tariff.device_limit or 0))
        if extra_devices_count > 0:
            extra_device_price_per_month = (
                tariff.device_price_kopeks if tariff.device_price_kopeks is not None else settings.PRICE_PER_DEVICE
            )

    periods = []
    if tariff.period_prices:
        for period_str, price_kopeks in sorted(tariff.period_prices.items(), key=lambda x: int(x[0])):
            if price_kopeks is None or int(price_kopeks) < 0:
                continue  # Skip disabled periods (negative price)
            period_days = int(period_str)
            months = calculate_months_from_days(period_days)

            # Базовая цена тарифа
            base_tariff_price = int(price_kopeks)

            # Стоимость доп. устройств за этот период
            extra_devices_cost = calculate_period_device_cost(
                extra_device_price_per_month, extra_devices_count, period_days
            )

            # Apply per-category promo group discounts
            original_price = base_tariff_price + extra_devices_cost
            discount_amount = 0

            if promo_group:
                period_pct = promo_group.get_discount_percent('period', period_days)
                devices_pct = promo_group.get_discount_percent('devices', period_days)
                discounted_base = (
                    pricing_engine.apply_discount(base_tariff_price, period_pct)
                    if period_pct > 0
                    else base_tariff_price
                )
                discounted_devices = (
                    pricing_engine.apply_discount(extra_devices_cost, devices_pct)
                    if devices_pct > 0
                    else extra_devices_cost
                )
                final_price = discounted_base + discounted_devices
                discount_amount = original_price - final_price
                discount_percent = max(period_pct, devices_pct)
            else:
                discount_percent = 0
                final_price = original_price

            per_month = calculate_price_per_month(final_price, period_days)
            original_per_month = calculate_price_per_month(original_price, period_days)

            period_data: dict[str, Any] = {
                'days': period_days,
                'months': months,
                'label': format_period_description(period_days, language),
                'price_kopeks': final_price,
                'price_label': settings.format_price(final_price),
                'price_per_month_kopeks': per_month,
                'price_per_month_label': settings.format_price(per_month),
                # Период, отмеченный оператором как самый выгодный: кабинет
                # обводит его рамкой, бот ставит подпись в кнопке.
                'is_highlighted': tariff.highlight_period_days == period_days,
            }

            # Информация о доп. устройствах в цене
            if extra_devices_count > 0:
                period_data['extra_devices_count'] = extra_devices_count
                period_data['extra_devices_cost_kopeks'] = extra_devices_cost
                period_data['extra_devices_cost_label'] = settings.format_price(extra_devices_cost)
                period_data['base_tariff_price_kopeks'] = base_tariff_price
                period_data['base_tariff_price_label'] = settings.format_price(base_tariff_price)

            # Add discount info if discount is applied
            if discount_percent > 0:
                period_data['original_price_kopeks'] = original_price
                period_data['original_price_label'] = settings.format_price(original_price)
                period_data['original_per_month_kopeks'] = original_per_month
                period_data['original_per_month_label'] = settings.format_price(original_per_month)
                period_data['discount_percent'] = discount_percent
                period_data['discount_amount_kopeks'] = discount_amount
                period_data['discount_label'] = f'-{discount_percent}%'

            periods.append(period_data)

    texts = get_texts(language)
    traffic_label = (
        f'♾️ {texts.t("TRAFFIC_UNLIMITED_SHORT")}'
        if tariff.traffic_limit_gb == 0
        else texts.t('TARIFF_PURCHASE_TRAFFIC_GB').format(traffic=tariff.traffic_limit_gb)
    )

    # Суточная цена — как и периоды, только со скидкой группы: промокод накладывает
    # кабинет для показа и сервер при списании (PricingEngine.daily_group_price).
    original_daily_price = getattr(tariff, 'daily_price_kopeks', 0) or 0
    daily_price, daily_discount_percent = PricingEngine.daily_group_price(original_daily_price, user)
    if tariff.is_daily and extra_devices_count:
        daily_devices_cost = pricing_engine.tariff_device_price(
            tariff,
            actual_device_limit,
            1,
            daily_devices_billing_version=resolve_daily_devices_billing_version(
                tariff, subscription, actual_device_limit
            ),
        )
        devices_percent = promo_group.get_discount_percent('devices', 1) if promo_group else 0
        daily_price += pricing_engine.apply_discount(daily_devices_cost, devices_percent)
        original_daily_price += daily_devices_cost
        daily_discount_percent = round((1 - daily_price / original_daily_price) * 100) if original_daily_price else 0

    # Apply discount to custom price_per_day if applicable
    price_per_day = tariff.price_per_day_kopeks or 0
    original_price_per_day = price_per_day
    custom_days_discount_percent = 0
    if promo_group and price_per_day > 0:
        custom_days_discount_percent = promo_group.get_discount_percent('period', 30)  # Use 30-day rate as base
        if custom_days_discount_percent > 0:
            price_per_day = pricing_engine.apply_discount(price_per_day, custom_days_discount_percent)

    # Apply discount to device price if applicable
    device_price = tariff.device_price_kopeks if tariff.device_price_kopeks is not None else settings.PRICE_PER_DEVICE
    original_device_price = device_price
    device_discount_percent = 0
    if promo_group and device_price > 0:
        device_discount_percent = promo_group.get_discount_percent('devices', 30)
        if device_discount_percent > 0:
            device_price = pricing_engine.apply_discount(device_price, device_discount_percent)

    # Показываем реальное количество устройств (с докупленными) для текущего тарифа
    actual_device_limit = resolve_tariff_purchase_device_limit(tariff, subscription)

    response: dict[str, Any] = {
        'id': tariff.id,
        'name': tariff.name,
        'description': tariff.description,
        # Тариф отмечен оператором как выгодный: кабинет обводит карточку рамкой,
        # бот ставит подпись в кнопке списка.
        'is_highlighted': bool(tariff.is_highlighted),
        'tier_level': tariff.tier_level,
        'traffic_limit_gb': tariff.traffic_limit_gb,
        'traffic_limit_label': traffic_label,
        'is_unlimited_traffic': tariff.traffic_limit_gb == 0,
        'device_limit': actual_device_limit,
        'purchase_device_selection_supported': True,
        'base_device_limit': tariff.device_limit,
        'extra_devices_count': extra_devices_count,
        'device_price_kopeks': device_price,
        'servers_count': servers_count,
        'servers': servers,
        'periods': periods,
        'is_current': current_tariff_id == tariff.id if current_tariff_id else False,
        'is_available': tariff.is_active,
        # Произвольное количество дней
        'custom_days_enabled': tariff.custom_days_enabled,
        'price_per_day_kopeks': price_per_day,
        'min_days': tariff.min_days,
        'max_days': tariff.max_days,
        # Произвольный трафик при покупке
        'custom_traffic_enabled': tariff.custom_traffic_enabled,
        'traffic_price_per_gb_kopeks': tariff.traffic_price_per_gb_kopeks,
        'min_traffic_gb': tariff.min_traffic_gb,
        'max_traffic_gb': tariff.max_traffic_gb,
        # Докупка трафика
        'traffic_topup_enabled': tariff.traffic_topup_enabled,
        'traffic_topup_packages': tariff.get_traffic_topup_packages()
        if hasattr(tariff, 'get_traffic_topup_packages')
        else {},
        'max_topup_traffic_gb': tariff.max_topup_traffic_gb,
        # Дневной тариф
        'is_daily': getattr(tariff, 'is_daily', False),
        'daily_price_kopeks': daily_price,
        # Сброс трафика
        'traffic_reset_mode': tariff.traffic_reset_mode or settings.DEFAULT_TRAFFIC_RESET_STRATEGY,
    }

    # Add promo group info if user has discounts
    if promo_group_name:
        response['promo_group_name'] = promo_group_name

    # Add original prices if discounts were applied
    if device_discount_percent > 0:
        response['original_device_price_kopeks'] = original_device_price
        response['device_discount_percent'] = device_discount_percent

    if daily_discount_percent > 0 and original_daily_price > 0:
        response['original_daily_price_kopeks'] = original_daily_price
        response['daily_discount_percent'] = daily_discount_percent

    if custom_days_discount_percent > 0 and original_price_per_day > 0:
        response['original_price_per_day_kopeks'] = original_price_per_day
        response['custom_days_discount_percent'] = custom_days_discount_percent

    if tariff.custom_days_enabled:
        # Custom days use exact-period rates and discount whole category totals.
        # Keep legacy discounted units for other consumers of purchase-options.
        custom_group = pricing_engine.resolve_promo_group(user)
        if custom_group is not None and not tariff.is_available_for_promo_group(custom_group.id):
            custom_group = None
        discount_days = set()
        if custom_group is not None:
            discount_days.update(custom_group._get_period_discounts_map())
            if custom_group.is_default and settings.is_base_promo_group_period_discount_enabled():
                discount_days.update(settings.get_base_promo_group_period_discounts())
        response['custom_days_pricing'] = {
            'price_per_day_kopeks': original_price_per_day,
            'device_price_kopeks': original_device_price,
            'period_prices': tariff.period_prices or {},
            'default_device_discount_percent': custom_group.get_discount_percent('devices') if custom_group else 0,
            'discounts_by_days': {
                str(days): {
                    'period': custom_group.get_discount_percent('period', days),
                    'devices': custom_group.get_discount_percent('devices', days),
                }
                for days in sorted(discount_days)
            },
        }

    return response


@router.get('/purchase-options')
async def get_purchase_options(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = None,
) -> dict[str, Any]:
    """Get all subscription purchase options (periods, servers, traffic, devices)."""
    from .payhot_recurrent import payhot_availability

    payhot_policy = await payhot_availability(db, user)
    try:
        settings.get_sales_mode()

        # Tariffs mode - return list of tariffs
        if settings.is_tariffs_mode():
            # Use get_primary_promo_group() for correct promo group resolution
            # (handles both legacy promo_group FK and new user_promo_groups M2M)
            promo_group = user.get_primary_promo_group() if hasattr(user, 'get_primary_promo_group') else None
            if promo_group is None:
                # Fallback to legacy promo_group attribute
                promo_group = getattr(user, 'promo_group', None)
            promo_group_id = promo_group.id if promo_group else None
            tariffs = await get_tariffs_for_user(db, promo_group_id)

            if settings.is_multi_tariff_enabled():
                from app.database.crud.subscription import get_active_subscriptions_by_user_id

                active_subs = await get_active_subscriptions_by_user_id(db, user.id)
                purchased_tariff_ids = {s.tariff_id for s in active_subs if s.tariff_id and not s.is_trial}

                if subscription_id:
                    from app.database.crud.subscription import get_subscription_by_id_for_user

                    subscription = await get_subscription_by_id_for_user(db, subscription_id, user.id)
                elif active_subs:
                    _non_daily = [s for s in active_subs if not getattr(s, 'is_daily_tariff', False)]
                    _pool = _non_daily or active_subs
                    subscription = max(_pool, key=lambda s: s.days_left)
                else:
                    subscription = None
            else:
                purchased_tariff_ids = set()
                subscription = await get_subscription_by_user_id(db, user.id)
            current_tariff_id = subscription.tariff_id if subscription else None
            language = getattr(user, 'language', 'ru') or 'ru'

            # Determine subscription status for frontend to decide purchase vs switch flow
            subscription_status = None
            subscription_is_expired = False
            if subscription:
                subscription_status = subscription.actual_status
                if subscription_status == 'expired' and switch_remaining_days(subscription) > 0:
                    # Суточная подписка между списаниями или на паузе не истекла: это смена, а не покупка
                    subscription_status = 'active'
                subscription_is_expired = subscription_status == 'expired'

            # Free (0₽) source tariff: switching is blocked (free_tariff_cannot_switch,
            # TARIFF_SWITCH_RESET_FREE_DAYS) — frontend must offer the purchase flow
            # instead of the prorated switch.
            subscription_on_free_tariff = False
            if current_tariff_id and settings.TARIFF_SWITCH_RESET_FREE_DAYS:
                _current_tariff = await get_tariff_by_id(db, current_tariff_id)
                subscription_on_free_tariff = bool(_current_tariff is not None and _current_tariff.is_free)

            tariff_responses = []
            for tariff in tariffs:
                # В мульти-тарифе покупка другого тарифа — новая подписка, а не смена этой.
                purchase_target = subscription
                if (
                    settings.is_multi_tariff_enabled()
                    and subscription is not None
                    and subscription.tariff_id not in (None, tariff.id)
                ):
                    purchase_target = None
                tariff_data = await _build_tariff_response(
                    db, tariff, current_tariff_id, language, user, purchase_target
                )
                # In multi-tariff mode: mark purchased tariffs so frontend can filter them
                if settings.is_multi_tariff_enabled() and tariff.id in purchased_tariff_ids:
                    tariff_data['is_purchased'] = True
                else:
                    tariff_data['is_purchased'] = False
                tariff_responses.append(tariff_data)

            return {
                'sales_mode': 'tariffs',
                'tariffs': tariff_responses,
                'current_tariff_id': current_tariff_id,
                'balance_kopeks': user.balance_kopeks,
                'balance_label': settings.format_price(user.balance_kopeks),
                # Include subscription status info for frontend decision making
                'subscription_status': subscription_status,
                'subscription_is_expired': subscription_is_expired,
                'subscription_on_free_tariff': subscription_on_free_tariff,
                'has_subscription': subscription is not None,
                # Multi-tariff: all tariffs purchased flag for frontend fallback
                'all_tariffs_purchased': len(purchased_tariff_ids) >= len(tariffs)
                if settings.is_multi_tariff_enabled()
                else False,
                # Мультитариф: купленный тариф можно купить ещё раз (as_copy) и
                # перейти на него сменой. Клиент без этого флага прячет такие тарифы.
                'tariff_copies_enabled': settings.is_multi_tariff_enabled(),
                # Направления смены тарифа
                'tariff_switch_upgrade_enabled': settings.TARIFF_SWITCH_UPGRADE_ENABLED,
                'tariff_switch_downgrade_enabled': settings.TARIFF_SWITCH_DOWNGRADE_ENABLED,
                # СБП-оформление (Platega recurrent): фронт показывает кнопку
                # «Оформить с автооплатой СБП» рядом с покупкой с баланса.
                'payhot_recurrent_enabled': payhot_policy['enabled'],
                'payhot_recurrent_methods': payhot_policy['methods'],
                'platega_recurrent_enabled': settings.is_platega_recurrent_enabled(),
                # Автопродление Lava: фронт показывает переключатель на странице
                # подписки, если фича включена.
                'lava_recurrent_enabled': settings.is_lava_recurrent_enabled(),
                'cashera_recurrent_enabled': settings.is_cashera_recurrent_enabled(),
                'cispay_recurrent_enabled': (await get_cispay_recurrent_policy(db, user=user, channel='cabinet'))[
                    'enabled'
                ],
            }

        # Classic mode - return periods
        context = await purchase_service.build_options(db, user, subscription_id=subscription_id)
        payload = context.payload
        payload['sales_mode'] = 'classic'
        payload['payhot_recurrent_enabled'] = payhot_policy['enabled']
        payload['payhot_recurrent_methods'] = payhot_policy['methods']
        # Автооплата — свойство системы, а не режима продаж. Без этих признаков
        # кабинет спрашивал состояние автооплаты у каждой подписки и узнавал об
        # отключённой фиче из ответа 403 — по красной строке в консоли на запрос.
        payload['platega_recurrent_enabled'] = settings.is_platega_recurrent_enabled()
        payload['lava_recurrent_enabled'] = settings.is_lava_recurrent_enabled()
        payload['cashera_recurrent_enabled'] = settings.is_cashera_recurrent_enabled()
        return payload

    except PurchaseValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except Exception as e:
        logger.error('Failed to build purchase options for user', user_id=user.id, error=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to load purchase options',
        )


@router.post('/purchase-preview')
async def preview_purchase(
    request: PurchasePreviewRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    """Calculate and preview the total price for selected options (classic mode only)."""
    # This endpoint is for classic mode only, tariffs mode uses /purchase-tariff
    if settings.is_tariffs_mode():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='This endpoint is not available in tariffs mode. Use /purchase-tariff instead.',
        )

    try:
        context = await purchase_service.build_options(db, user)

        # Convert request to dict for parsing
        selection_dict = {
            'period_id': request.selection.period_id,
            'period_days': request.selection.period_days,
            'traffic_value': request.selection.traffic_value,
            'servers': request.selection.servers,
            'devices': request.selection.devices,
        }

        selection = purchase_service.parse_selection(context, selection_dict)
        pricing = await purchase_service.calculate_pricing(db, context, selection)
        preview = purchase_service.build_preview_payload(context, pricing)

        return preview

    except PurchaseValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except Exception as e:
        logger.error('Failed to calculate purchase preview for user', user_id=user.id, error=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to calculate price',
        )


@router.post('/purchase')
async def submit_purchase(
    request: PurchasePreviewRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    """Submit subscription purchase (deduct from balance, classic mode only)."""
    if getattr(user, 'restriction_subscription', False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Subscription purchases are restricted for this account',
        )

    # This endpoint is for classic mode only, tariffs mode uses /purchase-tariff
    if settings.is_tariffs_mode():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='This endpoint is not available in tariffs mode. Use /purchase-tariff instead.',
        )

    try:
        from app.database.crud.user import lock_user_for_pricing

        user = await lock_user_for_pricing(db, user.id)
        context = await purchase_service.build_options(db, user)

        # Convert request to dict for parsing
        selection_dict = {
            'period_id': request.selection.period_id,
            'period_days': request.selection.period_days,
            'traffic_value': request.selection.traffic_value,
            'servers': request.selection.servers,
            'devices': request.selection.devices,
        }

        selection = purchase_service.parse_selection(context, selection_dict)
        pricing = await purchase_service.calculate_pricing(db, context, selection)
        result = await purchase_service.submit_purchase(db, context, pricing)

        subscription = result['subscription']

        # Send email notification for email-only users
        if not user.telegram_id and user.email and user.email_verified:
            try:
                is_new_subscription = result.get('was_trial_conversion') or not context.subscription
                notification_type = (
                    NotificationType.SUBSCRIPTION_ACTIVATED
                    if is_new_subscription
                    else NotificationType.SUBSCRIPTION_RENEWED
                )
                end_date_str = format_local_datetime(subscription.end_date, '%d.%m.%Y') if subscription.end_date else ''
                await notification_delivery_service.send_notification(
                    user=user,
                    notification_type=notification_type,
                    context={
                        'expires_at': end_date_str,  # for SUBSCRIPTION_ACTIVATED
                        'new_expires_at': end_date_str,  # for SUBSCRIPTION_RENEWED
                        'traffic_limit_gb': subscription.traffic_limit_gb,
                        'device_limit': subscription.device_limit,
                        'tariff_name': '',  # classic mode has no tariff
                    },
                    bot=None,
                )
            except Exception as notif_error:
                logger.warning('Failed to send subscription notification to', email=user.email, notif_error=notif_error)

        # Отправляем уведомление админам о покупке подписки
        try:
            from app.bot_factory import create_bot
            from app.services.admin_notification_service import AdminNotificationService

            if getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False):
                bot = create_bot()
                try:
                    notification_service = AdminNotificationService(bot)
                    is_new_subscription = result.get('was_trial_conversion') or not context.subscription
                    await notification_service.send_subscription_purchase_notification(
                        db=db,
                        user=user,
                        subscription=subscription,
                        transaction=result.get('transaction'),
                        period_days=selection.period.days,
                        was_trial_conversion=result.get('was_trial_conversion', False),
                        amount_kopeks=pricing.final_total,
                        purchase_type='renewal' if not is_new_subscription else 'first_purchase',
                    )
                finally:
                    await bot.session.close()
        except Exception as e:
            logger.error('Failed to send admin notification for subscription purchase', error=e)

        # Reload the committed state before building the response
        await db.refresh(subscription)

        # Persist Yandex CID (if frontend cached it) and fire offline-conv
        # purchase event — closes the race where the separate /yandex-cid POST
        # hadn't completed yet. See #558449.
        try:
            from app.services import yandex_offline_conv_service as yandex_conv

            # Purchase event fires centrally from create_transaction; here we
            # only persist the request-body CID synchronously (#558449).
            await yandex_conv.store_cid_only(
                user.id,
                request.yandex_cid,
            )
        except Exception as yconv_err:
            logger.debug('yandex_conv purchase hook failed (non-fatal)', user_id=user.id, error=str(yconv_err))

        return {
            'success': True,
            'message': result['message'],
            'subscription': _subscription_to_response(subscription, user=user),
            'was_trial_conversion': result.get('was_trial_conversion', False),
        }

    except PurchaseValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except PurchaseBalanceError as e:
        # Save cart for auto-purchase after balance top-up
        try:
            total_price = pricing.final_total if 'pricing' in locals() else 0
            cart_data = {
                'cart_mode': 'subscription_purchase',
                'period_id': request.selection.period_id,
                'period_days': request.selection.period_days,
                'traffic_gb': request.selection.traffic_value,  # _prepare_auto_purchase expects traffic_gb
                'countries': request.selection.servers,  # _prepare_auto_purchase expects countries
                'devices': request.selection.devices,
                'total_price': total_price,
                'user_id': user.id,
                'saved_cart': True,
                'return_to_cart': True,
                'source': 'cabinet',
            }
            await user_cart_service.save_user_cart(user.id, cart_data)
            logger.info('Cart saved for auto-purchase (cabinet /purchase) user', user_id=user.id)
        except Exception as cart_error:
            logger.error('Error saving cart for auto-purchase (cabinet /purchase)', cart_error=cart_error)

        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                'code': 'insufficient_funds',
                'message': str(e),
                'cart_saved': True,
                'cart_mode': 'subscription_purchase',
            },
        )
    except Exception as e:
        logger.error('Failed to submit purchase for user', user_id=user.id, error=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to process purchase',
        )


# ============ Tariff Purchase (for tariffs mode) ============


async def _resolve_tariff_purchase_target(
    db: AsyncSession, user: User, tariff: Tariff, request: TariffPurchaseRequest | TariffPurchasePreviewRequest
):
    """Use the same target resolution for preview and confirmation."""
    existing_subscription = None
    if settings.is_multi_tariff_enabled() and _is_copy_purchase(request):
        # Ещё одна копия тарифа, который у человека уже живёт: живые подписки
        # тарифа — не цель. Конверсия триала и реанимация истёкшей копии — по
        # общему правилу create_paid_subscription.
        if request.subscription_id is not None:
            raise HTTPException(status_code=409, detail={'code': 'copy_requires_new_subscription'})
        await _ensure_tariff_copy_allowed(db, user.id)
        if (
            isinstance(request, TariffPurchasePreviewRequest)
            or getattr(request, 'selected_device_limit', None) is not None
        ):
            from app.database.crud.subscription import resolve_trial_conversion_candidate

            existing_subscription = await resolve_trial_conversion_candidate(db, user.id, tariff.id, as_copy=True)
    elif settings.is_multi_tariff_enabled():
        if request.subscription_id is not None:
            existing_subscription = await get_subscription_by_id_for_user(db, request.subscription_id, user.id)
            if existing_subscription is None:
                raise HTTPException(status_code=404, detail='Subscription not found')
            if existing_subscription is not None and existing_subscription.tariff_id is None:
                # Старая подписка (куплена в классике, тариф не задан): тариф
                # надевается на неё же — та же строка и тот же аккаунт панели,
                # у человека остаётся прежняя ссылка. Живая подписка этого
                # тарифа уже есть → отказ до списания, а не падение на
                # частичном уникальном индексе после.
                await _ensure_tariff_not_already_active(db, user.id, tariff.id)
            elif existing_subscription and existing_subscription.tariff_id != tariff.id:
                # A paid switch must use the switch endpoint and its quote.
                # Discarding the explicit source would charge for a new
                # subscription (or renew a different one) instead.
                if not existing_subscription.is_trial and existing_subscription.actual_status in (
                    'active',
                    'limited',
                ):
                    source_tariff = await get_tariff_by_id(db, existing_subscription.tariff_id)
                    purchase_fallback = (
                        settings.TARIFF_SWITCH_RESET_FREE_DAYS and source_tariff is not None and source_tariff.is_free
                    )
                    if not purchase_fallback:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={
                                'code': 'subscription_tariff_mismatch',
                                'message': 'Для выбранной подписки требуется смена тарифа. '
                                'Обновите страницу и выберите «Сменить тариф».',
                            },
                        )
                # Trial/expired/free-source purchases retain their existing
                # conversion policy; they have no paid switch quote.
                logger.warning(
                    'Cabinet purchase: explicit subscription_id has divergent tariff_id; falling back',
                    request_subscription_id=request.subscription_id,
                    pinned_tariff_id=existing_subscription.tariff_id,
                    request_tariff_id=tariff.id,
                    user_id=user.id,
                )
                existing_subscription = None
        if existing_subscription is None:
            from app.database.crud.subscription import get_subscription_by_user_and_tariff

            # include_inactive=True so an EXPIRED (or disabled) trial of THIS
            # tariff is found and converted in place via the extend branch
            # below (same Remnawave user → same link). Without it the expired
            # trial is invisible → killed → re-created with a new link.
            existing_subscription = await get_subscription_by_user_and_tariff(
                db, user.id, tariff.id, include_inactive=True
            )
    elif request.subscription_id is not None:
        existing_subscription = await get_subscription_by_id_for_user(db, request.subscription_id, user.id)
        if existing_subscription is None:
            raise HTTPException(status_code=404, detail='Subscription not found')
    else:
        existing_subscription = await get_subscription_by_user_id(db, user.id)
    if (
        existing_subscription is None
        and settings.is_multi_tariff_enabled()
        and not _is_copy_purchase(request)
        and (
            isinstance(request, TariffPurchasePreviewRequest)
            or getattr(request, 'selected_device_limit', None) is not None
        )
    ):
        from app.database.crud.subscription import resolve_trial_conversion_candidate

        existing_subscription = await resolve_trial_conversion_candidate(db, user.id, tariff.id)
    if existing_subscription is not None:
        from app.services.cispay_recurrent_guard import require_no_cispay

        try:
            await require_no_cispay(db, user_id=user.id, subscription_id=existing_subscription.id)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
    # Бесплатный тариф поверх действующей платной подписки — переход с платного на
    # бесплатный: оплаченные дни сгорели бы при возврате на платный тариф.
    if await paid_to_free_switch_blocked_for(db, existing_subscription, tariff):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=paid_to_free_switch_error(getattr(user, 'language', None)),
        )
    return existing_subscription


@router.post('/purchase-tariff/preview')
async def preview_tariff_purchase(
    request: TariffPurchasePreviewRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    from app.services.tariff_purchase_devices import DeviceSelectionError
    from app.services.tariff_purchase_quote import (
        PurchaseQuoteError,
        calculate_purchase_quote,
        purchase_quote_terms,
        save_purchase_quote,
    )

    if getattr(user, 'restriction_subscription', False):
        raise HTTPException(status_code=403, detail='Subscription purchases are restricted for this account')
    if not settings.is_tariffs_mode():
        raise HTTPException(status_code=400, detail='Tariffs mode is not enabled')
    tariff = await get_tariff_by_id(db, request.tariff_id)
    if tariff is None or not tariff.is_active:
        raise HTTPException(status_code=404, detail='Tariff not found or inactive')
    group = user.get_primary_promo_group()
    if not tariff.is_available_for_promo_group(group.id if group else None):
        raise HTTPException(status_code=403, detail='This tariff is not available for your promo group')
    target = await _resolve_tariff_purchase_target(db, user, tariff, request)
    try:
        quote = await calculate_purchase_quote(
            tariff,
            user,
            target,
            period_days=request.period_days,
            selected_device_limit=request.selected_device_limit,
            traffic_gb=request.traffic_gb,
        )
        terms = purchase_quote_terms(request, target, quote)
        quote_id, expires_at = await save_purchase_quote(user.id, 'cabinet', terms)
    except (PurchaseQuoteError, DeviceSelectionError) as error:
        raise HTTPException(
            status_code=503 if error.code == 'quote_unavailable' else 409, detail={'code': error.code}
        ) from error
    from app.services.recurrent_purchase_selection import find_recurrent_pending_intent

    recurrent_pending = await find_recurrent_pending_intent(db, target) if target is not None else None
    return {
        'recurrent_checkout_pending': recurrent_pending is not None,
        'quote_id': str(quote_id),
        'expires_at': expires_at,
        'tariff_id': tariff.id,
        'subscription_id': target.id if target else None,
        'period_days': request.period_days,
        'traffic_gb': quote.traffic_limit_gb,
        'device_selection': asdict(quote.devices),
        'purchase_kind': quote.purchase_kind,
        'tariff_cost_kopeks': quote.pricing.base_price,
        'devices_cost_kopeks': quote.pricing.devices_price,
        'traffic_cost_kopeks': quote.pricing.traffic_price,
        'discount_kopeks': quote.pricing.promo_group_discount + quote.pricing.promo_offer_discount,
        'total_kopeks': quote.pricing.final_total,
        'next_daily_charge_kopeks': quote.next_daily_charge_kopeks,
        'balance_kopeks': user.balance_kopeks,
        'missing_kopeks': max(0, quote.pricing.final_total - user.balance_kopeks),
        'billing_mode': 'daily' if tariff.is_daily else 'period',
    }


@router.post('/purchase-tariff')
async def purchase_tariff(
    request: TariffCheckoutRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    """Purchase a tariff (for tariffs mode)."""
    purchase_user_id = user.id
    checkout_external_id = None
    selected_devices = getattr(request, 'selected_device_limit', None)
    device_checkout = selected_devices is not None
    try:
        from app.database.crud.user import lock_user_for_pricing

        if device_checkout:
            user = await lock_user_for_pricing(db, user.id)
            from app.database.models import TariffPurchaseIntent
            from app.services.tariff_purchase_quote import purchase_fingerprint, purchase_parameters

            parameters = purchase_parameters(request)
            fingerprint = purchase_fingerprint(parameters)
            completed = await db.scalar(
                select(TariffPurchaseIntent).where(
                    TariffPurchaseIntent.user_id == purchase_user_id,
                    TariffPurchaseIntent.checkout_id == str(request.checkout_id),
                )
            )
            if completed is not None:
                if completed.fingerprint != fingerprint:
                    raise HTTPException(status_code=409, detail={'code': 'checkout_conflict'})
                return {
                    'success': True,
                    'subscription_id': completed.subscription_id,
                    'charged_amount': completed.charged_kopeks,
                    'already_processed': True,
                }

        if getattr(user, 'restriction_subscription', False):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='Subscription purchases are restricted for this account',
            )

        # Check tariffs mode
        if not settings.is_tariffs_mode():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Tariffs mode is not enabled',
            )

        # Get tariff
        tariff = await get_tariff_by_id(db, request.tariff_id)
        if not tariff or not tariff.is_active:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Tariff not found or inactive',
            )

        # Lock user BEFORE price computation to prevent TOCTOU on promo offer
        if not device_checkout:
            user = await lock_user_for_pricing(db, user.id)

        if device_checkout:
            await db.refresh(tariff, with_for_update={'read': True})
            if not tariff.is_active or getattr(user, 'restriction_subscription', False):
                raise HTTPException(status_code=409, detail={'code': 'quote_changed'})

        if request.checkout_id is not None and (not tariff.is_daily or device_checkout):
            from app.services.subscription_auto_purchase_service import _saved_tariff_checkout_external_id

            checkout_external_id = _saved_tariff_checkout_external_id(
                purchase_user_id, {'tariff_checkout_id': str(request.checkout_id)}
            )
            existing_payment = await db.scalar(
                select(Transaction.id).where(
                    Transaction.external_id == checkout_external_id,
                    Transaction.payment_method == PaymentMethod.BALANCE.value,
                )
            )
            if existing_payment is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        'code': 'checkout_already_processed',
                        'message': 'Эта покупка уже принята. Проверьте список подписок перед новой покупкой.',
                    },
                )

        # Check tariff availability for user's promo group and get promo group for discounts
        promo_group = user.get_primary_promo_group() if hasattr(user, 'get_primary_promo_group') else None
        promo_group_id = promo_group.id if promo_group else None
        if not tariff.is_available_for_promo_group(promo_group_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='This tariff is not available for your promo group',
            )

        # Суточный тариф покупается на день; остальные — только на предложенный
        # период (общее правило для кабинета, Mini App и бота).
        is_daily_tariff = getattr(tariff, 'is_daily', False)
        try:
            period_days = resolve_tariff_purchase_period(tariff, request.period_days)
        except TariffPeriodError as error:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Selected period is not available for this tariff',
            ) from error

        # Determine traffic limit (custom traffic support)
        traffic_limit_gb = tariff.traffic_limit_gb
        custom_traffic_gb = None
        if request.traffic_gb is not None and tariff.can_purchase_custom_traffic():
            # Validate against the tariff's allowed custom-traffic range. Without this an
            # out-of-range value makes get_price_for_custom_traffic() return None, which the
            # pricing engine treats as 0 — provisioning free (even unlimited) traffic. The
            # bot-side flow clamps the same input (tariff_purchase.py); mirror that here.
            if request.traffic_gb < tariff.min_traffic_gb or request.traffic_gb > tariff.max_traffic_gb:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f'Traffic must be between {tariff.min_traffic_gb} and '
                        f'{tariff.max_traffic_gb} GB for this tariff'
                    ),
                )
            custom_traffic_gb = request.traffic_gb
            traffic_limit_gb = request.traffic_gb

        # Determine device_limit for renewal pricing.
        #
        # When the frontend passes an explicit ``subscription_id`` (the
        # user clicked "Renew this subscription" rather than a fresh
        # catalog buy), use it via the ownership-checked lookup. This
        # is race-resistant: even if a concurrent panel webhook briefly
        # flips the target sub's status between request arrival and
        # this query, the ID-based lookup still finds the right row.
        # Without this pin, the bot was hitting the partial UNIQUE
        # ``uq_subscriptions_user_tariff_active`` on confirm and
        # logging "Тариф уже активен" — the exact production scenario
        # the bot-side fix already closed (commit 5cd53e4c).
        existing_subscription = await _resolve_tariff_purchase_target(db, user, tariff, request)
        # Поиск подписки мог закоммитить и отпустить кошелёк: берём его снова и перечитываем подписку.
        user = await lock_user_for_pricing(db, user.id)
        if existing_subscription is not None and existing_subscription.tariff_id != tariff.id:
            from app.services.traffic_purchase_service import settle_packages_before_switch

            try:
                settled = await settle_packages_before_switch(db, existing_subscription)
            except Exception as error:
                logger.warning('Покупка тарифа отклонена до оплаты: учёт трафика недоступен', error=error)
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail='Tariff was not purchased. No funds were charged. Please try again.',
                ) from error
            if settled:
                return await purchase_tariff(request, user=user, db=db)
        if (
            is_daily_tariff
            and existing_subscription is not None
            and existing_subscription.tariff_id == tariff.id
            and not existing_subscription.is_trial
            and existing_subscription.is_active
            and not existing_subscription.is_daily_paused
        ):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Daily tariff is already active')
        from app.services.tariff_purchase_quote import PurchaseQuoteError, validate_purchase_duration

        try:
            validate_purchase_duration(period_days, existing_subscription)
        except PurchaseQuoteError as error:
            raise HTTPException(status_code=409, detail={'code': error.code}) from error

        if device_checkout:
            from app.services.tariff_purchase_devices import DeviceSelectionError
            from app.services.tariff_purchase_quote import (
                PurchaseQuoteError,
                calculate_purchase_quote,
                load_purchase_quote,
                purchase_quote_terms,
            )

            try:
                agreed_terms = await load_purchase_quote(user.id, 'cabinet', request.quote_id)
                quote = await calculate_purchase_quote(
                    tariff,
                    user,
                    existing_subscription,
                    period_days=period_days,
                    selected_device_limit=selected_devices,
                    traffic_gb=request.traffic_gb,
                )
                current_terms = purchase_quote_terms(request, existing_subscription, quote)
                if current_terms != agreed_terms:
                    raise PurchaseQuoteError('quote_changed')
            except (PurchaseQuoteError, DeviceSelectionError) as error:
                raise HTTPException(status_code=409, detail={'code': error.code}) from error
            effective_device_limit = quote.devices.effective_limit
            result = quote.pricing
        else:
            effective_device_limit = resolve_tariff_purchase_device_limit(tariff, existing_subscription)
            device_limit = effective_device_limit

            # Calculate price via PricingEngine (single source of truth)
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
        price_kopeks = result.final_total
        original_price = result.original_total
        bd = result.breakdown
        group_pcts = bd.get('group_discount_pct', {})
        discount_percent = group_pcts.get('period', 0)
        promo_offer_discount_percent = bd.get('offer_discount_pct', 0)
        promo_offer_discount_value = result.promo_offer_discount
        price_before_promo_offer = price_kopeks + promo_offer_discount_value

        # Safety guard: reject purchases whose price is zero because nothing is
        # configured. Use original_total (pre-discount price) — base_price is
        # already discounted, so a 100% group discount legitimately makes it 0.
        #
        # Нулевая цена сама по себе поломкой НЕ является: бесплатный тариф в
        # проекте штатный, и бот его продаёт. Признак настроенности — наличие
        # цены периода, а не её величина; раньше здесь стояла проверка «> 0», и
        # тариф, показанный кабинетом как «Бесплатно», купить было нельзя.
        try:
            ensure_tariff_total_payable(
                tariff, period_days, final_total=price_kopeks, original_total=result.original_total
            )
        except TariffPeriodError as error:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Invalid tariff period or pricing configuration',
            ) from error

        # Check balance
        if price_kopeks > 0 and user.balance_kopeks < price_kopeks:
            missing = price_kopeks - user.balance_kopeks

            # Save cart for auto-purchase after balance top-up
            if is_daily_tariff:
                cart_data = {
                    'cart_mode': 'daily_tariff_purchase',
                    'period_days': 1,
                    'tariff_id': tariff.id,
                    'is_daily': True,
                    'daily_price_kopeks': price_kopeks,
                    'total_price': price_kopeks,
                    'user_id': user.id,
                    'saved_cart': True,
                    'missing_amount': missing,
                    'return_to_cart': True,
                    'description': f'Покупка суточного тарифа {tariff.name}',
                    'traffic_limit_gb': tariff.traffic_limit_gb,
                    'device_limit': effective_device_limit,
                    'allowed_squads': tariff.allowed_squads or [],
                    'consume_promo_offer': promo_offer_discount_value > 0,
                    'source': 'cabinet',
                    'subscription_id': existing_subscription.id if existing_subscription else None,
                }
            else:
                cart_data = {
                    'cart_mode': 'tariff_purchase',
                    'tariff_id': tariff.id,
                    'period_days': period_days,
                    'total_price': price_kopeks,
                    'user_id': user.id,
                    'saved_cart': True,
                    'missing_amount': missing,
                    'return_to_cart': True,
                    'description': f'Покупка тарифа {tariff.name} на {period_days} дней',
                    'traffic_limit_gb': traffic_limit_gb,
                    'custom_traffic_gb': custom_traffic_gb,
                    'device_limit': effective_device_limit,
                    'allowed_squads': tariff.allowed_squads or [],
                    'discount_percent': discount_percent,
                    'consume_promo_offer': promo_offer_discount_value > 0,
                    'source': 'cabinet',
                    'subscription_id': existing_subscription.id if existing_subscription else None,
                }
            if _is_copy_purchase(request):
                from app.database.crud.subscription import new_tariff_copy_key

                # Корзина копии: после пополнения автопокупка заведёт новую подписку,
                # а не продлит живую того же тарифа.
                cart_data['copy_key'] = new_tariff_copy_key()

            if checkout_external_id is not None:
                cart_data['tariff_checkout_id'] = str(request.checkout_id)
            if device_checkout:
                cart_data['selected_device_limit'] = selected_devices
                cart_data['device_quote_terms'] = agreed_terms
                cart_data['device_parameters'] = parameters

            cart_saved = False
            try:
                cart_saved = bool(await user_cart_service.save_user_cart(user.id, cart_data))
                logger.info('Cart saved for auto-purchase (cabinet) user tariff', user_id=user.id, tariff_id=tariff.id)
            except Exception as e:
                logger.error('Error saving cart for auto-purchase (cabinet)', error=e)
            if device_checkout and not cart_saved:
                raise HTTPException(status_code=503, detail={'code': 'cart_unavailable'})

            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    'code': 'insufficient_funds',
                    'message': f'Недостаточно средств. Не хватает {settings.format_price(missing, round_kopeks=False)}',
                    'missing_amount': missing,
                    'cart_saved': cart_saved,
                    'cart_mode': cart_data['cart_mode'],
                },
            )

        subscription = existing_subscription
        copy_key = None
        if _is_copy_purchase(request):
            from app.database.crud.subscription import new_tariff_copy_key

            if subscription is not None and not subscription.is_trial:
                raise HTTPException(status_code=409, detail={'code': 'copy_requires_new_subscription'})
            copy_key = new_tariff_copy_key()

        # Get server squads from tariff
        squads = tariff.allowed_squads or []

        # If allowed_squads is empty, it means "all servers"
        if not squads:
            from app.database.crud.server_squad import get_all_server_squads

            all_servers, _ = await get_all_server_squads(db, available_only=True)
            squads = [s.squad_uuid for s in all_servers if s.squad_uuid]

        from app.services.checkout_squad_validation import CheckoutSquadsUnavailableError, validate_checkout_squads

        try:
            await validate_checkout_squads(squads)
        except CheckoutSquadsUnavailableError as error:
            raise HTTPException(status_code=409, detail={'code': error.code, 'message': error.message}) from error

        # Charge balance
        if is_daily_tariff:
            description = f"Активация суточного тарифа '{tariff.name}'"
        else:
            description = f"Покупка тарифа '{tariff.name}' на {period_days} дней"
        if discount_percent > 0:
            description += f' (скидка {discount_percent}%)'
        if promo_offer_discount_value > 0:
            description += f' (промо -{promo_offer_discount_percent}%)'
        managed_purchase = getattr(subscription, 'traffic_accounting_mode', None) in ('managed', 'migrating')
        atomic_charge = bool(checkout_external_id) or is_daily_tariff or managed_purchase
        saved_promo = (
            user.promo_offer_discount_percent,
            user.promo_offer_discount_source,
            user.promo_offer_discount_expires_at,
        )
        try:
            success = await subtract_user_balance(
                db,
                user,
                price_kopeks,
                description,
                consume_promo_offer=promo_offer_discount_value > 0,
                mark_as_paid_subscription=True,
                **({'commit': False} if atomic_charge else {}),
            )
            if not success:
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail='Failed to charge balance')
            transaction = await create_transaction(
                db=db,
                user_id=purchase_user_id,
                type=TransactionType.SUBSCRIPTION_PAYMENT,
                amount_kopeks=price_kopeks,
                description=description,
                payment_method=PaymentMethod.BALANCE,
                **(
                    {'external_id': checkout_external_id, 'is_completed': False, 'commit': False}
                    if checkout_external_id
                    else {'commit': False}
                    if is_daily_tariff or managed_purchase
                    else {}
                ),
            )
            if checkout_external_id and not device_checkout and not managed_purchase:
                await db.commit()
        except Exception:
            if atomic_charge:
                await db.rollback()
            raise
        transaction_id = transaction.id

        # Плоские копии для веток возврата средств ниже: после db.rollback()
        # ORM-объекты expired, а синхронный доступ к их атрибутам в async-контексте
        # падает с MissingGreenlet — компенсация обязана работать без живых инстансов.
        refund_user_id = user.id
        refund_tariff_id = tariff.id
        refund_tariff_name = tariff.name

        async def _refund_charge(reason: str) -> None:
            """Возврат уже списанной суммы после db.rollback().

            Сбои возврата только логируем (CRITICAL): исходную ошибку покупки
            маскировать нельзя, а двойного списания здесь быть не может.
            """
            if is_daily_tariff or device_checkout or managed_purchase:
                # Debit/product/ledger were rolled back together.
                return
            try:
                refund_user = await get_user_by_id(db, refund_user_id)
                if refund_user is None:
                    logger.critical(
                        'CRITICAL: пользователь не найден для возврата средств после ошибки покупки тарифа',
                        user_id=refund_user_id,
                        price_kopeks=price_kopeks,
                    )
                    await _persist_failed_refund(refund_user_id, price_kopeks, reason, 'user not found for refund')
                    return
                # add_user_balance swallows its own errors and returns False rather than
                # raising, so the return value — not just an exception — must be checked;
                # otherwise a failed refund would be lost silently (#3031).
                refund_success = await add_user_balance(
                    db,
                    refund_user,
                    price_kopeks,
                    reason,
                    create_transaction=not bool(checkout_external_id),
                    transaction_type=TransactionType.REFUND,
                    **({'commit': False} if checkout_external_id else {}),
                )
                if not refund_success:
                    if checkout_external_id:
                        await db.rollback()
                    logger.critical(
                        'CRITICAL: add_user_balance вернул False при возврате средств в кабинете',
                        user_id=refund_user_id,
                        price_kopeks=price_kopeks,
                    )
                    await _persist_failed_refund(
                        refund_user_id, price_kopeks, reason, 'add_user_balance returned False'
                    )
                    return
                if checkout_external_id:
                    refund = await create_transaction(
                        db, refund_user_id, TransactionType.REFUND, price_kopeks, reason, commit=False
                    )
                    failed_transaction = await db.get(Transaction, transaction_id)
                    failed_transaction.external_id = None
                    if promo_offer_discount_value > 0:
                        (
                            refund_user.promo_offer_discount_percent,
                            refund_user.promo_offer_discount_source,
                            refund_user.promo_offer_discount_expires_at,
                        ) = saved_promo
                    await db.commit()
                    await emit_transaction_side_effects(
                        db,
                        refund,
                        amount_kopeks=price_kopeks,
                        user_id=refund_user_id,
                        type=TransactionType.REFUND,
                        description=reason,
                    )
                logger.info(
                    'Cabinet purchase: средства возвращены после ошибки покупки тарифа',
                    user_id=refund_user_id,
                    refund_kopeks=price_kopeks,
                )
            except Exception as refund_error:
                if checkout_external_id:
                    await db.rollback()
                logger.critical(
                    'CRITICAL: не удалось вернуть средства после ошибки покупки тарифа в кабинете',
                    user_id=refund_user_id,
                    price_kopeks=price_kopeks,
                    refund_error=refund_error,
                )
                await _persist_failed_refund(refund_user_id, price_kopeks, reason, refund_error)

        # С этого места деньги уже списаны и закоммичены (subtract_user_balance +
        # create_transaction). Любая ошибка до успешного сохранения подписки без
        # компенсации — «тихая» потеря платежа: route-level обработчик отдал бы
        # HTTP 500 без возврата (#3031: запись в transactions есть, в subscriptions
        # нет). Пост-persist шаги (bonus_seconds, daily-маркер, синк с панелью)
        # остаются снаружи guard'а: их сбой не должен возвращать деньги за уже
        # выданную подписку.
        # Новая подписка (и конверсия триала на месте) — квота новая, счётчик панели
        # обнуляем; для продления/смены тарифа решение пересчитывается ниже по настройкам.
        reset_used_traffic = True
        # До чистки триалов: защитная ветка ниже и extend_subscription снимают флаг.
        _purchase_converts_trial = bool(subscription and subscription.is_trial)
        try:
            # --- Trial cleanup: find and kill all trials BEFORE creating/extending ---
            from app.database.crud.subscription import deactivate_user_trial_subscriptions

            # Collect remaining trial seconds (перенос — по общему правилу:
            # TARIFF_SWITCH_RESET_FREE_DAYS перебивает TRIAL_ADD_REMAINING_DAYS_TO_PAID).
            _bonus_seconds = 0
            _now_trial = datetime.now(UTC)
            # В мульти-тарифе create-ветка ниже (нет живой подписки покупаемого
            # тарифа) НЕ должна глушить живой триал здесь: create_paid_subscription
            # конвертирует его на месте (та же строка, тот же Remnawave-юзер и
            # ссылка) вместо вставки новой подписки. Убив его заранее, мы бы
            # спрятали кандидата от конверсии и вернули старое поведение — новый
            # панельный юзер + мёртвый триал, висящий в кабинете. Его остаток
            # дней переносит extend_subscription внутри конверсии, поэтому в
            # _bonus_seconds кандидат не попадает — двойного начисления нет.
            # resolve_trial_conversion_candidate повторяет приоритеты
            # create_paid_subscription (в т.ч. вернёт None, когда сработает
            # revive-ветка #3004) — тогда триал глушится по-старому: с переносом
            # остатка и отключением панельного юзера в цикле ниже.
            _conversion_trial = None
            if subscription is None and settings.is_multi_tariff_enabled():
                from app.database.crud.subscription import resolve_trial_conversion_candidate

                _conversion_trial = await resolve_trial_conversion_candidate(
                    db, user.id, tariff.id, as_copy=_is_copy_purchase(request)
                )
            killed_trials = await deactivate_user_trial_subscriptions(
                db,
                user.id,
                exclude_subscription_id=subscription.id if subscription else getattr(_conversion_trial, 'id', None),
            )
            if should_carry_trial_remaining_days():
                for _kt in killed_trials:
                    if _kt.end_date and _kt.end_date > _now_trial:
                        _bonus_seconds += max(0, (_kt.end_date - _now_trial).total_seconds())

            # Защитная ветка: собственный триал исключён из deactivate выше и сюда
            # НЕ попадает — его конвертацию (is_trial=False) выполняет
            # extend_subscription (convert_trial=True по умолчанию). Ветка оживёт,
            # только если exclude_subscription_id перестанут передавать: тогда
            # убитый триал нужно реанимировать перед extend, иначе продление
            # отработает по DISABLED-строке.
            if subscription and subscription.id in {kt.id for kt in killed_trials}:
                subscription.status = 'active'
                subscription.is_trial = False
                await db.flush()

            if subscription:
                # Решаем ДО extend_subscription: он записывает в объект новый tariff_id и
                # снимает триальный флаг — после вызова «тариф не менялся, триала не было».
                reset_used_traffic = should_reset_traffic_on_tariff_purchase(
                    is_tariff_change=subscription.tariff_id != tariff.id,
                    was_trial=_purchase_converts_trial,
                    paid_kopeks=price_kopeks,
                )
                if copy_key is not None:
                    # Триал становится копией тарифа: ключ — до записи тарифа.
                    subscription.copy_key = copy_key
                # Extend/change tariff — сохраняем докупленные устройства при продлении того же тарифа
                subscription = await extend_subscription(
                    remember_purchase_period=True,
                    db=db,
                    subscription=subscription,
                    days=period_days,
                    tariff_id=tariff.id,
                    traffic_limit_gb=traffic_limit_gb,
                    device_limit=effective_device_limit,
                    connected_squads=squads,
                    paid_traffic_reset=False,
                    reset_used_traffic=reset_used_traffic,
                    **({'commit': False} if is_daily_tariff or device_checkout or managed_purchase else {}),
                    paid_period=True,
                )
            else:
                # Create new subscription (или конверсия исключённого выше триала)
                try:
                    subscription = await create_paid_subscription(
                        remember_purchase_period=True,
                        db=db,
                        user_id=user.id,
                        duration_days=period_days,
                        traffic_limit_gb=traffic_limit_gb,
                        device_limit=effective_device_limit,
                        connected_squads=squads,
                        tariff_id=tariff.id,
                        conversion_trial=_conversion_trial,
                        copy_key=copy_key,
                        **({'commit': False} if is_daily_tariff or device_checkout or managed_purchase else {}),
                    )
                except IntegrityError:
                    # Partial unique index violation: user already has active subscription for this tariff
                    logger.warning(
                        'Cabinet purchase: tariff already active (IntegrityError), refunding',
                        tariff_id=refund_tariff_id,
                        user_id=refund_user_id,
                    )
                    await db.rollback()
                    await _refund_charge(f"Возврат: тариф '{refund_tariff_name}' уже активен")
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail='You already have an active subscription for this tariff',
                    )
            if is_daily_tariff:
                subscription.last_daily_charge_at = datetime.now(UTC)
                if device_checkout:
                    subscription.daily_devices_billing_version = 1
                subscription.is_daily_paused = False
                if not device_checkout:
                    await db.commit()
                    await db.refresh(subscription)
        except HTTPException:
            # 409-ветка выше уже вернула средства; повторная компенсация здесь
            # превратила бы одиночный возврат в двойной.
            raise
        except Exception as purchase_error:
            # Логируем до rollback — после него атрибуты ORM-объектов недоступны.
            logger.error(
                'Cabinet purchase: ошибка между списанием баланса и сохранением подписки — возвращаем средства',
                user_id=refund_user_id,
                tariff_id=refund_tariff_id,
                price_kopeks=price_kopeks,
                error=purchase_error,
                exc_info=True,
            )
            await db.rollback()
            await _refund_charge(f"Возврат: ошибка активации тарифа '{refund_tariff_name}'")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail='Failed to process tariff purchase',
            )

        if device_checkout:
            if _bonus_seconds > 0:
                subscription.end_date += timedelta(seconds=_bonus_seconds)
                subscription.pending_panel_expire_at = subscription.end_date
                _bonus_seconds = 0
            db.add(
                TariffPurchaseIntent(
                    user_id=purchase_user_id,
                    checkout_id=str(request.checkout_id),
                    fingerprint=fingerprint,
                    parameters=parameters,
                    subscription_id=subscription.id,
                    transaction_id=transaction.id,
                    charged_kopeks=price_kopeks,
                )
            )

        if checkout_external_id or managed_purchase:
            transaction.is_completed = True
            transaction.completed_at = datetime.now(UTC)
            await db.commit()
            await emit_transaction_side_effects(
                db,
                transaction,
                amount_kopeks=price_kopeks,
                user_id=purchase_user_id,
                type=TransactionType.SUBSCRIPTION_PAYMENT,
                payment_method=PaymentMethod.BALANCE,
                external_id=checkout_external_id,
                description=description,
            )

        # Add remaining trial time to paid subscription
        if _bonus_seconds > 0 and subscription:
            subscription.end_date = subscription.end_date + timedelta(seconds=_bonus_seconds)
            subscription.pending_panel_expire_at = subscription.end_date
            await db.commit()
            await db.refresh(subscription)
            logger.info(
                'Added remaining trial time to paid subscription',
                bonus_seconds=int(_bonus_seconds),
                subscription_id=subscription.id,
            )

        if is_daily_tariff:
            await emit_transaction_side_effects(
                db,
                transaction,
                amount_kopeks=price_kopeks,
                user_id=purchase_user_id,
                type=TransactionType.SUBSCRIPTION_PAYMENT,
                payment_method=PaymentMethod.BALANCE,
                description=description,
            )
            if existing_subscription is not None:
                # extend_subscription(commit=False) defers this external effect.
                # Keep it after the activation commit, outside compensation.
                try:
                    from app.services.payment.lava import shift_lava_next_charge_after_manual_extension

                    await shift_lava_next_charge_after_manual_extension(db, subscription.id, period_days)
                except Exception as shift_error:
                    logger.warning('Failed to shift Lava next charge after daily activation', error=shift_error)

        # --- Disable killed trials on RemnaWave panel ---
        service = SubscriptionService()
        for trial_sub in killed_trials:
            if trial_sub.id == (subscription.id if subscription else None):
                continue  # This trial became the paid subscription, don't disable
            try:
                _trial_panel_user_id = trial_sub.remnawave_id or (
                    getattr(user, 'remnawave_id', None) if not settings.is_multi_tariff_enabled() else None
                )
                if _trial_panel_user_id:
                    await service.disable_remnawave_user(_trial_panel_user_id)
                await decrement_subscription_server_counts(db, trial_sub)
            except Exception as trial_err:
                logger.warning('Failed to disable trial on RemnaWave', error=trial_err, trial_id=trial_sub.id)
        synced = None
        try:
            # Mirror the bot handler logic: in single-tariff mode, check user.remnawave_id
            # (webhook clears it on panel deletion), not subscription.remnawave_id
            _should_create = await should_create_panel_account(db, subscription, user)

            # Time-bounded (see REMNAWAVE_SYNC_TIMEOUT): the subscription is already
            # committed, so a slow panel must not keep the cabinet pay button spinning;
            # past the budget the sync is deferred to remnawave_retry_queue below.
            async with asyncio.timeout(REMNAWAVE_SYNC_TIMEOUT):
                if not _should_create:
                    # Тем же решением, что и счётчик в базе (GitHub #3227: здесь стоял
                    # литерал True — трафик в панели слетал при любой оплате).
                    synced = await service.update_remnawave_user(
                        db,
                        subscription,
                        reset_traffic=reset_used_traffic,
                        reset_reason='покупка тарифа (cabinet)',
                        sync_squads=True,
                    )
                else:
                    synced = await service.create_remnawave_user(
                        db,
                        subscription,
                        reset_traffic=True,
                        reset_reason='покупка тарифа (cabinet)',
                    )
        except Exception as remnawave_error:
            logger.error('Failed to sync subscription with RemnaWave', remnawave_error=remnawave_error)
        await finish_paid_sync(
            db,
            synced,
            subscription,
            user,
            reset_traffic=reset_used_traffic,
            reset_reason='покупка тарифа (cabinet)',
        )

        # Save cart for auto-renewal (not for daily tariffs - they have their own charging)
        if not is_daily_tariff:
            try:
                cart_data = {
                    'cart_mode': 'extend',
                    'subscription_id': subscription.id,
                    'period_days': period_days,
                    'total_price': price_kopeks,
                    'tariff_id': tariff.id,
                    'description': f'Продление тарифа {tariff.name} на {period_days} дней',
                }
                await user_cart_service.save_user_cart(user.id, cart_data)
                logger.info('Tariff cart saved for auto-renewal (cabinet) user', user_id=user.id)
            except Exception as e:
                logger.error('Error saving tariff cart (cabinet)', error=e)

        await db.refresh(user)
        await db.refresh(subscription)
        # refresh обнуляет загруженные связи, а ответ читает тариф подписки
        # (суточность, цена дня, режим сброса трафика). Дочитывать его лениво
        # в async-роуте нельзя: получится MissingGreenlet и HTTP 500 уже ПОСЛЕ
        # списания и создания подписки — человек заплатил и увидел ошибку.
        await db.refresh(subscription, ['tariff'])

        # Yandex.Metrika offline conversion — see /purchase endpoint for context (#558449).
        try:
            from app.services import yandex_offline_conv_service as yandex_conv

            # Purchase event fires centrally from create_transaction; here we
            # only persist the request-body CID synchronously (#558449).
            await yandex_conv.store_cid_only(
                user.id,
                request.yandex_cid,
            )
        except Exception as yconv_err:
            logger.debug('yandex_conv purchase hook failed (non-fatal)', user_id=user.id, error=str(yconv_err))

        response: dict[str, Any] = {
            'success': True,
            'message': f"Тариф '{tariff.name}' успешно активирован",
            'subscription': _subscription_to_response(subscription, user=user),
            'tariff_id': tariff.id,
            'tariff_name': tariff.name,
            'charged_amount': price_kopeks,
            'charged_label': settings.format_price(price_kopeks),
            'balance_kopeks': user.balance_kopeks,
            'balance_label': settings.format_price(user.balance_kopeks),
        }

        # Add discount info if discount was applied
        if discount_percent > 0:
            response['discount_percent'] = discount_percent
            response['original_price_kopeks'] = original_price
            response['original_price_label'] = settings.format_price(original_price)
            response['discount_amount_kopeks'] = original_price - price_before_promo_offer
            response['discount_label'] = settings.format_price(original_price - price_before_promo_offer)
            if promo_group:
                response['promo_group_name'] = promo_group.name

        # Add promo offer discount info if it was applied
        if promo_offer_discount_value > 0:
            response['promo_offer_discount_percent'] = promo_offer_discount_percent
            response['promo_offer_discount_amount_kopeks'] = promo_offer_discount_value
            response['promo_offer_discount_label'] = settings.format_price(promo_offer_discount_value)
            response['price_before_promo_offer_kopeks'] = price_before_promo_offer

        # Send email notification for email-only users
        if not user.telegram_id and user.email and user.email_verified:
            try:
                # Determine if this is a new subscription or extension
                was_new_subscription = (
                    subscription.start_date and (datetime.now(UTC) - subscription.start_date).total_seconds() < 60
                )
                notification_type = (
                    NotificationType.SUBSCRIPTION_ACTIVATED
                    if was_new_subscription
                    else NotificationType.SUBSCRIPTION_RENEWED
                )
                end_date_str = format_local_datetime(subscription.end_date, '%d.%m.%Y') if subscription.end_date else ''
                await notification_delivery_service.send_notification(
                    user=user,
                    notification_type=notification_type,
                    context={
                        'expires_at': end_date_str,  # for SUBSCRIPTION_ACTIVATED
                        'new_expires_at': end_date_str,  # for SUBSCRIPTION_RENEWED
                        'traffic_limit_gb': subscription.traffic_limit_gb,
                        'device_limit': subscription.device_limit,
                        'tariff_name': tariff.name,
                    },
                    bot=None,
                )
            except Exception as notif_error:
                logger.warning('Failed to send subscription notification to', email=user.email, notif_error=notif_error)

        # Уведомление пишет событие в своей сессии и эту не коммитит: сохраняем то, что
        # обработчик успел изменить (раньше это делал commit внутри уведомления).
        await db.commit()
        # Отправляем уведомление админам о покупке/продлении тарифа
        try:
            from app.bot_factory import create_bot
            from app.services.admin_notification_service import AdminNotificationService

            if getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False):
                bot = create_bot()
                try:
                    notification_service = AdminNotificationService(bot)
                    # Определяем тип покупки: новая подписка или продление
                    was_new_subscription = (
                        subscription.start_date and (datetime.now(UTC) - subscription.start_date).total_seconds() < 60
                    )
                    await notification_service.send_subscription_purchase_notification(
                        db=db,
                        user=user,
                        subscription=subscription,
                        transaction=transaction,
                        period_days=period_days,
                        # Маркер ставит extend_subscription, когда покупка
                        # конвертировала живой триал (в т.ч. конверсию внутри
                        # create_paid_subscription).
                        was_trial_conversion=bool(getattr(subscription, '_converted_from_trial', False)),
                        amount_kopeks=price_kopeks,
                        purchase_type='renewal' if not was_new_subscription else 'first_purchase',
                    )
                finally:
                    await bot.session.close()
        except Exception as e:
            logger.error('Failed to send admin notification for tariff purchase', error=e)

        return response

    except HTTPException:
        raise
    except Exception as e:
        logger.error('Failed to purchase tariff for user', user_id=purchase_user_id, error=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to process tariff purchase',
        )


# ============ Trial ============


@router.get('/trial', response_model=TrialInfoResponse)
async def get_trial_info(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get trial subscription info and availability."""
    await db.refresh(user, ['subscriptions'])

    # Проверяем, отключён ли триал для этого типа пользователя
    if settings.is_trial_disabled_for_user(getattr(user, 'auth_type', 'telegram')):
        return TrialInfoResponse(
            is_available=False,
            duration_days=settings.TRIAL_DURATION_DAYS,
            traffic_limit_gb=settings.TRIAL_TRAFFIC_LIMIT_GB,
            device_limit=settings.TRIAL_DEVICE_LIMIT,
            requires_payment=bool(settings.TRIAL_PAYMENT_ENABLED),
            price_kopeks=0,
            price_rubles=0,
            reason_unavailable='Trial is not available for your account type',
        )

    duration_days = settings.TRIAL_DURATION_DAYS
    traffic_limit_gb = settings.TRIAL_TRAFFIC_LIMIT_GB
    device_limit = settings.TRIAL_DEVICE_LIMIT
    requires_payment = bool(settings.TRIAL_PAYMENT_ENABLED)
    price_kopeks = settings.TRIAL_ACTIVATION_PRICE if requires_payment else 0

    # Get trial parameters from tariff if configured (same logic as activate_trial)
    try:
        from app.database.crud.tariff import get_tariff_by_id, get_trial_tariff

        trial_tariff = await get_trial_tariff(db)

        if not trial_tariff:
            trial_tariff_id = settings.get_trial_tariff_id()
            if trial_tariff_id > 0:
                # Триальный тариф намеренно может быть НЕактивным (скрыт из списка
                # покупки, но задаёт лимиты триала) — не отбраковываем по is_active,
                # иначе триал падает на TRIAL_TRAFFIC_LIMIT_GB. Так же ведут себя
                # бот и miniapp, и get_trial_tariff (по флагу is_trial_available).
                trial_tariff = await get_tariff_by_id(db, trial_tariff_id)

        if trial_tariff:
            traffic_limit_gb = trial_tariff.traffic_limit_gb
            device_limit = trial_tariff.device_limit
            tariff_trial_days = getattr(trial_tariff, 'trial_duration_days', None)
            if tariff_trial_days:
                duration_days = tariff_trial_days
    except Exception as e:
        logger.error('Error getting trial tariff for info', error=e)

    # Check if user already has an active subscription
    subs = getattr(user, 'subscriptions', None) or []
    has_active = any(s.status == 'active' and s.end_date and s.end_date > datetime.now(UTC) for s in subs)
    has_used_trial = user.is_trial_already_used()

    if has_active:
        return TrialInfoResponse(
            is_available=False,
            duration_days=duration_days,
            traffic_limit_gb=traffic_limit_gb,
            device_limit=device_limit,
            requires_payment=requires_payment,
            price_kopeks=price_kopeks,
            price_rubles=price_kopeks / 100,
            reason_unavailable='You already have an active subscription',
        )

    if has_used_trial:
        return TrialInfoResponse(
            is_available=False,
            duration_days=duration_days,
            traffic_limit_gb=traffic_limit_gb,
            device_limit=device_limit,
            requires_payment=requires_payment,
            price_kopeks=price_kopeks,
            price_rubles=price_kopeks / 100,
            reason_unavailable='Trial already used',
        )

    return TrialInfoResponse(
        is_available=True,
        duration_days=duration_days,
        traffic_limit_gb=traffic_limit_gb,
        device_limit=device_limit,
        requires_payment=requires_payment,
        price_kopeks=price_kopeks,
        price_rubles=price_kopeks / 100,
    )


@router.post('/trial', response_model=SubscriptionResponse)
async def activate_trial(
    request: TrialActivateRequest | None = None,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Activate trial subscription."""
    await db.refresh(user, ['subscriptions'])

    # Проверяем, отключён ли триал для этого типа пользователя
    if settings.is_trial_disabled_for_user(getattr(user, 'auth_type', 'telegram')):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Trial is not available for your account type',
        )

    # Check if user already has an active subscription
    subs = getattr(user, 'subscriptions', None) or []
    has_active = any(s.status == 'active' and s.end_date and s.end_date > datetime.now(UTC) for s in subs)
    if has_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='You already have an active subscription',
        )

    # Check if user already used trial
    if user.is_trial_already_used():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Trial already used',
        )

    from app.services.checkout_squad_validation import CheckoutSquadsUnavailableError, validate_trial_checkout_squads

    try:
        await validate_trial_checkout_squads(db)
    except CheckoutSquadsUnavailableError as error:
        raise HTTPException(status_code=409, detail={'code': error.code, 'message': error.message}) from error

    # Re-check under the user row lock, before any charge: a parallel request
    # (double click, bot at the same moment) must not get a second trial or a
    # second charge. The trial mark is committed together with the charge or
    # with the new subscription.
    from app.services.trial_activation_service import claim_trial_for_user

    if await claim_trial_for_user(db, user.id) is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Trial already used',
        )

    # Check if trial requires payment
    requires_payment = bool(settings.TRIAL_PAYMENT_ENABLED)
    if requires_payment:
        from app.database.crud.user import subtract_user_balance

        price_kopeks = settings.TRIAL_ACTIVATION_PRICE
        if price_kopeks > 0 and user.balance_kopeks < price_kopeks:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f'Insufficient balance. Need {price_kopeks / 100:.2f} RUB',
            )
        trial_description = 'Активация триальной подписки'
        success = await subtract_user_balance(
            db,
            user,
            price_kopeks,
            trial_description,
            mark_as_paid_subscription=True,
        )
        if not success:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail='Failed to charge trial activation fee',
            )

        # Persist the request-body CID BEFORE create_transaction. The
        # SUBSCRIPTION_PAYMENT below fires the purchase event centrally
        # (background fire_purchase_bg reads the CID from the DB), so the CID
        # must be stored and committed first or the fire races it and no-ops
        # (#558449). store_cid_and_fire_trial below still handles the separate
        # 'trial-add' event.
        cabinet_cid = request.yandex_cid if request is not None else None
        try:
            from app.services import yandex_offline_conv_service as yandex_conv

            await yandex_conv.store_cid_only(user.id, cabinet_cid)
        except Exception as yconv_err:
            logger.debug(
                'yandex_conv CID persist (pre-transaction) failed (non-fatal)',
                user_id=user.id,
                error=str(yconv_err),
            )

        # Создаём транзакцию для учёта списания за триал
        await create_transaction(
            db,
            user_id=user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=price_kopeks,
            description=trial_description,
            payment_method=PaymentMethod.BALANCE,
        )

        logger.info('User paid kopeks for trial activation', user_id=user.id, price_kopeks=price_kopeks)

    # Get trial parameters from tariff if configured (same logic as bot handler)
    trial_duration = settings.TRIAL_DURATION_DAYS
    trial_traffic_limit = settings.TRIAL_TRAFFIC_LIMIT_GB
    trial_device_limit = settings.TRIAL_DEVICE_LIMIT
    trial_squads = []
    tariff_id_for_trial = None

    # First check for tariff with is_trial_available flag in DB (set via admin panel)
    # Then fallback to TRIAL_TARIFF_ID from settings
    trial_tariff = None
    try:
        from app.database.crud.tariff import get_tariff_by_id, get_trial_tariff

        trial_tariff = await get_trial_tariff(db)

        if not trial_tariff:
            trial_tariff_id = settings.get_trial_tariff_id()
            if trial_tariff_id > 0:
                # Триальный тариф намеренно может быть НЕактивным (скрыт из списка
                # покупки, но задаёт лимиты триала) — не отбраковываем по is_active,
                # иначе триал падает на TRIAL_TRAFFIC_LIMIT_GB. Так же ведут себя
                # бот и miniapp, и get_trial_tariff (по флагу is_trial_available).
                trial_tariff = await get_tariff_by_id(db, trial_tariff_id)

        if trial_tariff:
            from app.database.crud.server_squad import get_effective_tariff_squad_uuids

            trial_traffic_limit = trial_tariff.traffic_limit_gb
            trial_device_limit = trial_tariff.device_limit
            trial_squads = await get_effective_tariff_squad_uuids(db, trial_tariff.allowed_squads)
            tariff_id_for_trial = trial_tariff.id
            tariff_trial_days = getattr(trial_tariff, 'trial_duration_days', None)
            if tariff_trial_days:
                trial_duration = tariff_trial_days
            logger.info(
                'Using trial tariff (ID: ) with squads',
                trial_tariff_name=trial_tariff.name,
                trial_tariff_id=trial_tariff.id,
                trial_squads=trial_squads,
            )
    except Exception as e:
        logger.error('Error getting trial tariff', error=e)

    # No trial tariff configured, use the legacy random trial squad fallback.
    if not trial_squads:
        from app.database.crud.server_squad import get_random_trial_squad_uuid

        trial_squad_uuid = await get_random_trial_squad_uuid(db)
        trial_squads = [trial_squad_uuid] if trial_squad_uuid else []

    # Create trial subscription
    subscription = await create_trial_subscription(
        db=db,
        user_id=user.id,
        duration_days=trial_duration,
        traffic_limit_gb=trial_traffic_limit,
        device_limit=trial_device_limit,
        connected_squads=trial_squads or None,
        tariff_id=tariff_id_for_trial,
    )

    logger.info('Trial subscription activated for user', user_id=user.id)

    # Create RemnaWave user
    subscription_service = SubscriptionService()
    panel_user = None
    try:
        if subscription_service.is_configured:
            # Time-bounded (see REMNAWAVE_SYNC_TIMEOUT): on timeout the panel_user
            # stays None and the check below enqueues remnawave_retry_queue, instead
            # of holding the cabinet response open after the trial is committed.
            async with asyncio.timeout(REMNAWAVE_SYNC_TIMEOUT):
                panel_user = await subscription_service.create_remnawave_user(db, subscription)
                await db.refresh(subscription)
    except Exception as e:
        logger.error('Failed to create RemnaWave user for trial', error=e)

    # create_remnawave_user проглатывает RemnaWaveAPIError внутри себя и
    # возвращает None (не пробрасывает) — поэтому одного except недостаточно.
    # Без явной проверки результата кабинет показывал бы триал «активен» без
    # subscription_url, а юзер так и не появлялся бы в панели Remnawave.
    if subscription_service.is_configured and panel_user is None:
        from app.services.remnawave_retry_queue import remnawave_retry_queue

        remnawave_retry_queue.enqueue(
            subscription_id=subscription.id,
            user_id=user.id,
            action='create',
        )
        logger.warning(
            'Trial RemnaWave user not provisioned, enqueued for retry',
            user_id=user.id,
            subscription_id=subscription.id,
        )

    # Уведомление пишет событие в своей сессии и эту не коммитит: сохраняем то, что
    # обработчик успел изменить (раньше это делал commit внутри уведомления).
    await db.commit()
    # Send admin notification about trial activation
    try:
        from app.bot_factory import create_bot
        from app.services.admin_notification_service import AdminNotificationService

        if getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False):
            bot = create_bot()
            try:
                notification_service = AdminNotificationService(bot)
                charged_amount = settings.TRIAL_ACTIVATION_PRICE if requires_payment else None
                await notification_service.send_trial_activation_notification(
                    db, user, subscription, charged_amount_kopeks=charged_amount
                )
            finally:
                await bot.session.close()
    except Exception as e:
        logger.error('Failed to send trial activation notification', error=e)

    # Yandex.Metrika offline conversion — sibling to #558449. Fire two events
    # when applicable: the regular 'trial-add' for every trial activation,
    # plus 'purchase' if TRIAL_PAYMENT_ENABLED and money was actually charged.
    cabinet_cid = request.yandex_cid if request is not None else None
    try:
        from app.services import yandex_offline_conv_service as yandex_conv

        # 'trial-add' event still fires here. The paid-trial 'purchase' event is
        # NOT fired here anymore: when a trial activation fee is charged it
        # creates a SUBSCRIPTION_PAYMENT transaction, which fires the purchase
        # event centrally from create_transaction (avoids double-fire).
        await yandex_conv.store_cid_and_fire_trial(user.id, cabinet_cid)
    except Exception as yconv_err:
        logger.debug(
            'yandex_conv trial/purchase hook failed (non-fatal)',
            user_id=user.id,
            error=str(yconv_err),
        )

    return _subscription_to_response(subscription, user=user)
