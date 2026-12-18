import asyncio
import html
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from aiogram import Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import InaccessibleMessage, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.subscription import (
    apply_trial_conversion_defaults,
    create_paid_subscription,
    create_pending_trial_subscription,
    create_trial_subscription,
    should_carry_trial_remaining_days,
)
from app.database.crud.transaction import create_transaction
from app.database.crud.user import subtract_user_balance
from app.database.models import PaymentMethod, Subscription, SubscriptionStatus, TransactionType, User
from app.keyboards.inline import (
    add_subscription_mirror_selector,
    get_back_keyboard,
    get_countries_keyboard,
    get_devices_keyboard,
    get_extend_subscription_keyboard_with_prices,
    get_happ_download_button_row,
    get_insufficient_balance_keyboard,
    get_insufficient_balance_keyboard_with_cart,
    get_payment_methods_keyboard_with_cart,
    get_subscription_confirm_keyboard,
    get_subscription_confirm_keyboard_with_cart,
    get_subscription_keyboard,
    get_subscription_period_keyboard,
    get_traffic_packages_keyboard,
    get_trial_keyboard,
    get_updated_subscription_settings_keyboard,
)
from app.localization.texts import Texts, get_texts
from app.services.admin_notification_service import AdminNotificationService
from app.services.pricing_engine import pricing_engine
from app.services.remnawave_service import RemnaWaveConfigurationError
from app.services.subscription_auto_purchase_service import ADDON_CART_MODES
from app.services.subscription_checkout_service import (
    clear_subscription_checkout_draft,
    get_subscription_checkout_draft,
    save_subscription_checkout_draft,
    should_offer_checkout_resume,
)
from app.services.subscription_service import SubscriptionService
from app.services.trial_activation_service import (
    TrialPaymentChargeFailed,
    TrialPaymentInsufficientFunds,
    charge_trial_activation_if_required,
    revert_trial_activation,
    rollback_trial_subscription_activation,
)
from app.services.user_cart_service import user_cart_service
from app.utils.decorators import error_handler
from app.utils.legacy_subscription import is_legacy_subscription as _legacy_subscription


logger = structlog.get_logger(__name__)


async def _resolve_subscription(callback, db_user, db, state=None):
    """Resolve subscription — delegates to shared resolve_subscription_from_context."""
    from .common import resolve_subscription_from_context

    return await resolve_subscription_from_context(callback, db_user, db, state)


def _serialize_markup(markup: InlineKeyboardMarkup | None) -> Any | None:
    if markup is None:
        return None

    model_dump = getattr(markup, 'model_dump', None)
    if callable(model_dump):
        try:
            return model_dump(exclude_none=True)
        except TypeError:
            return model_dump()

    to_python = getattr(markup, 'to_python', None)
    if callable(to_python):
        return to_python()

    return markup


def _message_needs_update(
    message: types.Message,
    new_text: str,
    new_markup: InlineKeyboardMarkup | None,
) -> bool:
    current_text = getattr(message, 'text', None)

    if current_text != new_text:
        return True

    current_markup = getattr(message, 'reply_markup', None)

    return _serialize_markup(current_markup) != _serialize_markup(new_markup)


from app.handlers.simple_subscription import (
    _calculate_simple_subscription_price,
    _get_simple_subscription_payment_keyboard,
)
from app.states import SubscriptionStates
from app.utils.price_display import PriceInfo, format_price_text
from app.utils.pricing_utils import (
    calculate_months_from_days,
    format_period_description,
)
from app.utils.subscription_time import format_expiry_warning, format_time_left
from app.utils.subscription_utils import (
    get_display_subscription_link,
    resolve_simple_subscription_device_limit,
)
from app.utils.timezone import format_local_datetime

from .autopay import (
    handle_autopay_menu,
    handle_cashera_recurring_cancel,
    handle_cashera_recurring_enable,
    handle_sbp_recurring_cancel,
    handle_sbp_recurring_enable,
    handle_sbp_recurring_menu,
    handle_subscription_cancel,
    handle_subscription_config_back,
    set_autopay_days,
    set_autopay_period,
    show_autopay_days,
    show_autopay_period,
    toggle_autopay,
)
from .common import _get_promo_offer_discount_percent, update_traffic_prices
from .countries import (
    _build_countries_selection_text,
    _get_available_countries,
    _get_preselected_free_countries,
    _should_show_countries_management,
    apply_countries_changes,
    countries_continue,
    handle_add_countries,
    handle_manage_country,
    select_country,
)
from .devices import (
    confirm_add_devices,
    confirm_change_devices,
    confirm_reset_devices,
    execute_change_devices,
    get_current_devices_count,
    get_servers_display_names,
    handle_all_devices_reset_from_management,
    handle_app_selection,
    handle_change_devices,
    handle_device_guide,
    handle_device_management,
    handle_devices_page,
    handle_reset_devices,
    handle_single_device_reset,
    handle_specific_app_guide,
    show_device_connection_help,
)
from .happ import (
    handle_happ_download_back,
    handle_happ_download_close,
    handle_happ_download_platform_choice,
    handle_happ_download_request,
)
from .links import handle_connect_subscription, handle_open_subscription_link, handle_subscription_mirrors
from .pricing import _build_subscription_period_prompt, _prepare_subscription_summary
from .promo import (
    _build_promo_group_discount_text,
    _get_promo_offer_hint,
    claim_discount_offer,
    handle_promo_offer_close,
)
from .summary import present_subscription_summary
from .traffic import (
    confirm_reset_traffic,
    confirm_switch_traffic,
    execute_switch_traffic,
    handle_no_traffic_packages,
    handle_reset_traffic,
    handle_switch_traffic,
    select_traffic,
)


async def show_subscription_info(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    # Multi-tariff: redirect to "My subscriptions" list
    if settings.is_multi_tariff_enabled():
        from app.handlers.subscription.my_subscriptions import show_my_subscriptions

        await show_my_subscriptions(callback, db_user, db)
        return

    # Проверяем, доступно ли сообщение для редактирования
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return

    await db.refresh(db_user)

    texts = get_texts(db_user.language)
    gift_enabled = True
    # Multi-tariff: this branch is only reached in single-tariff mode (multi-tariff
    # is redirected to show_my_subscriptions above). db_user.subscription returns
    # the first active or most recent subscription, which is correct here.
    subscription = db_user.subscription

    if not subscription:
        await callback.message.edit_text(
            texts.SUBSCRIPTION_NONE,
            reply_markup=get_subscription_keyboard(db_user.language, has_subscription=False, gift_enabled=gift_enabled),
        )
        await callback.answer()
        return

    from app.database.crud.subscription import check_and_update_subscription_status

    subscription = await check_and_update_subscription_status(db, subscription)

    subscription_service = SubscriptionService()
    await subscription_service.sync_subscription_usage(db, subscription)

    # Проверяем и синхронизируем подписку с RemnaWave если необходимо
    sync_success, sync_error = await subscription_service.ensure_subscription_synced(db, subscription)
    if not sync_success:
        logger.warning(
            'Не удалось синхронизировать подписку с RemnaWave', subscription_id=subscription.id, sync_error=sync_error
        )

    await db.refresh(subscription)
    await db.refresh(db_user)

    current_time = datetime.now(UTC)

    if subscription.status == 'limited':
        actual_status = 'limited'
        status_display = texts.t('SUBSCRIPTION_STATUS_LIMITED', 'Трафик исчерпан')
        status_emoji = '⚠️'
    elif subscription.status == 'disabled':
        actual_status = 'disabled'
        status_display = texts.t('SUBSCRIPTION_STATUS_DISABLED', 'Приостановлена')
        status_emoji = '⏸️'
    elif subscription.status == 'expired' or subscription.end_date <= current_time:
        actual_status = 'expired'
        status_display = texts.t('SUBSCRIPTION_STATUS_EXPIRED', 'Истекла')
        status_emoji = '🔴'
    elif subscription.status == 'active' and subscription.end_date > current_time:
        if subscription.is_trial:
            actual_status = 'trial_active'
            status_display = texts.t('SUBSCRIPTION_STATUS_TRIAL', 'Тестовая')
            status_emoji = '🎯'
        else:
            actual_status = 'paid_active'
            status_display = texts.t('SUBSCRIPTION_STATUS_ACTIVE', 'Активна')
            status_emoji = '💎'
    else:
        actual_status = 'unknown'
        status_display = texts.t('SUBSCRIPTION_STATUS_UNKNOWN', 'Неизвестно')
        status_emoji = '❓'

    time_left_text = format_time_left(texts, subscription.end_date, current_time)
    warning_text = format_expiry_warning(texts, subscription.end_date, current_time)

    subscription_type = (
        texts.t('SUBSCRIPTION_TYPE_TRIAL', 'Триал')
        if subscription.is_trial
        else texts.t('SUBSCRIPTION_TYPE_PAID', 'Платная')
    )

    used_traffic = f'{subscription.traffic_used_gb:.1f}'
    if subscription.traffic_limit_gb == 0:
        traffic_used_display = texts.t(
            'SUBSCRIPTION_TRAFFIC_UNLIMITED',
            '∞ (безлимит) | Использовано: {used} ГБ',
        ).format(used=used_traffic)
    else:
        traffic_used_display = texts.t(
            'SUBSCRIPTION_TRAFFIC_LIMITED',
            '{used} / {limit} ГБ',
        ).format(used=used_traffic, limit=subscription.traffic_limit_gb)

    devices_used_str = '—'
    devices_list = []
    devices_count = 0

    show_devices = settings.is_devices_selection_enabled()
    devices_used_str = ''
    devices_list: list[dict[str, Any]] = []

    if show_devices:
        try:
            _device_panel_id = (
                getattr(subscription, 'remnawave_id', None)
                if settings.is_multi_tariff_enabled() and subscription
                else None
            ) or db_user.remnawave_id
            if _device_panel_id:
                from app.services.remnawave_service import RemnaWaveService

                service = RemnaWaveService()

                async with service.get_api_client() as api:
                    devices_info = await api.get_user_devices(_device_panel_id)

                    if isinstance(devices_info, dict):
                        devices_count = devices_info.get('total', 0)
                        devices_list = devices_info.get('devices', [])
                        devices_used_str = str(devices_count)
                        logger.info(
                            'Найдено устройств для пользователя',
                            devices_count=devices_count,
                            telegram_id=db_user.telegram_id,
                        )
                    else:
                        logger.warning(
                            'Не удалось получить информацию об устройствах для', telegram_id=db_user.telegram_id
                        )

        except Exception as e:
            logger.error('Ошибка получения устройств для отображения', error=e)
            devices_used = await get_current_devices_count(db_user)
            devices_used_str = str(devices_used)

    servers_names = await get_servers_display_names(subscription.connected_squads, db_user.language)
    servers_display = servers_names or texts.t('SUBSCRIPTION_NO_SERVERS', 'Нет серверов')

    # Получаем информацию о тарифе для режима тарифов
    tariff_info_block = ''
    tariff = None
    if settings.is_tariffs_mode() and subscription.tariff_id:
        try:
            from app.database.crud.tariff import get_tariff_by_id

            tariff = await get_tariff_by_id(db, subscription.tariff_id)
            if tariff:
                # Прикрепляем тариф к подписке для использования в клавиатуре
                subscription.tariff = tariff

                # Формируем блок информации о тарифе
                is_daily = getattr(tariff, 'is_daily', False)
                tariff_type_str = (
                    texts.t('SUBSCRIPTION_UI_DAILY_TYPE', '🔄 Суточный')
                    if is_daily
                    else texts.t('SUBSCRIPTION_UI_PERIOD_TYPE', '📅 Периодный')
                )

                tariff_info_lines = [
                    f'<b>📦 {html.escape(tariff.name)}</b>',
                    texts.t('SUBSCRIPTION_UI_TYPE_VALUE', 'Тип: {type}').format(type=tariff_type_str),
                    texts.t('SUBSCRIPTION_UI_TRAFFIC_GB_PLAIN', 'Трафик: {traffic} ГБ').format(
                        traffic=tariff.traffic_limit_gb
                    )
                    if tariff.traffic_limit_gb > 0
                    else texts.t('SUBSCRIPTION_UI_UNLIMITED_TRAFFIC_PLAIN', 'Трафик: ∞ Безлимит'),
                    texts.t('SUBSCRIPTION_UI_DEVICES_PLAIN', 'Устройства: {devices}').format(
                        devices=Texts.format_device_limit(subscription.device_limit)
                    ),
                ]

                if is_daily:
                    from app.services.pricing_engine import PricingEngine

                    daily_kopeks = PricingEngine.daily_subscription_price(subscription, tariff, db_user)
                    daily_price = daily_kopeks / 100
                    tariff_info_lines.append(
                        texts.t('SUBSCRIPTION_UI_DAILY_PRICE', 'Цена: {price:.2f} ₽/день').format(price=daily_price)
                    )

                    # Прогресс-бар до следующего списания
                    last_charge = getattr(subscription, 'last_daily_charge_at', None)
                    is_paused = getattr(subscription, 'is_daily_paused', False)

                    if is_paused:
                        tariff_info_lines.append('')
                        tariff_info_lines.append(
                            texts.t('SUBSCRIPTION_UI_PAUSED_TITLE', '⏸️ <b>Подписка приостановлена</b>')
                        )
                        # Показываем оставшееся время даже при паузе
                        if last_charge:
                            next_charge = last_charge + timedelta(hours=24)
                            now = datetime.now(UTC)
                            if next_charge > now:
                                time_until = next_charge - now
                                hours_left = time_until.seconds // 3600
                                minutes_left = (time_until.seconds % 3600) // 60
                                tariff_info_lines.append(
                                    texts.t(
                                        'SUBSCRIPTION_UI_HOURS_MINUTES_LEFT', '⏳ Осталось: {hours}ч {minutes}мин'
                                    ).format(hours=hours_left, minutes=minutes_left)
                                )
                                tariff_info_lines.append(
                                    texts.t('SUBSCRIPTION_UI_CHARGING_PAUSED', '💤 Списание приостановлено')
                                )
                    elif last_charge:
                        next_charge = last_charge + timedelta(hours=24)
                        now = datetime.now(UTC)

                        if next_charge > now:
                            time_until = next_charge - now
                            hours_left = time_until.seconds // 3600
                            minutes_left = (time_until.seconds % 3600) // 60

                            # Процент оставшегося времени (24 часа = 100%)
                            total_seconds = 24 * 3600
                            remaining_seconds = time_until.total_seconds()
                            percent = min(100, max(0, (remaining_seconds / total_seconds) * 100))

                            # Генерируем прогресс-бар
                            bar_length = 10
                            filled = int(bar_length * percent / 100)
                            empty = bar_length - filled
                            progress_bar = '▓' * filled + '░' * empty

                            tariff_info_lines.append('')
                            tariff_info_lines.append(
                                texts.t(
                                    'SUBSCRIPTION_UI_HOURS_MINUTES_CHARGE', '⏳ До списания: {hours}ч {minutes}мин'
                                ).format(hours=hours_left, minutes=minutes_left)
                            )
                            tariff_info_lines.append(f'[{progress_bar}] {percent:.0f}%')
                    else:
                        tariff_info_lines.append('')
                        tariff_info_lines.append(
                            texts.t('SUBSCRIPTION_UI_FIRST_CHARGE_SOON', '⏳ Первое списание скоро')
                        )

                tariff_info_block = '\n<blockquote expandable>' + '\n'.join(tariff_info_lines) + '</blockquote>'

        except Exception as e:
            logger.warning('Ошибка получения тарифа', error=e, exc_info=True)

    # Определяем, суточный ли тариф для выбора шаблона
    is_daily_tariff = tariff and getattr(tariff, 'is_daily', False)

    if is_daily_tariff:
        # Для суточных тарифов другой шаблон без "Действует до" и "Осталось"
        message_template = texts.t(
            'SUBSCRIPTION_DAILY_OVERVIEW_TEMPLATE',
            """👤 {full_name}
💰 Баланс: {balance}
📱 Подписка: {status_emoji} {status_display}{warning}{tariff_info_block}

📱 Информация о подписке
🎭 Тип: {subscription_type}
📈 Трафик: {traffic}
🌍 Серверы: {servers}
📱 Устройства: {devices_used} / {device_limit}""",
        )
    else:
        message_template = texts.t(
            'SUBSCRIPTION_OVERVIEW_TEMPLATE',
            """👤 {full_name}
💰 Баланс: {balance}
📱 Подписка: {status_emoji} {status_display}{warning}{tariff_info_block}

📱 Информация о подписке
🎭 Тип: {subscription_type}
📅 Действует до: {end_date}
⏰ Осталось: {time_left}
📈 Трафик: {traffic}
🌍 Серверы: {servers}
📱 Устройства: {devices_used} / {device_limit}""",
        )

    if not show_devices:
        message_template = message_template.replace(
            '\n📱 Устройства: {devices_used} / {device_limit}',
            '',
        )

    device_limit_display = Texts.format_device_limit(subscription.device_limit)

    message = message_template.format(
        full_name=html.escape(db_user.full_name or ''),
        balance=settings.format_price(db_user.balance_kopeks),
        status_emoji=status_emoji,
        status_display=status_display,
        warning=warning_text,
        tariff_info_block=tariff_info_block,
        subscription_type=subscription_type,
        end_date=format_local_datetime(subscription.end_date, '%d.%m.%Y %H:%M'),
        time_left=time_left_text,
        traffic=traffic_used_display,
        servers=servers_display,
        devices_used=devices_used_str,
        device_limit=device_limit_display,
    )

    if show_devices and devices_list:
        message += '\n\n' + texts.t(
            'SUBSCRIPTION_CONNECTED_DEVICES_TITLE',
            '<blockquote>📱 <b>Подключенные устройства:</b>\n',
        )
        for device in devices_list[:5]:
            platform = device.get('platform', 'Unknown')
            device_model = device.get('deviceModel', 'Unknown')
            device_info = f'{platform} - {device_model}'

            if len(device_info) > 35:
                device_info = device_info[:32] + '...'
            message += f'• {device_info}\n'
        message += texts.t('SUBSCRIPTION_CONNECTED_DEVICES_FOOTER', '</blockquote>')

    # Отображаем докупленный трафик
    if subscription.traffic_limit_gb > 0:  # Только для лимитированных тарифов
        from sqlalchemy import select as sql_select

        from app.database.models import TrafficPurchase

        now = datetime.now(UTC)
        purchases_query = (
            sql_select(TrafficPurchase)
            .where(TrafficPurchase.subscription_id == subscription.id)
            .where(TrafficPurchase.expires_at > now)
            .order_by(TrafficPurchase.expires_at.asc())
        )
        purchases_result = await db.execute(purchases_query)
        purchases = purchases_result.scalars().all()

        if purchases:
            message += '\n\n' + texts.t(
                'SUBSCRIPTION_PURCHASED_TRAFFIC_TITLE',
                '<blockquote>📦 <b>Докупленный трафик:</b>\n',
            )

            for purchase in purchases:
                time_remaining = purchase.expires_at - now
                days_remaining = max(0, int(time_remaining.total_seconds() / 86400))

                # Генерируем прогресс-бар
                total_duration_seconds = (purchase.expires_at - purchase.created_at).total_seconds()
                elapsed_seconds = (now - purchase.created_at).total_seconds()
                progress_percent = min(
                    100.0,
                    max(0.0, (elapsed_seconds / total_duration_seconds * 100) if total_duration_seconds > 0 else 0),
                )

                bar_length = 10
                filled = int((progress_percent / 100) * bar_length)
                bar = '▰' * filled + '▱' * (bar_length - filled)

                # Форматируем дату истечения
                expire_date = format_local_datetime(purchase.expires_at, '%d.%m.%Y')

                # Формируем текст о времени
                if days_remaining == 0:
                    time_text = texts.t('SUBSCRIPTION_UI_EXPIRES_TODAY', 'истекает сегодня')
                elif days_remaining == 1:
                    time_text = texts.t('SUBSCRIPTION_UI_ONE_DAY_LEFT', 'остался 1 день')
                elif days_remaining < 5:
                    time_text = texts.t('SUBSCRIPTION_UI_DAYS_LEFT_FEW', 'осталось {days} дня').format(
                        days=days_remaining
                    )
                else:
                    time_text = texts.t('SUBSCRIPTION_UI_DAYS_LEFT_MANY', 'осталось {days} дней').format(
                        days=days_remaining
                    )

                message += texts.t('SUBSCRIPTION_UI_PACKAGE_LINE', '• {traffic} ГБ — {date}\n').format(
                    traffic=purchase.traffic_gb, date=time_text
                )
                message += texts.t('SUBSCRIPTION_UI_PACKAGE_PROGRESS', '  {bar} {percent:.0f}% | до {date}\n').format(
                    bar=bar, percent=progress_percent, date=expire_date
                )

            message += texts.t('SUBSCRIPTION_PURCHASED_TRAFFIC_FOOTER', '</blockquote>')

    subscription_link = get_display_subscription_link(subscription)
    hide_subscription_link = settings.should_hide_subscription_link()

    if subscription_link and actual_status in ['trial_active', 'paid_active'] and not hide_subscription_link:
        subscription_link_display = subscription_link

        if settings.is_happ_cryptolink_mode():
            subscription_link_display = f'<blockquote expandable><code>{subscription_link}</code></blockquote>'
        else:
            subscription_link_display = f'<code>{subscription_link}</code>'

        message += '\n\n' + texts.t(
            'SUBSCRIPTION_CONNECT_LINK_SECTION',
            '🔗 <b>Ссылка для подключения:</b>\n{subscription_url}',
        ).format(subscription_url=subscription_link_display)
        message += '\n\n' + texts.t(
            'SUBSCRIPTION_CONNECT_LINK_PROMPT',
            '📱 Скопируйте ссылку и добавьте в ваше VPN приложение',
        )

    from app.services.cispay_recurrent_guard import has_live_cispay

    cispay_recurring = await has_live_cispay(db, subscription.id)
    from .payhot_recurrent import payhot_menu_rows

    payhot_rows = await payhot_menu_rows(db, db_user, subscription, texts)
    keyboard = get_subscription_keyboard(
        db_user.language,
        has_subscription=True,
        is_trial=subscription.is_trial,
        cispay_recurring=cispay_recurring,
        subscription=subscription,
        gift_enabled=gift_enabled,
    )
    for row in payhot_rows:
        keyboard.inline_keyboard.insert(0, row)
    await callback.message.edit_text(
        message,
        reply_markup=keyboard,
        parse_mode='HTML',
    )
    await callback.answer()


async def show_trial_offer(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    # Проверяем, доступно ли сообщение для редактирования
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return

    texts = get_texts(db_user.language)

    # Триал отключён глобально (нулевая длительность) либо для этого типа пользователя
    if settings.TRIAL_DURATION_DAYS <= 0 or settings.is_trial_disabled_for_user(
        getattr(db_user, 'auth_type', 'telegram')
    ):
        await callback.message.edit_text(
            texts.t('TRIAL_DISABLED_FOR_USER_TYPE', 'Пробный период недоступен'),
            reply_markup=get_back_keyboard(db_user.language),
        )
        await callback.answer()
        return

    # Проверяем, использовал ли пользователь триал
    # PENDING триальные подписки не считаются - пользователь может повторить оплату
    # Multi-tariff note: db_user.subscription returns the first active/most recent
    # subscription. In multi-tariff mode a user can have multiple subscriptions, but
    # trial eligibility is still "has any subscription" so this check is correct.
    if db_user.is_trial_already_used():
        await callback.message.edit_text(texts.TRIAL_ALREADY_USED, reply_markup=get_back_keyboard(db_user.language))
        await callback.answer()
        return

    # Получаем параметры триала (из тарифа или из глобальных настроек)
    trial_days = settings.TRIAL_DURATION_DAYS
    trial_traffic = settings.TRIAL_TRAFFIC_LIMIT_GB
    trial_device_limit = settings.TRIAL_DEVICE_LIMIT
    trial_tariff = None
    trial_server_name = texts.t('TRIAL_SERVER_DEFAULT_NAME', '🎯 Тестовый сервер')

    # Проверяем триальный тариф
    if settings.is_tariffs_mode():
        try:
            from app.database.crud.tariff import get_tariff_by_id as get_tariff, get_trial_tariff

            trial_tariff = await get_trial_tariff(db)
            if not trial_tariff:
                trial_tariff_id = settings.get_trial_tariff_id()
                if trial_tariff_id > 0:
                    trial_tariff = await get_tariff(db, trial_tariff_id)

            if trial_tariff:
                trial_traffic = trial_tariff.traffic_limit_gb
                trial_device_limit = trial_tariff.device_limit
                tariff_trial_days = getattr(trial_tariff, 'trial_duration_days', None)
                if tariff_trial_days:
                    trial_days = tariff_trial_days
                logger.info('Показываем триал с тарифом', trial_tariff_name=trial_tariff.name)
        except Exception as e:
            logger.error('Ошибка получения триального тарифа', error=e)

    try:
        from app.database.crud.server_squad import get_trial_eligible_server_squads

        # Для тарифа используем его сервера
        if trial_tariff and trial_tariff.allowed_squads:
            from app.database.crud.server_squad import get_server_squads_by_uuids

            tariff_squads = await get_server_squads_by_uuids(db, trial_tariff.allowed_squads)
            if tariff_squads:
                if len(tariff_squads) == 1:
                    trial_server_name = html.escape(tariff_squads[0].display_name)
                else:
                    trial_server_name = texts.t(
                        'TRIAL_SERVER_RANDOM_POOL',
                        '🎲 Случайный из {count} серверов',
                    ).format(count=len(tariff_squads))
        else:
            trial_squads = await get_trial_eligible_server_squads(db, include_unavailable=True)
            if trial_squads:
                if len(trial_squads) == 1:
                    trial_server_name = html.escape(trial_squads[0].display_name)
                else:
                    trial_server_name = texts.t(
                        'TRIAL_SERVER_RANDOM_POOL',
                        '🎲 Случайный из {count} серверов',
                    ).format(count=len(trial_squads))
            else:
                logger.warning('Не настроены сквады для выдачи триалов')

    except Exception as e:
        logger.error('Ошибка получения триального сервера', error=e)

    if not settings.is_devices_selection_enabled():
        forced_limit = settings.get_disabled_mode_device_limit()
        if forced_limit is not None:
            trial_device_limit = forced_limit

    devices_line = ''
    if settings.is_devices_selection_enabled() or trial_tariff:
        devices_line_template = texts.t(
            'TRIAL_AVAILABLE_DEVICES_LINE',
            '\n📱 <b>Устройства:</b> {devices} шт.',
        )
        devices_line = devices_line_template.format(
            devices=trial_device_limit,
        )

    price_line = ''
    if settings.is_trial_paid_activation_enabled():
        trial_price = settings.get_trial_activation_price()
        if trial_price > 0:
            price_line = texts.t(
                'TRIAL_PAYMENT_PRICE_LINE',
                '\n💳 <b>Стоимость активации:</b> {price}',
            ).format(price=settings.format_price(trial_price))

    trial_text = texts.TRIAL_AVAILABLE.format(
        days=trial_days,
        traffic=texts.format_traffic(trial_traffic),
        devices=trial_device_limit if trial_device_limit is not None else '',
        devices_line=devices_line,
        server_name=trial_server_name,
        price_line=price_line,
    )

    await callback.message.edit_text(trial_text, reply_markup=get_trial_keyboard(db_user.language))
    await callback.answer()


def _get_trial_payment_keyboard(language: str, can_pay_from_balance: bool = False) -> types.InlineKeyboardMarkup:
    """Создает клавиатуру с методами оплаты для платного триала."""
    texts = get_texts(language)
    keyboard = []

    # Кнопка оплаты с баланса (если хватает средств)
    if can_pay_from_balance:
        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('SUBSCRIPTION_UI_PAY_BALANCE', '✅ Оплатить с баланса'),
                    callback_data='trial_pay_with_balance',
                )
            ]
        )

    # Добавляем доступные методы оплаты
    if settings.TELEGRAM_STARS_ENABLED:
        keyboard.append([types.InlineKeyboardButton(text='⭐ Telegram Stars', callback_data='trial_payment_stars')])

    if settings.is_yookassa_enabled():
        yookassa_methods = []
        if settings.YOOKASSA_SBP_ENABLED:
            yookassa_methods.append(
                types.InlineKeyboardButton(
                    text=texts.t('SUBSCRIPTION_UI_YOOKASSA_SBP', '🏦 YooKassa (СБП)'),
                    callback_data='trial_payment_yookassa_sbp',
                )
            )
        yookassa_methods.append(
            types.InlineKeyboardButton(
                text=texts.t('SUBSCRIPTION_UI_YOOKASSA_CARD', '💳 YooKassa (Карта)'),
                callback_data='trial_payment_yookassa',
            )
        )
        if yookassa_methods:
            keyboard.append(yookassa_methods)

    if settings.is_cryptobot_enabled():
        keyboard.append([types.InlineKeyboardButton(text='🪙 CryptoBot', callback_data='trial_payment_cryptobot')])

    if settings.is_heleket_enabled():
        keyboard.append([types.InlineKeyboardButton(text='🪙 Heleket', callback_data='trial_payment_heleket')])

    if settings.is_mulenpay_enabled():
        mulenpay_name = settings.get_mulenpay_display_name()
        keyboard.append(
            [types.InlineKeyboardButton(text=f'💳 {mulenpay_name}', callback_data='trial_payment_mulenpay')]
        )

    if settings.is_pal24_enabled():
        keyboard.append([types.InlineKeyboardButton(text='💳 PayPalych', callback_data='trial_payment_pal24')])

    if settings.is_anore_enabled():
        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('SUBSCRIPTION_UI_TOPUP_PROVIDER', '💳 Пополнить баланс: {provider}').format(
                        provider=settings.get_anore_display_name()
                    ),
                    callback_data='topup_anore',
                )
            ]
        )

    if settings.is_payhot_enabled():
        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('SUBSCRIPTION_UI_TOPUP_PROVIDER', '💳 Пополнить баланс: {provider}').format(
                        provider=settings.get_payhot_display_name()
                    ),
                    callback_data='topup_payhot',
                )
            ]
        )

    if settings.is_wata_enabled():
        keyboard.append([types.InlineKeyboardButton(text='💳 WATA', callback_data='trial_payment_wata')])

    if settings.is_platega_enabled():
        platega_name = settings.get_platega_display_name()
        keyboard.append([types.InlineKeyboardButton(text=f'💳 {platega_name}', callback_data='trial_payment_platega')])

    # Кнопка назад
    keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_trial')])

    return types.InlineKeyboardMarkup(inline_keyboard=keyboard)


