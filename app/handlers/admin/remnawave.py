import html
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from aiogram import Dispatcher, F, types
from aiogram.fsm.context import FSMContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.server_squad import (
    count_active_users_for_squad,
    get_all_server_squads,
    get_server_squad_by_uuid,
)
from app.database.models import User
from app.external.remnawave_api import (
    INTERNAL_SQUAD_NAME_MAX_LENGTH,
    INTERNAL_SQUAD_NAME_MIN_LENGTH,
    is_valid_internal_squad_name,
)
from app.keyboards.admin import (
    get_admin_remnawave_keyboard,
    get_node_management_keyboard,
    get_squad_edit_keyboard,
    get_squad_management_keyboard,
)
from app.localization.texts import get_texts
from app.services.remnawave_service import RemnaWaveConfigurationError, RemnaWaveService
from app.services.remnawave_sync_service import (
    FullSyncAlreadyRunning,
    RemnaWaveAutoSyncStatus,
    is_full_sync_running,
    perform_full_sync,
    remnawave_sync_service,
)
from app.services.system_settings_service import bot_configuration_service
from app.states import (
    RemnaWaveSyncStates,
    SquadCreateStates,
    SquadMigrationStates,
    SquadRenameStates,
)
from app.utils.decorators import admin_required, error_handler
from app.utils.formatters import format_bytes, format_datetime


logger = structlog.get_logger(__name__)

squad_inbound_selections = {}
squad_create_data = {}

MIGRATION_PAGE_SIZE = 8


def _localize_panel_value(texts, value: Any) -> Any:
    """Localize the service's closed display vocabulary, preserving unknown API data."""
    if not isinstance(value, str):
        return value
    known = {
        'ACTIVE': ('ACTIVE', 'Активен'),
        'DISABLED': ('DISABLED', 'Отключён'),
        'LIMITED': ('LIMITED', 'Лимит исчерпан'),
        'EXPIRED': ('EXPIRED', 'Истёк'),
        'high': ('HIGH', 'Высокий'),
        'medium': ('MEDIUM', 'Средний'),
        'low': ('LOW', 'Низкий'),
        'Подключение успешно': ('CONNECTED', 'Подключение успешно'),
        'RemnaWave API не настроен': ('NOT_CONFIGURED', 'RemnaWave API не настроен'),
        'REMNAWAVE_API_URL не настроен': ('URL_NOT_CONFIGURED', 'REMNAWAVE_API_URL не настроен'),
        'REMNAWAVE_API_KEY не настроен': ('KEY_NOT_CONFIGURED', 'REMNAWAVE_API_KEY не настроен'),
        '1-2 минуты': ('TIME_SHORT', '1-2 минуты'),
        '3-5 минут': ('TIME_LONG', '3-5 минут'),
        'Рекомендуется регулярная синхронизация данных': (
            'REGULAR_SYNC',
            'Рекомендуется регулярная синхронизация данных',
        ),
        'Ошибка анализа - рекомендуется полная синхронизация': (
            'ANALYSIS_ERROR',
            'Ошибка анализа - рекомендуется полная синхронизация',
        ),
    }
    if value in known:
        key, source = known[value]
        return texts.t(f'ADMIN_PANEL_VALUE_{key}', source)
    for prefix, key, source in (
        ('Ошибка API: ', 'API_ERROR', 'Ошибка API: {detail}'),
        ('Ошибка подключения: ', 'CONNECTION_ERROR', 'Ошибка подключения: {detail}'),
    ):
        if value.startswith(prefix):
            return texts.t(f'ADMIN_PANEL_VALUE_{key}', source).format(detail=value[len(prefix) :])
    patterns = (
        (
            r'Найдено ([0-9]+) пользователей без связи с Remnawave',
            'NO_PANEL_LINK',
            'Найдено {count} пользователей без связи с Remnawave',
        ),
        (
            r'Найдено ([0-9]+) активных подписок с истекшим сроком',
            'ACTIVE_EXPIRED',
            'Найдено {count} активных подписок с истекшим сроком',
        ),
    )
    for pattern, key, source in patterns:
        match = re.fullmatch(pattern, value)
        if match:
            return texts.t(f'ADMIN_PANEL_VALUE_{key}', source).format(count=match[1])
    return value


def _format_duration(seconds: float, language: str = 'ru') -> str:
    texts = get_texts(language)
    if seconds < 1:
        return texts.t('ADMIN_REMNAWAVE_UI_FORMAT_DURATION_000')

    minutes, sec = divmod(int(seconds), 60)
    if minutes:
        if sec:
            return texts.t('ADMIN_REMNAWAVE_UI_FORMAT_DURATION_001').format(value1=minutes, value2=sec)
        return texts.t('ADMIN_REMNAWAVE_UI_FORMAT_DURATION_002').format(value1=minutes)
    return texts.t('ADMIN_REMNAWAVE_UI_FORMAT_DURATION_003').format(value1=sec)


def _format_user_stats(stats: dict[str, Any] | None, language: str = 'ru') -> str:
    texts = get_texts(language)
    if not stats:
        return '—'

    created = stats.get('created', 0)
    updated = stats.get('updated', 0)
    deleted = stats.get('deleted', stats.get('deactivated', 0))
    errors = stats.get('errors', 0)

    return texts.t('ADMIN_REMNAWAVE_UI_FORMAT_USER_STATS_004').format(
        value1=created, value2=updated, value3=deleted, value4=errors
    )


def _format_server_stats(stats: dict[str, Any] | None, language: str = 'ru') -> str:
    texts = get_texts(language)
    if not stats:
        return '—'

    created = stats.get('created', 0)
    updated = stats.get('updated', 0)
    removed = stats.get('removed', 0)
    total = stats.get('total', 0)

    return texts.t('ADMIN_REMNAWAVE_UI_FORMAT_SERVER_STATS_005').format(
        value1=created, value2=updated, value3=removed, value4=total
    )


def _build_auto_sync_view(
    status: RemnaWaveAutoSyncStatus, language: str = 'ru'
) -> tuple[str, types.InlineKeyboardMarkup]:
    texts = get_texts(language)
    times_text = ', '.join(t.strftime('%H:%M') for t in status.times) if status.times else '—'
    next_run_text = format_datetime(status.next_run) if status.next_run else '—'

    if status.last_run_finished_at:
        finished_text = format_datetime(status.last_run_finished_at)
        started_text = format_datetime(status.last_run_started_at) if status.last_run_started_at else '—'
        duration = status.last_run_finished_at - status.last_run_started_at if status.last_run_started_at else None
        duration_text = f' ({_format_duration(duration.total_seconds(), language=language)})' if duration else ''
        reason_map = {
            'manual': texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_006'),
            'auto': texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_007'),
            'immediate': texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_008'),
        }
        reason_text = reason_map.get(status.last_run_reason or '', '—')
        result_icon = '✅' if status.last_run_success else '❌'
        result_label = (
            texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_009')
            if status.last_run_success
            else texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_010')
        )
        error_block = (
            texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_011').format(value1=status.last_run_error)
            if status.last_run_error
            else ''
        )
        last_run_text = texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_012').format(
            value1=result_icon,
            value2=result_label,
            value3=started_text,
            value4=finished_text,
            value5=duration_text,
            value6=reason_text,
            value7=error_block,
        )
    elif status.last_run_started_at:
        last_run_text = (
            texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_013')
            if status.is_running
            else texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_014').format(
                value1=format_datetime(status.last_run_started_at)
            )
        )
    else:
        last_run_text = '—'

    running_text = (
        texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_015')
        if status.is_running
        else texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_016')
    )
    toggle_text = (
        texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_017')
        if status.enabled
        else texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_018')
    )

    text = texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_019').format(
        value1=texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_020')
        if status.enabled
        else texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_021'),
        value2=times_text,
        value3=next_run_text if status.enabled else '—',
        value4=running_text,
        value5=last_run_text,
        value6=_format_user_stats(status.last_user_stats, language=language),
        value7=_format_server_stats(status.last_server_stats, language=language),
    )

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_022'),
                    callback_data='remnawave_auto_sync_run',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=toggle_text,
                    callback_data='remnawave_auto_sync_toggle',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_023'),
                    callback_data='remnawave_auto_sync_times',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'),
                    callback_data='admin_rw_sync',
                )
            ],
        ]
    )

    return text, keyboard


def _format_migration_server_label(texts, server) -> str:
    status = (
        texts.t('ADMIN_SQUAD_MIGRATION_STATUS_AVAILABLE')
        if getattr(server, 'is_available', True)
        else texts.t('ADMIN_SQUAD_MIGRATION_STATUS_UNAVAILABLE')
    )
    return texts.t('ADMIN_SQUAD_MIGRATION_SERVER_LABEL').format(
        name=html.escape(server.display_name), users=server.current_users, status=status
    )


def _build_migration_keyboard(
    texts,
    squads,
    page: int,
    total_pages: int,
    stage: str,
    *,
    exclude_uuid: str = None,
):
    prefix = 'admin_migration_source' if stage == 'source' else 'admin_migration_target'
    rows = []
    has_items = False

    button_template = texts.t('ADMIN_SQUAD_MIGRATION_SQUAD_BUTTON')

    for squad in squads:
        if exclude_uuid and squad.squad_uuid == exclude_uuid:
            continue

        has_items = True
        status = (
            texts.t('ADMIN_SQUAD_MIGRATION_STATUS_AVAILABLE_SHORT')
            if getattr(squad, 'is_available', True)
            else texts.t('ADMIN_SQUAD_MIGRATION_STATUS_UNAVAILABLE_SHORT')
        )
        rows.append(
            [
                types.InlineKeyboardButton(
                    text=button_template.format(
                        name=squad.display_name,
                        users=squad.current_users,
                        status=status,
                    ),
                    callback_data=f'{prefix}_{squad.squad_uuid}',
                )
            ]
        )

    if total_pages > 1:
        nav_buttons = []
        if page > 1:
            nav_buttons.append(
                types.InlineKeyboardButton(
                    text='⬅️',
                    callback_data=f'{prefix}_page_{page - 1}',
                )
            )
        nav_buttons.append(
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_SQUAD_MIGRATION_PAGE').format(page=page, pages=total_pages),
                callback_data='admin_migration_page_info',
            )
        )
        if page < total_pages:
            nav_buttons.append(
                types.InlineKeyboardButton(
                    text='➡️',
                    callback_data=f'{prefix}_page_{page + 1}',
                )
            )
        rows.append(nav_buttons)

    rows.append(
        [
            types.InlineKeyboardButton(
                text=texts.CANCEL,
                callback_data='admin_migration_cancel',
            )
        ]
    )

    return types.InlineKeyboardMarkup(inline_keyboard=rows), has_items


