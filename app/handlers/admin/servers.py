import html

import structlog
from aiogram import Dispatcher, F, types
from aiogram.fsm.context import FSMContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.promo_group import get_promo_groups_with_counts
from app.database.crud.server_squad import (
    delete_server_squad,
    get_all_server_squads,
    get_available_server_squads,
    get_server_connected_users,
    get_server_squad_by_id,
    get_server_statistics,
    sync_with_remnawave,
    update_server_squad,
    update_server_squad_promo_groups,
)
from app.database.models import User
from app.localization.texts import get_texts
from app.services.remnawave_service import RemnaWaveService
from app.states import AdminStates
from app.utils.cache import cache
from app.utils.decorators import admin_required, error_handler


logger = structlog.get_logger(__name__)


def _build_server_edit_view(server, language: str = 'ru'):
    status_emoji = (
        get_texts(language).t('ADMIN_SERVER_UI_005')
        if server.is_available
        else get_texts(language).t('ADMIN_SERVER_UI_006')
    )
    price_text = (
        f'{int(server.price_rubles)} ₽' if server.price_kopeks > 0 else get_texts(language).t('ADMIN_SERVER_UI_007')
    )
    promo_groups_text = (
        ', '.join(sorted(pg.name for pg in server.allowed_promo_groups))
        if server.allowed_promo_groups
        else get_texts(language).t('ADMIN_SERVER_UI_008')
    )

    trial_status = (
        get_texts(language).t('ADMIN_SERVER_UI_009')
        if server.is_trial_eligible
        else get_texts(language).t('ADMIN_SERVER_UI_010')
    )

    text = (
        get_texts(language)
        .t('ADMIN_SERVER_UI_000')
        .format(
            v0=server.id,
            v1=server.squad_uuid,
            v2=html.escape(server.display_name),
            v3=html.escape(server.original_name)
            if server.original_name
            else get_texts(language).t('ADMIN_SERVER_UI_026'),
            v4=status_emoji,
            v5=price_text,
            v6=server.country_code or get_texts(language).t('ADMIN_SERVER_UI_024'),
            v7=server.max_users or get_texts(language).t('ADMIN_SERVER_UI_025'),
            v8=server.current_users,
            v9=promo_groups_text,
            v10=trial_status,
            v11=server.description or get_texts(language).t('ADMIN_SERVER_UI_026'),
        )
    )

    keyboard = [
        [
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_060'),
                callback_data=f'admin_server_edit_name_{server.id}',
            ),
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_061'),
                callback_data=f'admin_server_edit_price_{server.id}',
            ),
        ],
        [
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_062'),
                callback_data=f'admin_server_edit_country_{server.id}',
            ),
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_063'),
                callback_data=f'admin_server_edit_limit_{server.id}',
            ),
        ],
        [
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_064'),
                callback_data=f'admin_server_users_{server.id}',
            ),
        ],
        [
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_094')
                if not server.is_trial_eligible
                else get_texts(language).t('ADMIN_SERVER_UI_095'),
                callback_data=f'admin_server_trial_{server.id}',
            ),
        ],
        [
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_065'),
                callback_data=f'admin_server_edit_promo_{server.id}',
            ),
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_066'),
                callback_data=f'admin_server_edit_desc_{server.id}',
            ),
        ],
        [
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_096')
                if server.is_available
                else get_texts(language).t('ADMIN_SERVER_UI_097'),
                callback_data=f'admin_server_toggle_{server.id}',
            )
        ],
        [
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_067'),
                callback_data=f'admin_server_delete_{server.id}',
            ),
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_068'), callback_data='admin_servers_list'
            ),
        ],
    ]

    return text, types.InlineKeyboardMarkup(inline_keyboard=keyboard)


def _build_server_promo_groups_keyboard(server_id: int, promo_groups, selected_ids, language: str = 'ru'):
    keyboard = []
    for group in promo_groups:
        emoji = '✅' if group['id'] in selected_ids else '⚪'
        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=f'{emoji} {group["name"]}',
                    callback_data=f'admin_server_promo_toggle_{server_id}_{group["id"]}',
                )
            ]
        )

    keyboard.append(
        [
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_069'),
                callback_data=f'admin_server_promo_save_{server_id}',
            )
        ]
    )
    keyboard.append(
        [
            types.InlineKeyboardButton(
                text=get_texts(language).t('ADMIN_SERVER_UI_068'),
                callback_data=f'admin_server_edit_{server_id}',
            )
        ]
    )

    return types.InlineKeyboardMarkup(inline_keyboard=keyboard)