async def activate_trial(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    from app.services.trial_activation_service import get_trial_activation_charge_amount

    texts = get_texts(db_user.language)

    # Проверка ограничения на покупку/продление подписки
    if getattr(db_user, 'restriction_subscription', False):
        reason = html.escape(
            getattr(db_user, 'restriction_reason', None)
            or texts.t('SUBSCRIPTION_UI_ADMIN_RESTRICTION_REASON', 'Действие ограничено администратором')
        )
        support_url = settings.get_support_contact_url()
        keyboard = []
        if support_url:
            keyboard.append(
                [
                    types.InlineKeyboardButton(
                        text=texts.t('SUBSCRIPTION_UI_APPEAL', '🆘 Обжаловать'),
                        url=support_url,
                    )
                ]
            )
        keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='subscription')])

        await callback.message.edit_text(
            texts.t(
                'SUBSCRIPTION_UI_ACTIVATION_RESTRICTED_REASON',
                '🚫 <b>Активация подписки ограничена</b>\n\n{reason}\n\nЕсли вы считаете это ошибкой, вы можете обжаловать решение.',
            ).format(reason=reason),
            reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard),
        )
        await callback.answer()
        return

    # Триал отключён глобально (нулевая длительность) либо для этого типа пользователя
    if settings.TRIAL_DURATION_DAYS <= 0 or settings.is_trial_disabled_for_user(
        getattr(db_user, 'auth_type', 'telegram')
    ):
        await callback.message.edit_text(
            texts.t('TRIAL_DISABLED_FOR_USER_TYPE', 'Пробный период недоступен'),
            reply_markup=get_back_keyboard(db_user.language),
        )
        await callback.answer()
        return

    # Проверяем, использовал ли пользователь триал
    # PENDING триальные подписки не считаются - пользователь может повторить оплату
    # Multi-tariff note: db_user.subscription returns the first active/most recent
    # subscription. Trial eligibility is "has any subscription" so this check is correct.
    if db_user.is_trial_already_used():
        await callback.message.edit_text(texts.TRIAL_ALREADY_USED, reply_markup=get_back_keyboard(db_user.language))
        await callback.answer()
        return

    # Проверяем, платный ли триал
    trial_price_kopeks = get_trial_activation_charge_amount()

    if trial_price_kopeks > 0:
        # Платный триал - показываем экран с выбором метода оплаты
        user_balance_kopeks = getattr(db_user, 'balance_kopeks', 0) or 0
        can_pay_from_balance = user_balance_kopeks >= trial_price_kopeks

        # Берём параметры из триального тарифа если доступен
        paid_trial_days = settings.TRIAL_DURATION_DAYS
        paid_trial_traffic = settings.TRIAL_TRAFFIC_LIMIT_GB
        paid_trial_devices = settings.TRIAL_DEVICE_LIMIT
        if settings.is_tariffs_mode():
            try:
                from app.database.crud.tariff import get_tariff_by_id as get_tariff, get_trial_tariff

                paid_trial_tariff = await get_trial_tariff(db)
                if not paid_trial_tariff:
                    trial_tariff_id = settings.get_trial_tariff_id()
                    if trial_tariff_id > 0:
                        paid_trial_tariff = await get_tariff(db, trial_tariff_id)
                if paid_trial_tariff:
                    paid_trial_traffic = paid_trial_tariff.traffic_limit_gb
                    paid_trial_devices = paid_trial_tariff.device_limit
                    tariff_trial_days = getattr(paid_trial_tariff, 'trial_duration_days', None)
                    if tariff_trial_days:
                        paid_trial_days = tariff_trial_days
            except Exception as e:
                logger.error('Ошибка получения триального тарифа для платного триала', error=e)

        traffic_label = (
            texts.t('SUBSCRIPTION_UI_UNLIMITED', 'Безлимит')
            if paid_trial_traffic == 0
            else texts.t('SUBSCRIPTION_UI_GB_VALUE', '{amount} ГБ').format(amount=paid_trial_traffic)
        )

        message_lines = [
            texts.t('PAID_TRIAL_HEADER', '⚡ <b>Пробная подписка</b>'),
            '',
            f'📅 {texts.t("PERIOD", "Период")}: {paid_trial_days} {texts.t("DAYS", "дней")}',
            f'📊 {texts.t("TRAFFIC", "Трафик")}: {traffic_label}',
            f'📱 {texts.t("DEVICES", "Устройства")}: {paid_trial_devices}',
            '',
            f'💰 {texts.t("PRICE", "Стоимость")}: {settings.format_price(trial_price_kopeks)}',
            f'💳 {texts.t("YOUR_BALANCE", "Ваш баланс")}: {settings.format_price(user_balance_kopeks)}',
            '',
        ]

        if can_pay_from_balance:
            message_lines.append(
                texts.t(
                    'PAID_TRIAL_CAN_PAY_BALANCE',
                    'Вы можете оплатить пробную подписку с баланса или выбрать другой способ оплаты.',
                )
            )
        else:
            message_lines.append(texts.t('PAID_TRIAL_SELECT_PAYMENT', 'Выберите подходящий способ оплаты:'))

        message_text = '\n'.join(message_lines)
        keyboard = _get_trial_payment_keyboard(db_user.language, can_pay_from_balance)

        await callback.message.edit_text(message_text, reply_markup=keyboard, parse_mode='HTML')
        await callback.answer()
        return

    # Бесплатный триал - текущее поведение
    charged_amount = 0
    subscription: Subscription | None = None
    remnawave_user = None

    try:
        forced_devices = None
        if not settings.is_devices_selection_enabled():
            forced_devices = settings.get_disabled_mode_device_limit()

        # Проверяем, настроен ли триальный тариф для режима тарифов
        trial_tariff = None
        trial_traffic_limit = None
        trial_device_limit = forced_devices
        trial_squads = None
        tariff_id_for_trial = None
        trial_duration = None  # None = использовать TRIAL_DURATION_DAYS

        if settings.is_tariffs_mode():
            try:
                from app.database.crud.tariff import get_tariff_by_id, get_trial_tariff

                # Сначала проверяем тариф из БД с флагом is_trial_available
                # Триальный тариф может быть неактивным — используется для отдельных лимитов
                trial_tariff = await get_trial_tariff(db)

                # Если не найден в БД, проверяем настройку TRIAL_TARIFF_ID
                if not trial_tariff:
                    trial_tariff_id = settings.get_trial_tariff_id()
                    if trial_tariff_id > 0:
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
                        'Используем триальный тариф (ID: )',
                        trial_tariff_name=trial_tariff.name,
                        trial_tariff_id=trial_tariff.id,
                    )
            except Exception as e:
                logger.error('Ошибка получения триального тарифа', error=e)

        # No trial tariff configured, use the legacy random trial squad fallback.
        if not trial_squads:
            from app.database.crud.server_squad import get_random_trial_squad_uuid

            trial_squad_uuid = await get_random_trial_squad_uuid(db)
            trial_squads = [trial_squad_uuid] if trial_squad_uuid else []

        from app.services.checkout_squad_validation import CheckoutSquadsUnavailableError, validate_checkout_squads

        try:
            await validate_checkout_squads(trial_squads)
        except CheckoutSquadsUnavailableError as error:
            await callback.message.edit_text(texts.t('TARIFF_SERVERS_UNAVAILABLE', error.message))
            await callback.answer()
            return

        subscription = await create_trial_subscription(
            db,
            db_user.id,
            duration_days=trial_duration,
            device_limit=trial_device_limit,
            traffic_limit_gb=trial_traffic_limit,
            connected_squads=trial_squads,
            tariff_id=tariff_id_for_trial,
        )

        await db.refresh(db_user)

        try:
            charged_amount = await charge_trial_activation_if_required(
                db,
                db_user,
                description='Активация триала через бота',
            )
        except TrialPaymentInsufficientFunds as error:
            rollback_success = await rollback_trial_subscription_activation(db, subscription)
            await db.refresh(db_user)
            if not rollback_success:
                await callback.answer(
                    texts.t(
                        'TRIAL_ROLLBACK_FAILED',
                        'Не удалось отменить активацию триала. Попробуйте позже.',
                    ),
                    show_alert=True,
                )
                return

            logger.error(
                'Insufficient funds detected after trial creation for user', db_user_id=db_user.id, error=error
            )
            # Без округления — копейки критичны, чтобы юзер понял что именно не хватает.
            required_label = settings.format_price(error.required_amount, round_kopeks=False)
            balance_label = settings.format_price(error.balance_amount, round_kopeks=False)
            missing_label = settings.format_price(error.missing_amount, round_kopeks=False)
            message = texts.t(
                'TRIAL_PAYMENT_INSUFFICIENT_FUNDS',
                '⚠️ Недостаточно средств для активации триала.\n'
                'Необходимо: {required}\nНа балансе: {balance}\n'
                'Не хватает: {missing}\n\nПополните баланс и попробуйте снова.',
            ).format(
                required=required_label,
                balance=balance_label,
                missing=missing_label,
            )

            await callback.message.edit_text(
                message,
                reply_markup=get_insufficient_balance_keyboard(
                    db_user.language,
                    amount_kopeks=error.required_amount,
                ),
            )
            await callback.answer()
            return
        except TrialPaymentChargeFailed:
            rollback_success = await rollback_trial_subscription_activation(db, subscription)
            await db.refresh(db_user)
            if not rollback_success:
                await callback.answer(
                    texts.t(
                        'TRIAL_ROLLBACK_FAILED',
                        'Не удалось отменить активацию триала. Попробуйте позже.',
                    ),
                    show_alert=True,
                )
                return

            await callback.answer(
                texts.t(
                    'TRIAL_PAYMENT_FAILED',
                    'Не удалось списать средства для активации триала. Попробуйте позже.',
                ),
                show_alert=True,
            )
            return

        subscription_service = SubscriptionService()
        try:
            remnawave_user = await subscription_service.create_remnawave_user(
                db,
                subscription,
            )
        except RemnaWaveConfigurationError as error:
            logger.error('RemnaWave update skipped due to configuration error', error=error)
            revert_result = await revert_trial_activation(
                db,
                db_user,
                subscription,
                charged_amount,
                refund_description='Возврат оплаты за активацию триала через бота',
            )
            if not revert_result.subscription_rolled_back:
                failure_text = texts.t(
                    'TRIAL_ROLLBACK_FAILED',
                    'Не удалось отменить активацию триала после ошибки списания. Свяжитесь с поддержкой и попробуйте позже.',
                )
            elif charged_amount > 0 and not revert_result.refunded:
                failure_text = texts.t(
                    'TRIAL_REFUND_FAILED',
                    'Не удалось вернуть оплату за активацию триала. Немедленно свяжитесь с поддержкой.',
                )
            else:
                failure_text = texts.t(
                    'TRIAL_PROVISIONING_FAILED',
                    'Не удалось завершить активацию триала. Средства возвращены на баланс. Попробуйте позже.',
                )

            await callback.message.edit_text(
                failure_text,
                reply_markup=get_back_keyboard(db_user.language),
            )
            await callback.answer()
            return
        except Exception as error:
            logger.error(
                'Failed to create RemnaWave user for trial subscription',
                getattr=getattr(subscription, 'id', '<unknown>'),
                error=error,
            )
            revert_result = await revert_trial_activation(
                db,
                db_user,
                subscription,
                charged_amount,
                refund_description='Возврат оплаты за активацию триала через бота',
            )
            if not revert_result.subscription_rolled_back:
                failure_text = texts.t(
                    'TRIAL_ROLLBACK_FAILED',
                    'Не удалось отменить активацию триала после ошибки списания. Свяжитесь с поддержкой и попробуйте позже.',
                )
            elif charged_amount > 0 and not revert_result.refunded:
                failure_text = texts.t(
                    'TRIAL_REFUND_FAILED',
                    'Не удалось вернуть оплату за активацию триала. Немедленно свяжитесь с поддержкой.',
                )
            else:
                failure_text = texts.t(
                    'TRIAL_PROVISIONING_FAILED',
                    'Не удалось завершить активацию триала. Средства возвращены на баланс. Попробуйте позже.',
                )

            await callback.message.edit_text(
                failure_text,
                reply_markup=get_back_keyboard(db_user.language),
            )
            await callback.answer()
            return

        await db.refresh(db_user)

        try:
            notification_service = AdminNotificationService(callback.bot)
            await notification_service.send_trial_activation_notification(
                db,
                db_user,
                subscription,
                charged_amount_kopeks=charged_amount,
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления о триале', error=e)

        subscription_link = get_display_subscription_link(subscription)
        hide_subscription_link = settings.should_hide_subscription_link()

        payment_note = ''
        if charged_amount > 0:
            payment_note = '\n\n' + texts.t(
                'TRIAL_PAYMENT_CHARGED_NOTE',
                '💳 С вашего баланса списано {amount}.',
            ).format(amount=settings.format_price(charged_amount))

        if remnawave_user and subscription_link:
            if settings.is_happ_cryptolink_mode():
                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_HAPP_LINK_PROMPT',
                        '🔒 Ссылка на подписку создана. Нажмите кнопку "Подключиться" ниже, чтобы открыть её в Happ.',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            elif hide_subscription_link:
                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_LINK_HIDDEN_NOTICE',
                        'ℹ️ Ссылка подписки доступна по кнопкам ниже или в разделе "Моя подписка".',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            else:
                subscription_import_link = texts.t(
                    'SUBSCRIPTION_IMPORT_LINK_SECTION',
                    '🔗 <b>Ваша ссылка для импорта в VPN приложение:</b>\n<code>{subscription_url}</code>',
                ).format(subscription_url=subscription_link)

                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    f'{subscription_import_link}\n\n'
                    f'{texts.t("SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT", "📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве")}'
                )

            trial_success_text += payment_note

            connect_mode = settings.CONNECT_BUTTON_MODE

            if connect_mode == 'miniapp_subscription':
                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                web_app=types.WebAppInfo(url=subscription_link),
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                                callback_data='back_to_menu',
                            )
                        ],
                    ]
                )
            elif connect_mode == 'miniapp_custom':
                if not settings.MINIAPP_CUSTOM_URL:
                    await callback.answer(
                        texts.t(
                            'CUSTOM_MINIAPP_URL_NOT_SET',
                            '⚠ Кастомная ссылка для мини-приложения не настроена',
                        ),
                        show_alert=True,
                    )
                    return

                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                web_app=types.WebAppInfo(url=settings.MINIAPP_CUSTOM_URL),
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                                callback_data='back_to_menu',
                            )
                        ],
                    ]
                )
            elif connect_mode == 'link':
                rows = [
                    [
                        InlineKeyboardButton(
                            text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                            url=subscription_link,
                        )
                    ]
                ]
                happ_row = get_happ_download_button_row(texts)
                if happ_row:
                    rows.append(happ_row)
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                            callback_data='back_to_menu',
                        )
                    ]
                )
                connect_keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
            elif connect_mode == 'happ_cryptolink':
                rows = [
                    [
                        InlineKeyboardButton(
                            text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                            callback_data='open_subscription_link',
                        )
                    ]
                ]
                happ_row = get_happ_download_button_row(texts)
                if happ_row:
                    rows.append(happ_row)
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                            callback_data='back_to_menu',
                        )
                    ]
                )
                connect_keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
            else:
                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                callback_data='subscription_connect',
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                                callback_data='back_to_menu',
                            )
                        ],
                    ]
                )

            await callback.message.edit_text(
                trial_success_text,
                reply_markup=add_subscription_mirror_selector(connect_keyboard, subscription, db_user.language),
                parse_mode='HTML',
            )
        else:
            trial_success_text = texts.t(
                'SUBSCRIPTION_UI_LINK_GENERATING',
                "{message}\n\n⚠️ Ссылка генерируется, попробуйте перейти в раздел 'Моя подписка' через несколько секунд.",
            ).format(message=texts.TRIAL_ACTIVATED)
            trial_success_text += payment_note
            await callback.message.edit_text(
                trial_success_text,
                reply_markup=get_back_keyboard(db_user.language),
            )

        logger.info('✅ Активирована тестовая подписка для пользователя', telegram_id=db_user.telegram_id)

    except Exception as e:
        logger.error('Ошибка активации триала', error=e)
        failure_text = texts.ERROR

        if subscription and remnawave_user is None:
            revert_result = await revert_trial_activation(
                db,
                db_user,
                subscription,
                charged_amount,
                refund_description='Возврат оплаты за активацию триала через бота',
            )
            if not revert_result.subscription_rolled_back:
                failure_text = texts.t(
                    'TRIAL_ROLLBACK_FAILED',
                    'Не удалось отменить активацию триала после ошибки списания. Свяжитесь с поддержкой и попробуйте позже.',
                )
            elif charged_amount > 0 and not revert_result.refunded:
                failure_text = texts.t(
                    'TRIAL_REFUND_FAILED',
                    'Не удалось вернуть оплату за активацию триала. Немедленно свяжитесь с поддержкой.',
                )
            else:
                failure_text = texts.t(
                    'TRIAL_PROVISIONING_FAILED',
                    'Не удалось завершить активацию триала. Средства возвращены на баланс. Попробуйте позже.',
                )

        await callback.message.edit_text(failure_text, reply_markup=get_back_keyboard(db_user.language))
        await callback.answer()
        return

    await callback.answer()


