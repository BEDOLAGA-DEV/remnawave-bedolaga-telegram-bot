"""Tariff switching endpoints.

POST /subscription/tariff/switch/preview
POST /subscription/tariff/switch
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query as QueryParam, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.tariff import get_tariff_by_id
from app.database.crud.transaction import create_transaction
from app.database.crud.user import subtract_user_balance
from app.database.models import PaymentMethod, Subscription, TransactionType, User
from app.localization.texts import get_texts
from app.services.pricing_engine import TariffSwitchPricingUnavailableError, pricing_engine
from app.services.remnawave_retry_queue import finish_paid_sync
from app.services.remnawave_service import RemnaWaveService
from app.services.subscription_service import SubscriptionService
from app.services.tariff_switch_policy import (
    apply_tariff_traffic_limit,
    lift_traffic_limit_after_switch,
    paid_to_free_switch_blocked,
    paid_to_free_switch_error,
    should_reset_used_traffic,
    switch_remaining_days,
    tariff_switch_limits,
)
from app.utils.subscription_utils import (
    daily_devices_billing_version_after_switch,
    resolve_tariff_purchase_device_limit,
)

from ...dependencies import get_cabinet_db, get_current_cabinet_user
from ...schemas.subscription import TariffPurchaseRequest
from .helpers import _subscription_to_response, resolve_subscription


logger = structlog.get_logger(__name__)

# See purchase.py: past this budget the panel sync is left to remnawave_retry_queue.
REMNAWAVE_SYNC_TIMEOUT = 10.0

router = APIRouter()


async def _resolve_switch_subscription(
    db: AsyncSession, user: User, subscription_id: int | None
) -> Subscription | None:
    """Never guess which subscription a multi-subscription switch will charge."""
    if subscription_id is not None and subscription_id <= 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Subscription not found')
    if settings.is_multi_tariff_enabled() and subscription_id is None:
        from app.database.crud.subscription import get_active_subscriptions_by_user_id

        subscriptions = await get_active_subscriptions_by_user_id(db, user.id)
        if len(subscriptions) > 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    'code': 'subscription_selection_required',
                    'message': 'Select the subscription to switch',
                },
            )
        return subscriptions[0] if subscriptions else None
    return await resolve_subscription(db, user, subscription_id)


@router.post('/tariff/switch/preview')
async def preview_tariff_switch(
    request: TariffPurchaseRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = QueryParam(None, description='Subscription ID for multi-tariff'),
) -> dict[str, Any]:
    """Preview tariff switch - shows cost calculation."""
    if not settings.is_tariffs_mode():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Tariffs mode is not enabled',
        )

    subscription = await _resolve_switch_subscription(db, user, subscription_id)

    if not subscription or not subscription.tariff_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='No active subscription with tariff',
        )

    # Use actual_status for correct status check (handles time-based expiration)
    actual_status = subscription.actual_status
    if actual_status == 'expired' and switch_remaining_days(subscription) > 0:
        # Суточная подписка между списаниями или на паузе не истекла
        actual_status = 'active'
    if actual_status == 'expired' or (actual_status == 'limited' and switch_remaining_days(subscription) == 0):
        # For expired subscriptions, user should purchase a new tariff, not switch
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'subscription_expired',
                'message': 'Subscription is expired. Please purchase a new tariff instead of switching.',
                'use_purchase_flow': True,
            },
        )
    if subscription.is_trial:
        # A trial has no paid value to prorate from — "switching" it would hand the
        # user a full paid period of the target tariff for the (often zero/cheap)
        # upgrade cost (bug #629889 class). Trials must buy a real tariff via the
        # purchase flow instead of switching.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'trial_cannot_switch',
                'message': 'Trial subscriptions cannot switch tariffs. Please purchase a tariff instead.',
                'use_purchase_flow': True,
            },
        )
    if actual_status not in ('active', 'trial', 'limited'):
        # For disabled/pending subscriptions, block switching with generic error
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'subscription_not_active',
                'message': f'Subscription is not active (status: {actual_status}). Cannot switch tariff.',
            },
        )

    current_tariff = await get_tariff_by_id(db, subscription.tariff_id)
    new_tariff = await get_tariff_by_id(db, request.tariff_id)

    if not new_tariff or not new_tariff.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Tariff not found or inactive',
        )

    if subscription.tariff_id == request.tariff_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Already on this tariff',
        )

    if settings.TARIFF_SWITCH_RESET_FREE_DAYS and current_tariff is not None and current_tariff.is_free:
        # A free (0₽) tariff has no paid value to prorate from — the prorated switch
        # would quote the full new-tariff rate for the whole (often huge) free
        # remainder AND carry those free days onto a paid tariff, violating
        # TARIFF_SWITCH_RESET_FREE_DAYS. Route to the purchase flow instead
        # (extend_subscription there resets the free remainder).
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'free_tariff_cannot_switch',
                'message': 'Free-tariff subscriptions cannot switch tariffs. Please purchase a tariff instead.',
                'use_purchase_flow': True,
            },
        )

    if paid_to_free_switch_blocked(subscription, current_tariff, new_tariff):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=paid_to_free_switch_error(getattr(user, 'language', None)),
        )

    # Check tariff availability for user's promo group
    # Use get_primary_promo_group() for correct promo group resolution
    promo_group = user.get_primary_promo_group() if hasattr(user, 'get_primary_promo_group') else None
    if promo_group is None:
        promo_group = getattr(user, 'promo_group', None)
    promo_group_id = promo_group.id if promo_group else None
    if not new_tariff.is_available_for_promo_group(promo_group_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Tariff not available for your promo group',
        )

    remaining_days = switch_remaining_days(subscription)
    limits = await tariff_switch_limits(db, subscription, new_tariff)

    # Calculate switch cost (PricingEngine handles all cases: periodic<->periodic, daily->periodic, periodic->daily)
    try:
        switch_result = pricing_engine.calculate_tariff_switch_cost(
            current_tariff,
            new_tariff,
            remaining_days,
            user=user,
            device_limit=limits.device_limit,
        )
    except TariffSwitchPricingUnavailableError as error:
        raise HTTPException(status_code=400, detail='Tariff pricing is unavailable') from error
    upgrade_cost = switch_result.upgrade_cost
    is_upgrade = switch_result.is_upgrade

    # Проверяем разрешение на смену в данном направлении
    if is_upgrade and not settings.TARIFF_SWITCH_UPGRADE_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Повышение тарифа недоступно',
        )
    if not is_upgrade and not settings.TARIFF_SWITCH_DOWNGRADE_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Понижение тарифа недоступно',
        )
    base_upgrade_cost = switch_result.raw_cost
    discount_value = switch_result.discount_value
    period_discount_percent = switch_result.effective_discount_pct

    balance = user.balance_kopeks or 0
    has_enough = balance >= upgrade_cost
    missing = max(0, upgrade_cost - balance) if not has_enough else 0

    response: dict[str, Any] = {
        'can_switch': has_enough,
        'current_tariff_id': current_tariff.id if current_tariff else None,
        'current_tariff_name': current_tariff.name if current_tariff else None,
        'new_tariff_id': new_tariff.id,
        'new_tariff_name': new_tariff.name,
        'remaining_days': remaining_days,
        'upgrade_cost_kopeks': upgrade_cost,
        'upgrade_cost_label': settings.format_price(upgrade_cost) if upgrade_cost > 0 else 'Бесплатно',
        'balance_kopeks': balance,
        # Когда есть нехватка <1₽ (FX-rounding), показ копеек обязателен — без него
        # юзер видит "Баланс 150 ₽, не хватает 0 ₽" и думает что баг.
        'balance_label': settings.format_price(balance, round_kopeks=False),
        'has_enough_balance': has_enough,
        'missing_amount_kopeks': missing,
        'missing_amount_label': settings.format_price(missing, round_kopeks=False) if missing > 0 else '',
        'is_upgrade': is_upgrade,
        # Что останется после смены: докупленный трафик живёт до своего срока, из устройств
        # сохраняются докупленные. extra_devices_cost_kopeks уже входит в доплату; ноль при
        # extra_devices > 0 — доп. устройства войдут в цену со следующего продления.
        'current_traffic_limit_gb': subscription.traffic_limit_gb,
        'current_device_limit': subscription.device_limit,
        'extra_devices_cost_kopeks': switch_result.devices_cost,
        'new_traffic_limit_gb': limits.traffic_limit_gb,
        'kept_traffic_gb': limits.kept_traffic_gb,
        'new_device_limit': limits.device_limit,
        'extra_devices': limits.extra_devices,
    }

    # Add discount info if applicable
    if period_discount_percent > 0 and discount_value > 0:
        response['discount_percent'] = period_discount_percent
        response['discount_kopeks'] = discount_value
        response['base_upgrade_cost_kopeks'] = base_upgrade_cost

    return response


@router.post('/tariff/switch')
async def switch_tariff(
    request: TariffPurchaseRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = QueryParam(None, description='Subscription ID for multi-tariff'),
) -> dict[str, Any]:
    """Switch to a different tariff without changing end date."""
    if not settings.is_tariffs_mode():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Tariffs mode is not enabled',
        )

    resolved = await _resolve_switch_subscription(db, user, subscription_id)

    if not resolved or not resolved.tariff_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='No active subscription with tariff',
        )

    from app.database.crud.user import lock_user_for_pricing
    from app.services.traffic_purchase_service import prepare_user_tariff_switch

    try:
        async with asyncio.timeout(REMNAWAVE_SYNC_TIMEOUT):
            subscription, accounting_panel = await prepare_user_tariff_switch(db, resolved)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as error:
        # Preparation failed (panel timeout, DB lock, ...); nothing has been charged yet.
        logger.warning(
            'Смена тарифа отклонена до оплаты: подготовка не завершилась',
            error=error,
            error_type=type(error).__name__,
        )
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail='Tariff switch was not applied. No funds were charged. Please try again.',
        ) from error
    user = await lock_user_for_pricing(db, user.id)
    if subscription.user_id != user.id:
        raise HTTPException(status_code=404, detail='Subscription not found')

    # Use actual_status for correct status check (handles time-based expiration)
    actual_status = subscription.actual_status
    if actual_status == 'expired' and switch_remaining_days(subscription) > 0:
        # Суточная подписка между списаниями или на паузе не истекла
        actual_status = 'active'
    if actual_status == 'expired' or (actual_status == 'limited' and switch_remaining_days(subscription) == 0):
        # For expired subscriptions, user should purchase a new tariff, not switch
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'subscription_expired',
                'message': 'Subscription is expired. Please purchase a new tariff instead of switching.',
                'use_purchase_flow': True,
            },
        )
    if subscription.is_trial:
        # A trial has no paid value to prorate from — "switching" it would hand the
        # user a full paid period of the target tariff for the (often zero/cheap)
        # upgrade cost (bug #629889 class). Trials must buy a real tariff via the
        # purchase flow instead of switching.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'trial_cannot_switch',
                'message': 'Trial subscriptions cannot switch tariffs. Please purchase a tariff instead.',
                'use_purchase_flow': True,
            },
        )
    if actual_status not in ('active', 'trial', 'limited'):
        # For disabled/pending subscriptions, block switching with generic error
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'subscription_not_active',
                'message': f'Subscription is not active (status: {actual_status}). Cannot switch tariff.',
            },
        )

    current_tariff = await get_tariff_by_id(db, subscription.tariff_id)
    new_tariff = await get_tariff_by_id(db, request.tariff_id)

    if not new_tariff or not new_tariff.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Tariff not found or inactive',
        )

    if subscription.tariff_id == request.tariff_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Already on this tariff',
        )

    if settings.TARIFF_SWITCH_RESET_FREE_DAYS and current_tariff is not None and current_tariff.is_free:
        # Same guard as in preview: free (0₽) source tariffs must go through the
        # purchase flow — prorated switching would charge for and carry the whole
        # free remainder (TARIFF_SWITCH_RESET_FREE_DAYS).
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'free_tariff_cannot_switch',
                'message': 'Free-tariff subscriptions cannot switch tariffs. Please purchase a tariff instead.',
                'use_purchase_flow': True,
            },
        )

    if paid_to_free_switch_blocked(subscription, current_tariff, new_tariff):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=paid_to_free_switch_error(getattr(user, 'language', None)),
        )

    # Check tariff availability
    # Use get_primary_promo_group() for correct promo group resolution
    promo_group = user.get_primary_promo_group() if hasattr(user, 'get_primary_promo_group') else None
    if promo_group is None:
        promo_group = getattr(user, 'promo_group', None)
    promo_group_id = promo_group.id if promo_group else None
    if not new_tariff.is_available_for_promo_group(promo_group_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Tariff not available',
        )

    from app.services.checkout_squad_validation import CheckoutSquadsUnavailableError, validate_checkout_squads

    try:
        await validate_checkout_squads(new_tariff.allowed_squads)
    except CheckoutSquadsUnavailableError as error:
        raise HTTPException(status_code=409, detail={'code': error.code, 'message': error.message}) from error

    # Оверлей грейса, осевший в подписке (v4.10–4.11), — не её срок: вернуть до расчёта.
    from app.services.grace_access_echo import undo_grace_overlay_echo

    await undo_grace_overlay_echo(db, subscription)
    remaining_days = switch_remaining_days(subscription)
    new_device_limit = resolve_tariff_purchase_device_limit(new_tariff, subscription)

    # Calculate cost (PricingEngine handles all cases: periodic<->periodic, daily->periodic, periodic->daily)
    try:
        switch_result = pricing_engine.calculate_tariff_switch_cost(
            current_tariff,
            new_tariff,
            remaining_days,
            user=user,
            device_limit=new_device_limit,
        )
    except TariffSwitchPricingUnavailableError as error:
        raise HTTPException(status_code=400, detail='Tariff pricing is unavailable') from error
    upgrade_cost = switch_result.upgrade_cost
    is_upgrade = switch_result.is_upgrade
    if (request.expected_upgrade_cost_kopeks not in (None, upgrade_cost)) or (
        request.expected_device_limit not in (None, new_device_limit)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                'code': 'switch_terms_changed',
                'message': get_texts(getattr(user, 'language', None)).t('CISREC_ERROR_QUOTECHANGED'),
                'upgrade_cost_kopeks': upgrade_cost,
                'new_device_limit': new_device_limit,
            },
        )
    base_upgrade_cost = switch_result.raw_cost
    discount_value = switch_result.discount_value
    period_discount_percent = switch_result.effective_discount_pct
    new_period_days = switch_result.new_period_days

    # Проверяем разрешение на смену в данном направлении
    if is_upgrade and not settings.TARIFF_SWITCH_UPGRADE_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Повышение тарифа недоступно',
        )
    if not is_upgrade and not settings.TARIFF_SWITCH_DOWNGRADE_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Понижение тарифа недоступно',
        )

    # Validate daily price for switching TO daily
    new_is_daily = getattr(new_tariff, 'is_daily', False)
    current_is_daily = getattr(current_tariff, 'is_daily', False) if current_tariff else False
    switching_to_daily = not current_is_daily and new_is_daily
    switching_from_daily = current_is_daily and not new_is_daily

    if switching_to_daily and (getattr(new_tariff, 'daily_price_kopeks', 0) or 0) <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Daily tariff has invalid price',
        )

    # Charge if upgrade
    switch_transaction = None
    if upgrade_cost > 0:
        if user.balance_kopeks < upgrade_cost:
            missing = upgrade_cost - user.balance_kopeks
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    'code': 'insufficient_funds',
                    'message': f'Insufficient funds. Missing {settings.format_price(missing, round_kopeks=False)}',
                    'missing_amount': missing,
                },
            )

        if switching_to_daily:
            description = f"Переход на суточный тариф '{new_tariff.name}'"
        elif switching_from_daily:
            description = f"Переход с суточного на тариф '{new_tariff.name}' ({new_period_days} дней)"
        else:
            description = f"Переход на тариф '{new_tariff.name}' (доплата за {remaining_days} дней)"

        # Add discount info to description if applicable
        if period_discount_percent > 0 and discount_value > 0:
            description += f' (скидка {period_discount_percent}%)'

        success = await subtract_user_balance(
            db,
            user,
            upgrade_cost,
            description,
            consume_promo_offer=switch_result.offer_discount_pct > 0,
            mark_as_paid_subscription=True,
            commit=False,
        )
        if not success:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail='Failed to charge balance',
            )

        # Persist the request-body CID BEFORE create_transaction. The
        # SUBSCRIPTION_PAYMENT below fires the purchase event centrally via
        # emit_transaction_side_effects -> background fire_purchase_bg, which
        # reads the CID from the DB. Storing (and committing) the CID first
        # closes the race where the background fire would see no CID and no-op
        # (#558449).
        try:
            from app.services import yandex_offline_conv_service as yandex_conv

            await yandex_conv.store_cid_only(
                user.id,
                request.yandex_cid,
            )
        except Exception as yconv_err:
            logger.debug(
                'yandex_conv CID persist (pre-transaction) failed (non-fatal)',
                user_id=user.id,
                error=str(yconv_err),
            )

        # Create transaction (commit=False to keep FOR UPDATE lock held)
        switch_transaction = await create_transaction(
            db=db,
            user_id=user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=upgrade_cost,
            description=description,
            payment_method=PaymentMethod.BALANCE,
            commit=False,
        )
    else:
        # Free switch (downgrade) — record in history
        description = f"Переход на тариф '{new_tariff.name}'"
        switch_transaction = await create_transaction(
            db=db,
            user_id=user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=0,
            description=description,
            commit=False,
        )

    # Update subscription
    old_tariff_name = current_tariff.name if current_tariff else 'Unknown'

    from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
    from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe

    # Cancel recurring bindings only after the complete switch has committed.
    from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

    # Re-load subscription to avoid MissingGreenlet from expired lazy relationship
    # (subtract_user_balance re-selects User with populate_existing=True which expires relationships)
    await db.refresh(subscription)

    from app.database.crud.subscription import ensure_tariff_copy_key

    # Тариф уже есть в другой подписке — эта станет его копией (ключ до записи тарифа).
    await ensure_tariff_copy_key(db, subscription, new_tariff.id)
    subscription.daily_devices_billing_version = daily_devices_billing_version_after_switch(
        new_tariff, new_device_limit
    )
    subscription.tariff_id = new_tariff.id
    if accounting_panel is not None:
        subscription.tariff = new_tariff
    await apply_tariff_traffic_limit(db, subscription, new_tariff)
    subscription.device_limit = new_device_limit
    subscription.connected_squads = new_tariff.allowed_squads or []

    # Счётчик трафика обнуляет только ОПЛАЧЕННОЕ переключение — иначе прыжок
    # туда-обратно по бесплатному направлению давал новую квоту каждый раз.
    reset_used_traffic = should_reset_used_traffic(upgrade_cost)
    if reset_used_traffic:
        # Оплаченная смена тарифа начинает новый цикл MONTH_PAID_PERIOD, бесплатная — нет.
        from app.services.traffic_paid_period import restart_paid_period

        restart_paid_period(subscription, now=datetime.now(UTC))
    if reset_used_traffic and accounting_panel is None:
        subscription.traffic_used_gb = 0.0

    if switching_to_daily:
        # Switching TO daily - reset end_date to 1 day, set last_daily_charge_at
        subscription.end_date = datetime.now(UTC) + timedelta(days=1)
        subscription.pending_panel_expire_at = subscription.end_date
        subscription.last_daily_charge_at = datetime.now(UTC)
        subscription.is_daily_paused = False
    elif switching_from_daily:
        subscription.last_purchased_period_days = new_period_days
        subscription.end_date = datetime.now(UTC) + timedelta(days=new_period_days)
        subscription.pending_panel_expire_at = subscription.end_date
        subscription.is_daily_paused = False

    # Новый тариф дал трафик — снять «трафик кончился», иначе открытый
    # грейс удержит Telegram-only оверлей в панели.
    lift_traffic_limit_after_switch(subscription)

    subscription.updated_at = datetime.now(UTC)
    if accounting_panel is not None:
        from app.services.traffic_accounting_service import change_managed_tariff_locked

        await change_managed_tariff_locked(
            db,
            subscription,
            accounting_panel,
            operation_key=f'user-switch:{switch_transaction.id}',
            reset_base=reset_used_traffic,
        )
    await db.commit()

    await cancel_platega_recurring_for_subscription_safe(db, subscription.id)

    await cancel_lava_recurring_for_subscription_safe(db, subscription.id)
    await cancel_cashera_recurring_for_subscription_safe(db, subscription.id)

    # Emit deferred side-effects after atomic commit
    if upgrade_cost > 0 and switch_transaction:
        from app.database.crud.transaction import emit_transaction_side_effects

        await emit_transaction_side_effects(
            db,
            switch_transaction,
            amount_kopeks=upgrade_cost,
            user_id=user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            payment_method=PaymentMethod.BALANCE,
        )

    # Sync with RemnaWave (optionally reset traffic based on admin setting)
    sync = {'reset_traffic': reset_used_traffic and accounting_panel is None, 'reset_reason': 'смена тарифа'}
    synced = None
    # Refresh subscription after commit (all objects are expired)
    await db.refresh(subscription)

    try:
        subscription_service = SubscriptionService()
        _has_panel = (
            getattr(subscription, 'remnawave_id', None)
            if settings.is_multi_tariff_enabled()
            else getattr(user, 'remnawave_id', None)
        )
        async with asyncio.timeout(REMNAWAVE_SYNC_TIMEOUT):
            if _has_panel:
                synced = await subscription_service.update_remnawave_user(db, subscription, sync_squads=True, **sync)
            else:
                synced = await subscription_service.create_remnawave_user(db, subscription, **sync)
    except Exception as e:
        logger.error('Failed to sync tariff switch with RemnaWave', error=e)
    await finish_paid_sync(db, synced, subscription, user, **sync)

    # Reset all devices on tariff switch
    devices_reset = False
    _switch_panel_user_id = (
        subscription.remnawave_id
        if settings.is_multi_tariff_enabled() and subscription.remnawave_id
        else user.remnawave_id
    )
    if _switch_panel_user_id:
        try:
            service = RemnaWaveService()
            async with asyncio.timeout(REMNAWAVE_SYNC_TIMEOUT), service.get_api_client() as api:
                # 3.0.0: сброс делается одним delete-all и исключений наружу не
                # бросает — сбой панели приходит как False, поэтому флаг ставим
                # по результату, а не по «не упало».
                devices_reset = await api.reset_user_devices(_switch_panel_user_id)
                if devices_reset:
                    logger.info('Reset all devices for user on tariff switch', user_id=user.id)
                else:
                    logger.error('Failed to reset devices on tariff switch', user_id=user.id)
        except Exception as e:
            logger.error('Failed to reset devices on tariff switch', error=e)

    await db.refresh(user)
    await db.refresh(subscription)

    # Отправляем уведомление админам о смене тарифа
    try:
        from app.bot_factory import create_bot
        from app.services.admin_notification_service import AdminNotificationService

        if getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False):
            bot = create_bot()
            try:
                notification_service = AdminNotificationService(bot)
                await notification_service.send_subscription_purchase_notification(
                    db=db,
                    user=user,
                    subscription=subscription,
                    transaction=switch_transaction if upgrade_cost > 0 else None,
                    period_days=remaining_days if remaining_days > 0 else new_period_days,
                    was_trial_conversion=False,
                    amount_kopeks=upgrade_cost,
                    purchase_type='tariff_switch',
                )
            finally:
                await bot.session.close()
    except Exception as e:
        logger.error('Failed to send admin notification for tariff switch', error=e)

    # Reload the committed state before building the response
    await db.refresh(subscription)
    await db.refresh(user)

    # Yandex.Metrika offline conversion: the request-body CID for a paid tariff
    # switch (upgrade_cost > 0) is now persisted BEFORE create_transaction above,
    # so the central purchase event fired by the SUBSCRIPTION_PAYMENT sees the
    # CID and does not race it (#558449). Nothing to do here.

    from app.services.traffic_accounting_service import traffic_accounting_summary

    accounting = await traffic_accounting_summary(db, subscription.id)
    response: dict[str, Any] = {
        'success': True,
        'message': f"Switched from '{old_tariff_name}' to '{new_tariff.name}'"
        + (' (devices reset)' if devices_reset else ''),
        'subscription': _subscription_to_response(subscription, user=user, traffic_accounting=accounting),
        'old_tariff_name': old_tariff_name,
        'new_tariff_id': new_tariff.id,
        'new_tariff_name': new_tariff.name,
        'charged_kopeks': upgrade_cost,
        'balance_kopeks': user.balance_kopeks,
        'balance_label': settings.format_price(user.balance_kopeks),
    }

    # Add discount info if applicable
    if period_discount_percent > 0 and discount_value > 0:
        response['discount_percent'] = period_discount_percent
        response['discount_kopeks'] = discount_value
        response['base_charged_kopeks'] = base_upgrade_cost

    return response