@admin_required
@error_handler
async def show_servers_menu(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    stats = await get_server_statistics(db)

    text = (
        get_texts(db_user.language)
        .t('ADMIN_SERVER_UI_001')
        .format(
            v0=stats['total_servers'],
            v1=stats['available_servers'],
            v2=stats['unavailable_servers'],
            v3=stats['servers_with_connections'],
            v4=int(stats['total_revenue_rubles']),
        )
    )

    keyboard = [
        [
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_070'),
                callback_data='admin_servers_list',
            ),
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_071'),
                callback_data='admin_servers_sync',
            ),
        ],
        [
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_072'),
                callback_data='admin_servers_sync_counts',
            ),
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_073'),
                callback_data='admin_servers_stats',
            ),
        ],
        [
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_068'), callback_data='admin_panel'
            )
        ],
    ]

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


@admin_required
@error_handler
async def show_servers_list(callback: types.CallbackQuery, db_user: User, db: AsyncSession, page: int = 1):
    servers, total_count = await get_all_server_squads(db, page=page, limit=10)
    total_pages = (total_count + 9) // 10

    if not servers:
        text = get_texts(db_user.language).t('ADMIN_SERVER_UI_011')
    else:
        text = get_texts(db_user.language).t('ADMIN_SERVER_UI_012')
        text += get_texts(db_user.language).t('ADMIN_SERVER_UI_013').format(v0=total_count, v1=page, v2=total_pages)

        for i, server in enumerate(servers, 1 + (page - 1) * 10):
            status_emoji = '✅' if server.is_available else '❌'
            price_text = (
                f'{int(server.price_rubles)} ₽'
                if server.price_kopeks > 0
                else get_texts(db_user.language).t('ADMIN_SERVER_UI_007')
            )

            text += f'{i}. {status_emoji} {html.escape(server.display_name)}\n'
            text += get_texts(db_user.language).t('ADMIN_SERVER_UI_030').format(v0=price_text)

            if server.max_users:
                text += f' | 👥 {server.current_users}/{server.max_users}'

            text += f'\n   UUID: <code>{server.squad_uuid}</code>\n\n'

    keyboard = []

    for i, server in enumerate(servers):
        row_num = i // 2
        if len(keyboard) <= row_num:
            keyboard.append([])

        status_emoji = '✅' if server.is_available else '❌'
        keyboard[row_num].append(
            types.InlineKeyboardButton(
                text=f'{status_emoji} {server.display_name[:15]}...', callback_data=f'admin_server_edit_{server.id}'
            )
        )

    if total_pages > 1:
        nav_row = []
        if page > 1:
            nav_row.append(types.InlineKeyboardButton(text='⬅️', callback_data=f'admin_servers_list_page_{page - 1}'))

        nav_row.append(types.InlineKeyboardButton(text=f'{page}/{total_pages}', callback_data='current_page'))

        if page < total_pages:
            nav_row.append(types.InlineKeyboardButton(text='➡️', callback_data=f'admin_servers_list_page_{page + 1}'))

        keyboard.append(nav_row)

    keyboard.extend(
        [
            [
                types.InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_SERVER_UI_068'), callback_data='admin_servers'
                )
            ]
        ]
    )

    await callback.message.edit_text(
        text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard), parse_mode='HTML'
    )
    await callback.answer()