async def start_subscription_purchase(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)

    # Проверяем режим продаж - если tariffs, перенаправляем на выбор тарифов
    if settings.is_tariffs_mode():
        from .tariff_purchase import show_tariffs_list

        await show_tariffs_list(callback, db_user, db, state)
        return

    keyboard = get_subscription_period_keyboard(db_user.language, db_user)
    prompt_text = await _build_subscription_period_prompt(db_user, texts, db)

    await _edit_message_text_or_caption(
        callback.message,
        prompt_text,
        keyboard,
    )

    # Multi-tariff note: this path is only reached in classic (non-tariff) mode.
    # Tariff mode redirects to show_tariffs_list above. db_user.subscription is safe.
    subscription = getattr(db_user, 'subscription', None)

    if settings.is_devices_selection_enabled():
        initial_devices = settings.DEFAULT_DEVICE_LIMIT
        if subscription and getattr(subscription, 'device_limit', None) is not None:
            initial_devices = max(settings.DEFAULT_DEVICE_LIMIT, subscription.device_limit)
    else:
        forced_limit = settings.get_disabled_mode_device_limit()
        if forced_limit is None:
            initial_devices = settings.DEFAULT_DEVICE_LIMIT
        else:
            initial_devices = forced_limit

    initial_data = {'period_days': None, 'countries': [], 'devices': initial_devices, 'total_price': 0}

    if settings.is_traffic_fixed():
        initial_data['traffic_gb'] = settings.get_fixed_traffic_limit()
    else:
        initial_data['traffic_gb'] = None

    await state.set_data(initial_data)
    await state.set_state(SubscriptionStates.selecting_period)
    await callback.answer()


async def _edit_message_text_or_caption(
    message: types.Message,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    parse_mode: str | None = 'HTML',
) -> None:
    """Edits message text when possible, falls back to caption or re-sends message."""

    # Если сообщение недоступно, отправляем новое
    if isinstance(message, InaccessibleMessage):
        await message.answer(
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
        return

    try:
        await message.edit_text(
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
    except TelegramBadRequest as error:
        error_message = str(error).lower()

        if 'message is not modified' in error_message:
            return

        if 'there is no text in the message to edit' in error_message:
            if message.caption is not None:
                await message.edit_caption(
                    caption=text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                )
                return

            await message.delete()
            await message.answer(
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            return

        raise


async def save_cart_and_redirect_to_topup(
    callback: types.CallbackQuery, state: FSMContext, db_user: User, missing_amount: int
):
    texts = get_texts(db_user.language)
    data = await state.get_data()

    # Сохраняем данные корзины в Redis
    cart_data = {
        **data,
        'saved_cart': True,
        'missing_amount': missing_amount,
        'return_to_cart': True,
        'user_id': db_user.id,
    }

    await user_cart_service.save_user_cart(db_user.id, cart_data)

    await callback.message.edit_text(
        texts.t(
            'SUBSCRIPTION_UI_INSUFFICIENT_CART_SAVED',
            '💰 Недостаточно средств для оформления подписки\n\nТребуется: {required}\nУ вас: {balance}\n\n🛒 Ваша корзина сохранена!\nПосле пополнения баланса вы сможете вернуться к оформлению подписки.\n\nВыберите способ пополнения:',
        ).format(
            required=texts.format_price(missing_amount, round_kopeks=False),
            balance=texts.format_price(db_user.balance_kopeks, round_kopeks=False),
        ),
        reply_markup=get_payment_methods_keyboard_with_cart(
            db_user.language,
            missing_amount,
        ),
        parse_mode='HTML',
    )


async def return_to_saved_cart(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    # Получаем данные корзины из Redis
    cart_data = await user_cart_service.get_user_cart(db_user.id)

    if not cart_data:
        await callback.answer(
            get_texts(getattr(db_user, 'language', None)).t(
                'SUBSCRIPTION_UI_CART_NOT_FOUND', '❌ Сохраненная корзина не найдена'
            ),
            show_alert=True,
        )
        return

    texts = get_texts(db_user.language)

    # Проверяем режим корзины - если это тарифная корзина, перенаправляем на соответствующий обработчик
    cart_mode = cart_data.get('cart_mode')
    if cart_mode in ('tariff_purchase', 'daily_tariff_purchase', 'extend') and cart_data.get('tariff_id'):
        from .tariff_purchase import return_to_saved_tariff_cart

        await return_to_saved_tariff_cart(callback, state, db_user, db, cart_data)
        return

    # Докупка трафика/устройств — не подписка: у такой корзины нет period_days,
    # и общая ветка ниже объявляла её «повреждённой» и удаляла.
    if cart_mode in ADDON_CART_MODES:
        from .addon_cart import resume_addon_cart_from_button

        await resume_addon_cart_from_button(callback, db_user, db, cart_data)
        return

    preserved_metadata_keys = {
        'saved_cart',
        'missing_amount',
        'return_to_cart',
        'user_id',
    }
    preserved_metadata = {key: cart_data[key] for key in preserved_metadata_keys if key in cart_data}

    prepared_cart_data = dict(cart_data)

    if 'period_days' not in prepared_cart_data:
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_CART_INVALID', '❌ Корзина повреждена. Оформите подписку заново.'),
            show_alert=True,
        )
        # Multi-tariff safe: try per-subscription deletion to avoid nuking other carts
        corrupted_sub_id = None
        try:
            raw = cart_data.get('subscription_id')
            if raw is not None:
                corrupted_sub_id = int(raw)
        except (TypeError, ValueError):
            pass

        if corrupted_sub_id is not None:
            await user_cart_service.delete_subscription_cart(db_user.id, corrupted_sub_id)
            global_cart = await user_cart_service.get_user_cart(db_user.id)
            if global_cart and global_cart.get('subscription_id') is not None:
                try:
                    if int(global_cart['subscription_id']) == corrupted_sub_id:
                        await user_cart_service.delete_global_cart_only(db_user.id)
                except (TypeError, ValueError):
                    pass
        else:
            # Cart corrupted beyond reading subscription_id -- global cleanup
            await user_cart_service.delete_user_cart(db_user.id)
        return

    if not settings.is_devices_selection_enabled():
        try:
            _, recalculated_data = await _prepare_subscription_summary(
                db_user,
                prepared_cart_data,
                texts,
            )
        except ValueError as recalculation_error:
            logger.error(
                'Не удалось пересчитать сохраненную корзину пользователя',
                telegram_id=db_user.telegram_id,
                recalculation_error=recalculation_error,
            )
            forced_limit = settings.get_disabled_mode_device_limit()
            if forced_limit is None:
                forced_limit = settings.DEFAULT_DEVICE_LIMIT
            prepared_cart_data['devices'] = forced_limit
            removed_devices_total = prepared_cart_data.pop('total_devices_price', 0) or 0
            if removed_devices_total:
                prepared_cart_data['total_price'] = max(
                    0,
                    prepared_cart_data.get('total_price', 0) - removed_devices_total,
                )
            prepared_cart_data.pop('devices_discount_percent', None)
            prepared_cart_data.pop('devices_discount_total', None)
            prepared_cart_data.pop('devices_discounted_price_per_month', None)
            prepared_cart_data.pop('devices_price_per_month', None)
        else:
            normalized_cart_data = dict(prepared_cart_data)
            normalized_cart_data.update(recalculated_data)

            for key, value in preserved_metadata.items():
                normalized_cart_data[key] = value

            prepared_cart_data = normalized_cart_data

        if prepared_cart_data != cart_data:
            await user_cart_service.save_user_cart(db_user.id, prepared_cart_data)

    total_price = prepared_cart_data.get('total_price', 0)

    if total_price > 0 and db_user.balance_kopeks < total_price:
        missing_amount = total_price - db_user.balance_kopeks
        insufficient_keyboard = get_insufficient_balance_keyboard_with_cart(
            db_user.language,
            missing_amount,
        )
        insufficient_text = texts.t(
            'SUBSCRIPTION_UI_STILL_INSUFFICIENT',
            '❌ Все еще недостаточно средств\n\nТребуется: {required}\nУ вас: {balance}\nНе хватает: {missing}',
        ).format(
            required=texts.format_price(total_price, round_kopeks=False),
            balance=texts.format_price(db_user.balance_kopeks, round_kopeks=False),
            missing=texts.format_price(missing_amount, round_kopeks=False),
        )

        if _message_needs_update(callback.message, insufficient_text, insufficient_keyboard):
            await callback.message.edit_text(
                insufficient_text,
                reply_markup=insufficient_keyboard,
            )
        else:
            await callback.answer(
                texts.t('SUBSCRIPTION_UI_TOPUP_TO_FINISH', 'ℹ️ Пополните баланс, чтобы завершить оформление.')
            )
        return

    countries = await _get_available_countries(db_user.promo_group_id, language=db_user.language)
    selected_countries_names = []

    period_display = format_period_description(prepared_cart_data['period_days'], db_user.language)

    # Проверяем наличие ключа 'countries' в данных корзины
    cart_countries = prepared_cart_data.get('countries', [])
    for country in countries:
        if country['uuid'] in cart_countries:
            selected_countries_names.append(country['name'])

    if settings.is_traffic_fixed():
        traffic_value = prepared_cart_data.get('traffic_gb')
        if traffic_value is None:
            traffic_value = prepared_cart_data.get('traffic_limit_gb')
        if traffic_value is None:
            traffic_value = settings.get_fixed_traffic_limit()
        traffic_display = (
            texts.t('SUBSCRIPTION_UI_UNLIMITED_LABEL', 'Безлимитный')
            if traffic_value == 0
            else texts.t('SUBSCRIPTION_UI_GB_VALUE', '{amount} ГБ').format(amount=traffic_value)
        )
    else:
        traffic_value = prepared_cart_data.get('traffic_gb')
        if traffic_value is None:
            traffic_value = prepared_cart_data.get('traffic_limit_gb', 0)
        traffic_display = (
            texts.t('SUBSCRIPTION_UI_UNLIMITED_LABEL', 'Безлимитный')
            if traffic_value == 0
            else texts.t('SUBSCRIPTION_UI_GB_VALUE', '{amount} ГБ').format(amount=traffic_value)
        )

    summary_lines = [
        texts.t('SUBSCRIPTION_UI_RESTORED_CART', '🛒 Восстановленная корзина'),
        '',
        texts.t('SUBSCRIPTION_UI_PERIOD_VALUE', '📅 Период: {period}').format(period=period_display),
        texts.t('SUBSCRIPTION_UI_TRAFFIC_VALUE', '📊 Трафик: {traffic}').format(traffic=traffic_display),
        texts.t('SUBSCRIPTION_UI_COUNTRIES_VALUE', '🌍 Страны: {countries}').format(
            countries=', '.join(selected_countries_names)
        ),
    ]

    if settings.is_devices_selection_enabled():
        devices_value = prepared_cart_data.get('devices')
        if devices_value is None:
            devices_value = prepared_cart_data.get('device_limit')
        if devices_value is not None:
            summary_lines.append(
                texts.t('SUBSCRIPTION_UI_DEVICES_VALUE', '📱 Устройства: {devices}').format(devices=devices_value)
            )

    summary_lines.extend(
        [
            '',
            texts.t('SUBSCRIPTION_UI_TOTAL_COST', '💎 Общая стоимость: {amount}').format(
                amount=texts.format_price(total_price)
            ),
            '',
            texts.t('SUBSCRIPTION_UI_CONFIRM_PURCHASE_QUESTION', 'Подтверждаете покупку?'),
        ]
    )

    summary_text = '\n'.join(summary_lines)

    # Устанавливаем данные в FSM для продолжения процесса
    await state.set_data(prepared_cart_data)
    await state.set_state(SubscriptionStates.confirming_purchase)

    confirm_keyboard = get_subscription_confirm_keyboard_with_cart(db_user.language)

    if _message_needs_update(callback.message, summary_text, confirm_keyboard):
        await callback.message.edit_text(summary_text, reply_markup=confirm_keyboard, parse_mode='HTML')

    await callback.answer(texts.t('SUBSCRIPTION_UI_CART_RESTORED', '✅ Корзина восстановлена!'))


async def handle_extend_subscription(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext = None,
):
    # Проверяем, доступно ли сообщение для редактирования
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return

    texts = get_texts(db_user.language)

    if settings.is_multi_tariff_enabled():
        subscription, _sub_id = await _resolve_subscription(callback, db_user, db, state)
        if subscription is None:
            return
    else:
        subscription = db_user.subscription

    if not subscription:
        await callback.message.edit_text(
            texts.t(
                'SUBSCRIPTION_UI_TRIAL_ENDING',
                '🎯 <b>Пробный период заканчивается</b>\n\nЧтобы продолжить пользоваться VPN, выберите подходящий тариф.',
            ),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [types.InlineKeyboardButton(text=texts.MENU_BUY_SUBSCRIPTION, callback_data='menu_buy')],
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('WEBHOOK_CLOSE_BUTTON', '✖️ Закрыть'),
                            callback_data='webhook:close',
                        )
                    ],
                ]
            ),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    # Триальная подписка с тарифом — направляем на покупку этого тарифа
    if subscription.is_trial:
        if subscription.tariff_id and settings.is_tariffs_mode():
            from .tariff_purchase import show_tariff_extend

            await show_tariff_extend(callback, db_user, db)
            return
        # Триал без тарифа — предлагаем выбрать
        await callback.message.edit_text(
            texts.t(
                'SUBSCRIPTION_UI_TRIAL_ENDING',
                '🎯 <b>Пробный период заканчивается</b>\n\nЧтобы продолжить пользоваться VPN, выберите подходящий тариф.',
            ),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [types.InlineKeyboardButton(text=texts.MENU_BUY_SUBSCRIPTION, callback_data='menu_buy')],
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('WEBHOOK_CLOSE_BUTTON', '✖️ Закрыть'),
                            callback_data='webhook:close',
                        )
                    ],
                ]
            ),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    # Подписка с тарифом — всегда используем тарифный flow,
    # даже если бот в классическом режиме (подписка могла быть куплена через кабинет)
    if subscription.tariff_id:
        # Проверяем, суточный ли тариф — у суточных нет period_prices, продление через resume
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, subscription.tariff_id)
        if tariff and getattr(tariff, 'is_daily', False):
            # Суточный тариф: перенаправляем на страницу подписки (там кнопка «Возобновить»)
            await show_subscription_info(callback, db_user, db)
            return

        if tariff:
            # У подписки есть тариф - перенаправляем на продление по тарифу
            from .tariff_purchase import show_tariff_extend

            await show_tariff_extend(callback, db_user, db)
            return

    if settings.is_tariffs_mode():
        # У подписки нет тарифа, но режим тарифов включён - предлагаем выбрать тариф
        await callback.message.edit_text(
            texts.t(
                'SUBSCRIPTION_UI_LEGACY_RENEW_PLAN',
                '📦 <b>Выберите тариф для продления</b>\n\nВаша текущая подписка была создана до введения тарифов.\nДля продления необходимо выбрать один из доступных тарифов.\n\n⚠️ Ваша текущая подписка продолжит действовать до окончания срока.',
            ),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('MOVE_TO_TARIFF_BUTTON', '📦 Перейти на тариф'),
                            callback_data='tariff_switch',
                        )
                    ],
                    [types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_subscription')],
                ]
            ),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    from app.services.pricing_engine import pricing_engine

    available_periods = settings.get_available_renewal_periods()
    renewal_prices = {}
    promo_offer_percent = _get_promo_offer_discount_percent(db_user)

    for days in available_periods:
        try:
            pricing = await pricing_engine.calculate_renewal_price(
                db,
                subscription,
                days,
                user=db_user,
            )

            # original = price before ALL discounts, final = price with all discounts
            total_original_price = pricing.original_total

            # Пропускаем периоды с нулевой ценой (если оригинальная цена тоже 0 — не настроен)
            if pricing.final_total <= 0 and pricing.original_total <= 0:
                continue

            renewal_prices[days] = {
                'final': pricing.final_total,
                'original': total_original_price,
            }

        except Exception as e:
            logger.error('Ошибка расчета цены для периода', days=days, error=e)
            continue

    if not renewal_prices:
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_NO_RENEW_PERIODS', '⚠ Нет доступных периодов для продления'),
            show_alert=True,
        )
        return

    prices_text = ''

    for days in available_periods:
        if days not in renewal_prices:
            continue

        price_info = renewal_prices[days]

        if isinstance(price_info, dict):
            final_price = price_info.get('final')
            if final_price is None:
                final_price = price_info.get('original', 0)
            original_price = price_info.get('original', final_price)
        else:
            final_price = price_info
            original_price = final_price

        period_display = format_period_description(days, db_user.language)

        # Calculate discount percentage for PriceInfo
        discount_percent = 0
        if original_price > final_price and original_price > 0:
            discount_percent = ((original_price - final_price) * 100) // original_price

        # Create PriceInfo and format text using unified system
        price_info_obj = PriceInfo(
            base_price=original_price, final_price=final_price, discount_percent=discount_percent
        )

        prices_text += (
            format_price_text(
                period_label=period_display, price_info=price_info_obj, format_price_func=texts.format_price
            )
            + '\n'
        )

    promo_discounts_text = await _build_promo_group_discount_text(
        db_user,
        available_periods,
        texts=texts,
    )

    renewal_lines = [
        texts.t('SUBSCRIPTION_UI_RENEW_TITLE', '⏰ Продление подписки'),
        '',
        texts.t('SUBSCRIPTION_UI_REMAINING_VALUE', 'Осталось: {remaining}').format(
            remaining=format_time_left(texts, subscription.end_date)
        ),
        '',
        texts.t('SUBSCRIPTION_UI_CURRENT_CONFIG', '<b>Ваша текущая конфигурация:</b>'),
        texts.t('SUBSCRIPTION_UI_SERVERS_COUNT', '🌍 Серверов: {count}').format(
            count=len(subscription.connected_squads or [])
        ),
        texts.t('SUBSCRIPTION_UI_TRAFFIC_VALUE', '📊 Трафик: {traffic}').format(
            traffic=texts.format_traffic(subscription.traffic_limit_gb)
        ),
    ]

    if settings.is_devices_selection_enabled():
        renewal_lines.append(
            texts.t('SUBSCRIPTION_UI_DEVICES_COUNT', '📱 Устройств: {count}').format(
                count=Texts.format_device_limit(subscription.device_limit)
            )
        )

    renewal_lines.extend(
        [
            '',
            texts.t('SUBSCRIPTION_UI_CHOOSE_RENEW_PERIOD', '<b>Выберите период продления:</b>'),
            prices_text.rstrip(),
            '',
        ]
    )

    message_text = '\n'.join(renewal_lines)

    if promo_discounts_text:
        message_text += f'{promo_discounts_text}\n\n'

    promo_offer_hint = await _get_promo_offer_hint(
        db,
        db_user,
        texts,
        promo_offer_percent,
    )
    if promo_offer_hint:
        message_text += f'{promo_offer_hint}\n\n'

    message_text += texts.t(
        'SUBSCRIPTION_UI_PRICE_INCLUDES_CONFIG', '💡 <i>Цена включает все ваши текущие серверы и настройки</i>'
    )

    await callback.message.edit_text(
        message_text,
        reply_markup=get_extend_subscription_keyboard_with_prices(db_user.language, renewal_prices),
        parse_mode='HTML',
    )

    await callback.answer()


