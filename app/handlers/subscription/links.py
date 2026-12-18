import html
import re

from aiogram import types
from aiogram.fsm.context import FSMContext
from aiogram.types import InaccessibleMessage, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import User
from app.keyboards.inline import (
    add_subscription_mirror_selector,
    get_device_selection_keyboard,
    get_happ_cryptolink_keyboard,
    get_happ_download_button_row,
)
from app.localization.texts import get_texts
from app.utils.subscription_mirrors import get_subscription_mirrors
from app.utils.subscription_time import local_days_until
from app.utils.subscription_utils import (
    convert_subscription_link_to_happ_scheme,
    get_display_subscription_link,
    get_happ_cryptolink_redirect_link,
)

from .common import get_platforms_list, load_app_config_async, logger


async def _resolve_subscription(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state=None):
    """Resolve subscription — delegates to shared resolve_subscription_from_context."""
    from .common import resolve_subscription_from_context

    return await resolve_subscription_from_context(callback, db_user, db, state)


async def handle_connect_subscription(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    # Проверяем, доступно ли сообщение для редактирования
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return

    texts = get_texts(db_user.language)

    # В режиме мульти-тарифов без явного sub_id в callback — показываем выбор подписки.
    if settings.is_multi_tariff_enabled() and callback.data == 'subscription_connect':
        from app.database.crud.subscription import get_active_subscriptions_by_user_id

        active_subs = await get_active_subscriptions_by_user_id(db, db_user.id)
        if len(active_subs) > 1:
            from app.database.crud.tariff import get_tariff_by_id as _get_tariff

            keyboard = []
            for sub in sorted(active_subs, key=lambda s: s.id):
                tariff_name = ''
                if sub.tariff_id:
                    _t = await _get_tariff(db, sub.tariff_id)
                    tariff_name = _t.name if _t else f'#{sub.id}'
                else:
                    tariff_name = texts.t('SUBSCRIPTION_UI_NAME_ID').format(id=sub.id)
                days_left = local_days_until(sub.end_date) if sub.end_date else 0
                keyboard.append(
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('SUBSCRIPTION_UI_CONNECT_DAYS').format(name=tariff_name, days=days_left),
                            callback_data=f'sl:{sub.id}',
                        )
                    ]
                )
            keyboard.append(
                [
                    types.InlineKeyboardButton(
                        text=texts.t('SUBSCRIPTION_UI_BACK'),
                        callback_data='back_to_menu',
                    )
                ]
            )
            await callback.message.edit_text(
                texts.t('SUBSCRIPTION_UI_CONNECT_SELECT'),
                reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard),
            )
            await callback.answer()
            return

    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    if subscription is None:
        return
    subscription_link = get_display_subscription_link(subscription)
    hide_subscription_link = settings.should_hide_subscription_link()
    back_cb = f'sm:{sub_id}' if settings.is_multi_tariff_enabled() else 'menu_subscription'

    if not subscription_link:
        await callback.answer(
            texts.t('SUBSCRIPTION_NO_ACTIVE_LINK'),
            show_alert=True,
        )
        return

    connect_mode = settings.CONNECT_BUTTON_MODE

    if connect_mode == 'miniapp_subscription':
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=texts.t('CONNECT_BUTTON'),
                        web_app=types.WebAppInfo(url=subscription_link),
                    )
                ],
                [InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)],
            ]
        )

        await callback.message.edit_text(
            texts.t('SUBSCRIPTION_CONNECT_MINIAPP_MESSAGE'),
            reply_markup=add_subscription_mirror_selector(keyboard, subscription, db_user.language),
            parse_mode='HTML',
        )

    elif connect_mode == 'miniapp_custom':
        if not settings.MINIAPP_CUSTOM_URL:
            await callback.answer(
                texts.t('CUSTOM_MINIAPP_URL_NOT_SET'),
                show_alert=True,
            )
            return

        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=texts.t('CONNECT_BUTTON'),
                        web_app=types.WebAppInfo(url=settings.MINIAPP_CUSTOM_URL),
                    )
                ],
                [InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)],
            ]
        )

        await callback.message.edit_text(
            texts.t('SUBSCRIPTION_CONNECT_CUSTOM_MESSAGE'),
            reply_markup=add_subscription_mirror_selector(keyboard, subscription, db_user.language),
            parse_mode='HTML',
        )

    elif connect_mode == 'link':
        rows = [[InlineKeyboardButton(text=texts.t('CONNECT_BUTTON'), url=subscription_link)]]
        happ_row = get_happ_download_button_row(texts)
        if happ_row:
            rows.append(happ_row)
        rows.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)])

        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)

        await callback.message.edit_text(
            texts.t('SUBSCRIPTION_CONNECT_LINK_MESSAGE'),
            reply_markup=add_subscription_mirror_selector(keyboard, subscription, db_user.language),
            parse_mode='HTML',
        )
    elif connect_mode == 'happ_cryptolink':
        rows = [
            [
                InlineKeyboardButton(
                    text=texts.t('CONNECT_BUTTON'),
                    callback_data=f'open_subscription_link:{sub_id}'
                    if settings.is_multi_tariff_enabled()
                    else 'open_subscription_link',
                )
            ]
        ]
        happ_row = get_happ_download_button_row(texts)
        if happ_row:
            rows.append(happ_row)
        rows.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)])

        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)

        await callback.message.edit_text(
            texts.t('SUBSCRIPTION_CONNECT_LINK_MESSAGE'),
            reply_markup=add_subscription_mirror_selector(keyboard, subscription, db_user.language),
            parse_mode='HTML',
        )
    else:
        # Guide mode: load config and build dynamic platform keyboard
        platforms = None
        try:
            config = await load_app_config_async()
            if config:
                platforms = get_platforms_list(config) or None
        except Exception as e:
            logger.warning('Failed to load platforms for guide mode', error=e)

        if not platforms:
            await callback.message.edit_text(
                texts.t('GUIDE_CONFIG_NOT_SET'),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)],
                    ]
                ),
                parse_mode='HTML',
            )
            await callback.answer()
            return

        if hide_subscription_link:
            device_text = texts.t('SUBSCRIPTION_CONNECT_DEVICE_MESSAGE_HIDDEN')
        else:
            device_text = texts.t('SUBSCRIPTION_CONNECT_DEVICE_MESSAGE').format(subscription_url=subscription_link)

        await callback.message.edit_text(
            device_text,
            reply_markup=add_subscription_mirror_selector(
                get_device_selection_keyboard(db_user.language, platforms=platforms, sub_id=sub_id),
                subscription,
                db_user.language,
            ),
            parse_mode='HTML',
        )

    await callback.answer()