@admin_required
@error_handler
async def sync_servers_with_remnawave(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    await callback.message.edit_text(
        get_texts(db_user.language).t('ADMIN_SERVER_UI_031'),
        reply_markup=None,
    )

    try:
        remnawave_service = RemnaWaveService()
        squads = await remnawave_service.get_all_squads()

        if not squads:
            await callback.message.edit_text(
                get_texts(db_user.language).t('ADMIN_SERVER_UI_074'),
                reply_markup=types.InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            types.InlineKeyboardButton(
                                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_068'),
                                callback_data='admin_servers',
                            )
                        ]
                    ]
                ),
            )
            return

        created, updated, removed = await sync_with_remnawave(db, squads)

        await cache.delete_pattern('available_countries*')

        text = (
            get_texts(db_user.language)
            .t('ADMIN_SERVER_UI_014')
            .format(v0=created, v1=updated, v2=removed, v3=len(squads))
        )

        keyboard = [
            [
                types.InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_SERVER_UI_070'),
                    callback_data='admin_servers_list',
                ),
                types.InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_SERVER_UI_098'),
                    callback_data='admin_servers_sync',
                ),
            ],
            [
                types.InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_SERVER_UI_068'), callback_data='admin_servers'
                )
            ],
        ]

        await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))

    except Exception as e:
        logger.error('Ошибка синхронизации серверов', error=e)
        await callback.message.edit_text(
            get_texts(db_user.language).t('ADMIN_SERVER_UI_075').format(v0=e),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_SERVER_UI_068'),
                            callback_data='admin_servers',
                        )
                    ]
                ]
            ),
        )

    await callback.answer()


@admin_required
@error_handler
async def show_server_edit_menu(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    text, keyboard = _build_server_edit_view(server, language=db_user.language)

    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode='HTML')
    await callback.answer()


@admin_required
@error_handler
async def show_server_users(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    payload = callback.data.split('admin_server_users_', 1)[-1]
    payload_parts = payload.split('_')

    server_id = int(payload_parts[0])
    page = int(payload_parts[1]) if len(payload_parts) > 1 else 1
    page = max(page, 1)
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    users = await get_server_connected_users(db, server_id)
    total_users = len(users)

    page_size = 10
    total_pages = max((total_users + page_size - 1) // page_size, 1)

    page = min(page, total_pages)

    start_index = (page - 1) * page_size
    end_index = start_index + page_size
    page_users = users[start_index:end_index]

    safe_name = html.escape(server.display_name or '—')
    safe_uuid = html.escape(server.squad_uuid or '—')

    header = [
        get_texts(db_user.language).t('ADMIN_SERVER_UI_015'),
        '',
        get_texts(db_user.language).t('ADMIN_SERVER_UI_016').format(v0=safe_name),
        f'• UUID: <code>{safe_uuid}</code>',
        get_texts(db_user.language).t('ADMIN_SERVER_UI_017').format(v0=total_users),
    ]

    if total_pages > 1:
        header.append(get_texts(db_user.language).t('ADMIN_SERVER_UI_032').format(v0=page, v1=total_pages))

    header.append('')

    text = '\n'.join(header)

    def _get_status_icon(status_text: str) -> str:
        if not status_text:
            return ''

        parts = status_text.split(' ', 1)
        return parts[0] if parts else status_text

    if users:
        lines = []
        for index, user in enumerate(page_users, start=start_index + 1):
            safe_user_name = html.escape(user.full_name)
            if user.telegram_id:
                user_link = f'<a href="tg://user?id={user.telegram_id}">{safe_user_name}</a>'
            else:
                user_link = f'<b>{safe_user_name}</b>'
            lines.append(f'{index}. {user_link}')

        text += '\n' + '\n'.join(lines)
    else:
        text += get_texts(db_user.language).t('ADMIN_SERVER_UI_018')

    keyboard: list[list[types.InlineKeyboardButton]] = []

    for user in page_users:
        display_name = user.full_name
        if len(display_name) > 30:
            display_name = display_name[:27] + '...'

        if settings.is_multi_tariff_enabled() and hasattr(user, 'subscriptions') and user.subscriptions:
            status_parts = []
            for sub in user.subscriptions:
                emoji = '🟢' if sub.is_active else '🔴'
                name = sub.tariff.name if sub.tariff else f'#{sub.id}'
                status_parts.append(f'{emoji}{name}')
            subscription_status = ', '.join(status_parts)
        elif user.subscription:
            subscription_status = user.subscription.status_display
        else:
            subscription_status = get_texts(db_user.language).t('ADMIN_SERVER_UI_045')
        status_icon = _get_status_icon(subscription_status)

        if status_icon:
            button_text = f'{status_icon} {display_name}'
        else:
            button_text = display_name

        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=button_text,
                    callback_data=f'admin_user_manage_{user.id}',
                )
            ]
        )

    if total_pages > 1:
        navigation_buttons: list[types.InlineKeyboardButton] = []

        if page > 1:
            navigation_buttons.append(
                types.InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_SERVER_UI_099'),
                    callback_data=f'admin_server_users_{server_id}_{page - 1}',
                )
            )

        navigation_buttons.append(
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_076').format(v0=page, v1=total_pages),
                callback_data=f'admin_server_users_{server_id}_{page}',
            )
        )

        if page < total_pages:
            navigation_buttons.append(
                types.InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_SERVER_UI_100'),
                    callback_data=f'admin_server_users_{server_id}_{page + 1}',
                )
            )

        keyboard.append(navigation_buttons)

    keyboard.append(
        [
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_077'),
                callback_data=f'admin_server_edit_{server_id}',
            )
        ]
    )

    keyboard.append(
        [
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_078'),
                callback_data='admin_servers_list',
            )
        ]
    )

    await callback.message.edit_text(
        text,
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard),
        parse_mode='HTML',
    )

    await callback.answer()