async def confirm_extend_subscription(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    if not callback.data:
        await callback.answer(
            get_texts(getattr(db_user, 'language', None)).t('SUBSCRIPTION_UI_DATA_ERROR', '⚠ Ошибка данных'),
            show_alert=True,
        )
        return
    days = int(callback.data.split('_')[2])
    texts = get_texts(db_user.language)

    # Block classic subscription renewal when tariff mode is active
    if settings.is_tariffs_mode():
        await callback.answer(
            texts.t('TARIFF_MODE_RENEWAL_BLOCKED', '❌ Продление в этом режиме недоступно. Выберите тариф.'),
            show_alert=True,
        )
        return

    # Валидация что период доступен для продления
    available_renewal_periods = settings.get_available_renewal_periods()
    if days not in available_renewal_periods:
        await callback.answer(
            texts.t('RENEWAL_PERIOD_NOT_AVAILABLE', '❌ Этот период больше недоступен для продления'), show_alert=True
        )
        return

    if settings.is_multi_tariff_enabled():
        from app.database.crud.subscription import get_subscription_by_id_for_user

        _state_data = await state.get_data() if state else {}
        _fsm_sub_id = _state_data.get('active_subscription_id')
        if _fsm_sub_id:
            subscription = await get_subscription_by_id_for_user(db, _fsm_sub_id, db_user.id)
        else:
            # Multi-tariff without FSM state — cannot determine which subscription
            await callback.answer(
                texts.t('SUBSCRIPTION_UI_SELECT_MY_SUBSCRIPTIONS', 'Выберите подписку через "Мои подписки"'),
                show_alert=True,
            )
            return
    else:
        subscription = db_user.subscription

    if not subscription:
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_NO_ACTIVE_SUBSCRIPTION', '⚠ У вас нет активной подписки'),
            show_alert=True,
        )
        return

    from app.database.crud.user import lock_user_for_pricing
    from app.services.pricing_engine import pricing_engine
    from app.services.subscription_renewal_service import SubscriptionRenewalChargeError, SubscriptionRenewalService

    db_user = await lock_user_for_pricing(db, db_user.id)
    months_in_period = calculate_months_from_days(days)

    try:
        pricing = await pricing_engine.calculate_renewal_price(
            db,
            subscription,
            days,
            user=db_user,
        )
        price = pricing.final_total

        # Derive device_limit from subscription (same logic as engine)
        device_limit = subscription.device_limit
        if device_limit is None:
            device_limit = settings.DEFAULT_DEVICE_LIMIT

        # Derive renewal_traffic_gb for cart data
        renewal_traffic_gb = subscription.traffic_limit_gb

        # Promo offer discount info for downstream consume_promo_offer flag
        promo_offer_discount = pricing.promo_offer_discount
        offer_pct = pricing.breakdown.get('offer_discount_pct', 0)

        logger.info(
            '💰 Расчет продления подписки (PricingEngine)',
            subscription_id=subscription.id,
            days=days,
            months_in_period=months_in_period,
            base_price=pricing.base_price,
            servers_price=pricing.servers_price,
            traffic_price=pricing.traffic_price,
            devices_price=pricing.devices_price,
            group_discount=pricing.promo_group_discount,
            offer_discount=pricing.promo_offer_discount,
            final_total=pricing.final_total,
        )
        logger.info('💎 ИТОГО: ₽', price=price / 100)

    except Exception as e:
        logger.error('⚠ ОШИБКА РАСЧЕТА ЦЕНЫ', error=e)
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_COST_CALCULATION_FAILED', '⚠ Ошибка расчета стоимости'),
            show_alert=True,
        )
        return

    if price > 0 and db_user.balance_kopeks < price:
        missing_kopeks = price - db_user.balance_kopeks
        required_text = texts.format_price(price)
        message_text = texts.t(
            'ADDON_INSUFFICIENT_FUNDS_MESSAGE',
            (
                '⚠️ <b>Недостаточно средств</b>\n\n'
                'Стоимость услуги: {required}\n'
                'На балансе: {balance}\n'
                'Не хватает: {missing}\n\n'
                'Выберите способ пополнения. Сумма подставится автоматически.'
            ),
        ).format(
            required=required_text,
            balance=texts.format_price(db_user.balance_kopeks, round_kopeks=False),
            missing=texts.format_price(missing_kopeks, round_kopeks=False),
        )

        # Подготовим данные для сохранения в корзину
        cart_data = {
            'cart_mode': 'extend',
            'subscription_id': subscription.id,
            'period_days': days,
            'total_price': price,
            'user_id': db_user.id,
            'saved_cart': True,
            'missing_amount': missing_kopeks,
            'return_to_cart': True,
            'description': f'Продление подписки на {days} дней',
            'consume_promo_offer': bool(promo_offer_discount > 0),
            'device_limit': device_limit,
            'devices': device_limit,
            'traffic_limit_gb': renewal_traffic_gb,
            'traffic_gb': renewal_traffic_gb,
            'countries': list(subscription.connected_squads or []),
        }

        await user_cart_service.save_user_cart(db_user.id, cart_data)

        await callback.message.edit_text(
            message_text,
            reply_markup=get_insufficient_balance_keyboard(
                db_user.language,
                amount_kopeks=missing_kopeks,
                has_saved_cart=True,  # Указываем, что есть сохраненная корзина
            ),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    old_traffic_gb = subscription.traffic_limit_gb
    renewal_description = f'Продление подписки на {days} дней ({months_in_period} мес)'

    try:
        renewal_service = SubscriptionRenewalService()
        result = await renewal_service.finalize(
            db,
            db_user,
            subscription,
            pricing,
            description=renewal_description,
            payment_method=PaymentMethod.BALANCE,
        )
    except SubscriptionRenewalChargeError:
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_DEBIT_WARNING', '⚠ Ошибка списания средств'),
            show_alert=True,
        )
        return
    except Exception as e:
        logger.error('⚠ КРИТИЧЕСКАЯ ОШИБКА ПРОДЛЕНИЯ', error=e)
        await callback.message.edit_text(
            texts.t(
                'SUBSCRIPTION_UI_RENEW_FAILED_SUPPORT',
                '⚠ Произошла ошибка при продлении подписки. Обратитесь в поддержку.',
            ),
            reply_markup=get_back_keyboard(db_user.language),
        )
        await callback.answer()
        return

    refreshed_end_date = result.subscription.end_date
    await db.refresh(db_user)

    success_message = texts.t(
        'SUBSCRIPTION_UI_RENEW_SUCCESS_DETAILS',
        '✅ Подписка успешно продлена!\n\n⏰ Добавлено: {days} дней\nДействует до: {date}\n\n💰 Списано: {amount}',
    ).format(
        days=days,
        date=format_local_datetime(refreshed_end_date, '%d.%m.%Y %H:%M'),
        amount=texts.format_price(price),
    )

    # Добавляем уведомление о сбросе трафика
    if settings.is_traffic_fixed() and result.subscription.traffic_limit_gb != old_traffic_gb:
        fixed_limit = settings.get_fixed_traffic_limit()
        success_message += texts.t('SUBSCRIPTION_UI_RESET_TO_GB', '\n\n📊 Трафик сброшен до {traffic} ГБ').format(
            traffic=fixed_limit
        )

    if promo_offer_discount > 0:
        success_message += texts.t(
            'SUBSCRIPTION_UI_EXTRA_DISCOUNT_SUFFIX', ' (включая доп. скидку {percent}%: -{amount})'
        ).format(percent=offer_pct, amount=texts.format_price(promo_offer_discount))

    await callback.message.edit_text(success_message, reply_markup=get_back_keyboard(db_user.language))

    logger.info(
        '✅ Пользователь продлил подписку на дней за ₽',
        telegram_id=db_user.telegram_id,
        days=days,
        price=price / 100,
    )

    await callback.answer()