async def _fetch_migration_page(
    db: AsyncSession,
    page: int,
):
    squads, total = await get_all_server_squads(
        db,
        page=max(1, page),
        limit=MIGRATION_PAGE_SIZE,
    )
    total_pages = max(1, math.ceil(total / MIGRATION_PAGE_SIZE))

    page = max(page, 1)
    if page > total_pages:
        page = total_pages
        squads, total = await get_all_server_squads(
            db,
            page=page,
            limit=MIGRATION_PAGE_SIZE,
        )
        total_pages = max(1, math.ceil(total / MIGRATION_PAGE_SIZE))

    return squads, page, total_pages


@admin_required
@error_handler
async def show_squad_migration_menu(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)

    await state.clear()

    squads, page, total_pages = await _fetch_migration_page(db, page=1)
    keyboard, has_items = _build_migration_keyboard(
        texts,
        squads,
        page,
        total_pages,
        'source',
    )

    message = texts.t('ADMIN_SQUAD_MIGRATION_TITLE') + '\n\n' + texts.t('ADMIN_SQUAD_MIGRATION_SELECT_SOURCE')

    if not has_items:
        message += '\n\n' + texts.t('ADMIN_SQUAD_MIGRATION_NO_OPTIONS')

    await state.set_state(SquadMigrationStates.selecting_source)

    await callback.message.edit_text(
        message,
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )
    await callback.answer()


@admin_required
@error_handler
async def paginate_migration_source(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    if await state.get_state() != SquadMigrationStates.selecting_source:
        await callback.answer()
        return

    try:
        page = int(callback.data.split('_page_')[-1])
    except (ValueError, IndexError):
        await callback.answer()
        return

    squads, page, total_pages = await _fetch_migration_page(db, page=page)
    texts = get_texts(db_user.language)
    keyboard, has_items = _build_migration_keyboard(
        texts,
        squads,
        page,
        total_pages,
        'source',
    )

    message = texts.t('ADMIN_SQUAD_MIGRATION_TITLE') + '\n\n' + texts.t('ADMIN_SQUAD_MIGRATION_SELECT_SOURCE')

    if not has_items:
        message += '\n\n' + texts.t('ADMIN_SQUAD_MIGRATION_NO_OPTIONS')

    await callback.message.edit_text(
        message,
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )
    await callback.answer()


@admin_required
@error_handler
async def handle_migration_source_selection(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    if await state.get_state() != SquadMigrationStates.selecting_source:
        await callback.answer()
        return

    if '_page_' in callback.data:
        await callback.answer()
        return

    source_uuid = callback.data.replace('admin_migration_source_', '', 1)

    texts = get_texts(db_user.language)
    server = await get_server_squad_by_uuid(db, source_uuid)

    if not server:
        await callback.answer(
            texts.t('ADMIN_SQUAD_MIGRATION_SQUAD_NOT_FOUND'),
            show_alert=True,
        )
        return

    await state.update_data(
        source_uuid=server.squad_uuid,
        source_display=_format_migration_server_label(texts, server),
    )

    squads, page, total_pages = await _fetch_migration_page(db, page=1)
    keyboard, has_items = _build_migration_keyboard(
        texts,
        squads,
        page,
        total_pages,
        'target',
        exclude_uuid=server.squad_uuid,
    )

    message = (
        texts.t('ADMIN_SQUAD_MIGRATION_TITLE')
        + '\n\n'
        + texts.t('ADMIN_SQUAD_MIGRATION_SELECTED_SOURCE').format(source=_format_migration_server_label(texts, server))
        + '\n\n'
        + texts.t('ADMIN_SQUAD_MIGRATION_SELECT_TARGET')
    )

    if not has_items:
        message += '\n\n' + texts.t('ADMIN_SQUAD_MIGRATION_TARGET_EMPTY')

    await state.set_state(SquadMigrationStates.selecting_target)

    await callback.message.edit_text(
        message,
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )
    await callback.answer()


@admin_required
@error_handler
async def paginate_migration_target(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    if await state.get_state() != SquadMigrationStates.selecting_target:
        await callback.answer()
        return

    try:
        page = int(callback.data.split('_page_')[-1])
    except (ValueError, IndexError):
        await callback.answer()
        return

    data = await state.get_data()
    source_uuid = data.get('source_uuid')
    if not source_uuid:
        await callback.answer()
        return

    texts = get_texts(db_user.language)

    squads, page, total_pages = await _fetch_migration_page(db, page=page)
    keyboard, has_items = _build_migration_keyboard(
        texts,
        squads,
        page,
        total_pages,
        'target',
        exclude_uuid=source_uuid,
    )

    source_display = data.get('source_display') or source_uuid

    message = (
        texts.t('ADMIN_SQUAD_MIGRATION_TITLE')
        + '\n\n'
        + texts.t('ADMIN_SQUAD_MIGRATION_SELECTED_SOURCE').format(source=source_display)
        + '\n\n'
        + texts.t('ADMIN_SQUAD_MIGRATION_SELECT_TARGET')
    )

    if not has_items:
        message += '\n\n' + texts.t('ADMIN_SQUAD_MIGRATION_TARGET_EMPTY')

    await callback.message.edit_text(
        message,
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )
    await callback.answer()


@admin_required
@error_handler
async def handle_migration_target_selection(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    current_state = await state.get_state()
    if current_state != SquadMigrationStates.selecting_target:
        await callback.answer()
        return

    if '_page_' in callback.data:
        await callback.answer()
        return

    data = await state.get_data()
    source_uuid = data.get('source_uuid')

    if not source_uuid:
        await callback.answer()
        return

    target_uuid = callback.data.replace('admin_migration_target_', '', 1)

    texts = get_texts(db_user.language)

    if target_uuid == source_uuid:
        await callback.answer(
            texts.t('ADMIN_SQUAD_MIGRATION_SAME_SQUAD'),
            show_alert=True,
        )
        return

    target_server = await get_server_squad_by_uuid(db, target_uuid)
    if not target_server:
        await callback.answer(
            texts.t('ADMIN_SQUAD_MIGRATION_SQUAD_NOT_FOUND'),
            show_alert=True,
        )
        return

    source_display = data.get('source_display') or source_uuid

    users_to_move = await count_active_users_for_squad(db, source_uuid)

    await state.update_data(
        target_uuid=target_server.squad_uuid,
        target_display=_format_migration_server_label(texts, target_server),
        migration_count=users_to_move,
    )

    await state.set_state(SquadMigrationStates.confirming)

    message_lines = [
        texts.t('ADMIN_SQUAD_MIGRATION_TITLE'),
        '',
        texts.t('ADMIN_SQUAD_MIGRATION_CONFIRM_DETAILS'),
        texts.t('ADMIN_SQUAD_MIGRATION_CONFIRM_SOURCE').format(source=source_display),
        texts.t('ADMIN_SQUAD_MIGRATION_CONFIRM_TARGET').format(
            target=_format_migration_server_label(texts, target_server)
        ),
        texts.t('ADMIN_SQUAD_MIGRATION_CONFIRM_COUNT').format(count=users_to_move),
        '',
        texts.t('ADMIN_SQUAD_MIGRATION_CONFIRM_PROMPT'),
    ]

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_SQUAD_MIGRATION_CONFIRM_BUTTON'),
                    callback_data='admin_migration_confirm',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_SQUAD_MIGRATION_CHANGE_TARGET'),
                    callback_data='admin_migration_change_target',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.CANCEL,
                    callback_data='admin_migration_cancel',
                )
            ],
        ]
    )

    await callback.message.edit_text(
        '\n'.join(message_lines),
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )
    await callback.answer()