@admin_required
@error_handler
async def toggle_server_availability(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    new_status = not server.is_available
    await update_server_squad(db, server_id, is_available=new_status)

    await cache.delete_pattern('available_countries*')

    status_text = (
        get_texts(db_user.language).t('ADMIN_SERVER_UI_019')
        if new_status
        else get_texts(db_user.language).t('ADMIN_SERVER_UI_020')
    )
    await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_033').format(v0=status_text))

    server = await get_server_squad_by_id(db, server_id)

    text, keyboard = _build_server_edit_view(server, language=db_user.language)

    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode='HTML')


@admin_required
@error_handler
async def toggle_server_trial_assignment(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    new_status = not server.is_trial_eligible
    await update_server_squad(db, server_id, is_trial_eligible=new_status)

    status_text = (
        get_texts(db_user.language).t('ADMIN_SERVER_UI_021')
        if new_status
        else get_texts(db_user.language).t('ADMIN_SERVER_UI_022')
    )
    await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_034').format(v0=status_text))

    server = await get_server_squad_by_id(db, server_id)

    text, keyboard = _build_server_edit_view(server, language=db_user.language)

    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode='HTML')


@admin_required
@error_handler
async def start_server_edit_price(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    await state.set_data({'server_id': server_id})
    await state.set_state(AdminStates.editing_server_price)

    current_price = (
        f'{int(server.price_rubles)} ₽'
        if server.price_kopeks > 0
        else get_texts(db_user.language).t('ADMIN_SERVER_UI_007')
    )

    await callback.message.edit_text(
        get_texts(db_user.language).t('ADMIN_SERVER_UI_035').format(v0=current_price),
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_SERVER_UI_084'),
                        callback_data=f'admin_server_edit_{server_id}',
                    )
                ]
            ]
        ),
        parse_mode='HTML',
    )
    await callback.answer()


@admin_required
@error_handler
async def process_server_price_edit(message: types.Message, state: FSMContext, db_user: User, db: AsyncSession):
    data = await state.get_data()
    server_id = data.get('server_id')

    try:
        price_rubles = float(message.text.replace(',', '.'))

        if price_rubles < 0:
            await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_079'))
            return

        if price_rubles > 10000:
            await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_080'))
            return

        price_kopeks = int(price_rubles * 100)

        server = await update_server_squad(db, server_id, price_kopeks=price_kopeks)

        if server:
            await state.clear()

            await cache.delete_pattern('available_countries*')

            price_text = (
                f'{int(price_rubles)} ₽' if price_kopeks > 0 else get_texts(db_user.language).t('ADMIN_SERVER_UI_007')
            )
            await message.answer(
                get_texts(db_user.language).t('ADMIN_SERVER_UI_081').format(v0=price_text),
                reply_markup=types.InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            types.InlineKeyboardButton(
                                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_101'),
                                callback_data=f'admin_server_edit_{server_id}',
                            )
                        ]
                    ]
                ),
                parse_mode='HTML',
            )
        else:
            await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_049'))

    except ValueError:
        await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_082'))