async def select_period(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    period_days = int(callback.data.split('_')[1])
    texts = get_texts(db_user.language)

    # Валидация что период доступен
    available_periods = settings.get_available_subscription_periods()
    if period_days not in available_periods:
        await callback.answer(texts.t('PERIOD_NOT_AVAILABLE', '❌ Этот период больше недоступен'), show_alert=True)
        return

    data = await state.get_data()
    data['period_days'] = period_days

    if settings.is_traffic_fixed():
        data['traffic_gb'] = settings.get_fixed_traffic_limit()

    # Вычисляем промежуточную цену через PricingEngine (countries/devices ещё не выбраны)
    pricing_result = await pricing_engine.calculate_classic_new_subscription_price(
        db,
        period_days,
        list(data.get('countries', [])),
        data.get('traffic_gb', 0) or 0,
        data.get('devices', settings.DEFAULT_DEVICE_LIMIT),
        user=db_user,
    )
    data['total_price'] = pricing_result.final_total

    await state.set_data(data)

    if settings.is_traffic_selectable():
        available_packages = [pkg for pkg in settings.get_traffic_packages() if pkg['enabled']]

        if not available_packages:
            await callback.answer(
                texts.t('SUBSCRIPTION_UI_TRAFFIC_NOT_CONFIGURED', '⚠️ Пакеты трафика не настроены'),
                show_alert=True,
            )
            return

        await callback.message.edit_text(
            texts.SELECT_TRAFFIC, reply_markup=get_traffic_packages_keyboard(db_user.language)
        )
        await state.set_state(SubscriptionStates.selecting_traffic)
        await callback.answer()
        return

    if await _should_show_countries_management(db_user):
        countries = await _get_available_countries(db_user.promo_group_id, language=db_user.language)
        # Автоматически предвыбираем бесплатные серверы
        preselected = _get_preselected_free_countries(countries)
        data['countries'] = preselected
        await state.set_data(data)
        # Формируем текст с описаниями сквадов
        selection_text = _build_countries_selection_text(countries, texts.SELECT_COUNTRIES)
        await callback.message.edit_text(
            selection_text,
            reply_markup=get_countries_keyboard(countries, preselected, db_user.language),
            parse_mode='HTML',
        )
        await state.set_state(SubscriptionStates.selecting_countries)
        await callback.answer()
        return

    countries = await _get_available_countries(db_user.promo_group_id, language=db_user.language)
    available_countries = [c for c in countries if c.get('is_available', True)]
    data['countries'] = [available_countries[0]['uuid']] if available_countries else []
    await state.set_data(data)

    if settings.is_devices_selection_enabled():
        selected_devices = data.get('devices', settings.DEFAULT_DEVICE_LIMIT)

        await callback.message.edit_text(
            texts.SELECT_DEVICES, reply_markup=get_devices_keyboard(selected_devices, db_user.language)
        )
        await state.set_state(SubscriptionStates.selecting_devices)
        await callback.answer()
        return

    if await present_subscription_summary(callback, state, db_user, texts):
        await callback.answer()


async def select_devices(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)

    if not settings.is_devices_selection_enabled():
        await callback.answer(
            texts.t('DEVICES_SELECTION_DISABLED', '⚠️ Выбор количества устройств недоступен'),
            show_alert=True,
        )
        return

    if not callback.data.startswith('devices_') or callback.data == 'devices_continue':
        await callback.answer(texts.t('DEVICES_INVALID_REQUEST', '❌ Некорректный запрос'), show_alert=True)
        return

    try:
        devices = int(callback.data.split('_')[1])
    except (ValueError, IndexError):
        await callback.answer(texts.t('DEVICES_INVALID_COUNT', '❌ Некорректное количество устройств'), show_alert=True)
        return

    data = await state.get_data()

    period_days = data.get('period_days')
    if not period_days:
        await callback.answer(
            texts.t('PERIOD_NOT_AVAILABLE', '❌ Период больше недоступен, начните заново'), show_alert=True
        )
        return

    previous_devices = data.get('devices', settings.DEFAULT_DEVICE_LIMIT)

    data['devices'] = devices

    # Вычисляем цену через PricingEngine с актуальными FSM-данными
    pricing_result = await pricing_engine.calculate_classic_new_subscription_price(
        db,
        period_days,
        list(data.get('countries', [])),
        data.get('traffic_gb', 0) or 0,
        devices,
        user=db_user,
    )
    data['total_price'] = pricing_result.final_total
    await state.set_data(data)

    if devices != previous_devices:
        try:
            await callback.message.edit_reply_markup(reply_markup=get_devices_keyboard(devices, db_user.language))
        except TelegramBadRequest as error:
            if 'message is not modified' in str(error).lower():
                logger.debug('ℹ️ Пропускаем обновление клавиатуры устройств: содержимое не изменилось')
            else:
                raise

    await callback.answer()


async def devices_continue(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    if callback.data != 'devices_continue':
        await callback.answer(
            get_texts(getattr(db_user, 'language', None)).t('SUBSCRIPTION_UI_INVALID_REQUEST', '⚠️ Некорректный запрос'),
            show_alert=True,
        )
        return

    if await present_subscription_summary(callback, state, db_user):
        await callback.answer()


async def confirm_purchase(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    # Проверка ограничения на покупку/продление подписки
    if getattr(db_user, 'restriction_subscription', False):
        reason = html.escape(
            getattr(db_user, 'restriction_reason', None)
            or get_texts(getattr(db_user, 'language', None)).t(
                'SUBSCRIPTION_UI_ADMIN_RESTRICTION_REASON', 'Действие ограничено администратором'
            )
        )
        texts = get_texts(db_user.language)
        support_url = settings.get_support_contact_url()
        keyboard = []
        if support_url:
            keyboard.append(
                [
                    types.InlineKeyboardButton(
                        text=get_texts(getattr(db_user, 'language', None)).t('SUBSCRIPTION_UI_APPEAL', '🆘 Обжаловать'),
                        url=support_url,
                    )
                ]
            )
        keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='subscription')])

        await callback.message.edit_text(
            get_texts(getattr(db_user, 'language', None))
            .t(
                'SUBSCRIPTION_UI_PURCHASE_RENEW_RESTRICTED_REASON',
                '🚫 <b>Покупка/продление подписки ограничено</b>\n\n{reason}\n\nЕсли вы считаете это ошибкой, вы можете обжаловать решение.',
            )
            .format(reason=reason),
            reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard),
        )
        await callback.answer()
        return

    data = await state.get_data()
    texts = get_texts(db_user.language)
    _ui_texts = texts

    await save_subscription_checkout_draft(db_user.id, dict(data))
    resume_callback = 'subscription_resume_checkout' if should_offer_checkout_resume(db_user, True) else None

    period_days = data.get('period_days')
    if period_days is None:
        await callback.message.edit_text(
            texts.t('SUBSCRIPTION_PURCHASE_ERROR', 'Ошибка при оформлении подписки. Попробуйте начать сначала.'),
            reply_markup=get_back_keyboard(db_user.language),
        )
        await callback.answer()
        return

    # --- Resolve device limit (needed for PricingEngine and subscription creation) ---
    devices_selection_enabled = settings.is_devices_selection_enabled()
    forced_disabled_limit: int | None = None
    if devices_selection_enabled:
        # Для extend-корзины ключ может быть 'device_limit' вместо 'devices'
        devices_selected = data.get('devices')
        if devices_selected is None:
            devices_selected = data.get('device_limit')
        if devices_selected is None:
            devices_selected = settings.DEFAULT_DEVICE_LIMIT
    else:
        forced_disabled_limit = settings.get_disabled_mode_device_limit()
        if forced_disabled_limit is None:
            devices_selected = settings.DEFAULT_DEVICE_LIMIT
        else:
            devices_selected = forced_disabled_limit

    # --- Resolve traffic ---
    if settings.is_traffic_fixed():
        final_traffic_gb = settings.get_fixed_traffic_limit()
    else:
        final_traffic_gb = data.get('final_traffic_gb', data.get('traffic_gb', 0))

    # --- Resolve connected squads ---
    connected_squads = list(data.get('countries', []))

    cached_total_price = data.get('total_price', 0)

    # Lock user BEFORE promo-offer read to prevent TOCTOU
    from app.database.crud.user import lock_user_for_pricing

    db_user = await lock_user_for_pricing(db, db_user.id)

    # --- Delegate pricing to PricingEngine ---
    from app.services.pricing_engine import PricingEngine, pricing_engine

    pricing_result = await pricing_engine.calculate_classic_new_subscription_price(
        db,
        period_days,
        connected_squads,
        final_traffic_gb,
        devices_selected,
        user=db_user,
    )
    details = PricingEngine.classic_pricing_to_purchase_details(pricing_result)

    final_price = pricing_result.final_total
    server_prices = details['servers_individual_prices']
    months_in_period = details['months_in_period']
    promo_offer_discount_value = pricing_result.promo_offer_discount
    promo_offer_discount_percent = pricing_result.breakdown.get('offer_discount_pct', 0)

    # --- Price validation: block if price increased significantly vs cached FSM price ---
    price_difference = final_price - cached_total_price
    if price_difference > 0:
        max_allowed_increase = max(500, int(final_price * 0.05))  # 5% или минимум 5₽
        if price_difference > max_allowed_increase:
            logger.error(
                'Цена выросла для пользователя кэш=₽, пересчет=₽, разница=+₽ (>₽). Покупка заблокирована.',
                telegram_id=db_user.telegram_id,
                cached_total_price=cached_total_price / 100,
                final_price=final_price / 100,
                price_difference=price_difference / 100,
                max_allowed_increase=max_allowed_increase / 100,
            )
            await callback.answer(
                _ui_texts.t('SUBSCRIPTION_UI_PRICE_CHANGED', 'Цена изменилась. Пожалуйста, начните оформление заново.'),
                show_alert=True,
            )
            return
        if price_difference > 100:  # допуск 1₽
            logger.warning(
                'Небольшой рост цены для пользователя кэш=₽, пересчет=₽. Используем пересчитанную цену.',
                telegram_id=db_user.telegram_id,
                cached_total_price=cached_total_price / 100,
                final_price=final_price / 100,
            )
    elif price_difference < -100:  # цена снизилась более чем на 1₽
        logger.info(
            'Цена снизилась для пользователя кэш=₽, пересчет=₽. Применяем новую цену.',
            telegram_id=db_user.telegram_id,
            cached_total_price=cached_total_price / 100,
            final_price=final_price / 100,
        )

    # --- Logging ---
    base_price_original = details['base_price_original']
    base_price = details['base_price']
    base_discount_total = details['base_discount_total']
    base_discount_percent = details['base_discount_percent']

    logger.info('Расчет покупки подписки на дней ( мес)', data=data['period_days'], months_in_period=months_in_period)
    base_log = _ui_texts.t('SUBSCRIPTION_UI_BREAKDOWN_PERIOD', '   Период: {amount}₽').format(
        amount=base_price_original / 100
    )
    if base_discount_total and base_discount_total > 0:
        base_log += _ui_texts.t(
            'SUBSCRIPTION_UI_BREAKDOWN_DISCOUNT_ARROW', ' → {amount}₽ (скидка {percent}%: -{discount}₽)'
        ).format(amount=base_price / 100, percent=base_discount_percent, discount=base_discount_total / 100)
    logger.info(base_log)
    if details['total_traffic_price'] > 0:
        traffic_msg = _ui_texts.t(
            'SUBSCRIPTION_UI_BREAKDOWN_TRAFFIC', '   Трафик: {price}₽/мес × {months} = {total}₽'
        ).format(
            price=details['traffic_price_per_month'] / 100,
            months=months_in_period,
            total=details['total_traffic_price'] / 100,
        )
        if details['traffic_discount_total'] > 0:
            traffic_msg += _ui_texts.t('SUBSCRIPTION_UI_BREAKDOWN_DISCOUNT', ' (скидка {percent}%: -{amount}₽)').format(
                percent=details['traffic_discount_percent'], amount=details['traffic_discount_total'] / 100
            )
        logger.info(traffic_msg)
    if details['total_servers_price'] > 0:
        servers_msg = _ui_texts.t(
            'SUBSCRIPTION_UI_BREAKDOWN_SERVERS', '   Серверы: {price}₽/мес × {months} = {total}₽'
        ).format(
            price=details['servers_price_per_month'] / 100,
            months=months_in_period,
            total=details['total_servers_price'] / 100,
        )
        if details['servers_discount_total'] > 0:
            servers_msg += _ui_texts.t('SUBSCRIPTION_UI_BREAKDOWN_DISCOUNT', ' (скидка {percent}%: -{amount}₽)').format(
                percent=details['servers_discount_percent'], amount=details['servers_discount_total'] / 100
            )
        logger.info(servers_msg)
    if details['total_devices_price'] > 0:
        devices_msg = _ui_texts.t(
            'SUBSCRIPTION_UI_BREAKDOWN_DEVICES', '   Устройства: {price}₽/мес × {months} = {total}₽'
        ).format(
            price=details['devices_price_per_month'] / 100,
            months=months_in_period,
            total=details['total_devices_price'] / 100,
        )
        if details['devices_discount_total'] > 0:
            devices_msg += _ui_texts.t('SUBSCRIPTION_UI_BREAKDOWN_DISCOUNT', ' (скидка {percent}%: -{amount}₽)').format(
                percent=details['devices_discount_percent'], amount=details['devices_discount_total'] / 100
            )
        logger.info(devices_msg)
    if promo_offer_discount_value > 0:
        logger.info(
            'Промо-предложение: -₽ (%)',
            promo_offer_discount_value=promo_offer_discount_value / 100,
            promo_offer_discount_percent=promo_offer_discount_percent,
        )
    logger.info('ИТОГО: ₽', final_price=final_price / 100)

    if final_price > 0 and db_user.balance_kopeks < final_price:
        missing_kopeks = final_price - db_user.balance_kopeks
        message_text = texts.t(
            'ADDON_INSUFFICIENT_FUNDS_MESSAGE',
            (
                '⚠️ <b>Недостаточно средств</b>\n\n'
                'Стоимость услуги: {required}\n'
                'На балансе: {balance}\n'
                'Не хватает: {missing}\n\n'
                'Выберите способ пополнения. Сумма подставится автоматически.'
            ),
        ).format(
            required=texts.format_price(final_price, round_kopeks=False),
            balance=texts.format_price(db_user.balance_kopeks, round_kopeks=False),
            missing=texts.format_price(missing_kopeks, round_kopeks=False),
        )

        # Сохраняем данные корзины в Redis перед переходом к пополнению
        cart_data = {
            **data,
            'saved_cart': True,
            'missing_amount': missing_kopeks,
            'return_to_cart': True,
            'user_id': db_user.id,
        }

        await user_cart_service.save_user_cart(db_user.id, cart_data)

        await callback.message.edit_text(
            message_text,
            reply_markup=get_insufficient_balance_keyboard(
                db_user.language,
                resume_callback=resume_callback,
                amount_kopeks=missing_kopeks,
                has_saved_cart=True,  # Указываем, что есть сохраненная корзина
            ),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    purchase_completed = False
    from sqlalchemy import select

    from app.database.models import Subscription

    existing_subscription = db_user.subscription
    if existing_subscription is not None:
        existing_subscription = (
            await db.execute(
                select(Subscription)
                .where(Subscription.id == existing_subscription.id, Subscription.user_id == db_user.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
    managed_purchase = getattr(existing_subscription, 'traffic_accounting_mode', None) in ('managed', 'migrating')
    atomic_purchase = managed_purchase or bool(existing_subscription and existing_subscription.is_trial)
    purchase_language = db_user.language

    try:
        success = await subtract_user_balance(
            db,
            db_user,
            final_price,
            f'Покупка подписки на {data["period_days"]} дней',
            consume_promo_offer=promo_offer_discount_value > 0,
            mark_as_paid_subscription=True,
            commit=not atomic_purchase,
        )

        if not success:
            missing_kopeks = final_price - db_user.balance_kopeks
            message_text = texts.t(
                'ADDON_INSUFFICIENT_FUNDS_MESSAGE',
                (
                    '⚠️ <b>Недостаточно средств</b>\n\n'
                    'Стоимость услуги: {required}\n'
                    'На балансе: {balance}\n'
                    'Не хватает: {missing}\n\n'
                    'Выберите способ пополнения. Сумма подставится автоматически.'
                ),
            ).format(
                required=texts.format_price(final_price, round_kopeks=False),
                balance=texts.format_price(db_user.balance_kopeks, round_kopeks=False),
                missing=texts.format_price(missing_kopeks, round_kopeks=False),
            )

            await callback.message.edit_text(
                message_text,
                reply_markup=get_insufficient_balance_keyboard(
                    db_user.language,
                    resume_callback=resume_callback,
                    amount_kopeks=missing_kopeks,
                ),
                parse_mode='HTML',
            )
            await callback.answer()
            return

        # Multi-tariff note: confirm_purchase runs in classic (non-tariff) mode only.
        # In tariff mode, start_subscription_purchase redirects to show_tariffs_list.
        # db_user.subscription is the correct single subscription for trial conversion.
        if devices_selection_enabled:
            selected_devices = devices_selected
        else:
            selected_devices = forced_disabled_limit

        should_update_devices = selected_devices is not None

        was_trial_conversion = False
        current_time = datetime.now(UTC)

        if existing_subscription:
            logger.info('Обновляем существующую подписку пользователя', telegram_id=db_user.telegram_id)

            bonus_period = timedelta()

            if existing_subscription.is_trial:
                logger.info('Конверсия из триала в платную для пользователя', telegram_id=db_user.telegram_id)
                was_trial_conversion = True

                trial_duration = (current_time - existing_subscription.start_date).days

                if should_carry_trial_remaining_days() and existing_subscription.end_date:
                    remaining_trial_delta = existing_subscription.end_date - current_time
                    if remaining_trial_delta.total_seconds() > 0:
                        bonus_period = remaining_trial_delta
                        logger.info(
                            'Добавляем оставшееся время триала к новой подписке пользователя',
                            bonus_period=bonus_period,
                            telegram_id=db_user.telegram_id,
                        )

                try:
                    from app.database.crud.subscription_conversion import create_subscription_conversion

                    await create_subscription_conversion(
                        db=db,
                        user_id=db_user.id,
                        trial_duration_days=trial_duration,
                        payment_method='balance',
                        first_payment_amount_kopeks=final_price,
                        first_paid_period_days=period_days,
                        commit=not atomic_purchase,
                    )
                    logger.info(
                        'Записана конверсия: дн. триал → дн. платная за ₽',
                        trial_duration=trial_duration,
                        period_days=period_days,
                        final_price=final_price / 100,
                    )
                except Exception as conversion_error:
                    logger.error('Ошибка записи конверсии', conversion_error=conversion_error)

            # Оверлей грейса, осевший в подписке (v4.10–4.11), — не её срок и не её
            # серверы: вернуть до расчёта (страны по умолчанию берутся из подписки).
            from app.services.grace_access_echo import undo_grace_overlay_echo

            await undo_grace_overlay_echo(db, existing_subscription)
            existing_subscription.is_trial = False
            if was_trial_conversion:
                # is_trial сбрасывается и при обычном продлении платной подписки —
                # дефолт автоплатежа вешаем на флаг конверсии, чтобы не затереть
                # выбор пользователя.
                apply_trial_conversion_defaults(existing_subscription)
            existing_subscription.status = SubscriptionStatus.ACTIVE.value
            existing_subscription.traffic_limit_gb = final_traffic_gb
            if should_update_devices:
                existing_subscription.device_limit = selected_devices
            # Проверяем, что при обновлении существующей подписки есть хотя бы одна страна
            selected_countries = data.get('countries')
            if not selected_countries:
                # Иногда после возврата к оформлению из сохраненной корзины список стран не передается.
                # В таком случае повторно используем текущие подключенные страны подписки.
                selected_countries = existing_subscription.connected_squads or []
                if selected_countries:
                    data['countries'] = selected_countries  # чтобы далее использовать фактический список стран

            if not selected_countries:
                texts = get_texts(db_user.language)
                await callback.message.edit_text(
                    texts.t(
                        'COUNTRIES_MINIMUM_REQUIRED',
                        '❌ Нельзя отключить все страны. Должна быть подключена хотя бы одна страна.',
                    ),
                    reply_markup=get_back_keyboard(db_user.language),
                )
                await callback.answer()
                return

            existing_subscription.connected_squads = selected_countries

            # Платную подписку продлеваем от даты окончания; триал — от now,
            # поскольку разрешённый остаток уже учтён в bonus_period.
            extension_base_date = current_time
            if (
                not was_trial_conversion
                and existing_subscription.end_date
                and existing_subscription.end_date > current_time
            ):
                extension_base_date = existing_subscription.end_date
            else:
                existing_subscription.start_date = current_time

            existing_subscription.end_date = extension_base_date + timedelta(days=period_days) + bonus_period
            existing_subscription.pending_panel_expire_at = existing_subscription.end_date
            existing_subscription.updated_at = current_time

            existing_subscription.traffic_used_gb = 0.0

            if atomic_purchase:
                transaction = await create_transaction(
                    db=db,
                    user_id=db_user.id,
                    type=TransactionType.SUBSCRIPTION_PAYMENT,
                    amount_kopeks=final_price,
                    description=f'Подписка на {period_days} дней ({months_in_period} мес)',
                    commit=False,
                )
                if managed_purchase:
                    from app.services.traffic_base_grant_service import stage_paid_base_grant

                    await stage_paid_base_grant(
                        db, existing_subscription, operation_key=f'classic-purchase:{transaction.id}'
                    )

            await db.commit()
            await db.refresh(existing_subscription)
            subscription = existing_subscription

        else:
            logger.info('Создаем новую подписку для пользователя', telegram_id=db_user.telegram_id)
            default_device_limit = getattr(settings, 'DEFAULT_DEVICE_LIMIT', 1)
            resolved_device_limit = selected_devices

            if resolved_device_limit is None:
                if devices_selection_enabled:
                    resolved_device_limit = default_device_limit
                elif forced_disabled_limit is not None:
                    resolved_device_limit = forced_disabled_limit
                else:
                    resolved_device_limit = default_device_limit

            if resolved_device_limit is None and devices_selection_enabled:
                resolved_device_limit = default_device_limit

            # Проверяем, что для новой подписки также есть хотя бы одна страна, если пользователь проходит через интерфейс стран
            new_subscription_countries = data.get('countries')
            if not new_subscription_countries:
                # Проверяем, была ли это покупка через интерфейс стран, и если да, то требуем хотя бы одну страну
                # Если в данных явно указано, что это интерфейс стран, или есть другие признаки - требуем страну
                # Для упрощения - проверим, что страна обязательна, если идет через UI стран
                texts = get_texts(db_user.language)
                await callback.message.edit_text(
                    texts.t(
                        'COUNTRIES_MINIMUM_REQUIRED',
                        '❌ Нельзя отключить все страны. Должна быть подключена хотя бы одна страна.',
                    ),
                    reply_markup=get_back_keyboard(db_user.language),
                )
                await callback.answer()
                return

            subscription = await create_paid_subscription_with_traffic_mode(
                db=db,
                user_id=db_user.id,
                duration_days=period_days,
                device_limit=resolved_device_limit,
                connected_squads=new_subscription_countries,
                traffic_gb=final_traffic_gb,
            )

        if atomic_purchase:
            from app.database.crud.transaction import emit_transaction_side_effects

            await emit_transaction_side_effects(
                db,
                transaction,
                amount_kopeks=final_price,
                user_id=db_user.id,
                type=TransactionType.SUBSCRIPTION_PAYMENT,
                description=f'Подписка на {period_days} дней ({months_in_period} мес)',
            )

        from app.database.crud.server_squad import add_user_to_servers, get_server_ids_by_uuids
        from app.database.crud.subscription import add_subscription_servers

        server_ids = await get_server_ids_by_uuids(db, data.get('countries', []))

        if server_ids:
            await add_subscription_servers(db, subscription, server_ids, server_prices)
            await add_user_to_servers(db, server_ids)

            logger.info('Сохранены цены серверов за весь период', server_prices=server_prices)

        await db.refresh(db_user)

        subscription_service = SubscriptionService()
        # При покупке подписки ВСЕГДА сбрасываем трафик в панели
        if settings.is_multi_tariff_enabled():
            _should_create = not subscription.remnawave_id
        else:
            _should_create = not getattr(db_user, 'remnawave_id', None)

        if _should_create:
            remnawave_user = await subscription_service.create_remnawave_user(
                db,
                subscription,
                reset_traffic=True,
                reset_reason='покупка подписки',
            )
        else:
            remnawave_user = await subscription_service.update_remnawave_user(
                db,
                subscription,
                reset_traffic=True,
                reset_reason='покупка подписки',
                sync_squads=True,
            )

        if not remnawave_user:
            logger.error('Не удалось создать/обновить RemnaWave пользователя', telegram_id=db_user.telegram_id)
            try:
                remnawave_user = await subscription_service.create_remnawave_user(
                    db,
                    subscription,
                    reset_traffic=True,
                    reset_reason='покупка подписки (повторная попытка)',
                )
            except Exception as retry_error:
                logger.error('Повторная попытка создания RemnaWave пользователя не удалась', error=retry_error)
                from app.services.remnawave_retry_queue import remnawave_retry_queue

                remnawave_retry_queue.enqueue(
                    subscription_id=subscription.id,
                    user_id=db_user.id,
                    action='create',
                )

        if not atomic_purchase:
            transaction = await create_transaction(
                db=db,
                user_id=db_user.id,
                type=TransactionType.SUBSCRIPTION_PAYMENT,
                amount_kopeks=final_price,
                description=f'Подписка на {period_days} дней ({months_in_period} мес)',
            )

        try:
            notification_service = AdminNotificationService(callback.bot)
            await notification_service.send_subscription_purchase_notification(
                db,
                db_user,
                subscription,
                transaction,
                period_days,
                was_trial_conversion,
                purchase_type='renewal' if existing_subscription else 'first_purchase',
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления о покупке', error=e)

        await db.refresh(db_user)
        await db.refresh(subscription)

        subscription_link = get_display_subscription_link(subscription)
        hide_subscription_link = settings.should_hide_subscription_link()

        discount_note = ''
        if promo_offer_discount_value > 0:
            discount_note = texts.t(
                'SUBSCRIPTION_PROMO_DISCOUNT_NOTE',
                '⚡ Доп. скидка {percent}%: -{amount}',
            ).format(
                percent=promo_offer_discount_percent,
                amount=texts.format_price(promo_offer_discount_value),
            )

        if remnawave_user and subscription_link:
            if settings.is_happ_cryptolink_mode():
                success_text = (
                    f'{texts.SUBSCRIPTION_PURCHASED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_HAPP_LINK_PROMPT',
                        '🔒 Ссылка на подписку создана. Нажмите кнопку "Подключиться" ниже, чтобы открыть её в Happ.',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            elif hide_subscription_link:
                success_text = (
                    f'{texts.SUBSCRIPTION_PURCHASED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_LINK_HIDDEN_NOTICE',
                        'ℹ️ Ссылка подписки доступна по кнопкам ниже или в разделе "Моя подписка".',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            else:
                import_link_section = texts.t(
                    'SUBSCRIPTION_IMPORT_LINK_SECTION',
                    '🔗 <b>Ваша ссылка для импорта в VPN приложение:</b>\\n<code>{subscription_url}</code>',
                ).format(subscription_url=subscription_link)

                success_text = (
                    f'{texts.SUBSCRIPTION_PURCHASED}\n\n'
                    f'{import_link_section}\n\n'
                    f'{texts.t("SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT", "📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве")}'
                )

            if discount_note:
                success_text = f'{success_text}\n\n{discount_note}'

            connect_mode = settings.CONNECT_BUTTON_MODE

            if connect_mode == 'miniapp_subscription':
                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                web_app=types.WebAppInfo(url=subscription_link),
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                                callback_data='back_to_menu',
                            )
                        ],
                    ]
                )
            elif connect_mode == 'miniapp_custom':
                if not settings.MINIAPP_CUSTOM_URL:
                    await callback.answer(
                        texts.t(
                            'CUSTOM_MINIAPP_URL_NOT_SET',
                            '⚠ Кастомная ссылка для мини-приложения не настроена',
                        ),
                        show_alert=True,
                    )
                    return

                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                web_app=types.WebAppInfo(url=settings.MINIAPP_CUSTOM_URL),
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                                callback_data='back_to_menu',
                            )
                        ],
                    ]
                )
            elif connect_mode == 'link':
                rows = [
                    [InlineKeyboardButton(text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'), url=subscription_link)]
                ]
                happ_row = get_happ_download_button_row(texts)
                if happ_row:
                    rows.append(happ_row)
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'), callback_data='back_to_menu'
                        )
                    ]
                )
                connect_keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
            elif connect_mode == 'happ_cryptolink':
                rows = [
                    [
                        InlineKeyboardButton(
                            text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                            callback_data='open_subscription_link',
                        )
                    ]
                ]
                happ_row = get_happ_download_button_row(texts)
                if happ_row:
                    rows.append(happ_row)
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'), callback_data='back_to_menu'
                        )
                    ]
                )
                connect_keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
            else:
                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'), callback_data='subscription_connect'
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                                callback_data='back_to_menu',
                            )
                        ],
                    ]
                )

            await callback.message.edit_text(
                success_text,
                reply_markup=add_subscription_mirror_selector(connect_keyboard, subscription, db_user.language),
                parse_mode='HTML',
            )
        else:
            purchase_text = texts.SUBSCRIPTION_PURCHASED
            if discount_note:
                purchase_text = f'{purchase_text}\n\n{discount_note}'
            await callback.message.edit_text(
                texts.t(
                    'SUBSCRIPTION_LINK_GENERATING_NOTICE',
                    "{purchase_text}\n\nСсылка генерируется, перейдите в раздел 'Моя подписка' через несколько секунд.",
                ).format(purchase_text=purchase_text),
                reply_markup=get_back_keyboard(db_user.language),
            )

        purchase_completed = True
        logger.info(
            'Пользователь купил подписку на дней за ₽',
            telegram_id=db_user.telegram_id,
            data=data['period_days'],
            final_price=final_price / 100,
        )

    except asyncio.CancelledError:
        if atomic_purchase:
            await db.rollback()
        raise
    except Exception as e:
        if atomic_purchase:
            await db.rollback()
        logger.error('Ошибка покупки подписки', error=e)
        await callback.message.edit_text(texts.ERROR, reply_markup=get_back_keyboard(purchase_language))

    if purchase_completed:
        await clear_subscription_checkout_draft(db_user.id)

    await state.clear()
    await callback.answer()


async def resume_subscription_checkout(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
):
    texts = get_texts(db_user.language)

    draft = await get_subscription_checkout_draft(db_user.id)

    if not draft:
        await callback.answer(texts.NO_SAVED_SUBSCRIPTION_ORDER, show_alert=True)
        return

    try:
        summary_text, prepared_data = await _prepare_subscription_summary(db_user, draft, texts)
    except ValueError as exc:
        logger.error(
            'Ошибка восстановления заказа подписки для пользователя', telegram_id=db_user.telegram_id, error=exc
        )
        await clear_subscription_checkout_draft(db_user.id)
        await callback.answer(texts.NO_SAVED_SUBSCRIPTION_ORDER, show_alert=True)
        return

    await state.set_data(prepared_data)
    await state.set_state(SubscriptionStates.confirming_purchase)
    await save_subscription_checkout_draft(db_user.id, prepared_data)

    await callback.message.edit_text(
        summary_text,
        reply_markup=get_subscription_confirm_keyboard(db_user.language),
        parse_mode='HTML',
    )

    await callback.answer()


async def create_paid_subscription_with_traffic_mode(
    db: AsyncSession,
    user_id: int,
    duration_days: int,
    device_limit: int | None,
    connected_squads: list[str],
    traffic_gb: int | None = None,
):
    from app.config import settings

    if traffic_gb is None:
        if settings.is_traffic_fixed():
            traffic_limit_gb = settings.get_fixed_traffic_limit()
        else:
            traffic_limit_gb = 0
    else:
        traffic_limit_gb = traffic_gb

    create_kwargs = dict(
        db=db,
        user_id=user_id,
        duration_days=duration_days,
        traffic_limit_gb=traffic_limit_gb,
        connected_squads=connected_squads,
        update_server_counters=False,
    )

    if device_limit is not None:
        create_kwargs['device_limit'] = device_limit

    subscription = await create_paid_subscription(**create_kwargs)

    logger.info(
        '📋 Создана подписка с трафиком: ГБ (режим: )',
        traffic_limit_gb=traffic_limit_gb,
        TRAFFIC_SELECTION_MODE=settings.TRAFFIC_SELECTION_MODE,
    )

    return subscription


async def handle_subscription_settings(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    # Проверяем, доступно ли сообщение для редактирования
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return

    texts = get_texts(db_user.language)

    if settings.is_multi_tariff_enabled():
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_SETTINGS_MY_SUBSCRIPTIONS', 'Настройки доступны через "Мои подписки"'),
            show_alert=True,
        )
        return

    subscription = db_user.subscription

    # Получаем тариф подписки если есть
    tariff = None
    if subscription and subscription.tariff_id:
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, subscription.tariff_id)

    if not subscription or subscription.is_trial:
        await callback.answer(
            texts.t(
                'SUBSCRIPTION_SETTINGS_PAID_ONLY',
                '⚠️ Настройки доступны только для платных подписок',
            ),
            show_alert=True,
        )
        return

    show_devices = settings.is_devices_selection_enabled()

    if show_devices:
        devices_used = await get_current_devices_count(db_user)
    else:
        devices_used = 0

    settings_template = texts.t(
        'SUBSCRIPTION_SETTINGS_OVERVIEW',
        (
            '⚙️ <b>Настройки подписки</b>\n\n'
            '📊 <b>Текущие параметры:</b>\n'
            '🌐 Стран: {countries_count}\n'
            '📈 Трафик: {traffic_used} / {traffic_limit}\n'
            '📱 Устройства: {devices_used} / {devices_limit}\n\n'
            'Выберите что хотите изменить:'
        ),
    )

    if not show_devices:
        settings_template = settings_template.replace(
            '\n📱 Устройства: {devices_used} / {devices_limit}',
            '',
        )

    devices_limit_display = Texts.format_device_limit(subscription.device_limit)

    settings_text = settings_template.format(
        countries_count=len(subscription.connected_squads or []),
        traffic_used=texts.format_traffic(subscription.traffic_used_gb, is_limit=False),
        traffic_limit=texts.format_traffic(subscription.traffic_limit_gb, is_limit=True),
        devices_used=devices_used,
        devices_limit=devices_limit_display,
    )

    show_countries = await _should_show_countries_management(db_user)

    await callback.message.edit_text(
        settings_text,
        reply_markup=get_updated_subscription_settings_keyboard(
            db_user.language,
            show_countries,
            tariff=tariff,
            subscription=subscription,
            is_legacy_subscription=_legacy_subscription(subscription),
        ),
        parse_mode='HTML',
    )
    await callback.answer()


