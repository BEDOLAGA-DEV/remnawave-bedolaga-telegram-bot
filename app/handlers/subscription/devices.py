import html as html_mod
import math
from datetime import UTC, datetime

from aiogram import types
from aiogram.fsm.context import FSMContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.transaction import create_transaction, mark_transaction_reversed
from app.database.crud.user import lock_user_for_pricing, subtract_user_balance
from app.database.crud.user_device_alias import (
    ALIAS_MAX_LENGTH,
    attach_aliases_to_devices,
    delete_alias,
    get_alias,
    get_aliases_for_user,
    normalize_alias,
    upsert_alias,
)
from app.database.models import Subscription, TransactionType, User
from app.keyboards.inline import (
    add_subscription_mirror_selector,
    get_app_selection_keyboard,
    get_back_keyboard,
    get_change_devices_keyboard,
    get_confirm_change_devices_keyboard,
    get_connection_guide_keyboard,
    get_device_management_help_keyboard,
    get_devices_management_keyboard,
    get_insufficient_balance_keyboard,
    get_specific_app_keyboard,
)
from app.localization.texts import get_texts
from app.services.pricing_engine import PricingEngine
from app.services.remnawave_service import RemnaWaveService
from app.services.subscription_service import SubscriptionService
from app.services.user_cart_service import user_cart_service
from app.states import SubscriptionStates
from app.utils.legacy_subscription import is_legacy_subscription
from app.utils.pagination import paginate_list
from app.utils.pricing_utils import (
    apply_percentage_discount,
    calculate_prorated_price,
)
from app.utils.subscription_utils import (
    get_display_subscription_link,
)

from .common import (
    _get_period_hint_from_subscription,
    answer_saved,
    get_apps_for_platform_async,
    get_device_name,
    logger,
    render_guide_blocks,
)
from .countries import _get_available_countries


async def _resolve_subscription(callback, db_user, db, state=None):
    """Resolve subscription — delegates to shared resolve_subscription_from_context."""
    from .common import resolve_subscription_from_context

    return await resolve_subscription_from_context(callback, db_user, db, state)


def _get_panel_user_id(subscription, db_user):
    """Get the numeric Remnawave user id for device operations.

    Multi-tariff: each subscription owns its OWN panel user, so use the
    subscription's id and do NOT fall back to the user-level id — the
    fallback would read/enforce HWID devices against another tariff's panel
    user, making the device limit look shared across tariffs (баг с общим
    лимитом «по наименьшему тарифу»). Single-tariff: one panel user per user,
    fall back to it as before.
    """
    if subscription is not None and settings.is_multi_tariff_enabled():
        return getattr(subscription, 'remnawave_id', None)
    return getattr(subscription, 'remnawave_id', None) or db_user.remnawave_id


async def get_current_devices_detailed(db_user: User, subscription=None) -> dict:
    try:
        panel_user_id = _get_panel_user_id(subscription, db_user) if subscription else db_user.remnawave_id
        if not panel_user_id:
            return {'count': 0, 'devices': []}

        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()

        async with service.get_api_client() as api:
            devices_info = await api.get_user_devices(panel_user_id)

            if isinstance(devices_info, dict):
                total_devices = devices_info.get('total', 0)
                devices_list = devices_info.get('devices', [])

                return {'count': total_devices, 'devices': devices_list[:5]}
            return {'count': 0, 'devices': []}

    except Exception as e:
        logger.error('Ошибка получения детальной информации об устройствах', error=e)
        return {'count': 0, 'devices': []}


async def get_servers_display_names(squad_uuids: list[str], language: str | None = None) -> str:
    texts = get_texts(language)
    if not squad_uuids:
        return texts.t('SUBSCRIPTION_UI_NO_SERVERS')

    try:
        from app.database.crud.server_squad import get_server_squad_by_uuid
        from app.database.database import AsyncSessionLocal

        server_names = []

        async with AsyncSessionLocal() as db:
            for uuid in squad_uuids:
                server = await get_server_squad_by_uuid(db, uuid)
                if server:
                    server_names.append(html_mod.escape(server.display_name))
                    logger.debug('Найден сервер в БД', uuid=uuid, display_name=server.display_name)
                else:
                    logger.warning('Сервер с UUID не найден в БД', uuid=uuid)

        if not server_names:
            countries = await _get_available_countries(language=language)
            for uuid in squad_uuids:
                for country in countries:
                    if country['uuid'] == uuid:
                        server_names.append(html_mod.escape(country['name']))
                        logger.debug('Найден сервер в кэше', uuid=uuid, country=country['name'])
                        break

        if not server_names:
            if len(squad_uuids) == 1:
                return texts.t('SUBSCRIPTION_UI_TEST_SERVER')
            return texts.t('SUBSCRIPTION_UI_COUNTRIES_COUNT_PLAIN').format(count=len(squad_uuids))

        if len(server_names) > 6:
            displayed = ', '.join(server_names[:6])
            remaining = len(server_names) - 6
            return texts.t('SUBSCRIPTION_UI_AND_MORE').format(names=displayed, count=remaining)
        return ', '.join(server_names)

    except Exception as e:
        logger.error('Ошибка получения названий серверов', error=e)
        if len(squad_uuids) == 1:
            return texts.t('SUBSCRIPTION_UI_TEST_SERVER')
        return texts.t('SUBSCRIPTION_UI_COUNTRIES_COUNT_PLAIN').format(count=len(squad_uuids))


async def get_current_devices_count(db_user: User, subscription=None) -> str:
    try:
        panel_user_id = _get_panel_user_id(subscription, db_user) if subscription else db_user.remnawave_id
        if not panel_user_id:
            return '—'

        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()

        async with service.get_api_client() as api:
            devices_info = await api.get_user_devices(panel_user_id)

            if isinstance(devices_info, dict):
                total_devices = devices_info.get('total', 0)
                return str(total_devices)
            return '—'

    except Exception as e:
        logger.error('Ошибка получения количества устройств', error=e)
        return '—'


def _device_change_terms(texts, subscription, tariff, new_devices_count: int) -> tuple[str | None, int]:
    """Check a requested device limit against the current rules.

    Returns ``(rejection_text, price_per_device)``; ``rejection_text`` is None
    when the change is allowed. Confirm and execute both call it, so a button
    older than the current limits cannot bypass them.
    """
    if subscription.is_trial:
        return texts.t('PAID_FEATURE_ONLY'), 0
    if is_legacy_subscription(subscription):
        return (
            texts.t('LEGACY_ADDONS_UNAVAILABLE'),
            0,
        )
    if subscription.device_limit == 0:
        return texts.t('DEVICES_SELECTION_DISABLED'), 0

    if tariff:
        tariff_device_price = getattr(tariff, 'device_price_kopeks', None)
        if tariff_device_price is None or tariff_device_price <= 0:
            return texts.t('TARIFF_DEVICES_DISABLED'), 0
        price_per_device = tariff_device_price
    elif not settings.is_devices_selection_enabled():
        return texts.t('DEVICES_SELECTION_DISABLED'), 0
    else:
        price_per_device = settings.PRICE_PER_DEVICE

    # Используем max_device_limit из тарифа если есть, иначе глобальную настройку
    tariff_max_devices = getattr(tariff, 'max_device_limit', None) if tariff else None
    effective_max = (tariff_max_devices if tariff_max_devices is not None and tariff_max_devices > 0 else None) or (
        settings.MAX_DEVICES_LIMIT if settings.MAX_DEVICES_LIMIT > 0 else None
    )
    if effective_max and new_devices_count > effective_max:
        return (
            texts.t('DEVICES_LIMIT_EXCEEDED').format(limit=effective_max),
            price_per_device,
        )

    # По умолчанию ниже включённого в тариф опускать нельзя
    # (ALLOW_DEVICES_BELOW_TARIFF_LIMIT=True возвращает прежний минимум 1).
    from app.utils.subscription_utils import resolve_min_device_limit

    min_devices_count = resolve_min_device_limit(tariff)
    if new_devices_count < min_devices_count:
        return (
            texts.t('DEVICES_MIN_LIMIT_REACHED').format(limit=min_devices_count),
            price_per_device,
        )
    return None, price_per_device