@admin_required
@error_handler
async def start_server_edit_name(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    await state.set_data({'server_id': server_id})
    await state.set_state(AdminStates.editing_server_name)

    await callback.message.edit_text(
        get_texts(db_user.language).t('ADMIN_SERVER_UI_036').format(v0=html.escape(server.display_name)),
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_SERVER_UI_084'),
                        callback_data=f'admin_server_edit_{server_id}',
                    )
                ]
            ]
        ),
        parse_mode='HTML',
    )
    await callback.answer()


@admin_required
@error_handler
async def process_server_name_edit(message: types.Message, state: FSMContext, db_user: User, db: AsyncSession):
    data = await state.get_data()
    server_id = data.get('server_id')

    new_name = message.text.strip()

    if len(new_name) > 255:
        await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_046'))
        return

    if len(new_name) < 3:
        await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_047'))
        return

    server = await update_server_squad(db, server_id, display_name=new_name)

    if server:
        await state.clear()

        await cache.delete_pattern('available_countries*')

        await message.answer(
            get_texts(db_user.language).t('ADMIN_SERVER_UI_048').format(v0=new_name),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_SERVER_UI_101'),
                            callback_data=f'admin_server_edit_{server_id}',
                        )
                    ]
                ]
            ),
            parse_mode='HTML',
        )
    else:
        await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_049'))


@admin_required
@error_handler
async def delete_server_confirm(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    text = get_texts(db_user.language).t('ADMIN_SERVER_UI_002').format(v0=html.escape(server.display_name))

    keyboard = [
        [
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_083'),
                callback_data=f'admin_server_delete_confirm_{server_id}',
            ),
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_084'),
                callback_data=f'admin_server_edit_{server_id}',
            ),
        ]
    ]

    await callback.message.edit_text(
        text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard), parse_mode='HTML'
    )
    await callback.answer()


@admin_required
@error_handler
async def delete_server_execute(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    success = await delete_server_squad(db, server_id)

    if success:
        await cache.delete_pattern('available_countries*')

        await callback.message.edit_text(
            get_texts(db_user.language).t('ADMIN_SERVER_UI_050').format(v0=html.escape(server.display_name)),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_SERVER_UI_102'),
                            callback_data='admin_servers_list',
                        )
                    ]
                ]
            ),
            parse_mode='HTML',
        )
    else:
        await callback.message.edit_text(
            get_texts(db_user.language).t('ADMIN_SERVER_UI_051').format(v0=html.escape(server.display_name)),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_SERVER_UI_101'),
                            callback_data=f'admin_server_edit_{server_id}',
                        )
                    ]
                ]
            ),
            parse_mode='HTML',
        )

    await callback.answer()


@admin_required
@error_handler
async def show_server_detailed_stats(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    stats = await get_server_statistics(db)
    available_servers = await get_available_server_squads(db)

    text = (
        get_texts(db_user.language)
        .t('ADMIN_SERVER_UI_003')
        .format(
            v0=stats['total_servers'],
            v1=stats['available_servers'],
            v2=stats['unavailable_servers'],
            v3=stats['servers_with_connections'],
            v4=int(stats['total_revenue_rubles']),
            v5=int(stats['total_revenue_rubles'] / max(stats['servers_with_connections'], 1)),
        )
    )

    sorted_servers = sorted(available_servers, key=lambda x: x.price_kopeks, reverse=True)

    for i, server in enumerate(sorted_servers[:5], 1):
        price_text = (
            f'{int(server.price_rubles)} ₽'
            if server.price_kopeks > 0
            else get_texts(db_user.language).t('ADMIN_SERVER_UI_007')
        )
        text += f'{i}. {html.escape(server.display_name)} - {price_text}\n'

    if not sorted_servers:
        text += get_texts(db_user.language).t('ADMIN_SERVER_UI_023')

    keyboard = [
        [
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_085'),
                callback_data='admin_servers_stats',
            ),
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_086'),
                callback_data='admin_servers_list',
            ),
        ],
        [
            types.InlineKeyboardButton(
                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_068'), callback_data='admin_servers'
            )
        ],
    ]

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