async def handle_open_subscription_link(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    texts = get_texts(db_user.language)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    if subscription is None:
        return
    subscription_link = get_display_subscription_link(subscription)
    back_cb = f'sm:{sub_id}' if settings.is_multi_tariff_enabled() else 'menu_subscription'

    if not subscription_link:
        await callback.answer(
            texts.t('SUBSCRIPTION_LINK_UNAVAILABLE'),
            show_alert=True,
        )
        return

    if settings.is_happ_cryptolink_mode():
        redirect_link = get_happ_cryptolink_redirect_link(subscription_link)
        happ_scheme_link = convert_subscription_link_to_happ_scheme(subscription_link)
        happ_message = (
            texts.t('SUBSCRIPTION_HAPP_OPEN_TITLE')
            + '\n\n'
            + texts.t('SUBSCRIPTION_HAPP_OPEN_LINK').format(subscription_link=happ_scheme_link)
            + '\n\n'
            + texts.t('SUBSCRIPTION_HAPP_OPEN_HINT')
        )

        if redirect_link:
            happ_message += '\n\n' + texts.t('SUBSCRIPTION_HAPP_OPEN_BUTTON_HINT')

        happ_message += '\n\n' + texts.t('SUBSCRIPTION_HAPP_CRYPTOLINK_BLOCK').format(crypto_link=subscription_link)

        keyboard = get_happ_cryptolink_keyboard(
            subscription_link,
            db_user.language,
            redirect_link=redirect_link,
        )

        await callback.message.answer(
            happ_message,
            parse_mode='HTML',
            disable_web_page_preview=True,
            reply_markup=add_subscription_mirror_selector(keyboard, subscription, db_user.language),
        )
        await callback.answer()
        return

    link_text = (
        texts.t('SUBSCRIPTION_DEVICE_LINK_TITLE')
        + '\n\n'
        + f'<code>{subscription_link}</code>\n\n'
        + texts.t('SUBSCRIPTION_LINK_USAGE_TITLE')
        + '\n'
        + '\n'.join(
            [
                texts.t('SUBSCRIPTION_LINK_STEP1'),
                texts.t('SUBSCRIPTION_LINK_STEP2'),
                texts.t('SUBSCRIPTION_LINK_STEP3'),
                texts.t('SUBSCRIPTION_LINK_STEP4'),
            ]
        )
        + '\n\n'
        + texts.t('SUBSCRIPTION_LINK_HINT')
    )

    await callback.message.edit_text(
        link_text,
        reply_markup=add_subscription_mirror_selector(
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=texts.t('CONNECT_BUTTON'),
                            callback_data=f'subscription_connect:{sub_id}'
                            if settings.is_multi_tariff_enabled()
                            else 'subscription_connect',
                        )
                    ],
                    [InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)],
                ]
            ),
            subscription,
            db_user.language,
        ),
        parse_mode='HTML',
    )
    await callback.answer()