async def clear_saved_cart(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    # Очищаем как FSM, так и Redis.
    # NOTE: Intentionally deletes ALL carts (global + per-subscription cascade)
    # because this is an explicit user action ("clear my cart").  In multi-tariff
    # mode the user expects a full reset, not per-subscription cleanup.
    await state.clear()
    await user_cart_service.delete_user_cart(db_user.id)

    from app.handlers.menu import show_main_menu

    await show_main_menu(callback, db_user, db)

    await callback.answer(
        get_texts(getattr(db_user, 'language', None)).t('SUBSCRIPTION_UI_CART_CLEARED', '🗑️ Корзина очищена')
    )


# ============== ХЕНДЛЕР ПАУЗЫ СУТОЧНОЙ ПОДПИСКИ ==============


async def handle_toggle_daily_subscription_pause(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """Переключает паузу суточной подписки."""
    from app.database.crud.subscription import toggle_daily_subscription_pause
    from app.database.crud.tariff import get_tariff_by_id

    texts = get_texts(db_user.language)

    if settings.is_multi_tariff_enabled():
        await callback.answer(
            texts.t(
                'DAILY_PAUSE_MULTI_TARIFF_REDIRECT',
                'Управление суточными подписками доступно через "Мои подписки"',
            ),
            show_alert=True,
        )
        return

    subscription = db_user.subscription

    if not subscription:
        await callback.answer(texts.t('NO_SUBSCRIPTION_ERROR', '❌ У вас нет активной подписки'), show_alert=True)
        return

    from app.database.crud.user import lock_user_for_pricing
    from app.services.traffic_purchase_service import lock_daily_accounting_subscription

    try:
        subscription = await lock_daily_accounting_subscription(db, subscription, db_user.id)
    except ValueError as error:
        await db.rollback()
        await callback.answer(str(error), show_alert=True)
        return
    db_user = await lock_user_for_pricing(db, db_user.id)
    managed = subscription.traffic_accounting_mode == 'managed'
    if subscription.is_trial:
        await callback.answer('Subscription renewal is unavailable', show_alert=True)
        return

    # Проверяем что это суточный тариф
    tariff = None
    if subscription.tariff_id:
        tariff = await get_tariff_by_id(db, subscription.tariff_id)

    if not tariff or not getattr(tariff, 'is_daily', False):
        await callback.answer(
            texts.t('NOT_DAILY_TARIFF_ERROR', '❌ Эта функция доступна только для суточных тарифов'), show_alert=True
        )
        return

    # Прикрепляем тариф к подписке для CRUD функций
    subscription.tariff = tariff

    # Определяем, нужно ли возобновление: пауза пользователя ИЛИ остановка системой (disabled/expired)
    from app.database.models import SubscriptionStatus

    was_paused = getattr(subscription, 'is_daily_paused', False)
    is_inactive = subscription.status in (
        SubscriptionStatus.DISABLED.value,
        SubscriptionStatus.EXPIRED.value,
        SubscriptionStatus.LIMITED.value,
    )
    needs_resume = was_paused or is_inactive
    if needs_resume and db_user.restriction_subscription:
        await callback.answer('Subscription renewal is unavailable', show_alert=True)
        return
    if needs_resume and subscription.panel_disabled_at is not None:
        # Отключённую из панели подписку бот не включит (Subscription.panel_disabled_at):
        # отказываем до списания, иначе деньги ушли бы, а доступ не вернулся.
        await callback.answer(
            texts.t(
                'DAILY_RESUME_PANEL_DISABLED',
                '❌ Подписка отключена администратором. Возобновить её сейчас нельзя — обратитесь в поддержку.',
            ),
            show_alert=True,
        )
        return

    # При возобновлении проверяем баланс
    if needs_resume:
        from app.database.crud.user import lock_user_for_pricing
        from app.services.pricing_engine import PricingEngine

        db_user = await lock_user_for_pricing(db, db_user.id)
        daily_price = PricingEngine.daily_subscription_price(subscription, tariff, db_user)
        if daily_price > 0 and db_user.balance_kopeks < daily_price:
            await callback.answer(
                texts.t(
                    'INSUFFICIENT_BALANCE_FOR_RESUME',
                    texts.t(
                        'SUBSCRIPTION_UI_RESUME_INSUFFICIENT',
                        '❌ Недостаточно средств для возобновления. Требуется: {amount}',
                    ).format(amount=settings.format_price(daily_price)),
                ),
                show_alert=True,
            )
            return

    if needs_resume:
        resume_transaction = None
        # Списываем суточную оплату ДО активации (чтобы не было бесплатного дня)
        if daily_price > 0 and is_inactive:
            from app.database.crud.user import subtract_user_balance

            deducted = await subtract_user_balance(
                db,
                db_user,
                daily_price,
                f'Суточная оплата тарифа «{tariff.name}» (возобновление)',
                mark_as_paid_subscription=True,
                commit=not managed,
            )
            if not deducted:
                await callback.answer(
                    texts.t(
                        'INSUFFICIENT_BALANCE_FOR_RESUME',
                        texts.t(
                            'SUBSCRIPTION_UI_RESUME_INSUFFICIENT',
                            '❌ Недостаточно средств для возобновления. Требуется: {amount}',
                        ).format(amount=settings.format_price(daily_price)),
                    ),
                    show_alert=True,
                )
                return

            from app.database.crud.transaction import create_transaction
            from app.database.models import TransactionType

            try:
                resume_transaction = await create_transaction(
                    db=db,
                    user_id=db_user.id,
                    type=TransactionType.SUBSCRIPTION_PAYMENT,
                    amount_kopeks=daily_price,
                    description=f'Суточная оплата тарифа «{tariff.name}» (возобновление)',
                    commit=not managed,
                )
            except Exception as tx_error:
                if managed:
                    raise
                logger.warning('Не удалось создать транзакцию при возобновлении', error=tx_error)

        # Принудительный resume: снимаем паузу + восстанавливаем статус ACTIVE
        from app.database.crud.subscription import resume_daily_subscription

        was_limited = subscription.status == SubscriptionStatus.LIMITED.value
        subscription = await resume_daily_subscription(db, subscription, commit=not managed)
        if managed:
            from app.services.traffic_purchase_service import stage_daily_resume_grant

            if is_inactive:
                await stage_daily_resume_grant(db, subscription, tariff, resume_transaction)
            await db.commit()
            await db.refresh(subscription)
            if resume_transaction is not None:
                from app.database.crud.transaction import emit_transaction_side_effects

                await emit_transaction_side_effects(
                    db,
                    resume_transaction,
                    amount_kopeks=daily_price,
                    user_id=db_user.id,
                    type=TransactionType.SUBSCRIPTION_PAYMENT,
                    description=resume_transaction.description,
                )
        message = texts.t('DAILY_SUBSCRIPTION_RESUMED', '▶️ Подписка возобновлена!')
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
                    await db.commit()
                    await db.refresh(subscription)
        except Exception as sq_err:
            logger.warning('Не удалось восстановить connected_squads', error=sq_err)

        # Синхронизируем с Remnawave - активируем пользователя
        try:
            from app.services.subscription_service import SubscriptionService
            from app.services.traffic_reset_policy import lift_panel_traffic_limit, should_reset_traffic_on_daily_charge

            # Возобновление после остановки системой списывает суточную оплату —
            # обнуление счётчика решает та же политика, что и в ночном списании,
            # а не жёсткая константа. Снятие своей паузы оплатой не является.
            reset_traffic = not managed and is_inactive and should_reset_traffic_on_daily_charge(tariff)
            reset_reason = 'суточное списание (возобновление)' if reset_traffic else None

            subscription_service = SubscriptionService()
            # В multi-tariff панельная идентичность живёт на подписке, а
            # User.remnawave_id не заполняется вовсе. Гейт только по User здесь
            # означал бы новый панельный дубль на каждом возобновлении.
            _panel_user_id = (
                subscription.remnawave_id
                if settings.is_multi_tariff_enabled() and subscription.remnawave_id
                else getattr(db_user, 'remnawave_id', None)
            )
            if _panel_user_id:
                await subscription_service.update_remnawave_user(
                    db,
                    subscription,
                    reset_traffic=reset_traffic,
                    reset_reason=reset_reason,
                    sync_squads=True,
                )
            else:
                await subscription_service.create_remnawave_user(
                    db,
                    subscription,
                    reset_traffic=reset_traffic,
                    reset_reason=reset_reason,
                )
                # POST может игнорировать activeInternalSquads — отправляем PATCH
                await db.refresh(db_user)
                _panel_user_id = (
                    subscription.remnawave_id
                    if settings.is_multi_tariff_enabled() and subscription.remnawave_id
                    else getattr(db_user, 'remnawave_id', None)
                )
                if _panel_user_id and subscription.connected_squads:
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

            if reset_traffic:
                # Счётчик бота ведут по данным панели, но до ближайшего прохода
                # мониторинга он показывал бы исчерпанный трафик.
                subscription.traffic_used_gb = 0.0
                await db.commit()
                if was_limited:
                    # PATCH сам по себе статус «трафик исчерпан» не снимает.
                    await lift_panel_traffic_limit(db, subscription, service=subscription_service)
            logger.info(
                '✅ Синхронизировано с Remnawave после возобновления суточной подписки', subscription_id=subscription.id
            )
        except Exception as e:
            logger.error('Ошибка синхронизации с Remnawave при возобновлении', error=e)
            from app.services.remnawave_retry_queue import remnawave_retry_queue

            remnawave_retry_queue.enqueue(
                subscription_id=subscription.id,
                user_id=db_user.id,
                action='update',
            )

        # Отправляем уведомление администраторам о возобновлении суточной подписки
        if resume_transaction is not None:
            try:
                from app.services.admin_notification_service import AdminNotificationService

                if getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False) and settings.BOT_TOKEN:
                    notification_service = AdminNotificationService(callback.bot)
                    await notification_service.send_subscription_purchase_notification(
                        db=db,
                        user=db_user,
                        subscription=subscription,
                        transaction=resume_transaction,
                        period_days=1,
                        was_trial_conversion=False,
                        amount_kopeks=daily_price,
                        purchase_type='renewal',
                    )
            except Exception as notif_err:
                logger.error('Не удалось отправить уведомление администраторам при возобновлении', error=notif_err)
    else:
        # Подписка активна, ставим на паузу
        subscription = await toggle_daily_subscription_pause(db, subscription)
        message = texts.t('DAILY_SUBSCRIPTION_PAUSED', '⏸️ Подписка приостановлена!')

    await callback.answer(message, show_alert=True)

    # Возвращаемся в меню подписки - вызываем show_subscription_info
    await db.refresh(db_user)
    await show_subscription_info(callback, db_user, db)


# ============== ХЕНДЛЕРЫ ПЛАТНОГО ТРИАЛА ==============


@error_handler
async def handle_trial_pay_with_balance(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """Обрабатывает оплату триала с баланса."""
    from app.services.trial_activation_service import get_trial_activation_charge_amount

    texts = get_texts(db_user.language)

    # Проверяем права на триал
    # PENDING триальные подписки не считаются - пользователь может повторить оплату
    # Multi-tariff note: trial eligibility is "has any subscription", so checking
    # db_user.subscription (first active/most recent) is correct in all modes.
    if db_user.is_trial_already_used():
        await callback.message.edit_text(texts.TRIAL_ALREADY_USED, reply_markup=get_back_keyboard(db_user.language))
        await callback.answer()
        return

    trial_price_kopeks = get_trial_activation_charge_amount()
    if trial_price_kopeks <= 0:
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_TRIAL_FREE', '❌ Ошибка: триал бесплатный'),
            show_alert=True,
        )
        return

    user_balance_kopeks = getattr(db_user, 'balance_kopeks', 0) or 0
    if user_balance_kopeks < trial_price_kopeks:
        topup_needed_kopeks = trial_price_kopeks - user_balance_kopeks
        await callback.answer(
            texts.t(
                'INSUFFICIENT_BALANCE',
                '❌ Недостаточно средств на балансе. Пополните баланс на {amount} и попробуйте снова.',
            ).format(amount=settings.format_price(topup_needed_kopeks)),
            show_alert=True,
        )
        return

    if settings.is_tariffs_mode():
        from app.services.checkout_squad_validation import (
            CheckoutSquadsUnavailableError,
            validate_trial_checkout_squads,
        )

        try:
            await validate_trial_checkout_squads(db)
        except CheckoutSquadsUnavailableError as error:
            await callback.answer(texts.t('TARIFF_SERVERS_UNAVAILABLE', error.message), show_alert=True)
            return

    # Списываем с баланса
    success = await subtract_user_balance(
        db,
        db_user,
        trial_price_kopeks,
        texts.t('TRIAL_PAYMENT_DESCRIPTION', 'Оплата пробной подписки'),
        mark_as_paid_subscription=True,
    )

    if not success:
        await callback.answer(texts.t('PAYMENT_FAILED', '❌ Не удалось списать средства'), show_alert=True)
        return

    # Создаём транзакцию для учёта списания за триал
    trial_description = texts.t('TRIAL_PAYMENT_DESCRIPTION', 'Оплата пробной подписки')
    await create_transaction(
        db,
        user_id=db_user.id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        amount_kopeks=trial_price_kopeks,
        description=trial_description,
        payment_method=PaymentMethod.BALANCE,
    )

    await db.refresh(db_user)

    # Сохраняем ID до начала транзакции (на случай detached session)
    user_id_snapshot = db_user.id

    # Создаем триальную подписку
    subscription: Subscription | None = None
    remnawave_user = None

    try:
        forced_devices = None
        if not settings.is_devices_selection_enabled():
            forced_devices = settings.get_disabled_mode_device_limit()

        # Получаем параметры из триального тарифа (аналогично бесплатному триалу)
        trial_tariff = None
        trial_traffic_limit = None
        trial_device_limit = forced_devices
        trial_squads = None
        tariff_id_for_trial = None
        trial_duration = None

        if settings.is_tariffs_mode():
            try:
                from app.database.crud.tariff import get_tariff_by_id as _get_tariff, get_trial_tariff

                trial_tariff = await get_trial_tariff(db)
                if not trial_tariff:
                    trial_tariff_id = settings.get_trial_tariff_id()
                    if trial_tariff_id > 0:
                        trial_tariff = await _get_tariff(db, trial_tariff_id)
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
                        'Платный триал с баланса: используем тариф',
                        trial_tariff_name=trial_tariff.name,
                        trial_tariff_id=trial_tariff.id,
                    )
            except Exception as e:
                logger.error('Ошибка получения триального тарифа для платного триала', error=e)

        # No trial tariff configured, use the legacy random trial squad fallback.
        if not trial_squads:
            from app.database.crud.server_squad import get_random_trial_squad_uuid

            trial_squad_uuid = await get_random_trial_squad_uuid(db)
            trial_squads = [trial_squad_uuid] if trial_squad_uuid else []

        subscription = await create_trial_subscription(
            db,
            db_user.id,
            duration_days=trial_duration,
            device_limit=trial_device_limit,
            traffic_limit_gb=trial_traffic_limit,
            connected_squads=trial_squads,
            tariff_id=tariff_id_for_trial,
        )

        await db.refresh(db_user)

        subscription_service = SubscriptionService()
        try:
            remnawave_user = await subscription_service.create_remnawave_user(
                db,
                subscription,
            )
        except RemnaWaveConfigurationError as error:
            logger.error('RemnaWave update skipped due to configuration error', error=error)
            # Откатываем подписку и возвращаем деньги
            await rollback_trial_subscription_activation(db, subscription)
            from app.database.crud.user import add_user_balance

            await add_user_balance(
                db,
                db_user,
                trial_price_kopeks,
                texts.t('TRIAL_REFUND_DESCRIPTION', 'Возврат за неудачную активацию триала'),
                transaction_type=TransactionType.REFUND,
            )
            await db.refresh(db_user)

            await callback.message.edit_text(
                texts.t(
                    'TRIAL_PROVISIONING_FAILED',
                    'Не удалось завершить активацию триала. Средства возвращены на баланс.',
                ),
                reply_markup=get_back_keyboard(db_user.language),
            )
            await callback.answer()
            return
        except Exception as error:
            logger.error(
                'Failed to create RemnaWave user for trial subscription',
                getattr=getattr(subscription, 'id', '<unknown>'),
                error=error,
            )
            # Откатываем подписку и возвращаем деньги
            await rollback_trial_subscription_activation(db, subscription)
            from app.database.crud.user import add_user_balance

            await add_user_balance(
                db,
                db_user,
                trial_price_kopeks,
                texts.t('TRIAL_REFUND_DESCRIPTION', 'Возврат за неудачную активацию триала'),
                transaction_type=TransactionType.REFUND,
            )
            await db.refresh(db_user)

            await callback.message.edit_text(
                texts.t(
                    'TRIAL_PROVISIONING_FAILED',
                    'Не удалось завершить активацию триала. Средства возвращены на баланс.',
                ),
                reply_markup=get_back_keyboard(db_user.language),
            )
            await callback.answer()
            return

        # Отправляем уведомление админам
        try:
            notification_service = AdminNotificationService(callback.bot)
            await notification_service.send_trial_activation_notification(
                db,
                db_user,
                subscription,
                charged_amount_kopeks=trial_price_kopeks,
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления о триале', error=e)

        # Показываем успешное сообщение с ссылкой
        subscription_link = get_display_subscription_link(subscription)
        hide_subscription_link = settings.should_hide_subscription_link()

        payment_note = '\n\n' + texts.t(
            'TRIAL_PAYMENT_CHARGED_NOTE',
            '💳 С вашего баланса списано {amount}.',
        ).format(amount=settings.format_price(trial_price_kopeks))

        if remnawave_user and subscription_link:
            if settings.is_happ_cryptolink_mode():
                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_HAPP_LINK_PROMPT',
                        '🔒 Ссылка на подписку создана. Нажмите кнопку "Подключиться" ниже, чтобы открыть её в Happ.',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            elif hide_subscription_link:
                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_LINK_HIDDEN_NOTICE',
                        'ℹ️ Ссылка подписки доступна по кнопкам ниже или в разделе "Моя подписка".',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            else:
                subscription_import_link = texts.t(
                    'SUBSCRIPTION_IMPORT_LINK_SECTION',
                    '🔗 <b>Ваша ссылка для импорта в VPN приложение:</b>\n<code>{subscription_url}</code>',
                ).format(subscription_url=subscription_link)

                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    f'{subscription_import_link}\n\n'
                    f'{texts.t("SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT", "📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве")}'
                )

            trial_success_text += payment_note

            connect_mode = settings.CONNECT_BUTTON_MODE
            connect_keyboard = _build_trial_success_keyboard(texts, subscription_link, connect_mode)

            await callback.message.edit_text(
                trial_success_text,
                reply_markup=add_subscription_mirror_selector(connect_keyboard, subscription, db_user.language),
                parse_mode='HTML',
            )
        else:
            trial_success_text = texts.t(
                'SUBSCRIPTION_UI_LINK_GENERATING',
                "{message}\n\n⚠️ Ссылка генерируется, попробуйте перейти в раздел 'Моя подписка' через несколько секунд.",
            ).format(message=texts.TRIAL_ACTIVATED)
            trial_success_text += payment_note

            await callback.message.edit_text(
                trial_success_text,
                reply_markup=get_back_keyboard(db_user.language),
                parse_mode='HTML',
            )

        await callback.answer()

    except Exception as error:
        logger.error(
            'Unexpected error during paid trial activation for user', user_id_snapshot=user_id_snapshot, error=error
        )
        # Откатываем сессию чтобы очистить PendingRollbackError
        try:
            await db.rollback()
        except Exception:
            pass

        # Пытаемся вернуть деньги
        try:
            from app.database.crud.user import add_user_balance

            await add_user_balance(
                db,
                db_user,
                trial_price_kopeks,
                texts.t('TRIAL_REFUND_DESCRIPTION', 'Возврат за неудачную активацию триала'),
                transaction_type=TransactionType.REFUND,
            )
            await db.refresh(db_user)
        except Exception as refund_error:
            logger.error(
                'Failed to refund trial payment for user', user_id_snapshot=user_id_snapshot, refund_error=refund_error
            )

        await callback.message.edit_text(
            texts.t(
                'TRIAL_ACTIVATION_ERROR',
                '❌ Произошла ошибка при активации триала. Средства возвращены на баланс.',
            ),
            reply_markup=get_back_keyboard(db_user.language),
        )
        await callback.answer()


def _build_trial_success_keyboard(texts, subscription_link: str, connect_mode: str) -> InlineKeyboardMarkup:
    """Создает клавиатуру успешной активации триала."""

    if connect_mode == 'miniapp_subscription':
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                        web_app=types.WebAppInfo(url=subscription_link),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                        callback_data='back_to_menu',
                    )
                ],
            ]
        )
    if connect_mode == 'miniapp_custom':
        if not settings.MINIAPP_CUSTOM_URL:
            return get_back_keyboard(texts.language if hasattr(texts, 'language') else 'ru')

        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                        web_app=types.WebAppInfo(url=settings.MINIAPP_CUSTOM_URL),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                        callback_data='back_to_menu',
                    )
                ],
            ]
        )
    if connect_mode == 'link':
        rows = [
            [
                InlineKeyboardButton(
                    text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                    url=subscription_link,
                )
            ]
        ]
        happ_row = get_happ_download_button_row(texts)
        if happ_row:
            rows.append(happ_row)
        rows.append(
            [
                InlineKeyboardButton(
                    text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                    callback_data='back_to_menu',
                )
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)
    if connect_mode == 'happ_cryptolink':
        rows = [
            [
                InlineKeyboardButton(
                    text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                    callback_data='open_subscription_link',
                )
            ]
        ]
        happ_row = get_happ_download_button_row(texts)
        if happ_row:
            rows.append(happ_row)
        rows.append(
            [
                InlineKeyboardButton(
                    text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                    callback_data='back_to_menu',
                )
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                    callback_data='subscription_connect',
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                    callback_data='back_to_menu',
                )
            ],
        ]
    )