@admin_required
@error_handler
async def change_migration_target(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    data = await state.get_data()
    source_uuid = data.get('source_uuid')

    if not source_uuid:
        await callback.answer()
        return

    await state.set_state(SquadMigrationStates.selecting_target)

    texts = get_texts(db_user.language)
    squads, page, total_pages = await _fetch_migration_page(db, page=1)
    keyboard, has_items = _build_migration_keyboard(
        texts,
        squads,
        page,
        total_pages,
        'target',
        exclude_uuid=source_uuid,
    )

    source_display = data.get('source_display') or source_uuid

    message = (
        texts.t('ADMIN_SQUAD_MIGRATION_TITLE')
        + '\n\n'
        + texts.t('ADMIN_SQUAD_MIGRATION_SELECTED_SOURCE').format(source=source_display)
        + '\n\n'
        + texts.t('ADMIN_SQUAD_MIGRATION_SELECT_TARGET')
    )

    if not has_items:
        message += '\n\n' + texts.t('ADMIN_SQUAD_MIGRATION_TARGET_EMPTY')

    await callback.message.edit_text(
        message,
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )
    await callback.answer()


@admin_required
@error_handler
async def confirm_squad_migration(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    current_state = await state.get_state()
    if current_state != SquadMigrationStates.confirming:
        await callback.answer()
        return

    data = await state.get_data()
    source_uuid = data.get('source_uuid')
    target_uuid = data.get('target_uuid')

    if not source_uuid or not target_uuid:
        await callback.answer()
        return

    texts = get_texts(db_user.language)
    remnawave_service = RemnaWaveService()

    await callback.answer(texts.t('ADMIN_SQUAD_MIGRATION_IN_PROGRESS'))

    try:
        result = await remnawave_service.migrate_squad_users(
            db,
            source_uuid=source_uuid,
            target_uuid=target_uuid,
        )
    except RemnaWaveConfigurationError as error:
        message = texts.t('ADMIN_SQUAD_MIGRATION_API_ERROR').format(error=str(error))
        reply_markup = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=texts.t('ADMIN_SQUAD_MIGRATION_BACK_BUTTON'),
                        callback_data='admin_remnawave',
                    )
                ]
            ]
        )
        await callback.message.edit_text(message, reply_markup=reply_markup)
        await state.clear()
        return

    source_display = data.get('source_display') or source_uuid
    target_display = data.get('target_display') or target_uuid

    if not result.get('success'):
        error_message = result.get('message') or ''
        error_code = result.get('error') or 'unexpected'
        message = texts.t('ADMIN_SQUAD_MIGRATION_ERROR').format(code=error_code, details=error_message)
        reply_markup = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=texts.t('ADMIN_SQUAD_MIGRATION_BACK_BUTTON'),
                        callback_data='admin_remnawave',
                    )
                ],
                [
                    types.InlineKeyboardButton(
                        text=texts.t('ADMIN_SQUAD_MIGRATION_NEW_BUTTON'),
                        callback_data='admin_rw_migration',
                    )
                ],
            ]
        )
        await callback.message.edit_text(message, reply_markup=reply_markup)
        await state.clear()
        return

    message_lines = [
        texts.t('ADMIN_SQUAD_MIGRATION_SUCCESS_TITLE'),
        '',
        texts.t('ADMIN_SQUAD_MIGRATION_CONFIRM_SOURCE').format(source=source_display),
        texts.t('ADMIN_SQUAD_MIGRATION_CONFIRM_TARGET').format(target=target_display),
        '',
        texts.t('ADMIN_SQUAD_MIGRATION_RESULT_TOTAL').format(count=result.get('total', 0)),
        texts.t('ADMIN_SQUAD_MIGRATION_RESULT_UPDATED').format(count=result.get('updated', 0)),
    ]

    panel_updated = result.get('panel_updated', 0)
    panel_failed = result.get('panel_failed', 0)

    if panel_updated:
        message_lines.append(texts.t('ADMIN_SQUAD_MIGRATION_RESULT_PANEL_UPDATED').format(count=panel_updated))
    if panel_failed:
        message_lines.append(texts.t('ADMIN_SQUAD_MIGRATION_RESULT_PANEL_FAILED').format(count=panel_failed))

    reply_markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_SQUAD_MIGRATION_NEW_BUTTON'),
                    callback_data='admin_rw_migration',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_SQUAD_MIGRATION_BACK_BUTTON'),
                    callback_data='admin_remnawave',
                )
            ],
        ]
    )

    await callback.message.edit_text(
        '\n'.join(message_lines),
        reply_markup=reply_markup,
        disable_web_page_preview=True,
    )
    await state.clear()


@admin_required
@error_handler
async def cancel_squad_migration(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    await state.clear()

    message = texts.t('ADMIN_SQUAD_MIGRATION_CANCELLED')

    reply_markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_SQUAD_MIGRATION_BACK_BUTTON'),
                    callback_data='admin_remnawave',
                )
            ]
        ]
    )

    await callback.message.edit_text(message, reply_markup=reply_markup)
    await callback.answer()


@admin_required
@error_handler
async def handle_migration_page_info(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    await callback.answer(
        texts.t('ADMIN_SQUAD_MIGRATION_PAGE_HINT'),
        show_alert=False,
    )


@admin_required
@error_handler
async def show_remnawave_menu(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    remnawave_service = RemnaWaveService()
    connection_test = await remnawave_service.test_api_connection()

    status = connection_test.get('status')
    if status == 'connected':
        status_emoji = '✅'
    elif status == 'not_configured':
        status_emoji = 'ℹ️'
    else:
        status_emoji = '❌'

    api_url_display = settings.REMNAWAVE_API_URL or '—'

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_REMNAWAVE_MENU_025').format(
        value1=status_emoji,
        value2=_localize_panel_value(
            texts, connection_test.get('message', texts.t('ADMIN_REMNAWAVE_UI_SHOW_REMNAWAVE_MENU_026'))
        ),
        value3=api_url_display,
    )

    await callback.message.edit_text(text, reply_markup=get_admin_remnawave_keyboard(db_user.language))
    await callback.answer()


@admin_required
@error_handler
async def show_system_stats(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    remnawave_service = RemnaWaveService()
    stats = await remnawave_service.get_system_statistics()

    if 'error' in stats:
        await callback.message.edit_text(
            texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_027').format(value1=stats['error']),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'),
                            callback_data='admin_remnawave',
                        )
                    ]
                ]
            ),
        )
        await callback.answer()
        return

    system = stats.get('system', {})
    users_by_status = stats.get('users_by_status', {})
    server_info = stats.get('server_info', {})
    bandwidth = stats.get('bandwidth', {})
    traffic_periods = stats.get('traffic_periods', {})
    nodes_realtime = stats.get('nodes_realtime', [])
    nodes_weekly = stats.get('nodes_weekly', [])

    memory_total = server_info.get('memory_total', 1)
    memory_used_percent = (server_info.get('memory_used', 0) / memory_total * 100) if memory_total > 0 else 0

    uptime_seconds = server_info.get('uptime_seconds', 0)
    uptime_days = int(uptime_seconds // 86400)
    uptime_hours = int((uptime_seconds % 86400) // 3600)
    uptime_str = texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_029').format(value1=uptime_days, value2=uptime_hours)

    users_status_text = ''
    for status, count in users_by_status.items():
        status_emoji = {'ACTIVE': '✅', 'DISABLED': '❌', 'LIMITED': '⚠️', 'EXPIRED': '⏰'}.get(status, '❓')
        users_status_text += f'  {status_emoji} {_localize_panel_value(texts, status)}: {count}\n'

    top_nodes_text = ''
    for i, node in enumerate(nodes_weekly[:3], 1):
        top_nodes_text += f'  {i}. {node["name"]}: {format_bytes(node["total_bytes"])}\n'

    realtime_nodes_text = ''
    for node in nodes_realtime[:3]:
        node_total = node.get('downloadBytes', 0) + node.get('uploadBytes', 0)
        if node_total > 0:
            realtime_nodes_text += (
                f'  📡 {node.get("nodeName", texts.t("ADMIN_PANEL_VALUE_UNKNOWN_NODE"))}: {format_bytes(node_total)}\n'
            )

    def format_traffic_change(difference_str):
        if not difference_str or difference_str == '0':
            return ''
        if difference_str.startswith('-'):
            return f' (🔻 {difference_str[1:]})'
        return f' (🔺 {difference_str})'

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_030').format(
        value1=server_info.get('cpu_cores', 0),
        value2=format_bytes(server_info.get('memory_used', 0)),
        value3=format_bytes(memory_total),
        value4=format(memory_used_percent, '.1f'),
        value5=format_bytes(server_info.get('memory_free', 0)),
        value6=uptime_str,
        value7=system.get('total_users', 0),
        value8=system.get('users_online', 0),
        value9=system.get('users_last_day', 0),
        value10=system.get('users_last_week', 0),
        value11=system.get('users_never_online', 0),
        value12=users_status_text,
        value13=system.get('nodes_online', 0),
    )

    if realtime_nodes_text:
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_031').format(value1=realtime_nodes_text)

    if top_nodes_text:
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_032').format(value1=top_nodes_text)

    text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_033').format(
        value1=format_bytes(system.get('total_user_traffic', 0)),
        value2=format_bytes(traffic_periods.get('last_2_days', {}).get('current', 0)),
        value3=format_traffic_change(traffic_periods.get('last_2_days', {}).get('difference', '')),
        value4=format_bytes(traffic_periods.get('last_7_days', {}).get('current', 0)),
        value5=format_traffic_change(traffic_periods.get('last_7_days', {}).get('difference', '')),
        value6=format_bytes(traffic_periods.get('last_30_days', {}).get('current', 0)),
        value7=format_traffic_change(traffic_periods.get('last_30_days', {}).get('difference', '')),
        value8=format_bytes(traffic_periods.get('current_month', {}).get('current', 0)),
        value9=format_traffic_change(traffic_periods.get('current_month', {}).get('difference', '')),
        value10=format_bytes(traffic_periods.get('current_year', {}).get('current', 0)),
        value11=format_traffic_change(traffic_periods.get('current_year', {}).get('difference', '')),
    )

    if bandwidth.get('realtime_total', 0) > 0:
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_034').format(
            value1=format_bytes(bandwidth.get('realtime_download', 0)),
            value2=format_bytes(bandwidth.get('realtime_upload', 0)),
            value3=format_bytes(bandwidth.get('realtime_total', 0)),
        )

    text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_035').format(
        value1=format_datetime(stats.get('last_updated', datetime.now(UTC)))
    )

    keyboard = [
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_036'), callback_data='admin_rw_system'
            )
        ],
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_037'), callback_data='admin_rw_nodes'
            ),
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_038'),
                callback_data='admin_rw_sync',
            ),
        ],
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'), callback_data='admin_remnawave'
            )
        ],
    ]

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