async def handle_subscription_mirrors(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """Resolve each choice against the current owned subscription and current config."""
    from app.database.crud.subscription import get_subscription_by_id_for_user

    texts = get_texts(db_user.language)
    match = re.fullmatch(r'sub_mirrors:([1-9][0-9]{0,18}):([0-9]{1,6}):(main|[a-f0-9]{16})', callback.data or '')
    pick = re.fullmatch(r'sub_mirror_pick:([1-9][0-9]{0,18}):(main|[a-f0-9]{16})', callback.data or '')
    if not match and not pick:
        await callback.answer(texts.t('SUBSCRIPTION_UI_INVALID_FORMAT'), show_alert=True)
        return
    if callback.message is None or isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return
    sub_id = int((match or pick).group(1))
    if sub_id > 2**31 - 1:
        await callback.answer(texts.t('SUBSCRIPTION_UI_INVALID_FORMAT'), show_alert=True)
        return
    subscription = await get_subscription_by_id_for_user(db, sub_id, db_user.id)
    url = getattr(subscription, 'subscription_url', None)
    mirrors = get_subscription_mirrors(url) if subscription else []
    if not url or not mirrors:
        await callback.answer(texts.t('SUBSCRIPTION_LINK_UNAVAILABLE'), show_alert=True)
        return
    choices = [{'id': 'main', 'label': texts.t('SUBSCRIPTION_MIRROR_MAIN'), 'url': url}, *mirrors]
    selected_id = match.group(3) if match else pick.group(2)
    selected = next((choice for choice in choices if choice['id'] == selected_id), None)
    if selected is None:
        await callback.answer(texts.t('SUBSCRIPTION_LINK_UNAVAILABLE'), show_alert=True)
        return
    back_cb = f'sm:{sub_id}' if settings.is_multi_tariff_enabled() else 'menu_subscription'
    rows = []
    if match:
        page = int(match.group(2))
        pages = (len(choices) + 5) // 6
        if page >= pages:
            await callback.answer(texts.t('SUBSCRIPTION_UI_INVALID_FORMAT'), show_alert=True)
            return
        for choice in choices[page * 6 : (page + 1) * 6]:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=('✓ ' if choice['id'] == selected_id else '') + choice['label'],
                        callback_data=f'sub_mirror_pick:{sub_id}:{choice["id"]}',
                    )
                ]
            )
        navigation = []
        for target, label in ((page - 1, '‹'), (page + 1, '›')):
            if 0 <= target < pages:
                navigation.append(
                    InlineKeyboardButton(text=label, callback_data=f'sub_mirrors:{sub_id}:{target}:{selected_id}')
                )
        if navigation:
            rows.append(navigation)
        message = texts.t('SUBSCRIPTION_MIRROR_CHOOSE') + f' ({page + 1}/{pages})'
    else:
        button_args = (
            {'web_app': types.WebAppInfo(url=selected['url'])}
            if settings.CONNECT_BUTTON_MODE == 'miniapp_subscription'
            else {'url': selected['url']}
        )
        rows.append([InlineKeyboardButton(text=texts.t('CONNECT_BUTTON'), **button_args)])
        rows.append(
            [
                InlineKeyboardButton(
                    text=texts.t('SUBSCRIPTION_MIRROR_SELECTOR').format(label=selected['label']),
                    callback_data=f'sub_mirrors:{sub_id}:0:{selected_id}',
                )
            ]
        )
        message = texts.t('SUBSCRIPTION_MIRROR_SELECTED').format(label=html.escape(selected['label']))
        message += f'\n\n<code>{html.escape(selected["url"])}</code>'
    rows.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)])
    await callback.message.edit_text(
        message,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode='HTML',
        disable_web_page_preview=True,
    )
    await callback.answer()