async def handle_change_devices(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    texts = get_texts(db_user.language)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    if subscription is None:
        return

    if not subscription or subscription.is_trial:
        await callback.answer(
            texts.t('PAID_FEATURE_ONLY'),
            show_alert=True,
        )
        return

    if is_legacy_subscription(subscription):
        # Старая подписка (без тарифа при включённых тарифах): докупок нет, сперва переход на тариф.
        await callback.answer(
            texts.t('LEGACY_ADDONS_UNAVAILABLE'),
            show_alert=True,
        )
        return

    if subscription.device_limit == 0:
        await callback.answer(
            texts.t('DEVICES_SELECTION_DISABLED'),
            show_alert=True,
        )
        return

    # Проверяем тариф подписки
    tariff = None
    if subscription.tariff_id:
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, subscription.tariff_id)

    # Для тарифов - проверяем разрешено ли изменение устройств
    tariff_device_price = getattr(tariff, 'device_price_kopeks', None) if tariff else None
    if tariff:
        if tariff_device_price is None or tariff_device_price <= 0:
            await callback.answer(
                texts.t('TARIFF_DEVICES_DISABLED'),
                show_alert=True,
            )
            return
    # Для обычных подписок проверяем глобальную настройку
    elif not settings.is_devices_selection_enabled():
        await callback.answer(
            texts.t('DEVICES_SELECTION_DISABLED'),
            show_alert=True,
        )
        return

    current_devices = subscription.device_limit

    period_hint_days = _get_period_hint_from_subscription(subscription)
    devices_discount_percent = PricingEngine.get_addon_discount_percent(
        db_user,
        'devices',
        period_hint_days,
    )

    # Для тарифов показываем цену из тарифа
    if tariff:
        price_per_device = tariff_device_price
        price_text = texts.format_price(price_per_device)
        prompt_text = texts.t('CHANGE_DEVICES_PROMPT_TARIFF').format(current_devices=current_devices, price=price_text)
    else:
        prompt_text = texts.t('CHANGE_DEVICES_PROMPT').format(current_devices=current_devices)

    # В мульти-тарифе кнопка "назад" ведёт к детальному виду подписки
    back_cb = f'sm:{sub_id}' if settings.is_multi_tariff_enabled() and sub_id else 'subscription_settings'

    await callback.message.edit_text(
        prompt_text,
        reply_markup=get_change_devices_keyboard(
            current_devices,
            db_user.language,
            subscription.end_date,
            devices_discount_percent,
            tariff=tariff,
            back_callback=back_cb,
        ),
    )

    await callback.answer()


async def confirm_change_devices(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    texts = get_texts(db_user.language)
    try:
        new_devices_count = int(callback.data.split('_')[2])
    except (ValueError, IndexError):
        await callback.answer(texts.t('INVALID_REQUEST'), show_alert=True)
        return
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    if subscription is None:
        return

    if subscription.device_limit == 0:
        await callback.answer(
            texts.t('DEVICES_SELECTION_DISABLED'),
            show_alert=True,
        )
        return

    tariff = None
    if subscription.tariff_id:
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, subscription.tariff_id)

    current_devices = subscription.device_limit

    if new_devices_count == current_devices:
        await callback.answer(
            texts.t('DEVICES_NO_CHANGE'),
            show_alert=True,
        )
        return

    rejection_text, price_per_device = _device_change_terms(texts, subscription, tariff, new_devices_count)
    if rejection_text is not None:
        await callback.answer(rejection_text, show_alert=True)
        return

    devices_difference = new_devices_count - current_devices

    if devices_difference > 0:
        additional_devices = devices_difference

        # Устройства в пределах тарифного лимита — бесплатные
        if tariff:
            tariff_included = tariff.device_limit or 0
            if current_devices < tariff_included:
                free_devices = tariff_included - current_devices
                chargeable_devices = max(0, additional_devices - free_devices)
            else:
                chargeable_devices = additional_devices
        elif current_devices < settings.DEFAULT_DEVICE_LIMIT:
            free_devices = settings.DEFAULT_DEVICE_LIMIT - current_devices
            chargeable_devices = max(0, additional_devices - free_devices)
        else:
            chargeable_devices = additional_devices

        devices_price_per_month = chargeable_devices * price_per_device

        # Считаем стоимость по оставшимся дням подписки.
        # Прорейт по фактическому остатку — как трафик/серверы (calculate_prorated_price),
        # без потолка: устройство активно до конца подписки, на продлении доначисляется
        # через pricing_engine.
        now = datetime.now(UTC)
        days_left = max(1, math.ceil((subscription.end_date - now).total_seconds() / 86400))
        period_hint_days = days_left

        devices_discount_percent = PricingEngine.get_addon_discount_percent(
            db_user,
            'devices',
            period_hint_days,
        )
        discounted_per_month, discount_per_month = apply_percentage_discount(
            devices_price_per_month,
            devices_discount_percent,
        )
        price, charged_days = calculate_prorated_price(discounted_per_month, subscription.end_date)
        total_discount = int(discount_per_month * charged_days / 30)
        period_label = (
            texts.t('SUBSCRIPTION_UI_DAYS_SHORT').format(days=charged_days)
            if charged_days > 1
            else texts.t('SUBSCRIPTION_UI_ONE_DAY')
        )

        if price > 0 and db_user.balance_kopeks < price:
            missing_kopeks = price - db_user.balance_kopeks
            required_text = texts.t('SUBSCRIPTION_UI_PRICE_FOR_PERIOD').format(
                price=texts.format_price(price), period=period_label
            )
            message_text = texts.t('ADDON_INSUFFICIENT_FUNDS_MESSAGE').format(
                required=required_text,
                balance=texts.format_price(db_user.balance_kopeks),
                missing=texts.format_price(missing_kopeks),
            )

            # Сохраняем корзину для автопокупки после пополнения баланса
            await user_cart_service.save_user_cart(
                user_id=db_user.id,
                cart_data={
                    'cart_mode': 'add_devices',
                    'subscription_id': subscription.id,
                    # Намерение пополнить ради этой корзины: без него тихая автопокупка после
                    # пополнения пропускает корзину, а кнопка «вернуться» её не знает.
                    'return_to_cart': True,
                    'devices_to_add': devices_difference,
                    'price_kopeks': price,
                },
            )
            logger.info(
                'Сохранена корзина add_devices для пользователя : + устройств, цена коп.',
                telegram_id=db_user.telegram_id,
                devices_difference=devices_difference,
                price=price,
            )

            await callback.message.answer(
                message_text,
                reply_markup=get_insufficient_balance_keyboard(
                    db_user.language,
                    amount_kopeks=missing_kopeks,
                    has_saved_cart=True,
                ),
                parse_mode='HTML',
            )
            await callback.answer()
            return

        action_text = texts.t('DEVICE_CHANGE_ACTION_INCREASE').format(count=new_devices_count)
        if price > 0:
            cost_text = texts.t('DEVICE_CHANGE_EXTRA_COST').format(
                amount=texts.format_price(price),
                period=period_label,
                months=period_label,
            )
            if total_discount > 0:
                cost_text += texts.t('DEVICE_CHANGE_DISCOUNT_INFO').format(
                    percent=devices_discount_percent,
                    amount=texts.format_price(total_discount),
                )
        else:
            cost_text = texts.t('DEVICE_CHANGE_FREE')

    else:
        price = 0
        action_text = texts.t('DEVICE_CHANGE_ACTION_DECREASE').format(count=new_devices_count)
        cost_text = texts.t('DEVICE_CHANGE_NO_REFUND')

    # Проверяем количество подключённых устройств для предупреждения
    devices_warning = ''
    panel_user_id = _get_panel_user_id(subscription, db_user)
    if new_devices_count < current_devices and panel_user_id:
        try:
            service = RemnaWaveService()
            async with service.get_api_client() as api:
                devices_info = await api.get_user_devices(panel_user_id)
                if isinstance(devices_info, dict):
                    connected_count = devices_info.get('total', 0)
                    if connected_count > new_devices_count:
                        devices_warning = texts.t('DEVICE_CHANGE_RESET_WARNING').format(
                            connected=connected_count, new=new_devices_count
                        )
        except Exception as e:
            logger.error('Ошибка проверки устройств', error=e)

    confirm_text = texts.t('DEVICE_CHANGE_CONFIRMATION').format(
        current=current_devices,
        new=new_devices_count,
        action=action_text,
        cost=cost_text,
    )

    if devices_warning:
        confirm_text += devices_warning

    await callback.message.edit_text(
        confirm_text,
        reply_markup=get_confirm_change_devices_keyboard(
            new_devices_count,
            price,
            db_user.language,
            back_callback=f'sm:{sub_id}' if settings.is_multi_tariff_enabled() and sub_id else 'subscription_settings',
        ),
    )

    await callback.answer()