@admin_required
@error_handler
async def show_traffic_stats(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    remnawave_service = RemnaWaveService()

    try:
        async with remnawave_service.get_api_client() as api:
            bandwidth_stats = await api.get_bandwidth_stats()

            realtime_usage = await api.get_nodes_realtime_usage()

            nodes_stats = await api.get_nodes_statistics()

    except Exception as e:
        await callback.message.edit_text(
            texts.t('ADMIN_REMNAWAVE_UI_SHOW_TRAFFIC_STATS_040').format(value1=str(e)),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'),
                            callback_data='admin_remnawave',
                        )
                    ]
                ]
            ),
        )
        await callback.answer()
        return

    def parse_bandwidth(bandwidth_str):
        return remnawave_service._parse_bandwidth_string(bandwidth_str)

    total_realtime_download = sum(node.get('downloadBytes', 0) for node in realtime_usage)
    total_realtime_upload = sum(node.get('uploadBytes', 0) for node in realtime_usage)
    total_realtime = total_realtime_download + total_realtime_upload

    total_users_online = sum(node.get('usersOnline', 0) for node in realtime_usage)

    periods = {
        'last_2_days': bandwidth_stats.get('bandwidthLastTwoDays', {}),
        'last_7_days': bandwidth_stats.get('bandwidthLastSevenDays', {}),
        'last_30_days': bandwidth_stats.get('bandwidthLast30Days', {}),
        'current_month': bandwidth_stats.get('bandwidthCalendarMonth', {}),
        'current_year': bandwidth_stats.get('bandwidthCurrentYear', {}),
    }

    def format_change(diff_str):
        if not diff_str or diff_str == '0':
            return ''
        if diff_str.startswith('-'):
            return f' 🔻 {diff_str[1:]}'
        return f' 🔺 {diff_str}'

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_TRAFFIC_STATS_042').format(
        value1=format_bytes(total_realtime_download),
        value2=format_bytes(total_realtime_upload),
        value3=format_bytes(total_realtime),
        value4=total_users_online,
        value5=format_bytes(parse_bandwidth(periods['last_2_days'].get('current', '0'))),
        value6=format_bytes(parse_bandwidth(periods['last_2_days'].get('previous', '0'))),
        value7=format_change(periods['last_2_days'].get('difference', '')),
        value8=format_bytes(parse_bandwidth(periods['last_7_days'].get('current', '0'))),
        value9=format_bytes(parse_bandwidth(periods['last_7_days'].get('previous', '0'))),
        value10=format_change(periods['last_7_days'].get('difference', '')),
        value11=format_bytes(parse_bandwidth(periods['last_30_days'].get('current', '0'))),
        value12=format_bytes(parse_bandwidth(periods['last_30_days'].get('previous', '0'))),
        value13=format_change(periods['last_30_days'].get('difference', '')),
        value14=format_bytes(parse_bandwidth(periods['current_month'].get('current', '0'))),
        value15=format_bytes(parse_bandwidth(periods['current_month'].get('previous', '0'))),
        value16=format_change(periods['current_month'].get('difference', '')),
        value17=format_bytes(parse_bandwidth(periods['current_year'].get('current', '0'))),
        value18=format_bytes(parse_bandwidth(periods['current_year'].get('previous', '0'))),
        value19=format_change(periods['current_year'].get('difference', '')),
    )

    if realtime_usage:
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_TRAFFIC_STATS_043')
        for node in sorted(realtime_usage, key=lambda x: x.get('totalBytes', 0), reverse=True):
            node_total = node.get('totalBytes', 0)
            if node_total > 0:
                text += (
                    f'- {node.get("nodeName", texts.t("ADMIN_PANEL_VALUE_UNKNOWN_NODE"))}: {format_bytes(node_total)}\n'
                )

    if nodes_stats.get('lastSevenDays'):
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_TRAFFIC_STATS_044')

        nodes_weekly = {}
        for day_data in nodes_stats['lastSevenDays']:
            node_name = day_data['nodeName']
            if node_name not in nodes_weekly:
                nodes_weekly[node_name] = 0
            nodes_weekly[node_name] += int(day_data['totalBytes'])

        sorted_nodes = sorted(nodes_weekly.items(), key=lambda x: x[1], reverse=True)
        for i, (node_name, total_bytes) in enumerate(sorted_nodes[:5], 1):
            text += f'{i}. {node_name}: {format_bytes(total_bytes)}\n'

    text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_TRAFFIC_STATS_045').format(value1=format_datetime(datetime.now(UTC)))

    keyboard = [
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_036'),
                callback_data='admin_rw_traffic',
            )
        ],
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_037'), callback_data='admin_rw_nodes'
            ),
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_TRAFFIC_STATS_048'), callback_data='admin_rw_system'
            ),
        ],
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'), callback_data='admin_remnawave'
            )
        ],
    ]

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


@admin_required
@error_handler
async def show_nodes_management(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    remnawave_service = RemnaWaveService()
    nodes = await remnawave_service.get_all_nodes()

    if not nodes:
        await callback.message.edit_text(
            texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODES_MANAGEMENT_050'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'),
                            callback_data='admin_remnawave',
                        )
                    ]
                ]
            ),
        )
        await callback.answer()
        return

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODES_MANAGEMENT_052')
    keyboard = []

    for node in nodes:
        status_emoji = '🟢' if node['is_node_online'] else '🔴'
        connection_emoji = '📡' if node['is_connected'] else '📵'

        text += f'{status_emoji} {connection_emoji} <b>{node["name"]}</b>\n'
        text += f'🌍 {node["country_code"]} • {node["address"]}\n'
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODES_MANAGEMENT_053').format(value1=node['users_online'] or 0)

        keyboard.append(
            [types.InlineKeyboardButton(text=f'⚙️ {node["name"]}', callback_data=f'admin_node_manage_{node["uuid"]}')]
        )

    keyboard.extend(
        [
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODES_MANAGEMENT_054'),
                    callback_data='admin_restart_all_nodes',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'), callback_data='admin_remnawave'
                )
            ],
        ]
    )

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


@admin_required
@error_handler
async def show_node_details(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    node_uuid = callback.data.split('_')[-1]

    remnawave_service = RemnaWaveService()
    node = await remnawave_service.get_node_details(node_uuid)

    if not node:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_056'), show_alert=True)
        return

    status_emoji = '🟢' if node['is_node_online'] else '🔴'
    xray_emoji = '✅' if node['is_xray_running'] else '❌'

    status_change = format_datetime(node['last_status_change']) if node.get('last_status_change') else '—'
    created_at = format_datetime(node['created_at']) if node.get('created_at') else '—'
    updated_at = format_datetime(node['updated_at']) if node.get('updated_at') else '—'
    notify_percent = f'{node["notify_percent"]}%' if node.get('notify_percent') is not None else '—'
    sys_info = (node.get('system') or {}).get('info', {})
    cpu_model = html.escape(str(sys_info.get('cpuModel') or '—'))
    cpu_count = sys_info.get('cpus', 0)
    cpu_info = f'{cpu_count}x {cpu_model}' if cpu_count else cpu_model
    memory_total = sys_info.get('memoryTotal', 0)
    total_ram = format_bytes(memory_total) if memory_total else '—'
    versions = node.get('versions') or {}
    xray_ver = html.escape(str(versions.get('xray') or '—'))
    node_ver = html.escape(str(versions.get('node') or '—'))
    xray_uptime_sec = node.get('xray_uptime', 0)
    if xray_uptime_sec:
        days, rem = divmod(int(xray_uptime_sec), 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        xray_uptime_str = f'{days}d {hours}h {mins}m' if days else (f'{hours}h {mins}m' if hours else f'{mins}m')
    else:
        xray_uptime_str = '—'

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_057').format(
        value1=html.escape(node['name']),
        value2=status_emoji,
        value3=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_058')
        if node['is_node_online']
        else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_059'),
        value4=xray_emoji,
        value5=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_060')
        if node['is_xray_running']
        else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_061'),
        value6=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_062')
        if node['is_connected']
        else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_063'),
        value7=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_064')
        if node['is_disabled']
        else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_065'),
        value8=status_change,
        value9=html.escape(str(node.get('last_status_message') or '—')),
        value10=xray_uptime_str,
        value11=xray_ver,
        value12=node_ver,
        value13=html.escape(node['address']),
        value14=html.escape(node['country_code']),
        value15=node['users_online'],
        value16=cpu_info,
        value17=total_ram,
        value18=html.escape(str(node.get('provider_uuid') or '—')),
        value19=format_bytes(node['traffic_used_bytes']),
        value20=format_bytes(node['traffic_limit_bytes'])
        if node['traffic_limit_bytes']
        else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_066'),
        value21=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_067')
        if node.get('is_traffic_tracking_active')
        else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_068'),
        value22=node.get('traffic_reset_day') or '—',
        value23=notify_percent,
        value24=node.get('consumption_multiplier') or 1,
        value25=created_at,
        value26=updated_at,
    )

    await callback.message.edit_text(text, reply_markup=get_node_management_keyboard(node_uuid, db_user.language))
    await callback.answer()


@admin_required
@error_handler
async def manage_node(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    action, node_uuid = callback.data.split('_')[1], callback.data.split('_')[-1]

    remnawave_service = RemnaWaveService()
    success = await remnawave_service.manage_node(node_uuid, action)

    if success:
        action_text = {
            'enable': texts.t('ADMIN_REMNAWAVE_UI_MANAGE_NODE_069'),
            'disable': texts.t('ADMIN_REMNAWAVE_UI_MANAGE_NODE_070'),
            'restart': texts.t('ADMIN_REMNAWAVE_UI_MANAGE_NODE_071'),
        }
        await callback.answer(
            texts.t('ADMIN_REMNAWAVE_UI_MANAGE_NODE_072').format(
                value1=action_text.get(action, texts.t('ADMIN_REMNAWAVE_UI_MANAGE_NODE_073'))
            )
        )
    else:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_MANAGE_NODE_074'), show_alert=True)

    await show_node_details(callback, db_user, db)


@admin_required
@error_handler
async def show_node_statistics(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    node_uuid = callback.data.split('_')[-1]

    remnawave_service = RemnaWaveService()

    node = await remnawave_service.get_node_details(node_uuid)

    if not node:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_056'), show_alert=True)
        return

    status_emoji = '🟢' if node['is_node_online'] else '🔴'
    xray_emoji = '✅' if node['is_xray_running'] else '❌'
    xray_uptime_sec = node.get('xray_uptime', 0)
    if xray_uptime_sec:
        days, rem = divmod(int(xray_uptime_sec), 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        xray_uptime_str = f'{days}d {hours}h {mins}m' if days else (f'{hours}h {mins}m' if hours else f'{mins}m')
    else:
        xray_uptime_str = '—'

    try:
        end_date = datetime.now(UTC)
        start_date = end_date - timedelta(days=7)

        node_usage = await remnawave_service.get_node_user_usage_by_range(node_uuid, start_date, end_date)

        realtime_stats = await remnawave_service.get_nodes_realtime_usage()

        node_realtime = None
        for stats in realtime_stats:
            if stats.get('nodeUuid') == node_uuid:
                node_realtime = stats
                break

        status_change = format_datetime(node['last_status_change']) if node.get('last_status_change') else '—'
        created_at = format_datetime(node['created_at']) if node.get('created_at') else '—'
        updated_at = format_datetime(node['updated_at']) if node.get('updated_at') else '—'
        notify_percent = f'{node["notify_percent"]}%' if node.get('notify_percent') is not None else '—'
        sys_info = (node.get('system') or {}).get('info', {})
        cpu_model = html.escape(str(sys_info.get('cpuModel') or '—'))
        cpu_count = sys_info.get('cpus', 0)
        cpu_info = f'{cpu_count}x {cpu_model}' if cpu_count else cpu_model
        memory_total = sys_info.get('memoryTotal', 0)
        total_ram = format_bytes(memory_total) if memory_total else '—'
        sys_stats = (node.get('system') or {}).get('stats', {})
        load_avg = sys_stats.get('loadAvg', [])
        load_str = ' / '.join(f'{v:.2f}' for v in load_avg[:3]) if load_avg else '—'
        versions = node.get('versions') or {}
        xray_ver = html.escape(str(versions.get('xray') or '—'))
        node_ver = html.escape(str(versions.get('node') or '—'))

        text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_STATISTICS_076').format(
            value1=html.escape(node['name']),
            value2=status_emoji,
            value3=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_058')
            if node['is_node_online']
            else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_059'),
            value4=xray_emoji,
            value5=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_060')
            if node['is_xray_running']
            else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_061'),
            value6=xray_ver,
            value7=node_ver,
            value8=node['users_online'],
            value9=status_change,
            value10=html.escape(str(node.get('last_status_message') or '—')),
            value11=xray_uptime_str,
            value12=cpu_info,
            value13=total_ram,
            value14=load_str,
            value15=html.escape(str(node.get('provider_uuid') or '—')),
            value16=format_bytes(node['traffic_used_bytes'] or 0),
            value17=format_bytes(node['traffic_limit_bytes'])
            if node['traffic_limit_bytes']
            else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_066'),
            value18=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_067')
            if node.get('is_traffic_tracking_active')
            else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_068'),
            value19=node.get('traffic_reset_day') or '—',
            value20=notify_percent,
            value21=node.get('consumption_multiplier') or 1,
            value22=created_at,
            value23=updated_at,
        )

        if node_realtime:
            text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_STATISTICS_084').format(
                value1=format_bytes(node_realtime.get('downloadBytes', 0)),
                value2=format_bytes(node_realtime.get('uploadBytes', 0)),
                value3=format_bytes(node_realtime.get('totalBytes', 0)),
                value4=node_realtime.get('usersOnline', 0),
            )

        if node_usage:
            # Remnawave 3.0.0 удалил суточную разбивку по ноде: POST
            # /api/bandwidth-stats/nodes/usage отдаёт строку НА ПОЛЬЗОВАТЕЛЯ
            # ({id, totalBytes}) за весь период, без дат. Поэтому показываем
            # топ потребителей, а не «по дням», и суммируем ВЕСЬ список —
            # срез для показа не должен влиять на итог.
            total_usage = sum(entry.get('total', 0) or 0 for entry in node_usage)
            top_consumers = sorted(node_usage, key=lambda e: e.get('total', 0) or 0, reverse=True)[:5]

            text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_STATISTICS_085')
            for usage in top_consumers:
                panel_user_id = usage.get('userId')
                label = (
                    f'ID {panel_user_id}'
                    if panel_user_id is not None
                    else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_STATISTICS_086')
                )
                text += f'- {label}: {format_bytes(usage.get("total", 0) or 0)}\n'

            if len(node_usage) > len(top_consumers):
                text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_STATISTICS_087').format(
                    value1=len(node_usage) - len(top_consumers)
                )

            text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_STATISTICS_088').format(value1=format_bytes(total_usage))
        else:
            text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_STATISTICS_089')

        keyboard = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_036'),
                        callback_data=f'node_stats_{node_uuid}',
                    )
                ],
                [
                    types.InlineKeyboardButton(
                        text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'),
                        callback_data=f'admin_node_manage_{node_uuid}',
                    )
                ],
            ]
        )

        await callback.message.edit_text(text, reply_markup=keyboard)
        await callback.answer()

    except Exception as e:
        logger.error('Ошибка получения статистики ноды', node_uuid=node_uuid, error=e)

        text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_STATISTICS_092').format(
            value1=html.escape(node['name']),
            value2=status_emoji,
            value3=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_058')
            if node['is_node_online']
            else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_059'),
            value4=xray_emoji,
            value5=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_060')
            if node['is_xray_running']
            else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_061'),
            value6=node['users_online'],
            value7=format_datetime(node.get('last_status_change')) if node.get('last_status_change') else '—',
            value8=html.escape(str(node.get('last_status_message') or '—')),
            value9=xray_uptime_str,
            value10=format_bytes(node['traffic_used_bytes'] or 0),
            value11=format_bytes(node['traffic_limit_bytes'])
            if node['traffic_limit_bytes']
            else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_066'),
            value12=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_067')
            if node.get('is_traffic_tracking_active')
            else texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_DETAILS_068'),
            value13=node.get('traffic_reset_day') or '—',
            value14=node.get('notify_percent') or '—',
            value15=node.get('consumption_multiplier') or 1,
            value16=format_datetime('now'),
        )

        keyboard = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_STATISTICS_100'),
                        callback_data=f'node_stats_{node_uuid}',
                    )
                ],
                [
                    types.InlineKeyboardButton(
                        text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'),
                        callback_data=f'admin_node_manage_{node_uuid}',
                    )
                ],
            ]
        )

        await callback.message.edit_text(text, reply_markup=keyboard)
        await callback.answer()