@error_handler
async def handle_trial_payment_method(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """Обрабатывает выбор метода оплаты для платного триала."""
    from app.services.payment_service import PaymentService
    from app.services.trial_activation_service import get_trial_activation_charge_amount

    texts = get_texts(db_user.language)

    # Проверяем права на триал
    # PENDING триальные подписки не считаются - пользователь может повторить оплату
    # Multi-tariff note: trial eligibility is "has any subscription", so checking
    # db_user.subscription (first active/most recent) is correct in all modes.
    if db_user.is_trial_already_used():
        await callback.message.edit_text(texts.TRIAL_ALREADY_USED, reply_markup=get_back_keyboard(db_user.language))
        await callback.answer()
        return

    trial_price_kopeks = get_trial_activation_charge_amount()
    if trial_price_kopeks <= 0:
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_TRIAL_FREE', '❌ Ошибка: триал бесплатный'),
            show_alert=True,
        )
        return

    # Определяем метод оплаты
    payment_method = callback.data.replace('trial_payment_', '')

    try:
        payment_service = PaymentService(callback.bot)

        # Получаем параметры из триального тарифа
        trial_duration = settings.TRIAL_DURATION_DAYS
        trial_traffic = settings.TRIAL_TRAFFIC_LIMIT_GB
        trial_devices = settings.TRIAL_DEVICE_LIMIT
        trial_squads_list = []
        tariff_id_for_trial = None

        if settings.is_tariffs_mode():
            try:
                from app.database.crud.tariff import get_tariff_by_id as _get_tariff, get_trial_tariff

                trial_tariff = await get_trial_tariff(db)
                if not trial_tariff:
                    trial_tariff_id = settings.get_trial_tariff_id()
                    if trial_tariff_id > 0:
                        trial_tariff = await _get_tariff(db, trial_tariff_id)
                if trial_tariff:
                    from app.database.crud.server_squad import get_effective_tariff_squad_uuids

                    trial_traffic = trial_tariff.traffic_limit_gb
                    trial_devices = trial_tariff.device_limit
                    trial_squads_list = await get_effective_tariff_squad_uuids(db, trial_tariff.allowed_squads)
                    tariff_id_for_trial = trial_tariff.id
                    tariff_trial_days = getattr(trial_tariff, 'trial_duration_days', None)
                    if tariff_trial_days:
                        trial_duration = tariff_trial_days
                    logger.info(
                        'Платный триал через платёжку: используем тариф',
                        trial_tariff_name=trial_tariff.name,
                        trial_tariff_id=trial_tariff.id,
                    )
            except Exception as e:
                logger.error('Ошибка получения триального тарифа для платного триала', error=e)

        # Если триальный тариф не найден, используем legacy fallback со случайным сквадом.
        if not trial_squads_list:
            from app.database.crud.server_squad import get_random_trial_squad_uuid

            trial_squad_uuid = await get_random_trial_squad_uuid(db)
            trial_squads_list = [trial_squad_uuid] if trial_squad_uuid else []

        from app.services.checkout_squad_validation import CheckoutSquadsUnavailableError, validate_checkout_squads

        try:
            await validate_checkout_squads(trial_squads_list)
        except CheckoutSquadsUnavailableError as error:
            await callback.message.edit_text(texts.t('TARIFF_SERVERS_UNAVAILABLE', error.message))
            await callback.answer()
            return

        # Создаем pending триальную подписку
        pending_subscription = await create_pending_trial_subscription(
            db=db,
            user_id=db_user.id,
            duration_days=trial_duration,
            traffic_limit_gb=trial_traffic,
            device_limit=trial_devices,
            connected_squads=trial_squads_list,
            payment_method=f'trial_{payment_method}',
            total_price_kopeks=trial_price_kopeks,
            tariff_id=tariff_id_for_trial,
        )

        if not pending_subscription:
            await callback.answer(
                texts.t(
                    'SUBSCRIPTION_UI_ORDER_PREPARATION_FAILED', '❌ Не удалось подготовить заказ. Попробуйте позже.'
                ),
                show_alert=True,
            )
            return

        traffic_label = (
            texts.t('SUBSCRIPTION_UI_UNLIMITED', 'Безлимит')
            if trial_traffic == 0
            else texts.t('SUBSCRIPTION_UI_GB_VALUE', '{amount} ГБ').format(amount=trial_traffic)
        )

        if payment_method == 'stars':
            # Оплата через Telegram Stars
            stars_count = settings.rubles_to_stars(settings.kopeks_to_rubles(trial_price_kopeks))

            await callback.bot.send_invoice(
                chat_id=callback.from_user.id,
                title=texts.t('PAID_TRIAL_INVOICE_TITLE', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                description=(
                    f'{texts.t("PERIOD", "Период")}: {trial_duration} {texts.t("DAYS", "дней")}\n'
                    f'{texts.t("DEVICES", "Устройства")}: {trial_devices}\n'
                    f'{texts.t("TRAFFIC", "Трафик")}: {traffic_label}'
                ),
                payload=f'trial_{pending_subscription.id}',
                provider_token='',
                currency='XTR',
                prices=[
                    types.LabeledPrice(label=texts.t('PAID_TRIAL_STARS_LABEL', 'Пробная подписка'), amount=stars_count)
                ],
            )

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_STARS_WAITING',
                    '⭐ Для оплаты пробной подписки нажмите кнопку оплаты в сообщении выше.\n\n'
                    'После успешной оплаты подписка будет активирована автоматически.',
                ),
                reply_markup=get_back_keyboard(db_user.language),
                parse_mode='HTML',
            )

        elif payment_method == 'yookassa_sbp':
            # Оплата через YooKassa СБП
            payment_result = await payment_service.create_yookassa_sbp_payment(
                db=db,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                user_id=db_user.id,
                metadata={
                    'type': 'trial',
                    'subscription_id': pending_subscription.id,
                    'user_id': db_user.id,
                },
            )

            if not payment_result or not payment_result.get('confirmation_url'):
                await callback.answer(
                    texts.t('SUBSCRIPTION_UI_PAYMENT_FAILED_RETRY', '❌ Не удалось создать платеж. Попробуйте позже.'),
                    show_alert=True,
                )
                return

            qr_url = payment_result.get('qr_code_url') or payment_result.get('confirmation_url')

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_YOOKASSA_SBP',
                    '🏦 <b>Оплата через СБП</b>\n\n'
                    'Отсканируйте QR-код или перейдите по ссылке для оплаты.\n\n'
                    '💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('SUBSCRIPTION_UI_PAY_CARD_BUTTON', '💳 Оплатить'),
                                url=qr_url,
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'yookassa':
            # Оплата через YooKassa карта
            payment_result = await payment_service.create_yookassa_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                metadata={
                    'type': 'trial',
                    'subscription_id': pending_subscription.id,
                    'user_id': db_user.id,
                },
            )

            if not payment_result or not payment_result.get('confirmation_url'):
                await callback.answer(
                    texts.t('SUBSCRIPTION_UI_PAYMENT_FAILED_RETRY', '❌ Не удалось создать платеж. Попробуйте позже.'),
                    show_alert=True,
                )
                return

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_YOOKASSA_CARD',
                    '💳 <b>Оплата картой</b>\n\nНажмите кнопку ниже для перехода к оплате.\n\n💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('SUBSCRIPTION_UI_PAY_CARD_BUTTON', '💳 Оплатить'),
                                url=payment_result['confirmation_url'],
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'cryptobot':
            # Оплата через CryptoBot
            # Конвертируем копейки в USD
            from app.utils.currency_converter import currency_converter

            try:
                usd_rate = await currency_converter.get_usd_to_rub_rate()
            except Exception as rate_error:
                logger.warning('Не удалось получить курс USD', rate_error=rate_error)
                usd_rate = 95.0

            amount_rubles = trial_price_kopeks / 100
            amount_usd = round(amount_rubles / usd_rate, 2)
            if amount_usd < 1:
                amount_usd = 1.0

            payment_result = await payment_service.create_cryptobot_payment(
                db=db,
                user_id=db_user.id,
                amount_usd=amount_usd,
                asset=settings.CRYPTOBOT_DEFAULT_ASSET,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                payload=f'trial_{pending_subscription.id}_{db_user.id}',
            )

            payment_url = (
                (
                    payment_result.get('mini_app_invoice_url')
                    or payment_result.get('bot_invoice_url')
                    or payment_result.get('web_app_invoice_url')
                )
                if payment_result
                else None
            )

            if not payment_result or not payment_url:
                await callback.answer(
                    texts.t('SUBSCRIPTION_UI_PAYMENT_FAILED_RETRY', '❌ Не удалось создать платеж. Попробуйте позже.'),
                    show_alert=True,
                )
                return

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_CRYPTOBOT',
                    '🪙 <b>Оплата криптовалютой</b>\n\n'
                    'Нажмите кнопку ниже для перехода к оплате.\n\n'
                    '💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('SUBSCRIPTION_UI_PAY_CRYPTO_BUTTON', '🪙 Оплатить'),
                                url=payment_url,
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_cryptobot_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'heleket':
            # Оплата через Heleket
            payment_result = await payment_service.create_heleket_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                language=db_user.language,
            )

            if not payment_result or not payment_result.get('payment_url'):
                await callback.answer(
                    texts.t('SUBSCRIPTION_UI_PAYMENT_FAILED_RETRY', '❌ Не удалось создать платеж. Попробуйте позже.'),
                    show_alert=True,
                )
                return

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_HELEKET',
                    '🪙 <b>Оплата криптовалютой (Heleket)</b>\n\n'
                    'Нажмите кнопку ниже для перехода к оплате.\n\n'
                    '💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('SUBSCRIPTION_UI_PAY_CRYPTO_BUTTON', '🪙 Оплатить'),
                                url=payment_result['payment_url'],
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_heleket_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'mulenpay':
            # Оплата через MulenPay
            payment_result = await payment_service.create_mulenpay_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                language=db_user.language,
            )

            if not payment_result or not payment_result.get('payment_url'):
                await callback.answer(
                    texts.t('SUBSCRIPTION_UI_PAYMENT_FAILED_RETRY', '❌ Не удалось создать платеж. Попробуйте позже.'),
                    show_alert=True,
                )
                return

            mulenpay_name = settings.get_mulenpay_display_name()
            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_MULENPAY',
                    '💳 <b>Оплата через {name}</b>\n\nНажмите кнопку ниже для перехода к оплате.\n\n💰 Сумма: {amount}',
                ).format(name=mulenpay_name, amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('SUBSCRIPTION_UI_PAY_CARD_BUTTON', '💳 Оплатить'),
                                url=payment_result['payment_url'],
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_mulenpay_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'pal24':
            # Оплата через PAL24
            payment_result = await payment_service.create_pal24_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                language=db_user.language,
            )

            if not payment_result or not payment_result.get('payment_url'):
                await callback.answer(
                    texts.t('SUBSCRIPTION_UI_PAYMENT_FAILED_RETRY', '❌ Не удалось создать платеж. Попробуйте позже.'),
                    show_alert=True,
                )
                return

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_PAL24',
                    '💳 <b>Оплата через PayPalych</b>\n\n'
                    'Нажмите кнопку ниже для перехода к оплате.\n\n'
                    '💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('SUBSCRIPTION_UI_PAY_CARD_BUTTON', '💳 Оплатить'),
                                url=payment_result['payment_url'],
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_pal24_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'wata':
            # Оплата через WATA
            payment_result = await payment_service.create_wata_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                language=db_user.language,
            )

            if not payment_result or not payment_result.get('payment_url'):
                await callback.answer(
                    texts.t('SUBSCRIPTION_UI_PAYMENT_FAILED_RETRY', '❌ Не удалось создать платеж. Попробуйте позже.'),
                    show_alert=True,
                )
                return

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_WATA',
                    '💳 <b>Оплата через WATA</b>\n\nНажмите кнопку ниже для перехода к оплате.\n\n💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('SUBSCRIPTION_UI_PAY_CARD_BUTTON', '💳 Оплатить'),
                                url=payment_result['payment_url'],
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_wata_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'platega':
            # Оплата через Platega
            active_methods = settings.get_platega_active_methods()
            if not active_methods:
                await callback.answer(
                    texts.t('SUBSCRIPTION_UI_PLATEGA_NOT_CONFIGURED', '❌ Platega не настроена'),
                    show_alert=True,
                )
                return

            # Используем первый активный метод
            method_code = active_methods[0]

            payment_result = await payment_service.create_platega_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                language=db_user.language,
                payment_method_code=method_code,
            )

            if not payment_result or not payment_result.get('redirect_url'):
                await callback.answer(
                    texts.t('SUBSCRIPTION_UI_PAYMENT_FAILED_RETRY', '❌ Не удалось создать платеж. Попробуйте позже.'),
                    show_alert=True,
                )
                return

            platega_name = settings.get_platega_display_name()
            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_PLATEGA',
                    '💳 <b>Оплата через {provider}</b>\n\n'
                    'Нажмите кнопку ниже для перехода к оплате.\n\n'
                    '💰 Сумма: {amount}',
                ).format(provider=platega_name, amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('SUBSCRIPTION_UI_PAY_CARD_BUTTON', '💳 Оплатить'),
                                url=payment_result['redirect_url'],
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_platega_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        else:
            await callback.answer(
                texts.t('SUBSCRIPTION_UI_UNKNOWN_METHOD_VALUE', '❌ Неизвестный метод оплаты: {method}').format(
                    method=payment_method
                ),
                show_alert=True,
            )
            return

        await callback.answer()

    except Exception as error:
        logger.error('Error processing trial payment method', payment_method=payment_method, error=error)
        await callback.answer(
            texts.t(
                'SUBSCRIPTION_UI_PAYMENT_ERROR_RETRY', '❌ Произошла ошибка при создании платежа. Попробуйте позже.'
            ),
            show_alert=True,
        )


def register_handlers(dp: Dispatcher):
    update_traffic_prices()

    dp.callback_query.register(show_subscription_info, F.data == 'menu_subscription')

    # Multi-tariff: "My subscriptions" list and detail views
    from app.handlers.subscription.my_subscriptions import show_my_subscriptions, show_subscription_detail

    dp.callback_query.register(show_my_subscriptions, F.data == 'my_subscriptions')
    dp.callback_query.register(show_subscription_detail, F.data.startswith('sm:'))

    # Multi-tariff delegation handlers from subscription detail view
    from app.handlers.subscription.my_subscriptions import (
        handle_change_devices_menu,
        handle_device_management_menu,
        handle_subscription_delete_confirm,
        handle_subscription_delete_execute,
        handle_subscription_devices,
        handle_subscription_extend,
        handle_subscription_link,
        handle_subscription_traffic,
    )

    dp.callback_query.register(handle_subscription_link, F.data.startswith('sl:'))
    dp.callback_query.register(handle_subscription_extend, F.data.startswith('se:'))
    dp.callback_query.register(handle_subscription_traffic, F.data.startswith('st:'))
    dp.callback_query.register(handle_subscription_devices, F.data.startswith('sd:'))
    dp.callback_query.register(handle_subscription_delete_confirm, F.data.startswith('sub_del:'))
    dp.callback_query.register(handle_subscription_delete_execute, F.data.startswith('sub_del_yes:'))
    dp.callback_query.register(handle_change_devices_menu, F.data.startswith('change_devices_menu:'))
    dp.callback_query.register(handle_device_management_menu, F.data.startswith('device_management:'))

    # Subscription revoke (reissue)
    from app.handlers.subscription.revoke import (
        confirm_subscription_revoke,
        start_multi_revoke,
        start_subscription_revoke,
    )

    dp.callback_query.register(start_subscription_revoke, F.data == 'subscription_revoke')
    dp.callback_query.register(confirm_subscription_revoke, F.data == 'subscription_revoke_confirm')
    dp.callback_query.register(start_multi_revoke, F.data.startswith('sr:'))

    dp.callback_query.register(show_trial_offer, F.data == 'menu_trial')

    dp.callback_query.register(activate_trial, F.data == 'trial_activate')

    # Хендлеры платного триала
    dp.callback_query.register(handle_trial_pay_with_balance, F.data == 'trial_pay_with_balance')

    dp.callback_query.register(handle_trial_payment_method, F.data.startswith('trial_payment_'))

    dp.callback_query.register(
        start_subscription_purchase, F.data.in_(['menu_buy', 'subscription_upgrade', 'subscription_purchase'])
    )

    dp.callback_query.register(handle_add_countries, F.data == 'subscription_add_countries')

    dp.callback_query.register(handle_switch_traffic, F.data == 'subscription_switch_traffic')

    dp.callback_query.register(confirm_switch_traffic, F.data.startswith('switch_traffic_'))

    dp.callback_query.register(execute_switch_traffic, F.data.startswith('confirm_switch_traffic_'))

    dp.callback_query.register(handle_change_devices, F.data == 'subscription_change_devices')

    dp.callback_query.register(confirm_change_devices, F.data.startswith('change_devices_'))

    dp.callback_query.register(execute_change_devices, F.data.startswith('confirm_change_devices_'))

    dp.callback_query.register(handle_extend_subscription, F.data == 'subscription_extend')

    dp.callback_query.register(handle_reset_traffic, F.data == 'subscription_reset_traffic')

    dp.callback_query.register(confirm_add_devices, F.data.startswith('add_devices_'))

    dp.callback_query.register(confirm_extend_subscription, F.data.startswith('extend_period_'))

    dp.callback_query.register(
        confirm_reset_traffic, (F.data == 'confirm_reset_traffic') | F.data.startswith('confirm_reset_traffic:')
    )

    dp.callback_query.register(handle_reset_devices, F.data == 'subscription_reset_devices')

    dp.callback_query.register(confirm_reset_devices, F.data == 'confirm_reset_devices')

    dp.callback_query.register(select_period, F.data.startswith('period_'), SubscriptionStates.selecting_period)

    dp.callback_query.register(select_traffic, F.data.startswith('traffic_'), SubscriptionStates.selecting_traffic)

    dp.callback_query.register(
        select_devices,
        F.data.startswith('devices_') & ~F.data.in_(['devices_continue']),
        SubscriptionStates.selecting_devices,
    )

    dp.callback_query.register(devices_continue, F.data == 'devices_continue', SubscriptionStates.selecting_devices)

    dp.callback_query.register(
        confirm_purchase, F.data == 'subscription_confirm', SubscriptionStates.confirming_purchase
    )

    dp.callback_query.register(
        resume_subscription_checkout,
        F.data == 'subscription_resume_checkout',
    )

    dp.callback_query.register(
        return_to_saved_cart,
        F.data == 'return_to_saved_cart',
    )

    dp.callback_query.register(
        clear_saved_cart,
        F.data == 'clear_saved_cart',
    )

    from .payhot_recurrent import handle_payhot_recurrent, process_payhot_period, purchase_payhot_from_tariff

    dp.message.register(process_payhot_period, SubscriptionStates.entering_payhot_period)
    dp.callback_query.register(handle_payhot_recurrent, F.data.startswith('hotrec:'))
    dp.callback_query.register(purchase_payhot_from_tariff, F.data.startswith('tariff_payhot:'))

    from .cispay_recurrent import handle_cispay_recurrent, process_cispay_period, purchase_cispay_from_tariff

    dp.message.register(process_cispay_period, SubscriptionStates.entering_cispay_period)
    dp.callback_query.register(handle_cispay_recurrent, F.data.startswith('cisrec:'))
    dp.callback_query.register(purchase_cispay_from_tariff, F.data.startswith('tariff_cispay:'))
    dp.callback_query.register(handle_autopay_menu, F.data == 'subscription_autopay')

    dp.callback_query.register(toggle_autopay, F.data.in_(['autopay_enable', 'autopay_disable']))

    dp.callback_query.register(show_autopay_days, F.data == 'autopay_set_days')

    dp.callback_query.register(show_autopay_period, F.data == 'autopay_set_period')

    dp.callback_query.register(handle_sbp_recurring_menu, F.data == 'sbp_recurring_menu')

    dp.callback_query.register(handle_sbp_recurring_enable, F.data == 'sbp_recurring_enable')

    dp.callback_query.register(handle_sbp_recurring_cancel, F.data == 'sbp_recurring_cancel')

    dp.callback_query.register(handle_cashera_recurring_enable, F.data == 'cashera_recurring_enable')

    dp.callback_query.register(handle_cashera_recurring_cancel, F.data == 'cashera_recurring_cancel')

    dp.callback_query.register(handle_subscription_config_back, F.data == 'subscription_config_back')

    dp.callback_query.register(handle_subscription_cancel, F.data == 'subscription_cancel')

    dp.callback_query.register(set_autopay_days, F.data.startswith('autopay_days_'))

    dp.callback_query.register(set_autopay_period, F.data.startswith('autopay_period_'))

    dp.callback_query.register(select_country, F.data.startswith('country_'), SubscriptionStates.selecting_countries)

    dp.callback_query.register(
        countries_continue, F.data == 'countries_continue', SubscriptionStates.selecting_countries
    )

    dp.callback_query.register(handle_manage_country, F.data.startswith('country_manage_'))

    dp.callback_query.register(apply_countries_changes, F.data == 'countries_apply')

    dp.callback_query.register(claim_discount_offer, F.data.startswith('claim_discount_'))

    dp.callback_query.register(
        handle_promo_offer_close,
        F.data == 'promo_offer_close',
    )

    dp.callback_query.register(handle_happ_download_request, F.data == 'subscription_happ_download')

    dp.callback_query.register(
        handle_happ_download_platform_choice,
        F.data.in_(
            [
                'happ_download_ios',
                'happ_download_android',
                'happ_download_pc',
                'happ_download_macos',
                'happ_download_windows',
            ]
        ),
    )

    dp.callback_query.register(handle_happ_download_close, F.data == 'happ_download_close')

    dp.callback_query.register(handle_happ_download_back, F.data == 'happ_download_back')

    dp.callback_query.register(
        handle_subscription_mirrors, F.data.startswith('sub_mirrors:') | F.data.startswith('sub_mirror_pick:')
    )
    dp.callback_query.register(handle_connect_subscription, F.data.startswith('subscription_connect'))

    dp.callback_query.register(handle_device_guide, F.data.startswith('device_guide_'))

    dp.callback_query.register(handle_app_selection, F.data.startswith('app_list_'))

    dp.callback_query.register(handle_specific_app_guide, F.data.startswith('app_') & ~F.data.startswith('app_list_'))

    dp.callback_query.register(handle_open_subscription_link, F.data.startswith('open_subscription_link'))

    dp.callback_query.register(handle_subscription_settings, F.data == 'subscription_settings')

    dp.callback_query.register(handle_toggle_daily_subscription_pause, F.data == 'toggle_daily_subscription_pause')

    dp.callback_query.register(handle_no_traffic_packages, F.data == 'no_traffic_packages')

    dp.callback_query.register(handle_device_management, F.data == 'subscription_manage_devices')

    dp.callback_query.register(handle_devices_page, F.data.startswith('devices_page_'))

    dp.callback_query.register(handle_single_device_reset, F.data.regexp(r'^reset_device_\d+_\d+$'))

    # Локальное переименование устройства (alias). Callback пускает FSM-prompt,
    # текстовый handler ловит ответ юзера (см. process_device_rename ниже).
    # NB: `SubscriptionStates` уже импортирован на уровне модуля (строка 107) —
    # повторный локальный `from app.states import …` превратил бы имя в local
    # и сломал бы строку 4197 с UnboundLocalError на старте.
    from app.handlers.subscription.devices import (
        cancel_device_rename,
        process_device_rename,
        start_device_rename,
    )

    dp.callback_query.register(start_device_rename, F.data.regexp(r'^device_rename_\d+_\d+$'))
    # Кнопка «Отмена» в промпте переименования — чистит FSM и возвращает список.
    dp.callback_query.register(cancel_device_rename, F.data == 'device_rename_cancel')
    # F.text — игнорируем стикеры/фото/voice пока юзер в FSM, иначе
    # message.text==None трактуется как пустая строка и очищает alias.
    dp.message.register(process_device_rename, SubscriptionStates.renaming_device, F.text)

    dp.callback_query.register(handle_all_devices_reset_from_management, F.data == 'reset_all_devices')

    dp.callback_query.register(show_device_connection_help, F.data == 'device_connection_help')

    # Регистрируем обработчики покупки по тарифам
    from .tariff_purchase import register_tariff_purchase_handlers

    register_tariff_purchase_handlers(dp)

    # Регистрируем обработчик для простой покупки
    dp.callback_query.register(handle_simple_subscription_purchase, F.data == 'simple_subscription_purchase')


async def handle_simple_subscription_purchase(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
    db: AsyncSession,
):
    """Обрабатывает простую покупку подписки."""
    texts = get_texts(db_user.language)

    if not settings.SIMPLE_SUBSCRIPTION_ENABLED:
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_SIMPLE_UNAVAILABLE', '❌ Простая покупка подписки временно недоступна'),
            show_alert=True,
        )
        return

    # This callback carries no subscription id. Never choose an arbitrary
    # primary subscription for a multi-subscription account.
    if settings.is_multi_tariff_enabled():
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_SELECT_MY_SUBSCRIPTIONS_ALT', 'Выберите подписку через «Мои подписки»'),
            show_alert=True,
        )
        return

    if getattr(db_user, 'restriction_subscription', False):
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_PURCHASE_RESTRICTED', 'Покупка подписки ограничена администратором'),
            show_alert=True,
        )
        return

    # Определяем ограничение по устройствам для текущего режима
    simple_device_limit = resolve_simple_subscription_device_limit()

    # Проверяем, есть ли у пользователя активная подписка
    from app.database.crud.subscription import get_subscription_by_user_id

    current_subscription = await get_subscription_by_user_id(db, db_user.id)

    if current_subscription and current_subscription.tariff_id:
        await _extend_simple_tariff_subscription(callback, db_user, db, current_subscription)
        return

    if settings.is_tariffs_mode():
        from .tariff_purchase import show_tariffs_list

        await show_tariffs_list(callback, db_user, db, state)
        return

    # Если у пользователя уже есть активная подписка, продлеваем её
    if current_subscription and current_subscription.is_active:
        # При продлении используем текущие устройства подписки, а не дефолтные
        extend_device_limit = current_subscription.device_limit or simple_device_limit
        # Используем максимум из текущего и дефолтного
        extend_device_limit = max(simple_device_limit, extend_device_limit)

        # Продлеваем существующую подписку
        await _extend_existing_subscription(
            callback=callback,
            db_user=db_user,
            db=db,
            current_subscription=current_subscription,
            period_days=settings.SIMPLE_SUBSCRIPTION_PERIOD_DAYS,
            device_limit=extend_device_limit,
            traffic_limit_gb=settings.SIMPLE_SUBSCRIPTION_TRAFFIC_GB,
            squad_uuid=settings.SIMPLE_SUBSCRIPTION_SQUAD_UUID,
        )
        return

    # Подготовим параметры простой подписки
    subscription_params = {
        'period_days': settings.SIMPLE_SUBSCRIPTION_PERIOD_DAYS,
        'device_limit': simple_device_limit,
        'traffic_limit_gb': settings.SIMPLE_SUBSCRIPTION_TRAFFIC_GB,
        'squad_uuid': settings.SIMPLE_SUBSCRIPTION_SQUAD_UUID,
    }

    # Сохраняем параметры в состояние
    await state.update_data(subscription_params=subscription_params)

    # Проверяем баланс пользователя
    user_balance_kopeks = getattr(db_user, 'balance_kopeks', 0)
    # Рассчитываем цену подписки
    price_kopeks, price_breakdown = await _calculate_simple_subscription_price(
        db,
        subscription_params,
        user=db_user,
        resolved_squad_uuid=subscription_params.get('squad_uuid'),
    )
    logger.debug(
        'SIMPLE_SUBSCRIPTION_PURCHASE_PRICE | user= | total= | base= | traffic= | devices= | servers= | discount',
        db_user_id=db_user.id,
        price_kopeks=price_kopeks,
        price_breakdown=price_breakdown.get('base_price', 0),
        price_breakdown_2=price_breakdown.get('traffic_price', 0),
        price_breakdown_3=price_breakdown.get('devices_price', 0),
        price_breakdown_4=price_breakdown.get('servers_price', 0),
        price_breakdown_5=price_breakdown.get('total_discount', 0),
    )
    traffic_text = (
        texts.t('SUBSCRIPTION_UI_UNLIMITED', 'Безлимит')
        if subscription_params['traffic_limit_gb'] == 0
        else texts.t('SUBSCRIPTION_UI_GB_VALUE', '{amount} ГБ').format(amount=subscription_params['traffic_limit_gb'])
    )

    if user_balance_kopeks >= price_kopeks:
        # Если баланс достаточный, предлагаем оплатить с баланса
        simple_lines = [
            texts.t('SUBSCRIPTION_UI_SIMPLE_TITLE', '⚡ <b>Простая покупка подписки</b>'),
            '',
            texts.t('SUBSCRIPTION_UI_PERIOD_DAYS', '📅 Период: {days} дней').format(
                days=subscription_params['period_days']
            ),
        ]

        if settings.is_devices_selection_enabled():
            simple_lines.append(
                texts.t('SUBSCRIPTION_UI_DEVICES_VALUE', '📱 Устройства: {devices}').format(
                    devices=subscription_params['device_limit']
                )
            )

        simple_lines.extend(
            [
                texts.t('SUBSCRIPTION_UI_TRAFFIC_VALUE', '📊 Трафик: {traffic}').format(traffic=traffic_text),
                texts.t('SUBSCRIPTION_UI_SERVER_VALUE', '🌍 Сервер: {server}').format(
                    server=texts.t('SUBSCRIPTION_UI_ANY_SERVER', 'Любой доступный')
                    if not subscription_params['squad_uuid']
                    else texts.t('SUBSCRIPTION_UI_SELECTED_SERVER', 'Выбранный')
                ),
                '',
                texts.t('SUBSCRIPTION_UI_COST_VALUE', '💰 Стоимость: {amount}').format(
                    amount=settings.format_price(price_kopeks)
                ),
                texts.t('SUBSCRIPTION_UI_BALANCE_VALUE', '💳 Ваш баланс: {amount}').format(
                    amount=settings.format_price(user_balance_kopeks)
                ),
                '',
                texts.t(
                    'SUBSCRIPTION_UI_BALANCE_OR_METHOD',
                    'Вы можете оплатить подписку с баланса или выбрать другой способ оплаты.',
                ),
            ]
        )

        message_text = '\n'.join(simple_lines)

        keyboard = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=texts.t('SUBSCRIPTION_UI_PAY_BALANCE', '✅ Оплатить с баланса'),
                        callback_data='simple_subscription_pay_with_balance',
                    )
                ],
                [
                    types.InlineKeyboardButton(
                        text=texts.t('SUBSCRIPTION_UI_OTHER_PAYMENT_METHODS', '💳 Другие способы оплаты'),
                        callback_data='simple_subscription_other_payment_methods',
                    )
                ],
                [types.InlineKeyboardButton(text=texts.BACK, callback_data='subscription_purchase')],
            ]
        )
    else:
        # Если баланс недостаточный, предлагаем внешние способы оплаты
        simple_lines = [
            texts.t('SUBSCRIPTION_UI_SIMPLE_TITLE', '⚡ <b>Простая покупка подписки</b>'),
            '',
            texts.t('SUBSCRIPTION_UI_PERIOD_DAYS', '📅 Период: {days} дней').format(
                days=subscription_params['period_days']
            ),
        ]

        if settings.is_devices_selection_enabled():
            simple_lines.append(
                texts.t('SUBSCRIPTION_UI_DEVICES_VALUE', '📱 Устройства: {devices}').format(
                    devices=subscription_params['device_limit']
                )
            )

        simple_lines.extend(
            [
                texts.t('SUBSCRIPTION_UI_TRAFFIC_VALUE', '📊 Трафик: {traffic}').format(traffic=traffic_text),
                texts.t('SUBSCRIPTION_UI_SERVER_VALUE', '🌍 Сервер: {server}').format(
                    server=texts.t('SUBSCRIPTION_UI_ANY_SERVER', 'Любой доступный')
                    if not subscription_params['squad_uuid']
                    else texts.t('SUBSCRIPTION_UI_SELECTED_SERVER', 'Выбранный')
                ),
                '',
                texts.t('SUBSCRIPTION_UI_COST_VALUE', '💰 Стоимость: {amount}').format(
                    amount=settings.format_price(price_kopeks)
                ),
                texts.t('SUBSCRIPTION_UI_BALANCE_VALUE', '💳 Ваш баланс: {amount}').format(
                    amount=settings.format_price(user_balance_kopeks)
                ),
                '',
                texts.t('SUBSCRIPTION_UI_CHOOSE_PAYMENT_METHOD', 'Выберите способ оплаты:'),
            ]
        )

        message_text = '\n'.join(simple_lines)

        keyboard = _get_simple_subscription_payment_keyboard(db_user.language)

    await callback.message.edit_text(message_text, reply_markup=keyboard, parse_mode='HTML')

    await state.set_state(SubscriptionStates.waiting_for_simple_subscription_payment_method)
    await callback.answer()