async def execute_change_devices(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    callback_parts = callback.data.split('_')
    texts = get_texts(db_user.language)
    try:
        new_devices_count = int(callback_parts[3])
    except (ValueError, IndexError):
        await callback.answer(texts.t('INVALID_REQUEST'), show_alert=True)
        return

    db_user = await lock_user_for_pricing(db, db_user.id)
    # Re-resolve after lock since db_user was refreshed
    subscription, _ = await _resolve_subscription(callback, db_user, db, state)
    if not subscription:
        await callback.answer(
            texts.t('NO_ACTIVE_SUBSCRIPTION'),
            show_alert=True,
        )
        return
    if subscription.device_limit == 0:
        await callback.answer(
            texts.t('DEVICES_SELECTION_DISABLED'),
            show_alert=True,
        )
        return

    current_devices = subscription.device_limit

    # Проверяем тариф подписки
    tariff = None
    if subscription.tariff_id:
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, subscription.tariff_id)

    # confirm_change_devices_<count>_<price>: the price segment is ignored; the
    # same rules as on the confirm screen are applied to the current settings.
    rejection_text, price_per_device = _device_change_terms(texts, subscription, tariff, new_devices_count)
    if rejection_text is not None:
        await callback.answer(rejection_text, show_alert=True)
        return

    # Recompute price under lock (callback-baked value may be stale)
    devices_difference = new_devices_count - current_devices
    if devices_difference > 0:
        if tariff:
            tariff_included = tariff.device_limit or 0
            if current_devices < tariff_included:
                free_devices = tariff_included - current_devices
                chargeable_devices = max(0, devices_difference - free_devices)
            else:
                chargeable_devices = devices_difference
        elif current_devices < settings.DEFAULT_DEVICE_LIMIT:
            free_devices = settings.DEFAULT_DEVICE_LIMIT - current_devices
            chargeable_devices = max(0, devices_difference - free_devices)
        else:
            chargeable_devices = devices_difference

        devices_price_per_month = chargeable_devices * price_per_device
        days_left = max(1, math.ceil((subscription.end_date - datetime.now(UTC)).total_seconds() / 86400))
        devices_discount_percent = PricingEngine.get_addon_discount_percent(
            db_user,
            'devices',
            days_left,
        )
        discounted_per_month, _ = apply_percentage_discount(
            devices_price_per_month,
            devices_discount_percent,
        )
        # Прорейт по остатку подписки (как трафик/серверы), без потолка.
        price, _ = calculate_prorated_price(discounted_per_month, subscription.end_date)
    else:
        price = 0

    charge_transaction = None
    saved = False
    try:
        if price > 0:
            success = await subtract_user_balance(
                db, db_user, price, f'Изменение количества устройств с {current_devices} до {new_devices_count}'
            )

            if not success:
                await callback.answer(
                    texts.t('PAYMENT_CHARGE_ERROR'),
                    show_alert=True,
                )
                return

            charged_days = max(1, math.ceil((subscription.end_date - datetime.now(UTC)).total_seconds() / 86400))
            charge_transaction = await create_transaction(
                db=db,
                user_id=db_user.id,
                type=TransactionType.SUBSCRIPTION_PAYMENT,
                amount_kopeks=price,
                description=f'Изменение устройств с {current_devices} до {new_devices_count} за {charged_days} дн.',
            )

        # Re-lock subscription after subtract_user_balance committed (released all locks)
        db_user = await lock_user_for_pricing(db, db_user.id)
        relock_result = await db.execute(
            select(Subscription)
            .where(Subscription.id == subscription.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        subscription = relock_result.scalar_one()

        if subscription.device_limit == 0:
            if price > 0:
                db_user.balance_kopeks += price
                await create_transaction(
                    db=db,
                    user_id=db_user.id,
                    type=TransactionType.REFUND,
                    amount_kopeks=price,
                    description='Возврат докупки устройств: подписка стала безлимитной',
                    commit=False,
                )
                await mark_transaction_reversed(db, charge_transaction)
                await db.commit()
            await callback.answer(
                texts.t('SUBSCRIPTION_UI_DEVICES_UNLIMITED_REFUND'),
                show_alert=True,
            )
            return

        # Re-validate: prevent double-charge and max-limit violation
        if new_devices_count > current_devices:
            tariff_max_recheck = getattr(tariff, 'max_device_limit', None) if tariff else None
            max_devices = (
                tariff_max_recheck if tariff_max_recheck is not None and tariff_max_recheck > 0 else None
            ) or (settings.MAX_DEVICES_LIMIT if settings.MAX_DEVICES_LIMIT > 0 else None)
            if max_devices and new_devices_count > max_devices:
                if price > 0:
                    user_refund = await db.execute(
                        select(User)
                        .where(User.id == db_user.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    refund_user = user_refund.scalar_one()
                    refund_user.balance_kopeks += price
                    await create_transaction(
                        db=db,
                        user_id=db_user.id,
                        type=TransactionType.REFUND,
                        amount_kopeks=price,
                        description='Возврат отменённого изменения устройств',
                        commit=False,
                    )
                    await mark_transaction_reversed(db, charge_transaction)
                    await db.commit()
                await callback.answer(
                    (
                        texts.t('SUBSCRIPTION_UI_DEVICES_UNLIMITED_REFUND')
                        if subscription.device_limit == 0
                        else texts.t('SUBSCRIPTION_UI_DEVICE_LIMIT_REFUNDED').format(limit=max_devices)
                    ),
                    show_alert=True,
                )
                return
            # Check if concurrent request already applied the same change
            if price > 0 and subscription.device_limit >= new_devices_count:
                user_refund = await db.execute(
                    select(User)
                    .where(User.id == db_user.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                refund_user = user_refund.scalar_one()
                refund_user.balance_kopeks += price
                await create_transaction(
                    db=db,
                    user_id=db_user.id,
                    type=TransactionType.REFUND,
                    amount_kopeks=price,
                    description='Возврат отменённого изменения устройств',
                    commit=False,
                )
                await mark_transaction_reversed(db, charge_transaction)
                await db.commit()
                await callback.answer(
                    texts.t('SUBSCRIPTION_UI_CHANGE_APPLIED_REFUND'),
                    show_alert=True,
                )
                return

        if subscription.device_limit != new_devices_count:
            from app.services.cispay_recurrent_guard import stage_cispay_cancellation

            await stage_cispay_cancellation(db, subscription.id, reason='price_changed')
        subscription.device_limit = new_devices_count
        subscription.updated_at = datetime.now(UTC)

        await db.commit()
        saved = True

        # Реактивируем подписку если она была DISABLED/EXPIRED (например, после LIMITED/EXPIRED в RemnaWave)
        from app.database.crud.subscription import reactivate_subscription

        await reactivate_subscription(db, subscription)

        await _deliver_device_limit(db, subscription, db_user)
        panel_user_id = _get_panel_user_id(subscription, db_user)

        # При уменьшении лимита - удалить лишние устройства (последние подключённые)
        devices_reset_count = 0
        if new_devices_count < current_devices and panel_user_id:
            try:
                service = RemnaWaveService()
                async with service.get_api_client() as api:
                    devices_info = await api.get_user_devices(panel_user_id)
                    if isinstance(devices_info, dict):
                        devices_list = devices_info.get('devices', [])
                        connected_count = len(devices_list)

                        # Если подключённых устройств больше чем новый лимит - удалить лишние
                        if connected_count > new_devices_count:
                            devices_to_remove = connected_count - new_devices_count
                            logger.info(
                                '🔧 Удаление лишних устройств при уменьшении лимита: подключено новый лимит удаляем',
                                connected_count=connected_count,
                                new_devices_count=new_devices_count,
                                devices_to_remove=devices_to_remove,
                            )

                            # Сортируем по дате (последние в конце) и удаляем последние
                            sorted_devices = sorted(
                                devices_list,
                                key=lambda d: d.get('updatedAt') or d.get('createdAt') or '',
                            )
                            devices_to_delete = sorted_devices[-devices_to_remove:]

                            for device in devices_to_delete:
                                device_hwid = device.get('hwid')
                                if device_hwid:
                                    # remove_device сам логирует и возвращает False вместо исключения
                                    if await api.remove_device(panel_user_id, device_hwid):
                                        devices_reset_count += 1
                                        logger.info('✅ Удалено устройство', device_hwid=device_hwid)
                                    else:
                                        logger.error('Ошибка удаления устройства', device_hwid=device_hwid)
            except Exception as reset_error:
                logger.error('Ошибка удаления устройств при уменьшении лимита', reset_error=reset_error)

        await db.refresh(db_user)
        await db.refresh(subscription)

        try:
            from app.services.admin_notification_service import AdminNotificationService

            notification_service = AdminNotificationService(callback.bot)
            await notification_service.send_subscription_update_notification(
                db, db_user, subscription, 'devices', current_devices, new_devices_count, price
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления об изменении устройств', error=e)

        if new_devices_count > current_devices:
            success_text = texts.t('DEVICE_CHANGE_INCREASE_SUCCESS')
            success_text += texts.t('DEVICE_CHANGE_RESULT_LINE').format(old=current_devices, new=new_devices_count)
            if price > 0:
                success_text += texts.t('DEVICE_CHANGE_CHARGED').format(amount=texts.format_price(price))
        else:
            success_text = texts.t('DEVICE_CHANGE_DECREASE_SUCCESS')
            success_text += texts.t('DEVICE_CHANGE_RESULT_LINE').format(old=current_devices, new=new_devices_count)
            if devices_reset_count > 0:
                success_text += texts.t('DEVICE_CHANGE_DEVICES_REMOVED').format(count=devices_reset_count)
            success_text += texts.t('DEVICE_CHANGE_NO_REFUND_INFO')

        await callback.message.edit_text(success_text, reply_markup=get_back_keyboard(db_user.language))

        logger.info(
            '✅ Пользователь изменил количество устройств с на доплата: ₽',
            telegram_id=db_user.telegram_id,
            current_devices=current_devices,
            new_devices_count=new_devices_count,
            price=price / 100,
        )

    except Exception as e:
        await db.rollback()
        logger.error('Ошибка изменения количества устройств', error=e)
        if saved:
            await answer_saved(callback, texts)
        else:
            await callback.message.edit_text(texts.ERROR, reply_markup=get_back_keyboard(texts.language))

    await callback.answer()


async def handle_device_management(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    texts = get_texts(db_user.language)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    if subscription is None:
        return

    if not subscription or subscription.is_trial:
        await callback.answer(
            texts.t('PAID_FEATURE_ONLY'),
            show_alert=True,
        )
        return

    panel_user_id = _get_panel_user_id(subscription, db_user)
    if not panel_user_id:
        await callback.answer(
            texts.t('DEVICE_UUID_NOT_FOUND'),
            show_alert=True,
        )
        return

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()

        async with service.get_api_client() as api:
            devices_info = await api.get_user_devices(panel_user_id)

            if isinstance(devices_info, dict):
                total_devices = devices_info.get('total', 0)
                devices_list = devices_info.get('devices', [])

                if total_devices == 0:
                    await callback.message.edit_text(
                        texts.t('DEVICE_NONE_CONNECTED'),
                        reply_markup=get_back_keyboard(db_user.language),
                    )
                    await callback.answer()
                    return

                await show_devices_page(callback, db_user, devices_list, page=1, sub_id=sub_id)
            else:
                await callback.answer(
                    texts.t('DEVICE_FETCH_INFO_ERROR'),
                    show_alert=True,
                )

    except Exception as e:
        logger.error('Ошибка получения списка устройств', error=e)
        await callback.answer(
            texts.t('DEVICE_FETCH_INFO_ERROR'),
            show_alert=True,
        )

    await callback.answer()


async def _enrich_devices_with_aliases(devices_list: list[dict], user_id: int) -> list[dict]:
    """Attach user-local aliases to each device dict, in-place.

    `local_name` is read from `user_device_aliases` (per-user, per-hwid) and
    falls back to None when the user hasn't set one. Keeping this in a
    dedicated helper lets all show-page callers stay tiny.
    """
    try:
        from app.database.database import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            aliases = await get_aliases_for_user(db, user_id)
    except Exception as exc:  # pragma: no cover - alias DB read is best-effort
        logger.warning('Failed to load device aliases', user_id=user_id, error=str(exc)[:200])
        aliases = {}
    return attach_aliases_to_devices(devices_list, aliases)


async def show_devices_page(
    callback: types.CallbackQuery, db_user: User, devices_list: list[dict], page: int = 1, sub_id: int | None = None
):
    texts = get_texts(db_user.language)
    devices_per_page = 5

    # Все вызовы рендера проходят через show_devices_page, поэтому единое место
    # для прикрепления локальных имён — здесь. Клавиатура и текст подтягивают
    # `local_name` из enriched dict'ов.
    devices_list = await _enrich_devices_with_aliases(devices_list, db_user.id)

    pagination = paginate_list(devices_list, page=page, per_page=devices_per_page)

    devices_text = texts.t('DEVICE_MANAGEMENT_OVERVIEW').format(
        total=len(devices_list), page=pagination.page, pages=pagination.total_pages
    )

    if pagination.items:
        devices_text += texts.t('DEVICE_MANAGEMENT_CONNECTED_HEADER')
        for device in pagination.items:
            local_name = (device.get('local_name') or '').strip()
            if local_name:
                device_info = local_name
            else:
                platform = device.get('platform', 'Unknown')
                device_model = device.get('deviceModel', 'Unknown')
                device_info = f'{platform} - {device_model}'

            if len(device_info) > 35:
                device_info = device_info[:32] + '...'

            devices_text += texts.t('DEVICE_MANAGEMENT_LIST_ITEM').format(device=html_mod.escape(device_info))
            if hwid := device.get('hwid'):
                devices_text += f'  <code>{html_mod.escape(hwid)}</code>\n'

    devices_text += texts.t('DEVICE_MANAGEMENT_ACTIONS')

    await callback.message.edit_text(
        devices_text,
        reply_markup=get_devices_management_keyboard(
            pagination.items,
            pagination,
            db_user.language,
            back_callback=f'sm:{sub_id}' if settings.is_multi_tariff_enabled() and sub_id else 'subscription_settings',
        ),
    )


async def handle_devices_page(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None):
    page = int(callback.data.split('_')[2])
    texts = get_texts(db_user.language)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    panel_user_id = _get_panel_user_id(subscription, db_user) if subscription else db_user.remnawave_id

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()

        async with service.get_api_client() as api:
            devices_info = await api.get_user_devices(panel_user_id)

            if isinstance(devices_info, dict):
                devices_list = devices_info.get('devices', [])
                await show_devices_page(callback, db_user, devices_list, page=page, sub_id=sub_id)
            else:
                await callback.answer(
                    texts.t('DEVICE_FETCH_ERROR'),
                    show_alert=True,
                )

    except Exception as e:
        logger.error('Ошибка перехода на страницу устройств', error=e)
        await callback.answer(
            texts.t('DEVICE_PAGE_LOAD_ERROR'),
            show_alert=True,
        )


async def start_device_rename(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None):
    """Callback `device_rename_<idx>_<page>` — prompts user for the new alias.

    Stores hwid/page/sub_id in FSM state so the text-handler can finalize and
    re-render the same listing page.
    """
    texts = get_texts(db_user.language)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    panel_user_id = _get_panel_user_id(subscription, db_user) if subscription else db_user.remnawave_id
    if not panel_user_id:
        await callback.answer(
            texts.t('DEVICE_UUID_NOT_FOUND'),
            show_alert=True,
        )
        return

    try:
        callback_parts = callback.data.split('_')
        if len(callback_parts) < 4:
            await callback.answer(
                texts.t('DEVICE_RENAME_INVALID_REQUEST'),
                show_alert=True,
            )
            return
        device_index = int(callback_parts[2])
        page = int(callback_parts[3])
    except (ValueError, IndexError) as exc:
        logger.error('❌ Ошибка парсинга rename callback_data', callback_data=callback.data, error=exc)
        await callback.answer(
            texts.t('DEVICE_RENAME_PARSE_ERROR'),
            show_alert=True,
        )
        return

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        async with service.get_api_client() as api:
            devices_info = await api.get_user_devices(panel_user_id)
    except Exception as exc:
        logger.error('Ошибка получения устройств перед переименованием', error=exc)
        await callback.answer(
            texts.t('DEVICE_FETCH_INFO_ERROR'),
            show_alert=True,
        )
        return

    devices_list = (devices_info or {}).get('devices', []) or []
    pagination = paginate_list(devices_list, page=page, per_page=5)
    if device_index >= len(pagination.items):
        await callback.answer(
            texts.t('DEVICE_RENAME_NOT_FOUND'),
            show_alert=True,
        )
        return

    device = pagination.items[device_index]
    hwid = (device.get('hwid') or '').strip()
    if not hwid:
        await callback.answer(
            texts.t('DEVICE_RENAME_NO_HWID'),
            show_alert=True,
        )
        return

    # Загружаем текущий alias чтобы юзер видел что меняет
    current = await get_alias(db, db_user.id, hwid)

    if state is not None:
        await state.set_state(SubscriptionStates.renaming_device)
        await state.update_data(rename_hwid=hwid, rename_page=page, rename_sub_id=sub_id)

    prompt = texts.t('DEVICE_RENAME_PROMPT').format(
        current=html_mod.escape(current or '—'),
        max_len=ALIAS_MAX_LENGTH,
    )
    cancel_keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('DEVICE_RENAME_CANCEL_BTN'),
                    callback_data='device_rename_cancel',
                )
            ]
        ]
    )
    await callback.message.edit_text(prompt, reply_markup=cancel_keyboard)
    await callback.answer()


async def process_device_rename(message: types.Message, db_user: User, db: AsyncSession, state: FSMContext):
    """Text input from the user with the new alias (or `-`/`/clear` to delete).

    State carries hwid + the listing page so we can re-render after save.
    """
    texts = get_texts(db_user.language)
    data = await state.get_data() if state else {}
    hwid = data.get('rename_hwid')
    page = int(data.get('rename_page') or 1)
    sub_id = data.get('rename_sub_id')

    if not hwid:
        await message.answer(texts.t('DEVICE_RENAME_STATE_LOST'))
        if state is not None:
            await state.clear()
        return

    raw = (message.text or '').strip()
    if raw.lower() in {'/cancel', 'cancel', 'отмена'}:
        await message.answer(texts.t('DEVICE_RENAME_CANCELLED'))
        # NB: НЕ выходим здесь — проваливаемся ниже, чтобы перерисовать список
        # устройств. Иначе пользователь остаётся без списка и без кнопки «назад».
    elif raw in {'-', '—', '/clear', 'clear'} or not raw:
        await delete_alias(db, db_user.id, hwid)
        await message.answer(texts.t('DEVICE_RENAME_CLEARED'))
    else:
        new_alias = normalize_alias(raw)
        if not new_alias:
            await message.answer(texts.t('DEVICE_RENAME_EMPTY'))
            return  # оставляем FSM-состояние, чтобы юзер мог повторить ввод
        if len(new_alias) > ALIAS_MAX_LENGTH:
            # Доп. защита; normalize_alias уже режет, но даём явный feedback.
            await message.answer(texts.t('DEVICE_RENAME_TOO_LONG').format(max_len=ALIAS_MAX_LENGTH))
        saved = await upsert_alias(db, db_user.id, hwid, new_alias)
        await message.answer(
            texts.t('DEVICE_RENAME_SAVED').format(name=html_mod.escape(saved)),
            parse_mode='HTML',
        )

    if state is not None:
        await state.clear()

    # Re-fetch + re-render текущей страницы списка, чтобы юзер сразу увидел
    # новое имя. Используем fake callback из последнего message — пишем
    # новый список «как новое сообщение» (edit_text здесь не сработает).
    try:
        subscription = None
        if sub_id:
            result = await db.execute(select(Subscription).where(Subscription.id == sub_id))
            subscription = result.scalar_one_or_none()
        panel_user_id = _get_panel_user_id(subscription, db_user) if subscription else db_user.remnawave_id
        if not panel_user_id:
            return
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        async with service.get_api_client() as api:
            devices_info = await api.get_user_devices(panel_user_id)
        devices_list = (devices_info or {}).get('devices', []) or []

        # Сообщения от FSM-handler'а — не callback, поэтому отдельный пост.
        devices_list = await _enrich_devices_with_aliases(devices_list, db_user.id)
        pagination = paginate_list(devices_list, page=page, per_page=5)
        back_cb = f'sm:{sub_id}' if settings.is_multi_tariff_enabled() and sub_id else 'subscription_settings'

        await message.answer(
            texts.t('DEVICE_RENAME_OPEN_LIST'),
            reply_markup=get_devices_management_keyboard(
                pagination.items, pagination, db_user.language, back_callback=back_cb
            ),
        )
    except Exception as exc:
        logger.warning('Failed to re-render devices list after rename', error=str(exc)[:200])


async def cancel_device_rename(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    """Callback `device_rename_cancel` — «Отмена» в промпте переименования.

    Сбрасывает FSM-состояние и переоткрывает список устройств на той странице,
    с которой пользователь зашёл, чтобы он не остался в тупике без кнопки «назад».
    """
    texts = get_texts(db_user.language)
    data = await state.get_data() if state else {}
    page = int(data.get('rename_page') or 1)
    sub_id = data.get('rename_sub_id')
    if state is not None:
        await state.clear()

    subscription = None
    if sub_id:
        result = await db.execute(select(Subscription).where(Subscription.id == sub_id))
        subscription = result.scalar_one_or_none()
    panel_user_id = _get_panel_user_id(subscription, db_user) if subscription else db_user.remnawave_id

    if panel_user_id:
        try:
            service = RemnaWaveService()
            async with service.get_api_client() as api:
                devices_info = await api.get_user_devices(panel_user_id)
            devices_list = (devices_info or {}).get('devices', []) or []
            await show_devices_page(callback, db_user, devices_list, page=page, sub_id=sub_id)
            await callback.answer(texts.t('DEVICE_RENAME_CANCELLED'))
            return
        except Exception as exc:
            logger.warning('Failed to reopen devices list after rename cancel', error=str(exc)[:200])

    # Fallback: список не достали — хотя бы внятно сообщаем и не оставляем пустоту.
    await callback.message.edit_text(
        texts.t('DEVICE_RENAME_CANCELLED'),
        reply_markup=get_back_keyboard(db_user.language),
    )
    await callback.answer()


async def handle_single_device_reset(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    texts = get_texts(db_user.language)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    panel_user_id = _get_panel_user_id(subscription, db_user) if subscription else db_user.remnawave_id
    try:
        callback_parts = callback.data.split('_')
        if len(callback_parts) < 4:
            logger.error('Некорректный формат callback_data', callback_data=callback.data)
            await callback.answer(
                texts.t('DEVICE_RESET_INVALID_REQUEST'),
                show_alert=True,
            )
            return

        device_index = int(callback_parts[2])
        page = int(callback_parts[3])

        logger.info('🔧 Сброс устройства: index=, page', device_index=device_index, page=page)

    except (ValueError, IndexError) as e:
        logger.error('❌ Ошибка парсинга callback_data', callback_data=callback.data, error=e)
        await callback.answer(
            texts.t('DEVICE_RESET_PARSE_ERROR'),
            show_alert=True,
        )
        return

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()

        async with service.get_api_client() as api:
            devices_info = await api.get_user_devices(panel_user_id)

            if isinstance(devices_info, dict):
                devices_list = devices_info.get('devices', [])

                devices_per_page = 5
                pagination = paginate_list(devices_list, page=page, per_page=devices_per_page)

                if device_index < len(pagination.items):
                    device = pagination.items[device_index]
                    device_hwid = device.get('hwid')

                    if device_hwid:
                        # remove_device не бросает исключений — сообщаем об отказе явно
                        if not await api.remove_device(panel_user_id, device_hwid):
                            await callback.answer(
                                texts.t('DEVICE_RESET_ERROR'),
                                show_alert=True,
                            )
                            return

                        platform = device.get('platform', 'Unknown')
                        device_model = device.get('deviceModel', 'Unknown')
                        device_info = f'{platform} - {device_model}'

                        await callback.answer(
                            texts.t('DEVICE_RESET_SUCCESS').format(device=device_info),
                            show_alert=True,
                        )

                        updated_devices_info = await api.get_user_devices(panel_user_id)
                        if isinstance(updated_devices_info, dict):
                            updated_devices = updated_devices_info.get('devices', [])

                            if updated_devices:
                                updated_pagination = paginate_list(
                                    updated_devices, page=page, per_page=devices_per_page
                                )
                                if not updated_pagination.items and page > 1:
                                    page = page - 1

                                await show_devices_page(callback, db_user, updated_devices, page=page, sub_id=sub_id)
                            else:
                                await callback.message.edit_text(
                                    texts.t('DEVICE_RESET_ALL_DONE'),
                                    reply_markup=get_back_keyboard(db_user.language),
                                )

                        logger.info(
                            '✅ Пользователь сбросил устройство',
                            telegram_id=db_user.telegram_id,
                            device_info=device_info,
                        )
                    else:
                        await callback.answer(
                            texts.t('DEVICE_RESET_ID_FAILED'),
                            show_alert=True,
                        )
                else:
                    await callback.answer(
                        texts.t('DEVICE_RESET_NOT_FOUND'),
                        show_alert=True,
                    )
            else:
                await callback.answer(
                    texts.t('DEVICE_FETCH_ERROR'),
                    show_alert=True,
                )

    except Exception as e:
        logger.error('Ошибка сброса устройства', error=e)
        await callback.answer(
            texts.t('DEVICE_RESET_ERROR'),
            show_alert=True,
        )


async def handle_all_devices_reset_from_management(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    texts = get_texts(db_user.language)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    panel_user_id = _get_panel_user_id(subscription, db_user) if subscription else db_user.remnawave_id

    if not panel_user_id:
        await callback.answer(
            texts.t('DEVICE_UUID_NOT_FOUND'),
            show_alert=True,
        )
        return

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()

        async with service.get_api_client() as api:
            devices_info = await api.get_user_devices(panel_user_id)

            if not isinstance(devices_info, dict):
                await callback.answer(
                    texts.t('DEVICE_LIST_FETCH_ERROR'),
                    show_alert=True,
                )
                return

            devices_list = devices_info.get('devices', [])

            if not devices_list:
                await callback.answer(
                    texts.t('DEVICE_NONE_CONNECTED'),
                    show_alert=True,
                )
                return

            logger.info('🔧 Найдено устройств для сброса', devices_list_count=len(devices_list))

            success_count = 0
            failed_count = 0

            for device in devices_list:
                device_hwid = device.get('hwid')
                if device_hwid:
                    # remove_device сам логирует и возвращает False вместо исключения
                    if await api.remove_device(panel_user_id, device_hwid):
                        success_count += 1
                        logger.info('✅ Устройство удалено', device_hwid=device_hwid)
                    else:
                        failed_count += 1
                        logger.error('❌ Ошибка удаления устройства', device_hwid=device_hwid)
                else:
                    failed_count += 1
                    logger.warning('⚠️ У устройства нет HWID', device=device)

            if success_count > 0:
                if failed_count == 0:
                    await callback.message.edit_text(
                        texts.t('DEVICE_RESET_ALL_SUCCESS_MESSAGE').format(count=success_count),
                        reply_markup=get_back_keyboard(db_user.language),
                        parse_mode='HTML',
                    )
                    logger.info(
                        '✅ Пользователь успешно сбросил устройств',
                        telegram_id=db_user.telegram_id,
                        success_count=success_count,
                    )
                else:
                    await callback.message.edit_text(
                        texts.t('DEVICE_RESET_PARTIAL_MESSAGE').format(success=success_count, failed=failed_count),
                        reply_markup=get_back_keyboard(db_user.language),
                        parse_mode='HTML',
                    )
                    logger.warning(
                        '⚠️ Частичный сброс у пользователя /',
                        telegram_id=db_user.telegram_id,
                        success_count=success_count,
                        devices_list_count=len(devices_list),
                    )
            else:
                await callback.message.edit_text(
                    texts.t('DEVICE_RESET_ALL_FAILED_MESSAGE').format(total=len(devices_list)),
                    reply_markup=get_back_keyboard(db_user.language),
                    parse_mode='HTML',
                )
                logger.error(
                    '❌ Не удалось сбросить ни одного устройства у пользователя', telegram_id=db_user.telegram_id
                )

    except Exception as e:
        logger.error('Ошибка сброса всех устройств', error=e)
        await callback.message.edit_text(texts.ERROR, reply_markup=get_back_keyboard(db_user.language))

    await callback.answer()


async def _deliver_device_limit(db: AsyncSession, subscription: Subscription, db_user: User) -> None:
    """Довезти сохранённый лимит до панели (сбой забирает очередь) и сверить автопродление с новой ценой."""
    from app.services.recurrent_amount import sync_recurrent_bindings_after_price_change
    from app.services.remnawave_retry_queue import deliver_paid_change

    subscription_service = SubscriptionService()
    synced = await deliver_paid_change(subscription_service, db, subscription, db_user, create=False)
    # Явно включаем пользователя на панели (PATCH может не снять LIMITED-статус)
    panel_user_id = _get_panel_user_id(subscription, db_user)
    if synced is not None and panel_user_id and subscription.status == 'active':
        await subscription_service.enable_remnawave_user(panel_user_id)
    await sync_recurrent_bindings_after_price_change(db, subscription.id)


# Покупки «добавить устройства», которые ещё выполняются. Кнопка прибавляет к текущему числу,
# и второе нажатие того же сообщения, дождавшись блокировки, купило бы устройства ещё раз.
_running_device_purchases: set[tuple[int, int]] = set()


async def confirm_add_devices(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None):
    purchase = (db_user.id, callback.message.message_id)
    if purchase in _running_device_purchases:
        await callback.answer()
        return
    _running_device_purchases.add(purchase)
    try:
        await _add_devices(callback, db_user, db, state)
    finally:
        _running_device_purchases.discard(purchase)


async def _add_devices(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None):
    devices_count = int(callback.data.split('_')[2])
    texts = get_texts(db_user.language)
    # Блокировки User → Subscription до расчёта цены и до общего commit покупки.
    db_user = await lock_user_for_pricing(db, db_user.id)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    if subscription is None:
        return
    await db.refresh(subscription, with_for_update=True)

    if subscription.device_limit == 0:
        await callback.answer(
            texts.t('DEVICES_SELECTION_DISABLED'),
            show_alert=True,
        )
        return

    # Проверяем тариф подписки
    tariff = None
    if subscription.tariff_id:
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, subscription.tariff_id)

    # Для тарифов - проверяем разрешено ли добавление устройств
    tariff_device_price = getattr(tariff, 'device_price_kopeks', None) if tariff else None
    if tariff:
        if tariff_device_price is None or tariff_device_price <= 0:
            await callback.answer(
                texts.t('TARIFF_DEVICES_DISABLED'),
                show_alert=True,
            )
            return
        price_per_device = tariff_device_price
    else:
        if not settings.is_devices_selection_enabled():
            await callback.answer(
                texts.t('DEVICES_SELECTION_DISABLED'),
                show_alert=True,
            )
            return
        price_per_device = settings.PRICE_PER_DEVICE

    resume_callback = None

    new_total_devices = subscription.device_limit + devices_count

    # Используем max_device_limit из тарифа если есть, иначе глобальную настройку
    tariff_max_devices = getattr(tariff, 'max_device_limit', None) if tariff else None
    effective_max = tariff_max_devices or (settings.MAX_DEVICES_LIMIT if settings.MAX_DEVICES_LIMIT > 0 else None)
    if effective_max and new_total_devices > effective_max:
        await callback.answer(
            texts.t('DEVICES_LIMIT_EXCEEDED_DETAIL').format(
                limit=effective_max, current=subscription.device_limit, adding=devices_count
            ),
            show_alert=True,
        )
        return

    # Устройства в пределах тарифного лимита — бесплатные
    current_devices = subscription.device_limit or 1
    if tariff:
        tariff_included = tariff.device_limit or 0
        if current_devices < tariff_included:
            free_devices = tariff_included - current_devices
            chargeable_devices = max(0, devices_count - free_devices)
        else:
            chargeable_devices = devices_count
    elif current_devices < settings.DEFAULT_DEVICE_LIMIT:
        free_devices = settings.DEFAULT_DEVICE_LIMIT - current_devices
        chargeable_devices = max(0, devices_count - free_devices)
    else:
        chargeable_devices = devices_count

    devices_price_per_month = chargeable_devices * price_per_device

    # Проверяем является ли тариф суточным
    is_daily_tariff = tariff and getattr(tariff, 'is_daily', False)

    if is_daily_tariff:
        # Для суточных тарифов считаем по дням (как в кабинете)
        now = datetime.now(UTC)
        days_left = max(1, math.ceil((subscription.end_date - now).total_seconds() / 86400))
        period_hint_days = days_left

        devices_discount_percent = PricingEngine.get_addon_discount_percent(
            db_user,
            'devices',
            period_hint_days,
        )
        discounted_per_month, discount_per_month = apply_percentage_discount(
            devices_price_per_month,
            devices_discount_percent,
        )
        # Прорейт по остатку подписки (как трафик/серверы), без потолка.
        price, charged_days = calculate_prorated_price(discounted_per_month, subscription.end_date)
        total_discount = int(discount_per_month * charged_days / 30)
        period_label = (
            texts.t('SUBSCRIPTION_UI_DAYS_SHORT').format(days=charged_days)
            if charged_days > 1
            else texts.t('SUBSCRIPTION_UI_ONE_DAY')
        )
    else:
        # Для обычных тарифов - по дням (как в кабинете)
        now = datetime.now(UTC)
        days_left = max(1, math.ceil((subscription.end_date - now).total_seconds() / 86400))
        period_hint_days = days_left

        devices_discount_percent = PricingEngine.get_addon_discount_percent(
            db_user,
            'devices',
            period_hint_days,
        )
        discounted_per_month, discount_per_month = apply_percentage_discount(
            devices_price_per_month,
            devices_discount_percent,
        )
        # Прорейт по остатку подписки (как трафик/серверы), без потолка.
        price, charged_days = calculate_prorated_price(discounted_per_month, subscription.end_date)
        total_discount = int(discount_per_month * charged_days / 30)
        period_label = (
            texts.t('SUBSCRIPTION_UI_DAYS_SHORT').format(days=charged_days)
            if charged_days > 1
            else texts.t('SUBSCRIPTION_UI_ONE_DAY')
        )

    logger.info(
        'Добавление устройств',
        devices_count=devices_count,
        discounted_per_month=discounted_per_month / 100,
        period_label=period_label,
        price=price / 100,
        total_discount=total_discount / 100,
    )

    if price > 0 and db_user.balance_kopeks < price:
        missing_kopeks = price - db_user.balance_kopeks
        required_text = texts.t('SUBSCRIPTION_UI_PRICE_FOR_PERIOD').format(
            price=texts.format_price(price), period=period_label
        )
        message_text = texts.t('ADDON_INSUFFICIENT_FUNDS_MESSAGE').format(
            required=required_text,
            balance=texts.format_price(db_user.balance_kopeks),
            missing=texts.format_price(missing_kopeks),
        )

        # Сохраняем корзину для автопокупки после пополнения баланса
        await user_cart_service.save_user_cart(
            user_id=db_user.id,
            cart_data={
                'cart_mode': 'add_devices',
                'subscription_id': subscription.id,
                # Намерение пополнить ради этой корзины: без него тихая автопокупка после
                # пополнения пропускает корзину, а кнопка «вернуться» её не знает.
                'return_to_cart': True,
                'devices_to_add': devices_count,
                'price_kopeks': price,
            },
        )
        logger.info(
            'Сохранена корзина add_devices для пользователя : + устройств, цена коп.',
            telegram_id=db_user.telegram_id,
            devices_count=devices_count,
            price=price,
        )

        await callback.message.edit_text(
            message_text,
            reply_markup=get_insufficient_balance_keyboard(
                db_user.language,
                resume_callback=resume_callback,
                amount_kopeks=missing_kopeks,
                has_saved_cart=True,
            ),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    saved = False
    try:
        description = f'Добавление {devices_count} устройств на {period_label}'
        success = await subtract_user_balance(db, db_user, price, description, commit=False)

        if not success:
            await callback.answer(
                texts.t('SUBSCRIPTION_UI_DEBIT_WARNING_EMOJI'),
                show_alert=True,
            )
            return

        from app.database.crud.subscription import reactivate_subscription
        from app.database.crud.transaction import emit_transaction_side_effects
        from app.services.cispay_recurrent_guard import stage_cispay_cancellation

        transaction = await create_transaction(
            db=db,
            user_id=db_user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=price,
            description=description,
            commit=False,
        )
        await stage_cispay_cancellation(db, subscription.id, reason='price_changed')
        subscription.device_limit = current_devices + devices_count
        subscription.updated_at = datetime.now(UTC)
        await db.commit()
        saved = True

        await emit_transaction_side_effects(
            db,
            transaction,
            amount_kopeks=price,
            user_id=db_user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            description=description,
        )

        # Реактивируем подписку если она была DISABLED/EXPIRED (например, после LIMITED/EXPIRED в RemnaWave)
        await reactivate_subscription(db, subscription)

        await _deliver_device_limit(db, subscription, db_user)

        await db.refresh(db_user)
        await db.refresh(subscription)

        # Отправляем уведомление админам о докупке устройств
        try:
            from app.services.admin_notification_service import AdminNotificationService

            notification_service = AdminNotificationService(callback.bot)
            old_device_limit = subscription.device_limit - devices_count
            await notification_service.send_subscription_update_notification(
                db, db_user, subscription, 'devices', old_device_limit, subscription.device_limit, price
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления о докупке устройств', error=e)

        success_text = texts.t('SUBSCRIPTION_UI_DEVICES_ADDED_DETAILS').format(
            added=devices_count, limit=subscription.device_limit
        )
        success_text += texts.t('SUBSCRIPTION_UI_CHARGED_FOR_PERIOD').format(
            amount=texts.format_price(price), period=period_label
        )
        if total_discount > 0:
            success_text += texts.t('SUBSCRIPTION_UI_DISCOUNT_SUFFIX').format(
                percent=devices_discount_percent, amount=texts.format_price(total_discount)
            )

        await callback.message.edit_text(success_text, reply_markup=get_back_keyboard(db_user.language))

        logger.info(
            '✅ Пользователь добавил устройств за ₽',
            telegram_id=db_user.telegram_id,
            devices_count=devices_count,
            price=price / 100,
        )

    except Exception as e:
        await db.rollback()
        logger.error('Ошибка добавления устройств', error=e)
        if saved:
            await answer_saved(callback, texts)
        else:
            await callback.message.edit_text(texts.ERROR, reply_markup=get_back_keyboard(texts.language))

    await callback.answer()


async def handle_reset_devices(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    await handle_device_management(callback, db_user, db, state)


async def confirm_reset_devices(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    await handle_device_management(callback, db_user, db, state)


async def handle_device_guide(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None):
    device_type = callback.data.split('_')[2]
    texts = get_texts(db_user.language)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    if subscription is None:
        return
    subscription_link = get_display_subscription_link(subscription)

    if not subscription_link:
        await callback.answer(
            texts.t('SUBSCRIPTION_LINK_UNAVAILABLE'),
            show_alert=True,
        )
        return

    apps = await get_apps_for_platform_async(device_type, db_user.language)

    hide_subscription_link = settings.should_hide_subscription_link()

    if not apps:
        await callback.answer(
            texts.t('SUBSCRIPTION_DEVICE_APPS_NOT_FOUND'),
            show_alert=True,
        )
        return

    featured_app = next((app for app in apps if app.get('isFeatured', False)), apps[0])
    featured_app_id = featured_app.get('id')
    other_apps = [app for app in apps if isinstance(app, dict) and app.get('id') and app.get('id') != featured_app_id]

    other_app_names = ', '.join(
        html_mod.escape(str(app.get('name')).strip())
        for app in other_apps
        if isinstance(app.get('name'), str) and app.get('name').strip()
    )

    if hide_subscription_link:
        link_section = (
            texts.t('SUBSCRIPTION_DEVICE_LINK_TITLE') + '\n' + texts.t('SUBSCRIPTION_LINK_HIDDEN_NOTICE') + '\n\n'
        )
    else:
        link_section = (
            texts.t('SUBSCRIPTION_DEVICE_LINK_TITLE') + f'\n<code>{html_mod.escape(subscription_link)}</code>\n\n'
        )

    guide_text = (
        texts.t('SUBSCRIPTION_DEVICE_GUIDE_TITLE').format(
            device_name=html_mod.escape(get_device_name(device_type, db_user.language))
        )
        + '\n\n'
        + link_section
        + texts.t('SUBSCRIPTION_DEVICE_FEATURED_APP').format(app_name=html_mod.escape(featured_app.get('name', '')))
    )

    if other_app_names:
        guide_text += '\n\n' + texts.t('SUBSCRIPTION_DEVICE_OTHER_APPS').format(app_list=other_app_names)
        guide_text += '\n' + texts.t('SUBSCRIPTION_DEVICE_OTHER_APPS_HINT')

    blocks_text = render_guide_blocks(featured_app.get('blocks', []), db_user.language)
    if blocks_text:
        guide_text += '\n\n' + blocks_text

    guide_text += '\n\n' + texts.t('SUBSCRIPTION_DEVICE_HOW_TO_TITLE')
    guide_text += '\n' + '\n'.join(
        [
            texts.t('SUBSCRIPTION_DEVICE_HOW_TO_STEP1'),
            texts.t('SUBSCRIPTION_DEVICE_HOW_TO_STEP2'),
            texts.t('SUBSCRIPTION_DEVICE_HOW_TO_STEP3'),
            texts.t('SUBSCRIPTION_DEVICE_HOW_TO_STEP4'),
        ]
    )

    await callback.message.edit_text(
        guide_text,
        reply_markup=add_subscription_mirror_selector(
            get_connection_guide_keyboard(
                subscription_link,
                featured_app,
                device_type,
                db_user.language,
                has_other_apps=bool(other_apps),
                sub_id=sub_id,
            ),
            subscription,
            db_user.language,
        ),
        parse_mode='HTML',
    )
    await callback.answer()


async def handle_app_selection(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    device_type = callback.data.split('_')[2]
    texts = get_texts(db_user.language)

    apps = await get_apps_for_platform_async(device_type, db_user.language)

    if not apps:
        await callback.answer(
            texts.t('SUBSCRIPTION_DEVICE_APPS_NOT_FOUND'),
            show_alert=True,
        )
        return

    app_text = (
        texts.t('SUBSCRIPTION_APPS_TITLE').format(
            device_name=html_mod.escape(get_device_name(device_type, db_user.language))
        )
        + '\n\n'
        + texts.t('SUBSCRIPTION_APPS_PROMPT')
    )

    await callback.message.edit_text(
        app_text, reply_markup=get_app_selection_keyboard(device_type, apps, db_user.language), parse_mode='HTML'
    )
    await callback.answer()


async def handle_specific_app_guide(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    parts = callback.data.split('_', 2)
    if len(parts) < 3:
        await callback.answer('Invalid callback data', show_alert=True)
        return
    _, device_type, app_id = parts
    texts = get_texts(db_user.language)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    if subscription is None:
        return

    subscription_link = get_display_subscription_link(subscription)

    if not subscription_link:
        await callback.answer(
            texts.t('SUBSCRIPTION_LINK_UNAVAILABLE'),
            show_alert=True,
        )
        return

    apps = await get_apps_for_platform_async(device_type, db_user.language)
    app = next((a for a in apps if a.get('id') == app_id), None) if apps else None

    if not app:
        await callback.answer(
            texts.t('SUBSCRIPTION_APP_NOT_FOUND'),
            show_alert=True,
        )
        return

    hide_subscription_link = settings.should_hide_subscription_link()

    if hide_subscription_link:
        link_section = (
            texts.t('SUBSCRIPTION_DEVICE_LINK_TITLE') + '\n' + texts.t('SUBSCRIPTION_LINK_HIDDEN_NOTICE') + '\n\n'
        )
    else:
        link_section = (
            texts.t('SUBSCRIPTION_DEVICE_LINK_TITLE') + f'\n<code>{html_mod.escape(subscription_link)}</code>\n\n'
        )

    guide_text = (
        texts.t('SUBSCRIPTION_SPECIFIC_APP_TITLE').format(
            app_name=html_mod.escape(app.get('name', '')),
            device_name=html_mod.escape(get_device_name(device_type, db_user.language)),
        )
        + '\n\n'
        + link_section
    )

    blocks_text = render_guide_blocks(app.get('blocks', []), db_user.language)
    if blocks_text:
        guide_text += blocks_text + '\n\n'

    await callback.message.edit_text(
        guide_text,
        reply_markup=add_subscription_mirror_selector(
            get_specific_app_keyboard(
                subscription_link,
                app,
                device_type,
                db_user.language,
                sub_id=sub_id,
            ),
            subscription,
            db_user.language,
        ),
        parse_mode='HTML',
    )
    await callback.answer()


async def show_device_connection_help(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    if subscription is None:
        return
    subscription_link = get_display_subscription_link(subscription)

    if not subscription_link:
        await callback.answer(
            get_texts(getattr(db_user, 'language', None)).t('SUBSCRIPTION_UI_LINK_UNAVAILABLE'),
            show_alert=True,
        )
        return

    if settings.should_hide_subscription_link():
        texts = get_texts(db_user.language)
        help_text = texts.t('SUBSCRIPTION_LINK_HIDDEN_NOTICE')
    else:
        help_text = (
            get_texts(getattr(db_user, 'language', None))
            .t('SUBSCRIPTION_UI_DEVICE_RECONNECT_HELP')
            .format(link=html_mod.escape(subscription_link))
        )

    await callback.message.edit_text(
        help_text,
        reply_markup=add_subscription_mirror_selector(
            get_device_management_help_keyboard(db_user.language), subscription, db_user.language
        ),
        parse_mode='HTML',
    )
    await callback.answer()