@admin_required
@error_handler
async def show_squad_details(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    squad_uuid = callback.data.split('_')[-1]

    remnawave_service = RemnaWaveService()
    squad = await remnawave_service.get_squad_details(squad_uuid)

    if not squad:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_DETAILS_102'), show_alert=True)
        return

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_DETAILS_103').format(
        value1=squad['name'], value2=squad['uuid'], value3=squad['members_count'], value4=squad['inbounds_count']
    )

    if squad.get('inbounds'):
        for inbound in squad['inbounds']:
            text += f'- {inbound["tag"]} ({inbound["type"]})\n'
    else:
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_DETAILS_104')

    await callback.message.edit_text(text, reply_markup=get_squad_management_keyboard(squad_uuid, db_user.language))
    await callback.answer()


@admin_required
@error_handler
async def manage_squad_action(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    parts = callback.data.split('_')
    action = parts[1]
    squad_uuid = parts[-1]

    remnawave_service = RemnaWaveService()

    if action == 'add_users':
        success = await remnawave_service.add_all_users_to_squad(squad_uuid)
        if success:
            await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_MANAGE_SQUAD_ACTION_105'))
        else:
            await callback.answer(
                texts.t('ADMIN_REMNAWAVE_UI_MANAGE_SQUAD_ACTION_106'),
                show_alert=True,
            )

    elif action == 'remove_users':
        success = await remnawave_service.remove_all_users_from_squad(squad_uuid)
        if success:
            await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_MANAGE_SQUAD_ACTION_107'))
        else:
            await callback.answer(
                texts.t('ADMIN_REMNAWAVE_UI_MANAGE_SQUAD_ACTION_108'),
                show_alert=True,
            )

    elif action == 'delete':
        success = await remnawave_service.delete_squad(squad_uuid)
        if success:
            await callback.message.edit_text(
                texts.t('ADMIN_REMNAWAVE_UI_MANAGE_SQUAD_ACTION_109'),
                reply_markup=types.InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            types.InlineKeyboardButton(
                                text=texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_131'),
                                callback_data='admin_rw_squads',
                            )
                        ]
                    ]
                ),
            )
        else:
            await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_MANAGE_SQUAD_ACTION_111'), show_alert=True)
        return

    refreshed_callback = callback.model_copy(update={'data': f'admin_squad_manage_{squad_uuid}'}).as_(callback.bot)

    await show_squad_details(refreshed_callback, db_user, db)


@admin_required
@error_handler
async def show_squad_edit_menu(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    squad_uuid = callback.data.split('_')[-1]

    remnawave_service = RemnaWaveService()
    squad = await remnawave_service.get_squad_details(squad_uuid)

    if not squad:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_DETAILS_102'), show_alert=True)
        return

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_EDIT_MENU_113').format(value1=squad['name'])

    if squad.get('inbounds'):
        for inbound in squad['inbounds']:
            text += f'✅ {inbound["tag"]} ({inbound["type"]})\n'
    else:
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_EDIT_MENU_114')

    text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_EDIT_MENU_115')

    await callback.message.edit_text(text, reply_markup=get_squad_edit_keyboard(squad_uuid, db_user.language))
    await callback.answer()


@admin_required
@error_handler
async def show_squad_inbounds_selection(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    squad_uuid = callback.data.split('_')[-1]

    remnawave_service = RemnaWaveService()

    squad = await remnawave_service.get_squad_details(squad_uuid)
    all_inbounds = await remnawave_service.get_all_inbounds()

    if not squad:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_DETAILS_102'), show_alert=True)
        return

    if not all_inbounds:
        await callback.answer(
            texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_INBOUNDS_SELECTION_117'),
            show_alert=True,
        )
        return

    if squad_uuid not in squad_inbound_selections:
        squad_inbound_selections[squad_uuid] = {inbound['uuid'] for inbound in squad.get('inbounds', [])}

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_INBOUNDS_SELECTION_118').format(
        value1=squad['name'], value2=len(squad_inbound_selections[squad_uuid])
    )

    keyboard = []

    for i, inbound in enumerate(all_inbounds[:15]):
        is_selected = inbound['uuid'] in squad_inbound_selections[squad_uuid]
        emoji = '✅' if is_selected else '☐'

        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=f'{emoji} {inbound["tag"]} ({inbound["type"]})', callback_data=f'sqd_tgl_{i}_{squad_uuid[:8]}'
                )
            ]
        )

    if len(all_inbounds) > 15:
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_INBOUNDS_SELECTION_119').format(value1=len(all_inbounds))

    keyboard.extend(
        [
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_INBOUNDS_SELECTION_120'),
                    callback_data=f'sqd_save_{squad_uuid[:8]}',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'),
                    callback_data=f'sqd_edit_{squad_uuid[:8]}',
                )
            ],
        ]
    )

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


@admin_required
@error_handler
async def show_squad_rename_form(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    squad_uuid = callback.data.split('_')[-1]

    remnawave_service = RemnaWaveService()
    squad = await remnawave_service.get_squad_details(squad_uuid)

    if not squad:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_DETAILS_102'), show_alert=True)
        return

    await state.update_data(squad_uuid=squad_uuid, squad_name=squad['name'])
    await state.set_state(SquadRenameStates.waiting_for_new_name)

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_RENAME_FORM_123').format(value1=squad['name'])

    keyboard = [
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_RENAME_FORM_124'),
                callback_data=f'cancel_rename_{squad_uuid}',
            )
        ]
    ]

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