@admin_required
@error_handler
async def start_server_edit_country(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    await state.set_data({'server_id': server_id})
    await state.set_state(AdminStates.editing_server_country)

    current_country = server.country_code or get_texts(db_user.language).t('ADMIN_SERVER_UI_024')

    await callback.message.edit_text(
        get_texts(db_user.language).t('ADMIN_SERVER_UI_037').format(v0=current_country),
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_SERVER_UI_084'),
                        callback_data=f'admin_server_edit_{server_id}',
                    )
                ]
            ]
        ),
        parse_mode='HTML',
    )
    await callback.answer()


@admin_required
@error_handler
async def process_server_country_edit(message: types.Message, state: FSMContext, db_user: User, db: AsyncSession):
    data = await state.get_data()
    server_id = data.get('server_id')

    new_country = message.text.strip().upper()

    if new_country == '-':
        new_country = None
    elif len(new_country) > 5:
        await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_087'))
        return

    server = await update_server_squad(db, server_id, country_code=new_country)

    if server:
        await state.clear()

        await cache.delete_pattern('available_countries*')

        country_text = new_country or get_texts(db_user.language).t('ADMIN_SERVER_UI_038')
        await message.answer(
            get_texts(db_user.language).t('ADMIN_SERVER_UI_052').format(v0=country_text),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_SERVER_UI_101'),
                            callback_data=f'admin_server_edit_{server_id}',
                        )
                    ]
                ]
            ),
            parse_mode='HTML',
        )
    else:
        await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_049'))


@admin_required
@error_handler
async def start_server_edit_limit(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    await state.set_data({'server_id': server_id})
    await state.set_state(AdminStates.editing_server_limit)

    current_limit = server.max_users or get_texts(db_user.language).t('ADMIN_SERVER_UI_025')

    await callback.message.edit_text(
        get_texts(db_user.language).t('ADMIN_SERVER_UI_039').format(v0=current_limit),
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_SERVER_UI_084'),
                        callback_data=f'admin_server_edit_{server_id}',
                    )
                ]
            ]
        ),
        parse_mode='HTML',
    )
    await callback.answer()


@admin_required
@error_handler
async def process_server_limit_edit(message: types.Message, state: FSMContext, db_user: User, db: AsyncSession):
    data = await state.get_data()
    server_id = data.get('server_id')

    try:
        limit = int(message.text.strip())

        if limit < 0:
            await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_088'))
            return

        if limit > 10000:
            await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_089'))
            return

        max_users = limit if limit > 0 else None

        server = await update_server_squad(db, server_id, max_users=max_users)

        if server:
            await state.clear()

            limit_text = (
                get_texts(db_user.language).t('ADMIN_SERVER_UI_053').format(v0=limit)
                if limit > 0
                else get_texts(db_user.language).t('ADMIN_SERVER_UI_025')
            )
            await message.answer(
                get_texts(db_user.language).t('ADMIN_SERVER_UI_090').format(v0=limit_text),
                reply_markup=types.InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            types.InlineKeyboardButton(
                                text=get_texts(db_user.language).t('ADMIN_SERVER_UI_101'),
                                callback_data=f'admin_server_edit_{server_id}',
                            )
                        ]
                    ]
                ),
                parse_mode='HTML',
            )
        else:
            await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_049'))

    except ValueError:
        await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_091'))


@admin_required
@error_handler
async def start_server_edit_description(
    callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession
):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    await state.set_data({'server_id': server_id})
    await state.set_state(AdminStates.editing_server_description)

    current_desc = server.description or get_texts(db_user.language).t('ADMIN_SERVER_UI_026')

    await callback.message.edit_text(
        get_texts(db_user.language).t('ADMIN_SERVER_UI_040').format(v0=current_desc),
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_SERVER_UI_084'),
                        callback_data=f'admin_server_edit_{server_id}',
                    )
                ]
            ]
        ),
        parse_mode='HTML',
    )
    await callback.answer()