async def _extend_simple_tariff_subscription(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    subscription: Subscription,
):
    """Renew the attached tariff without applying classic purchase defaults."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.database.crud.user import lock_user_for_pricing
    from app.services.subscription_renewal_service import SubscriptionRenewalChargeError, SubscriptionRenewalService

    subscription_id = subscription.id
    db_user = await lock_user_for_pricing(db, db_user.id)
    # Rollback expires ORM attributes; keep the translation context beforehand.
    texts = get_texts(db_user.language)
    subscription = await db.scalar(
        select(Subscription)
        .where(Subscription.id == subscription_id, Subscription.user_id == db_user.id)
        .options(selectinload(Subscription.tariff))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    tariff = subscription.tariff if subscription else None
    period_days = settings.SIMPLE_SUBSCRIPTION_PERIOD_DAYS
    # Missing periods are not zero-priced periods. Trial conversion and daily
    # billing use their own existing flows instead of classic defaults.
    if (
        not tariff
        or not tariff.is_active
        or tariff.is_daily
        or subscription.is_trial
        or subscription.status in (SubscriptionStatus.DISABLED.value, SubscriptionStatus.PENDING.value)
        or db_user.restriction_subscription
        or period_days <= 0
        or (tariff.period_prices or {}).get(str(period_days)) is None
    ):
        await db.rollback()
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_OPEN_RENEWAL', 'Откройте продление подписки и выберите доступный тариф и период'),
            show_alert=True,
        )
        return

    pricing = await pricing_engine.calculate_renewal_price(db, subscription, period_days, user=db_user)
    price = pricing.final_total
    if price > db_user.balance_kopeks:
        missing = price - db_user.balance_kopeks
        user_id = db_user.id
        language = db_user.language
        balance = db_user.balance_kopeks
        cart = {
            'cart_mode': 'extend',
            'subscription_id': subscription.id,
            'tariff_id': tariff.id,
            'period_days': period_days,
            'total_price': price,
            'user_id': user_id,
            'saved_cart': True,
            'missing_amount': missing,
            'return_to_cart': True,
            'device_limit': subscription.device_limit,
            'devices': subscription.device_limit,
            'traffic_limit_gb': subscription.traffic_limit_gb,
            'traffic_gb': subscription.traffic_limit_gb,
            'countries': list(subscription.connected_squads or []),
            'consume_promo_offer': pricing.promo_offer_discount > 0,
        }
        # Do not hold financial locks while contacting Redis or Telegram.
        await db.rollback()
        await user_cart_service.save_user_cart(user_id, cart)
        message = texts.t(
            'ADDON_INSUFFICIENT_FUNDS_MESSAGE',
            '⚠️ <b>Недостаточно средств</b>\n\nСтоимость услуги: {required}\n'
            'На балансе: {balance}\nНе хватает: {missing}\n\nВыберите способ пополнения.',
        ).format(
            required=texts.format_price(price), balance=texts.format_price(balance), missing=texts.format_price(missing)
        )
        await callback.message.edit_text(
            message,
            reply_markup=get_insufficient_balance_keyboard(language, amount_kopeks=missing, has_saved_cart=True),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    try:
        result = await SubscriptionRenewalService().finalize(
            db, db_user, subscription, pricing, payment_method=PaymentMethod.BALANCE
        )
    except SubscriptionRenewalChargeError:
        await callback.answer(
            texts.t('SUBSCRIPTION_UI_DEBIT_WARNING', '⚠ Ошибка списания средств'),
            show_alert=True,
        )
        return
    await callback.message.edit_text(
        texts.t(
            'SUBSCRIPTION_UI_RENEW_SUCCESS_DETAILS',
            '✅ Подписка успешно продлена!\n\n⏰ Добавлено: {days} дней\nДействует до: {date}\n\n💰 Списано: {amount}',
        ).format(
            days=period_days,
            date=format_local_datetime(result.subscription.end_date, '%d.%m.%Y %H:%M'),
            amount=texts.format_price(price),
        ),
        reply_markup=get_back_keyboard(db_user.language),
    )
    await callback.answer()


async def _extend_existing_subscription(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    current_subscription: Subscription,
    period_days: int,
    device_limit: int,
    traffic_limit_gb: int,
    squad_uuid: str,
):
    """Продлевает существующую подписку."""
    from app.database.crud.transaction import create_transaction
    from app.database.crud.user import lock_user_for_pricing, subtract_user_balance
    from app.database.models import TransactionType
    from app.services.subscription_service import SubscriptionService

    db_user = await lock_user_for_pricing(db, db_user.id)
    from sqlalchemy import select

    from app.database.crud.subscription import extend_subscription
    from app.database.models import Subscription

    current_subscription = (
        await db.execute(
            select(Subscription)
            .where(Subscription.id == current_subscription.id, Subscription.user_id == db_user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    texts = get_texts(db_user.language)

    # Рассчитываем цену подписки (group discounts per-category)
    subscription_params = {
        'period_days': period_days,
        'device_limit': device_limit,
        'traffic_limit_gb': traffic_limit_gb,
        'squad_uuid': squad_uuid,
    }
    price_kopeks, price_breakdown = await _calculate_simple_subscription_price(
        db,
        subscription_params,
        user=db_user,
        resolved_squad_uuid=squad_uuid,
    )

    # PricingEngine already applies promo-offer discount inside calculate_classic_new_subscription_price.
    # Only determine whether to consume the offer (zero it out after use).
    from app.utils.promo_offer import get_user_active_promo_discount_percent

    consume_promo = get_user_active_promo_discount_percent(db_user) > 0
    logger.warning(
        'SIMPLE_SUBSCRIPTION_EXTEND_PRICE | user= | total= | base= | traffic= | devices= | servers= | discount= | device_limit',
        db_user_id=db_user.id,
        price_kopeks=price_kopeks,
        price_breakdown=price_breakdown.get('base_price', 0),
        price_breakdown_2=price_breakdown.get('traffic_price', 0),
        price_breakdown_3=price_breakdown.get('devices_price', 0),
        price_breakdown_4=price_breakdown.get('servers_price', 0),
        price_breakdown_5=price_breakdown.get('total_discount', 0),
        device_limit=device_limit,
    )

    # Проверяем баланс пользователя (при 100% скидке — пропускаем)
    if price_kopeks > 0 and db_user.balance_kopeks < price_kopeks:
        missing_kopeks = price_kopeks - db_user.balance_kopeks
        message_text = texts.t(
            'ADDON_INSUFFICIENT_FUNDS_MESSAGE',
            (
                '⚠️ <b>Недостаточно средств</b>\n\n'
                'Стоимость услуги: {required}\n'
                'На балансе: {balance}\n'
                'Не хватает: {missing}\n\n'
                'Выберите способ пополнения. Сумма подставится автоматически.'
            ),
        ).format(
            required=texts.format_price(price_kopeks, round_kopeks=False),
            balance=texts.format_price(db_user.balance_kopeks, round_kopeks=False),
            missing=texts.format_price(missing_kopeks, round_kopeks=False),
        )

        # Подготовим данные для сохранения в корзину
        from app.services.user_cart_service import user_cart_service

        cart_data = {
            'cart_mode': 'extend',
            'subscription_id': current_subscription.id,
            'period_days': period_days,
            'total_price': price_kopeks,
            'user_id': db_user.id,
            'saved_cart': True,
            'missing_amount': missing_kopeks,
            'return_to_cart': True,
            'description': f'Продление подписки на {period_days} дней',
            'device_limit': device_limit,
            'devices': device_limit,
            'traffic_limit_gb': traffic_limit_gb,
            'traffic_gb': traffic_limit_gb,
            'squad_uuid': squad_uuid,
            'countries': [squad_uuid] if squad_uuid else [],
            'consume_promo_offer': consume_promo,
        }

        await user_cart_service.save_user_cart(db_user.id, cart_data)

        await callback.message.edit_text(
            message_text,
            reply_markup=get_insufficient_balance_keyboard(
                db_user.language, amount_kopeks=missing_kopeks, has_saved_cart=True
            ),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    was_trial = bool(current_subscription.is_trial)
    old_end_date = current_subscription.end_date
    reset_traffic = settings.RESET_TRAFFIC_ON_PAYMENT or was_trial
    description = f'Продление подписки на {period_days} дней'
    paid_squads = list(current_subscription.connected_squads or [])
    if squad_uuid and squad_uuid not in paid_squads:
        paid_squads.append(squad_uuid)
    try:
        success = await subtract_user_balance(
            db,
            db_user,
            price_kopeks,
            description,
            consume_promo_offer=consume_promo,
            mark_as_paid_subscription=True,
            commit=False,
        )
        if not success:
            await db.rollback()
            await callback.answer(
                texts.t('SUBSCRIPTION_UI_DEBIT_WARNING', '⚠ Ошибка списания средств'), show_alert=True
            )
            return
        current_subscription = await extend_subscription(
            db,
            current_subscription,
            period_days,
            paid_trial_conversion=was_trial,
            traffic_limit_gb=traffic_limit_gb if was_trial or traffic_limit_gb != 0 else None,
            device_limit=device_limit if was_trial else max(current_subscription.device_limit or 0, device_limit),
            connected_squads=([squad_uuid] if squad_uuid else []) if was_trial else paid_squads,
            reset_used_traffic=reset_traffic,
            paid_traffic_reset=reset_traffic,
            commit=False,
        )
        transaction = await create_transaction(
            db=db,
            user_id=db_user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=price_kopeks,
            description=description,
            commit=False,
        )
        await db.commit()
    except asyncio.CancelledError:
        await db.rollback()
        raise
    except Exception as error:
        await db.rollback()
        logger.error('Ошибка сохранения продления подписки', error=error, exc_info=True)
        await callback.answer(texts.t('SUBSCRIPTION_UI_RENEW_FAILED', '⚠ Ошибка продления подписки'), show_alert=True)
        return
    await db.refresh(current_subscription)
    await db.refresh(db_user)
    new_end_date = current_subscription.end_date
    from app.database.crud.transaction import emit_transaction_side_effects

    await emit_transaction_side_effects(
        db,
        transaction,
        user_id=db_user.id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        amount_kopeks=price_kopeks,
        description=description,
    )

    # Обновляем пользователя в Remnawave
    subscription_service = SubscriptionService()
    try:
        remnawave_result = await subscription_service.update_remnawave_user(
            db,
            current_subscription,
            reset_traffic=reset_traffic,
            reset_reason='продление подписки',
        )
        if remnawave_result:
            logger.info('✅ RemnaWave обновлен успешно')
        else:
            logger.error('⚠ ОШИБКА ОБНОВЛЕНИЯ REMNAWAVE')
    except Exception as e:
        logger.error('⚠ ИСКЛЮЧЕНИЕ ПРИ ОБНОВЛЕНИИ REMNAWAVE', error=e)
        from app.services.remnawave_retry_queue import remnawave_retry_queue

        remnawave_retry_queue.enqueue(
            subscription_id=current_subscription.id,
            user_id=db_user.id,
            action='update',
        )

    # Отправляем уведомление админу
    try:
        notification_service = AdminNotificationService(callback.bot)
        await notification_service.send_subscription_extension_notification(
            db,
            db_user,
            current_subscription,
            transaction,
            period_days,
            old_end_date,
            new_end_date=new_end_date,
            balance_after=db_user.balance_kopeks,
        )
    except Exception as e:
        logger.error('Ошибка отправки уведомления о продлении', error=e)

    # Отправляем сообщение пользователю
    success_message = texts.t(
        'SUBSCRIPTION_UI_RENEW_SUCCESS_DETAILS',
        '✅ Подписка успешно продлена!\n\n⏰ Добавлено: {days} дней\nДействует до: {date}\n\n💰 Списано: {amount}',
    ).format(
        days=period_days,
        date=format_local_datetime(new_end_date, '%d.%m.%Y %H:%M'),
        amount=texts.format_price(price_kopeks),
    )

    # Если это была триальная подписка, добавляем информацию о преобразовании
    if was_trial:
        success_message += texts.t('SUBSCRIPTION_UI_TRIAL_CONVERTED', '\n🎯 Триальная подписка преобразована в платную')

    await callback.message.edit_text(success_message, reply_markup=get_back_keyboard(db_user.language))

    logger.info(
        '✅ Пользователь продлил подписку на дней за ₽',
        telegram_id=db_user.telegram_id,
        period_days=period_days,
        price_kopeks=price_kopeks / 100,
    )
    await callback.answer()