@admin_required
@error_handler
async def cancel_squad_rename(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    squad_uuid = callback.data.split('_')[-1]

    await state.clear()

    refreshed_callback = callback.model_copy(update={'data': f'squad_edit_{squad_uuid}'}).as_(callback.bot)

    await show_squad_edit_menu(refreshed_callback, db_user, db)


@admin_required
@error_handler
async def process_squad_new_name(message: types.Message, db_user: User, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    data = await state.get_data()
    squad_uuid = data.get('squad_uuid')
    old_name = data.get('squad_name')

    if not squad_uuid:
        await message.answer(texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_125'))
        await state.clear()
        return

    new_name = message.text.strip()

    if not new_name:
        await message.answer(texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_126'))
        return

    # Правила панели (POST/PATCH /api/internal-squads): иначе она ответит 400.
    if not is_valid_internal_squad_name(new_name):
        await message.answer(
            texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_127').format(
                value1=INTERNAL_SQUAD_NAME_MIN_LENGTH, value2=INTERNAL_SQUAD_NAME_MAX_LENGTH
            )
        )
        return

    if new_name == old_name:
        await message.answer(texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_128'))
        return

    remnawave_service = RemnaWaveService()
    success = await remnawave_service.rename_squad(squad_uuid, new_name)

    if success:
        await message.answer(
            texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_129').format(value1=old_name, value2=new_name),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_130'),
                            callback_data=f'admin_squad_manage_{squad_uuid}',
                        )
                    ],
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_131'),
                            callback_data='admin_rw_squads',
                        )
                    ],
                ]
            ),
        )
        await state.clear()
    else:
        await message.answer(
            texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_132'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_RENAME_FORM_124'),
                            callback_data=f'cancel_rename_{squad_uuid}',
                        )
                    ]
                ]
            ),
        )


@admin_required
@error_handler
async def toggle_squad_inbound(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    parts = callback.data.split('_')
    inbound_index = int(parts[2])
    short_squad_uuid = parts[3]

    remnawave_service = RemnaWaveService()
    squads = await remnawave_service.get_all_squads()

    full_squad_uuid = None
    for squad in squads:
        if squad['uuid'].startswith(short_squad_uuid):
            full_squad_uuid = squad['uuid']
            break

    if not full_squad_uuid:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_DETAILS_102'), show_alert=True)
        return

    all_inbounds = await remnawave_service.get_all_inbounds()
    if inbound_index >= len(all_inbounds):
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_SQUAD_INBOUND_135'), show_alert=True)
        return

    selected_inbound = all_inbounds[inbound_index]

    if full_squad_uuid not in squad_inbound_selections:
        squad_inbound_selections[full_squad_uuid] = set()

    if selected_inbound['uuid'] in squad_inbound_selections[full_squad_uuid]:
        squad_inbound_selections[full_squad_uuid].remove(selected_inbound['uuid'])
        await callback.answer(
            texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_SQUAD_INBOUND_136').format(value1=selected_inbound['tag'])
        )
    else:
        squad_inbound_selections[full_squad_uuid].add(selected_inbound['uuid'])
        await callback.answer(
            texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_SQUAD_INBOUND_137').format(value1=selected_inbound['tag'])
        )

    text = texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_SQUAD_INBOUND_138').format(
        value1=squads[0]['name'] if squads else texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_SQUAD_INBOUND_139'),
        value2=len(squad_inbound_selections[full_squad_uuid]),
    )

    keyboard = []
    for i, inbound in enumerate(all_inbounds[:15]):
        is_selected = inbound['uuid'] in squad_inbound_selections[full_squad_uuid]
        emoji = '✅' if is_selected else '☐'

        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=f'{emoji} {inbound["tag"]} ({inbound["type"]})',
                    callback_data=f'sqd_tgl_{i}_{short_squad_uuid}',
                )
            ]
        )

    keyboard.extend(
        [
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_INBOUNDS_SELECTION_120'),
                    callback_data=f'sqd_save_{short_squad_uuid}',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'),
                    callback_data=f'sqd_edit_{short_squad_uuid}',
                )
            ],
        ]
    )

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))


@admin_required
@error_handler
async def save_squad_inbounds(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    short_squad_uuid = callback.data.split('_')[-1]

    remnawave_service = RemnaWaveService()
    squads = await remnawave_service.get_all_squads()

    full_squad_uuid = None
    squad_name = None
    for squad in squads:
        if squad['uuid'].startswith(short_squad_uuid):
            full_squad_uuid = squad['uuid']
            squad_name = squad['name']
            break

    if not full_squad_uuid:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_DETAILS_102'), show_alert=True)
        return

    selected_inbounds = squad_inbound_selections.get(full_squad_uuid, set())

    try:
        success = await remnawave_service.update_squad_inbounds(full_squad_uuid, list(selected_inbounds))

        if success:
            squad_inbound_selections.pop(full_squad_uuid, None)

            await callback.message.edit_text(
                texts.t('ADMIN_REMNAWAVE_UI_SAVE_SQUAD_INBOUNDS_143').format(
                    value1=squad_name, value2=len(selected_inbounds)
                ),
                reply_markup=types.InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            types.InlineKeyboardButton(
                                text=texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_131'),
                                callback_data='admin_rw_squads',
                            )
                        ],
                        [
                            types.InlineKeyboardButton(
                                text=texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_130'),
                                callback_data=f'admin_squad_manage_{full_squad_uuid}',
                            )
                        ],
                    ]
                ),
            )
            await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SAVE_SQUAD_INBOUNDS_146'))
        else:
            await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SAVE_SQUAD_INBOUNDS_147'), show_alert=True)

    except Exception as e:
        logger.error('Error saving squad inbounds', error=e)
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SAVE_SQUAD_INBOUNDS_148'), show_alert=True)


@admin_required
@error_handler
async def show_squad_edit_menu_short(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    short_squad_uuid = callback.data.split('_')[-1]

    remnawave_service = RemnaWaveService()
    squads = await remnawave_service.get_all_squads()

    full_squad_uuid = None
    for squad in squads:
        if squad['uuid'].startswith(short_squad_uuid):
            full_squad_uuid = squad['uuid']
            break

    if not full_squad_uuid:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_DETAILS_102'), show_alert=True)
        return

    refreshed_callback = callback.model_copy(update={'data': f'squad_edit_{full_squad_uuid}'}).as_(callback.bot)

    await show_squad_edit_menu(refreshed_callback, db_user, db)


@admin_required
@error_handler
async def start_squad_creation(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    await state.set_state(SquadCreateStates.waiting_for_name)

    text = texts.t('ADMIN_REMNAWAVE_UI_START_SQUAD_CREATION_150')

    keyboard = [
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_RENAME_FORM_124'),
                callback_data='cancel_squad_create',
            )
        ]
    ]

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


@admin_required
@error_handler
async def process_squad_name(message: types.Message, db_user: User, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    squad_name = message.text.strip()

    if not squad_name:
        await message.answer(texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_126'))
        return

    # Правила панели (POST/PATCH /api/internal-squads): иначе она ответит 400.
    if not is_valid_internal_squad_name(squad_name):
        await message.answer(
            texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_127').format(
                value1=INTERNAL_SQUAD_NAME_MIN_LENGTH, value2=INTERNAL_SQUAD_NAME_MAX_LENGTH
            )
        )
        return

    await state.update_data(squad_name=squad_name)
    await state.set_state(SquadCreateStates.selecting_inbounds)

    user_id = message.from_user.id
    squad_create_data[user_id] = {'name': squad_name, 'selected_inbounds': set()}

    remnawave_service = RemnaWaveService()
    all_inbounds = await remnawave_service.get_all_inbounds()

    if not all_inbounds:
        await message.answer(
            texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NAME_154'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_131'),
                            callback_data='admin_rw_squads',
                        )
                    ]
                ]
            ),
        )
        await state.clear()
        return

    text = texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NAME_156').format(value1=squad_name)

    keyboard = []

    for i, inbound in enumerate(all_inbounds[:15]):
        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=f'☐ {inbound["tag"]} ({inbound["type"]})', callback_data=f'create_tgl_{i}'
                )
            ]
        )

    if len(all_inbounds) > 15:
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_INBOUNDS_SELECTION_119').format(value1=len(all_inbounds))

    keyboard.extend(
        [
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NAME_158'),
                    callback_data='create_squad_finish',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_RENAME_FORM_124'),
                    callback_data='cancel_squad_create',
                )
            ],
        ]
    )

    await message.answer(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))


@admin_required
@error_handler
async def toggle_create_inbound(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    inbound_index = int(callback.data.split('_')[-1])
    user_id = callback.from_user.id

    if user_id not in squad_create_data:
        await callback.answer(
            texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_CREATE_INBOUND_160'),
            show_alert=True,
        )
        await state.clear()
        return

    remnawave_service = RemnaWaveService()
    all_inbounds = await remnawave_service.get_all_inbounds()

    if inbound_index >= len(all_inbounds):
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_SQUAD_INBOUND_135'), show_alert=True)
        return

    selected_inbound = all_inbounds[inbound_index]
    selected_inbounds = squad_create_data[user_id]['selected_inbounds']

    if selected_inbound['uuid'] in selected_inbounds:
        selected_inbounds.remove(selected_inbound['uuid'])
        await callback.answer(
            texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_SQUAD_INBOUND_136').format(value1=selected_inbound['tag'])
        )
    else:
        selected_inbounds.add(selected_inbound['uuid'])
        await callback.answer(
            texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_SQUAD_INBOUND_137').format(value1=selected_inbound['tag'])
        )

    squad_name = squad_create_data[user_id]['name']

    text = texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_CREATE_INBOUND_164').format(
        value1=squad_name, value2=len(selected_inbounds)
    )

    keyboard = []

    for i, inbound in enumerate(all_inbounds[:15]):
        is_selected = inbound['uuid'] in selected_inbounds
        emoji = '✅' if is_selected else '☐'

        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=f'{emoji} {inbound["tag"]} ({inbound["type"]})', callback_data=f'create_tgl_{i}'
                )
            ]
        )

    keyboard.extend(
        [
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NAME_158'),
                    callback_data='create_squad_finish',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_RENAME_FORM_124'),
                    callback_data='cancel_squad_create',
                )
            ],
        ]
    )

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))