@admin_required
@error_handler
async def process_server_description_edit(message: types.Message, state: FSMContext, db_user: User, db: AsyncSession):
    data = await state.get_data()
    server_id = data.get('server_id')

    new_description = message.text.strip()

    if new_description == '-':
        new_description = None
    elif len(new_description) > 1000:
        await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_092'))
        return

    server = await update_server_squad(db, server_id, description=new_description)

    if server:
        await state.clear()

        desc_text = new_description or get_texts(db_user.language).t('ADMIN_SERVER_UI_041')
        await cache.delete_pattern('available_countries*')
        await message.answer(
            get_texts(db_user.language).t('ADMIN_SERVER_UI_054').format(v0=desc_text),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_SERVER_UI_101'),
                            callback_data=f'admin_server_edit_{server_id}',
                        )
                    ]
                ]
            ),
            parse_mode='HTML',
        )
    else:
        await message.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_049'))


@admin_required
@error_handler
async def start_server_edit_promo_groups(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
    db: AsyncSession,
):
    server_id = int(callback.data.split('_')[-1])
    server = await get_server_squad_by_id(db, server_id)

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_044'), show_alert=True)
        return

    promo_groups_data = await get_promo_groups_with_counts(db)
    promo_groups = [
        {'id': group.id, 'name': group.name, 'is_default': group.is_default} for group, _ in promo_groups_data
    ]

    if not promo_groups:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_055'), show_alert=True)
        return

    selected_ids = {pg.id for pg in server.allowed_promo_groups}
    if not selected_ids:
        default_group = next((pg for pg in promo_groups if pg['is_default']), None)
        if default_group:
            selected_ids.add(default_group['id'])

    await state.set_state(AdminStates.editing_server_promo_groups)
    await state.set_data(
        {
            'server_id': server_id,
            'promo_groups': promo_groups,
            'selected_promo_groups': list(selected_ids),
            'server_name': server.display_name,
        }
    )

    text = get_texts(db_user.language).t('ADMIN_SERVER_UI_004').format(v0=html.escape(server.display_name))

    await callback.message.edit_text(
        text,
        reply_markup=_build_server_promo_groups_keyboard(
            server_id, promo_groups, selected_ids, language=db_user.language
        ),
        parse_mode='HTML',
    )
    await callback.answer()


@admin_required
@error_handler
async def toggle_server_promo_group(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
    db: AsyncSession,
):
    parts = callback.data.split('_')
    server_id = int(parts[4])
    group_id = int(parts[5])

    data = await state.get_data()
    if not data or data.get('server_id') != server_id:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_056'), show_alert=True)
        return

    selected = {int(pg_id) for pg_id in data.get('selected_promo_groups', [])}
    promo_groups = data.get('promo_groups', [])

    if group_id in selected:
        if len(selected) == 1:
            await callback.answer(
                get_texts(db_user.language).t('ADMIN_SERVER_UI_093'),
                show_alert=True,
            )
            return
        selected.remove(group_id)
        message = get_texts(db_user.language).t('ADMIN_SERVER_UI_027')
    else:
        selected.add(group_id)
        message = get_texts(db_user.language).t('ADMIN_SERVER_UI_028')

    await state.update_data(selected_promo_groups=list(selected))

    await callback.message.edit_reply_markup(
        reply_markup=_build_server_promo_groups_keyboard(server_id, promo_groups, selected, language=db_user.language)
    )
    await callback.answer(message)


@admin_required
@error_handler
async def save_server_promo_groups(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
    db: AsyncSession,
):
    data = await state.get_data()
    if not data:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_057'), show_alert=True)
        return

    server_id = data.get('server_id')
    selected = data.get('selected_promo_groups', [])

    if not selected:
        await callback.answer(
            get_texts(db_user.language).t('ADMIN_SERVER_UI_058'),
            show_alert=True,
        )
        return

    try:
        server = await update_server_squad_promo_groups(db, server_id, selected)
    except ValueError as exc:
        await callback.answer(f'❌ {exc}', show_alert=True)
        return

    if not server:
        await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_059'), show_alert=True)
        return

    await cache.delete_pattern('available_countries*')
    await state.clear()

    text, keyboard = _build_server_edit_view(server, language=db_user.language)

    await callback.message.edit_text(
        text,
        reply_markup=keyboard,
        parse_mode='HTML',
    )
    await callback.answer(get_texts(db_user.language).t('ADMIN_SERVER_UI_042'))