@admin_required
@error_handler
async def finish_squad_creation(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    user_id = callback.from_user.id

    if user_id not in squad_create_data:
        await callback.answer(
            texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_CREATE_INBOUND_160'),
            show_alert=True,
        )
        await state.clear()
        return

    squad_name = squad_create_data[user_id]['name']
    selected_inbounds = list(squad_create_data[user_id]['selected_inbounds'])

    if not selected_inbounds:
        await callback.answer(
            texts.t('ADMIN_REMNAWAVE_UI_FINISH_SQUAD_CREATION_168'),
            show_alert=True,
        )
        return

    remnawave_service = RemnaWaveService()
    success = await remnawave_service.create_squad(squad_name, selected_inbounds)

    squad_create_data.pop(user_id, None)
    await state.clear()

    if success:
        await callback.message.edit_text(
            texts.t('ADMIN_REMNAWAVE_UI_FINISH_SQUAD_CREATION_169').format(
                value1=squad_name, value2=len(selected_inbounds)
            ),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_FINISH_SQUAD_CREATION_170'),
                            callback_data='admin_rw_squads',
                        )
                    ],
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_FINISH_SQUAD_CREATION_171'),
                            callback_data='admin_remnawave',
                        )
                    ],
                ]
            ),
        )
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_FINISH_SQUAD_CREATION_172'))
    else:
        await callback.message.edit_text(
            texts.t('ADMIN_REMNAWAVE_UI_FINISH_SQUAD_CREATION_173').format(value1=squad_name),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_NODE_STATISTICS_100'),
                            callback_data='admin_squad_create',
                        )
                    ],
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_PROCESS_SQUAD_NEW_NAME_131'),
                            callback_data='admin_rw_squads',
                        )
                    ],
                ]
            ),
        )
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_FINISH_SQUAD_CREATION_176'), show_alert=True)


@admin_required
@error_handler
async def cancel_squad_creation(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    user_id = callback.from_user.id

    squad_create_data.pop(user_id, None)
    await state.clear()

    await show_squads_management(callback, db_user, db)


@admin_required
@error_handler
async def restart_all_nodes(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    remnawave_service = RemnaWaveService()
    success = await remnawave_service.restart_all_nodes()

    if success:
        await callback.message.edit_text(
            texts.t('ADMIN_REMNAWAVE_UI_RESTART_ALL_NODES_177'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_RESTART_ALL_NODES_178'),
                            callback_data='admin_rw_nodes',
                        )
                    ]
                ]
            ),
        )
    else:
        await callback.message.edit_text(
            texts.t('ADMIN_REMNAWAVE_UI_RESTART_ALL_NODES_179'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_RESTART_ALL_NODES_178'),
                            callback_data='admin_rw_nodes',
                        )
                    ]
                ]
            ),
        )

    await callback.answer()


@admin_required
@error_handler
async def show_sync_options(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    status = remnawave_sync_service.get_status()
    times_text = ', '.join(t.strftime('%H:%M') for t in status.times) if status.times else '—'
    next_run_text = format_datetime(status.next_run) if status.next_run else '—'
    last_result = '—'

    if status.last_run_finished_at:
        result_icon = '✅' if status.last_run_success else '❌'
        result_label = (
            texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_009')
            if status.last_run_success
            else texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_010')
        )
        finished_text = format_datetime(status.last_run_finished_at)
        last_result = f'{result_icon} {result_label} ({finished_text})'
    elif status.last_run_started_at:
        last_result = texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYNC_OPTIONS_183').format(
            value1=format_datetime(status.last_run_started_at)
        )

    status_lines = [
        texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYNC_OPTIONS_184').format(
            value1=texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_020')
            if status.enabled
            else texts.t('ADMIN_REMNAWAVE_UI_BUILD_AUTO_SYNC_VIEW_021')
        ),
        texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYNC_OPTIONS_187').format(value1=times_text),
        texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYNC_OPTIONS_188').format(value1=next_run_text if status.enabled else '—'),
        texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYNC_OPTIONS_189').format(value1=last_result),
    ]

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYNC_OPTIONS_190') + '\n'.join(status_lines)

    keyboard = [
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYNC_OPTIONS_191'),
                callback_data='sync_all_users',
            )
        ],
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYNC_OPTIONS_192'),
                callback_data='sync_to_panel',
            )
        ],
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYNC_OPTIONS_193'),
                callback_data='admin_rw_auto_sync',
            )
        ],
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'), callback_data='admin_remnawave'
            )
        ],
    ]

    await callback.message.edit_text(
        text,
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard),
    )
    await callback.answer()


@admin_required
@error_handler
async def show_auto_sync_settings(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    await state.clear()
    status = remnawave_sync_service.get_status()
    text, keyboard = _build_auto_sync_view(status, language=db_user.language)

    await callback.message.edit_text(
        text,
        reply_markup=keyboard,
        parse_mode='HTML',
    )
    await callback.answer()


@admin_required
@error_handler
async def toggle_auto_sync_setting(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    await state.clear()
    new_value = not bool(settings.REMNAWAVE_AUTO_SYNC_ENABLED)
    await bot_configuration_service.set_value(
        db,
        'REMNAWAVE_AUTO_SYNC_ENABLED',
        new_value,
    )
    await db.commit()

    status = remnawave_sync_service.get_status()
    text, keyboard = _build_auto_sync_view(status, language=db_user.language)

    await callback.message.edit_text(
        text,
        reply_markup=keyboard,
        parse_mode='HTML',
    )
    await callback.answer(
        texts.t('ADMIN_REMNAWAVE_UI_TOGGLE_AUTO_SYNC_SETTING_195').format(
            value1=texts.t('ADMIN_REMNAWAVE_UI_MANAGE_NODE_069')
            if new_value
            else texts.t('ADMIN_REMNAWAVE_UI_MANAGE_NODE_070')
        )
    )


@admin_required
@error_handler
async def prompt_auto_sync_schedule(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    status = remnawave_sync_service.get_status()
    current_schedule = ', '.join(t.strftime('%H:%M') for t in status.times) if status.times else '—'

    instructions = texts.t('ADMIN_REMNAWAVE_UI_PROMPT_AUTO_SYNC_SCHEDULE_198').format(value1=current_schedule)

    await state.set_state(RemnaWaveSyncStates.waiting_for_schedule)
    await state.update_data(
        auto_sync_message_id=callback.message.message_id,
        auto_sync_message_chat_id=callback.message.chat.id,
    )

    await callback.message.edit_text(
        instructions,
        parse_mode='HTML',
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUAD_RENAME_FORM_124'),
                        callback_data='remnawave_auto_sync_cancel',
                    )
                ]
            ]
        ),
    )
    await callback.answer()


@admin_required
@error_handler
async def cancel_auto_sync_schedule(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    await state.clear()
    status = remnawave_sync_service.get_status()
    text, keyboard = _build_auto_sync_view(status, language=db_user.language)

    await callback.message.edit_text(
        text,
        reply_markup=keyboard,
        parse_mode='HTML',
    )
    await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_CANCEL_AUTO_SYNC_SCHEDULE_200'))


@admin_required
@error_handler
async def run_auto_sync_now(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    if remnawave_sync_service.get_status().is_running:
        await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_RUN_AUTO_SYNC_NOW_201'), show_alert=True)
        return

    await state.clear()
    await callback.message.edit_text(
        texts.t('ADMIN_REMNAWAVE_UI_RUN_AUTO_SYNC_NOW_202'),
        parse_mode='HTML',
    )
    await callback.answer(texts.t('ADMIN_REMNAWAVE_UI_RUN_AUTO_SYNC_NOW_203'))

    result = await remnawave_sync_service.run_sync_now(reason='manual')
    status = remnawave_sync_service.get_status()
    base_text, keyboard = _build_auto_sync_view(status, language=db_user.language)

    if not result.get('started'):
        await callback.message.edit_text(
            texts.t('ADMIN_REMNAWAVE_UI_RUN_AUTO_SYNC_NOW_204') + base_text,
            reply_markup=keyboard,
            parse_mode='HTML',
        )
        return

    if result.get('success'):
        user_stats = result.get('user_stats') or {}
        server_stats = result.get('server_stats') or {}
        summary = texts.t('ADMIN_REMNAWAVE_UI_RUN_AUTO_SYNC_NOW_205').format(
            value1=user_stats.get('created', 0),
            value2=user_stats.get('updated', 0),
            value3=user_stats.get('deleted', user_stats.get('deactivated', 0)),
            value4=user_stats.get('errors', 0),
            value5=server_stats.get('created', 0),
            value6=server_stats.get('updated', 0),
            value7=server_stats.get('removed', 0),
        )
        final_text = summary + base_text
        await callback.message.edit_text(
            final_text,
            reply_markup=keyboard,
            parse_mode='HTML',
        )
    else:
        error_text = result.get('error') or texts.t('ADMIN_REMNAWAVE_UI_RUN_AUTO_SYNC_NOW_206')
        summary = texts.t('ADMIN_REMNAWAVE_UI_RUN_AUTO_SYNC_NOW_207').format(value1=error_text)
        await callback.message.edit_text(
            summary + base_text,
            reply_markup=keyboard,
            parse_mode='HTML',
        )


@admin_required
@error_handler
async def save_auto_sync_schedule(
    message: types.Message,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    text = (message.text or '').strip()
    data = await state.get_data()

    if text.lower() in {'отмена', 'cancel'}:
        await state.clear()
        status = remnawave_sync_service.get_status()
        view_text, keyboard = _build_auto_sync_view(status, language=db_user.language)
        message_id = data.get('auto_sync_message_id')
        chat_id = data.get('auto_sync_message_chat_id', message.chat.id)
        if message_id:
            await message.bot.edit_message_text(
                view_text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=keyboard,
                parse_mode='HTML',
            )
        else:
            await message.answer(
                view_text,
                reply_markup=keyboard,
                parse_mode='HTML',
            )
        await message.answer(texts.t('ADMIN_REMNAWAVE_UI_SAVE_AUTO_SYNC_SCHEDULE_209'))
        return

    parsed_times = settings.parse_daily_time_list(text)

    if not parsed_times:
        await message.answer(
            texts.t('ADMIN_REMNAWAVE_UI_SAVE_AUTO_SYNC_SCHEDULE_210'),
        )
        return

    normalized_value = ', '.join(t.strftime('%H:%M') for t in parsed_times)
    await bot_configuration_service.set_value(
        db,
        'REMNAWAVE_AUTO_SYNC_TIMES',
        normalized_value,
    )
    await db.commit()

    status = remnawave_sync_service.get_status()
    view_text, keyboard = _build_auto_sync_view(status, language=db_user.language)
    message_id = data.get('auto_sync_message_id')
    chat_id = data.get('auto_sync_message_chat_id', message.chat.id)

    if message_id:
        await message.bot.edit_message_text(
            view_text,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=keyboard,
            parse_mode='HTML',
        )
    else:
        await message.answer(
            view_text,
            reply_markup=keyboard,
            parse_mode='HTML',
        )

    await state.clear()
    await message.answer(texts.t('ADMIN_REMNAWAVE_UI_SAVE_AUTO_SYNC_SCHEDULE_211'))


@admin_required
@error_handler
async def sync_all_users(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """Выполняет полную синхронизацию всех пользователей"""

    # Проход идёт десятки минут; повторное нажатие не должно запускать второй
    # проход параллельно первому (двойная нагрузка на панель и её лимит частоты).
    texts = get_texts(db_user.language)
    if is_full_sync_running():
        await callback.answer(
            texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_212'),
            show_alert=True,
        )
        return

    progress_text = texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_213')

    await callback.message.edit_text(progress_text, reply_markup=None)

    remnawave_service = RemnaWaveService()
    # Одна функция на бота, кабинет и расписание: из панели в бота → серверы.
    try:
        stats, server_stats = await perform_full_sync(db, remnawave_service)
    except FullSyncAlreadyRunning:
        await callback.message.edit_text(
            texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_214'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'),
                            callback_data='admin_remnawave',
                        )
                    ]
                ]
            ),
        )
        await callback.answer()
        return
    errors_total = stats['errors']
    total_operations = stats['created'] + stats['updated'] + stats.get('deleted', 0)

    if errors_total == 0:
        status_emoji = '✅'
        status_text = texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_216')
    elif errors_total < total_operations:
        status_emoji = '⚠️'
        status_text = texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_217')
    else:
        status_emoji = '❌'
        status_text = texts.t('ADMIN_REMNAWAVE_UI_VALIDATE_SUBSCRIPTIONS_247')

    text = texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_219').format(
        value1=status_emoji,
        value2=status_text,
        value3=stats['created'],
        value4=stats['updated'],
        value5=stats.get('deleted', 0),
        value6=stats['errors'],
        value7=server_stats.get('created', 0),
        value8=server_stats.get('updated', 0),
        value9=server_stats.get('removed', 0),
        value10=server_stats.get('total', 0),
    )

    if stats.get('deleted', 0) > 0:
        text += texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_220')

    if errors_total > 0:
        text += texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_221')

    text += texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_222')

    keyboard = []

    if errors_total > 0:
        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_223'),
                    callback_data='sync_all_users',
                )
            ]
        )

    keyboard.extend(
        [
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_224'),
                    callback_data='admin_rw_system',
                ),
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_225'), callback_data='admin_rw_nodes'
                ),
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'), callback_data='admin_remnawave'
                )
            ],
        ]
    )

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