@admin_required
@error_handler
async def sync_server_user_counts_handler(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    await callback.message.edit_text(
        get_texts(db_user.language).t('ADMIN_SERVER_UI_043'),
        reply_markup=None,
    )

    try:
        from app.database.crud.server_squad import sync_server_user_counts

        updated_count = await sync_server_user_counts(db)

        text = get_texts(db_user.language).t('ADMIN_SERVER_UI_029').format(v0=updated_count)

        keyboard = [
            [
                types.InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_SERVER_UI_070'),
                    callback_data='admin_servers_list',
                ),
                types.InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_SERVER_UI_098'),
                    callback_data='admin_servers_sync_counts',
                ),
            ],
            [
                types.InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_SERVER_UI_068'), callback_data='admin_servers'
                )
            ],
        ]

        await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))

    except Exception as e:
        logger.error('Ошибка синхронизации счетчиков', error=e)
        await callback.message.edit_text(
            get_texts(db_user.language).t('ADMIN_SERVER_UI_075').format(v0=e),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_SERVER_UI_068'),
                            callback_data='admin_servers',
                        )
                    ]
                ]
            ),
        )

    await callback.answer()


@admin_required
@error_handler
async def handle_servers_pagination(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    page = int(callback.data.split('_')[-1])
    await show_servers_list(callback, db_user, db, page)


def register_handlers(dp: Dispatcher):
    dp.callback_query.register(show_servers_menu, F.data == 'admin_servers')
    dp.callback_query.register(show_servers_list, F.data == 'admin_servers_list')
    dp.callback_query.register(sync_servers_with_remnawave, F.data == 'admin_servers_sync')
    dp.callback_query.register(sync_server_user_counts_handler, F.data == 'admin_servers_sync_counts')
    dp.callback_query.register(show_server_detailed_stats, F.data == 'admin_servers_stats')

    dp.callback_query.register(
        show_server_edit_menu,
        F.data.startswith('admin_server_edit_')
        & ~F.data.contains('name')
        & ~F.data.contains('price')
        & ~F.data.contains('country')
        & ~F.data.contains('limit')
        & ~F.data.contains('desc')
        & ~F.data.contains('promo'),
    )
    dp.callback_query.register(toggle_server_availability, F.data.startswith('admin_server_toggle_'))
    dp.callback_query.register(toggle_server_trial_assignment, F.data.startswith('admin_server_trial_'))
    dp.callback_query.register(show_server_users, F.data.startswith('admin_server_users_'))

    dp.callback_query.register(start_server_edit_name, F.data.startswith('admin_server_edit_name_'))
    dp.callback_query.register(start_server_edit_price, F.data.startswith('admin_server_edit_price_'))
    dp.callback_query.register(start_server_edit_country, F.data.startswith('admin_server_edit_country_'))
    dp.callback_query.register(start_server_edit_promo_groups, F.data.startswith('admin_server_edit_promo_'))
    dp.callback_query.register(start_server_edit_limit, F.data.startswith('admin_server_edit_limit_'))
    dp.callback_query.register(start_server_edit_description, F.data.startswith('admin_server_edit_desc_'))

    dp.message.register(process_server_name_edit, AdminStates.editing_server_name)
    dp.message.register(process_server_price_edit, AdminStates.editing_server_price)
    dp.message.register(process_server_country_edit, AdminStates.editing_server_country)
    dp.message.register(process_server_limit_edit, AdminStates.editing_server_limit)
    dp.message.register(process_server_description_edit, AdminStates.editing_server_description)
    dp.callback_query.register(toggle_server_promo_group, F.data.startswith('admin_server_promo_toggle_'))
    dp.callback_query.register(save_server_promo_groups, F.data.startswith('admin_server_promo_save_'))

    dp.callback_query.register(
        delete_server_confirm, F.data.startswith('admin_server_delete_') & ~F.data.contains('confirm')
    )
    dp.callback_query.register(delete_server_execute, F.data.startswith('admin_server_delete_confirm_'))

    dp.callback_query.register(handle_servers_pagination, F.data.startswith('admin_servers_list_page_'))