@admin_required
@error_handler
async def sync_users_to_panel(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    await callback.message.edit_text(
        texts.t('ADMIN_REMNAWAVE_UI_SYNC_USERS_TO_PANEL_227'),
        reply_markup=None,
    )

    remnawave_service = RemnaWaveService()
    stats = await remnawave_service.sync_users_to_panel(db)

    if stats['errors'] == 0:
        status_emoji = '✅'
        status_text = texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_216')
    else:
        status_emoji = '⚠️' if (stats['created'] + stats['updated']) > 0 else '❌'
        status_text = (
            texts.t('ADMIN_REMNAWAVE_UI_SYNC_ALL_USERS_217')
            if status_emoji == '⚠️'
            else texts.t('ADMIN_REMNAWAVE_UI_VALIDATE_SUBSCRIPTIONS_247')
        )

    text = texts.t('ADMIN_REMNAWAVE_UI_SYNC_USERS_TO_PANEL_231').format(
        value1=status_emoji,
        value2=status_text,
        value3=stats['created'],
        value4=stats['updated'],
        value5=stats['errors'],
    )

    keyboard = [
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SYNC_USERS_TO_PANEL_232'),
                callback_data='sync_to_panel',
            )
        ],
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYNC_RECOMMENDATIONS_237'),
                callback_data='sync_all_users',
            )
        ],
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_REMNAWAVE_UI_SYNC_USERS_TO_PANEL_234'),
                callback_data='admin_rw_sync',
            )
        ],
    ]

    await callback.message.edit_text(
        text,
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard),
    )
    await callback.answer()


@admin_required
@error_handler
async def show_squads_management(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    remnawave_service = RemnaWaveService()
    squads = await remnawave_service.get_all_squads()

    text = texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUADS_MANAGEMENT_326')
    keyboard = []

    if squads:
        for squad in squads:
            text += f'🔹 <b>{squad["name"]}</b>\n'
            text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUADS_MANAGEMENT_327').format(value1=squad['members_count'])
            text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUADS_MANAGEMENT_328').format(value1=squad['inbounds_count'])

            keyboard.append(
                [
                    types.InlineKeyboardButton(
                        text=f'⚙️ {squad["name"]}', callback_data=f'admin_squad_manage_{squad["uuid"]}'
                    )
                ]
            )
    else:
        text += texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUADS_MANAGEMENT_329')

    keyboard.extend(
        [
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SQUADS_MANAGEMENT_330'),
                    callback_data='admin_squad_create',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_REMNAWAVE_UI_SHOW_SYSTEM_STATS_039'), callback_data='admin_remnawave'
                )
            ],
        ]
    )

    await callback.message.edit_text(text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


def register_handlers(dp: Dispatcher):
    dp.callback_query.register(show_remnawave_menu, F.data == 'admin_remnawave')
    dp.callback_query.register(show_system_stats, F.data == 'admin_rw_system')
    dp.callback_query.register(show_traffic_stats, F.data == 'admin_rw_traffic')
    dp.callback_query.register(show_nodes_management, F.data == 'admin_rw_nodes')
    dp.callback_query.register(show_node_details, F.data.startswith('admin_node_manage_'))
    dp.callback_query.register(show_node_statistics, F.data.startswith('node_stats_'))
    dp.callback_query.register(manage_node, F.data.startswith('node_enable_'))
    dp.callback_query.register(manage_node, F.data.startswith('node_disable_'))
    dp.callback_query.register(manage_node, F.data.startswith('node_restart_'))
    dp.callback_query.register(restart_all_nodes, F.data == 'admin_restart_all_nodes')
    dp.callback_query.register(show_sync_options, F.data == 'admin_rw_sync')
    dp.callback_query.register(show_auto_sync_settings, F.data == 'admin_rw_auto_sync')
    dp.callback_query.register(toggle_auto_sync_setting, F.data == 'remnawave_auto_sync_toggle')
    dp.callback_query.register(prompt_auto_sync_schedule, F.data == 'remnawave_auto_sync_times')
    dp.callback_query.register(cancel_auto_sync_schedule, F.data == 'remnawave_auto_sync_cancel')
    dp.callback_query.register(run_auto_sync_now, F.data == 'remnawave_auto_sync_run')
    dp.callback_query.register(sync_all_users, F.data == 'sync_all_users')
    dp.callback_query.register(sync_users_to_panel, F.data == 'sync_to_panel')
    dp.callback_query.register(show_squad_migration_menu, F.data == 'admin_rw_migration')
    dp.callback_query.register(paginate_migration_source, F.data.startswith('admin_migration_source_page_'))
    dp.callback_query.register(handle_migration_source_selection, F.data.startswith('admin_migration_source_'))
    dp.callback_query.register(paginate_migration_target, F.data.startswith('admin_migration_target_page_'))
    dp.callback_query.register(handle_migration_target_selection, F.data.startswith('admin_migration_target_'))
    dp.callback_query.register(change_migration_target, F.data == 'admin_migration_change_target')
    dp.callback_query.register(confirm_squad_migration, F.data == 'admin_migration_confirm')
    dp.callback_query.register(cancel_squad_migration, F.data == 'admin_migration_cancel')
    dp.callback_query.register(handle_migration_page_info, F.data == 'admin_migration_page_info')
    dp.callback_query.register(show_squads_management, F.data == 'admin_rw_squads')
    dp.callback_query.register(show_squad_details, F.data.startswith('admin_squad_manage_'))
    dp.callback_query.register(manage_squad_action, F.data.startswith('squad_add_users_'))
    dp.callback_query.register(manage_squad_action, F.data.startswith('squad_remove_users_'))
    dp.callback_query.register(manage_squad_action, F.data.startswith('squad_delete_'))
    dp.callback_query.register(
        show_squad_edit_menu, F.data.startswith('squad_edit_') & ~F.data.startswith('squad_edit_inbounds_')
    )
    dp.callback_query.register(show_squad_inbounds_selection, F.data.startswith('squad_edit_inbounds_'))
    dp.callback_query.register(show_squad_rename_form, F.data.startswith('squad_rename_'))
    dp.callback_query.register(cancel_squad_rename, F.data.startswith('cancel_rename_'))
    dp.callback_query.register(toggle_squad_inbound, F.data.startswith('sqd_tgl_'))
    dp.callback_query.register(save_squad_inbounds, F.data.startswith('sqd_save_'))
    dp.callback_query.register(show_squad_edit_menu_short, F.data.startswith('sqd_edit_'))
    dp.callback_query.register(start_squad_creation, F.data == 'admin_squad_create')
    dp.callback_query.register(cancel_squad_creation, F.data == 'cancel_squad_create')
    dp.callback_query.register(toggle_create_inbound, F.data.startswith('create_tgl_'))
    dp.callback_query.register(finish_squad_creation, F.data == 'create_squad_finish')

    dp.message.register(process_squad_new_name, SquadRenameStates.waiting_for_new_name, F.text)

    dp.message.register(process_squad_name, SquadCreateStates.waiting_for_name, F.text)

    dp.message.register(
        save_auto_sync_schedule,
        RemnaWaveSyncStates.waiting_for_schedule,
        F.text,
    )
