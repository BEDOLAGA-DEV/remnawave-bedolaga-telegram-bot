import html
import re
from datetime import UTC, datetime

import structlog
from aiogram import Dispatcher, F, types
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import User
from app.localization.texts import get_texts
from app.services.backup_service import backup_service
from app.utils.decorators import admin_required, error_handler
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)


_BACKUP_RESULT_KEYS = {
    '❌ Метаданные бекапа отсутствуют': 'ADMIN_BACKUP_RESULT_NO_METADATA',
    '❌ Недопустимое имя файла бекапа': 'ADMIN_BACKUP_RESULT_INVALID_FILENAME',
    '❌ Файл бекапа не содержит данных': 'ADMIN_BACKUP_RESULT_NO_DATA',
    'Файл пуст (0 байт)': 'ADMIN_BACKUP_RESULT_EMPTY_FILE',
    'неизвестно': 'ADMIN_BACKUP_RESULT_UNKNOWN_DATE',
}
_BACKUP_RESULT_PATTERNS = [
    (
        '✅\\ Бекап\\ успешно\\ создан!\\\n📁\\ Файл:\\ (?P<file>[\\s\\S]*)\\\n📊\\ Таблиц:\\ (?P<tables>\\d+)\\\n📈\\ Записей:\\ (?P<records>[\\d,]+)\\\n💾\\ Размер:\\ (?P<size>\\d+\\.\\d+)\\ MB',
        'ADMIN_BACKUP_RESULT_CREATED',
        '✅ Бекап успешно создан!\n📁 Файл: {file}\n📊 Таблиц: {tables}\n📈 Записей: {records}\n💾 Размер: {size} MB',
    ),
    (
        '✅\\ Восстановление\\ завершено!\\\n📊\\ Таблиц:\\ (?P<tables>\\d+)\\\n📈\\ Записей:\\ (?P<records>[\\d,]+)\\\n📅\\ Дата\\ бекапа:\\ (?P<date>[\\s\\S]*)',
        'ADMIN_BACKUP_RESULT_RESTORED',
        '✅ Восстановление завершено!\n📊 Таблиц: {tables}\n📈 Записей: {records}\n📅 Дата бекапа: {date}',
    ),
    ('✅\\ Бекап\\ (?P<file>[\\s\\S]*)\\ удален', 'ADMIN_BACKUP_RESULT_DELETED', '✅ Бекап {file} удален'),
    (
        '❌\\ Ошибка\\ создания\\ бекапа:\\ (?P<detail>[\\s\\S]*)',
        'ADMIN_BACKUP_RESULT_CREATE_ERROR',
        '❌ Ошибка создания бекапа: {detail}',
    ),
    (
        '❌\\ Ошибка\\ восстановления:\\ (?P<detail>[\\s\\S]*)',
        'ADMIN_BACKUP_RESULT_RESTORE_ERROR',
        '❌ Ошибка восстановления: {detail}',
    ),
    (
        '❌\\ Ошибка\\ удаления\\ бекапа:\\ (?P<detail>[\\s\\S]*)',
        'ADMIN_BACKUP_RESULT_DELETE_ERROR',
        '❌ Ошибка удаления бекапа: {detail}',
    ),
    (
        '❌\\ Файл\\ бекапа\\ не\\ найден:\\ (?P<file>[\\s\\S]*)',
        'ADMIN_BACKUP_RESULT_NOT_FOUND',
        '❌ Файл бекапа не найден: {file}',
    ),
    ('Ошибка\\ чтения:\\ (?P<detail>[\\s\\S]*)', 'ADMIN_BACKUP_RESULT_READ_ERROR', 'Ошибка чтения: {detail}'),
    (
        'pg_dump\\ завершился\\ с\\ ошибкой:\\ (?P<detail>[\\s\\S]*)',
        'ADMIN_BACKUP_RESULT_PG_DUMP_ERROR',
        'pg_dump завершился с ошибкой: {detail}',
    ),
    (
        'Не\\ удалось\\ очистить\\ схему:\\ (?P<detail>[\\s\\S]*)',
        'ADMIN_BACKUP_RESULT_SCHEMA_ERROR',
        'Не удалось очистить схему: {detail}',
    ),
    ('Ошибка\\ psql:\\ (?P<detail>[\\s\\S]*)', 'ADMIN_BACKUP_RESULT_PSQL_ERROR', 'Ошибка psql: {detail}'),
]


def _localize_backup_message(message: str, language: str) -> str:
    """Translate only known service reports without changing backup operations."""
    texts = get_texts(language)
    if key := _BACKUP_RESULT_KEYS.get(message):
        return texts.t(key, message)
    for pattern, key, default in _BACKUP_RESULT_PATTERNS:
        if match := re.fullmatch(pattern, message):
            values = match.groupdict()
            if values.get('date') == 'неизвестно':
                values['date'] = texts.t('ADMIN_BACKUP_RESULT_UNKNOWN_DATE')
            if 'detail' in values:
                values['detail'] = _localize_backup_message(values['detail'], language)
            return texts.t(key, default).format(**values)
    return message


class BackupStates(StatesGroup):
    waiting_backup_file = State()
    waiting_settings_update = State()


def get_backup_main_keyboard(language: str = 'ru'):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=get_texts(language).t('ADMIN_BACKUP_UI_056'), callback_data='backup_create'),
                InlineKeyboardButton(text=get_texts(language).t('ADMIN_BACKUP_UI_057'), callback_data='backup_restore'),
            ],
            [
                InlineKeyboardButton(text=get_texts(language).t('ADMIN_BACKUP_UI_058'), callback_data='backup_list'),
                InlineKeyboardButton(
                    text=get_texts(language).t('ADMIN_BACKUP_UI_059'), callback_data='backup_settings'
                ),
            ],
            [InlineKeyboardButton(text=get_texts(language).t('ADMIN_BACKUP_UI_054'), callback_data='admin_panel')],
        ]
    )


def get_backup_list_keyboard(backups: list, page: int = 1, per_page: int = 5, language: str = 'ru'):
    keyboard = []

    start_idx = (page - 1) * per_page
    end_idx = start_idx + per_page
    page_backups = backups[start_idx:end_idx]

    for backup in page_backups:
        try:
            if backup.get('timestamp'):
                dt = datetime.fromisoformat(backup['timestamp'].replace('Z', '+00:00'))
                date_str = format_local_datetime(dt, '%d.%m %H:%M')
            else:
                date_str = '?'
        except:
            date_str = '?'

        size_str = f'{backup.get("file_size_mb", 0):.1f}MB'
        records_str = backup.get('total_records', '?')

        button_text = get_texts(language).t('ADMIN_BACKUP_UI_006').format(v0=date_str, v1=size_str, v2=records_str)
        callback_data = f'backup_manage_{backup["filename"]}'

        keyboard.append([InlineKeyboardButton(text=button_text, callback_data=callback_data)])

    if len(backups) > per_page:
        total_pages = (len(backups) + per_page - 1) // per_page
        nav_row = []

        if page > 1:
            nav_row.append(InlineKeyboardButton(text='⬅️', callback_data=f'backup_list_page_{page - 1}'))

        nav_row.append(InlineKeyboardButton(text=f'{page}/{total_pages}', callback_data='noop'))

        if page < total_pages:
            nav_row.append(InlineKeyboardButton(text='➡️', callback_data=f'backup_list_page_{page + 1}'))

        keyboard.append(nav_row)

    keyboard.extend(
        [[InlineKeyboardButton(text=get_texts(language).t('ADMIN_BACKUP_UI_054'), callback_data='backup_panel')]]
    )

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_backup_manage_keyboard(backup_filename: str, language: str = 'ru'):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=get_texts(language).t('ADMIN_BACKUP_UI_057'),
                    callback_data=f'backup_restore_file_{backup_filename}',
                )
            ],
            [
                InlineKeyboardButton(
                    text=get_texts(language).t('ADMIN_BACKUP_UI_060'),
                    callback_data=f'backup_delete_{backup_filename}',
                )
            ],
            [InlineKeyboardButton(text=get_texts(language).t('ADMIN_BACKUP_UI_061'), callback_data='backup_list')],
        ]
    )


def get_backup_settings_keyboard(settings_obj, language: str = 'ru'):
    auto_status = (
        get_texts(language).t('ADMIN_BACKUP_UI_007')
        if settings_obj.auto_backup_enabled
        else get_texts(language).t('ADMIN_BACKUP_UI_008')
    )
    compression_status = (
        get_texts(language).t('ADMIN_BACKUP_UI_009')
        if settings_obj.compression_enabled
        else get_texts(language).t('ADMIN_BACKUP_UI_010')
    )
    logs_status = (
        get_texts(language).t('ADMIN_BACKUP_UI_007')
        if settings_obj.include_logs
        else get_texts(language).t('ADMIN_BACKUP_UI_008')
    )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=get_texts(language).t('ADMIN_BACKUP_UI_062').format(v0=auto_status),
                    callback_data='backup_toggle_auto',
                )
            ],
            [
                InlineKeyboardButton(
                    text=get_texts(language).t('ADMIN_BACKUP_UI_063').format(v0=compression_status),
                    callback_data='backup_toggle_compression',
                )
            ],
            [
                InlineKeyboardButton(
                    text=get_texts(language).t('ADMIN_BACKUP_UI_064').format(v0=logs_status),
                    callback_data='backup_toggle_logs',
                )
            ],
            [InlineKeyboardButton(text=get_texts(language).t('ADMIN_BACKUP_UI_054'), callback_data='backup_panel')],
        ]
    )


@admin_required
@error_handler
async def show_backup_panel(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    settings_obj = await backup_service.get_backup_settings()

    status_auto = (
        get_texts(db_user.language).t('ADMIN_BACKUP_UI_007')
        if settings_obj.auto_backup_enabled
        else get_texts(db_user.language).t('ADMIN_BACKUP_UI_008')
    )

    text = (
        get_texts(db_user.language)
        .t('ADMIN_BACKUP_UI_000')
        .format(
            v0=status_auto,
            v1=settings_obj.backup_interval_hours,
            v2=settings_obj.max_backups_keep,
            v3=get_texts(db_user.language).t('ADMIN_BACKUP_UI_034')
            if settings_obj.compression_enabled
            else get_texts(db_user.language).t('ADMIN_BACKUP_UI_035'),
        )
    )

    await callback.message.edit_text(text, parse_mode='HTML', reply_markup=get_backup_main_keyboard(db_user.language))
    await callback.answer()


@admin_required
@error_handler
async def create_backup_handler(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    await callback.answer(get_texts(db_user.language).t('ADMIN_BACKUP_UI_026'))

    progress_msg = await callback.message.edit_text(
        get_texts(db_user.language).t('ADMIN_BACKUP_UI_027'),
        parse_mode='HTML',
    )

    # Создаем бекап
    created_by_id = db_user.telegram_id or db_user.email or f'#{db_user.id}'
    success, message, file_path = await backup_service.create_backup(created_by=created_by_id, compress=True)
    message = _localize_backup_message(message, db_user.language)

    if success:
        await progress_msg.edit_text(
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_036').format(v0=message),
            parse_mode='HTML',
            reply_markup=get_backup_main_keyboard(db_user.language),
        )
    else:
        await progress_msg.edit_text(
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_037').format(v0=html.escape(message)),
            parse_mode='HTML',
            reply_markup=get_backup_main_keyboard(db_user.language),
        )


@admin_required
@error_handler
async def show_backup_list(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    page = 1
    if callback.data.startswith('backup_list_page_'):
        try:
            page = int(callback.data.split('_')[-1])
        except:
            page = 1

    backups = await backup_service.get_backup_list()

    if not backups:
        text = get_texts(db_user.language).t('ADMIN_BACKUP_UI_011')
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_067'),
                        callback_data='backup_create',
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_054'),
                        callback_data='backup_panel',
                    )
                ],
            ]
        )
    else:
        text = get_texts(db_user.language).t('ADMIN_BACKUP_UI_012').format(v0=len(backups))
        text += get_texts(db_user.language).t('ADMIN_BACKUP_UI_013')
        keyboard = get_backup_list_keyboard(backups, page, language=db_user.language)

    await callback.message.edit_text(text, parse_mode='HTML', reply_markup=keyboard)
    await callback.answer()


@admin_required
@error_handler
async def manage_backup_file(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    filename = callback.data.replace('backup_manage_', '')

    backups = await backup_service.get_backup_list()
    backup_info = None

    for backup in backups:
        if backup['filename'] == filename:
            backup_info = backup
            break

    if not backup_info:
        await callback.answer(get_texts(db_user.language).t('ADMIN_BACKUP_UI_038'), show_alert=True)
        return

    try:
        if backup_info.get('timestamp'):
            dt = datetime.fromisoformat(backup_info['timestamp'].replace('Z', '+00:00'))
            date_str = format_local_datetime(dt, '%d.%m.%Y %H:%M:%S')
        else:
            date_str = get_texts(db_user.language).t('ADMIN_BACKUP_UI_028')
    except:
        date_str = get_texts(db_user.language).t('ADMIN_BACKUP_UI_029')

    text = (
        get_texts(db_user.language)
        .t('ADMIN_BACKUP_UI_001')
        .format(
            v0=filename,
            v1=date_str,
            v2=backup_info.get('file_size_mb', 0),
            v3=backup_info.get('tables_count', '?'),
            v4=backup_info.get('total_records', '?'),
            v5=get_texts(db_user.language).t('ADMIN_BACKUP_UI_034')
            if backup_info.get('compressed')
            else get_texts(db_user.language).t('ADMIN_BACKUP_UI_035'),
            v6=backup_info.get('database_type', 'unknown'),
        )
    )

    if backup_info.get('error'):
        text += (
            get_texts(db_user.language)
            .t('ADMIN_BACKUP_UI_014')
            .format(v0=_localize_backup_message(backup_info['error'], db_user.language))
        )

    await callback.message.edit_text(
        text, parse_mode='HTML', reply_markup=get_backup_manage_keyboard(filename, language=db_user.language)
    )
    await callback.answer()


@admin_required
@error_handler
async def delete_backup_confirm(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    filename = callback.data.replace('backup_delete_', '')

    text = get_texts(db_user.language).t('ADMIN_BACKUP_UI_002')
    text += get_texts(db_user.language).t('ADMIN_BACKUP_UI_003')
    text += f'📄 <code>{filename}</code>\n\n'
    text += get_texts(db_user.language).t('ADMIN_BACKUP_UI_004')

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_065'),
                    callback_data=f'backup_delete_confirm_{filename}',
                ),
                InlineKeyboardButton(
                    text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_066'),
                    callback_data=f'backup_manage_{filename}',
                ),
            ]
        ]
    )

    await callback.message.edit_text(text, parse_mode='HTML', reply_markup=keyboard)
    await callback.answer()


@admin_required
@error_handler
async def delete_backup_execute(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    filename = callback.data.replace('backup_delete_confirm_', '')

    success, message = await backup_service.delete_backup(filename)
    message = _localize_backup_message(message, db_user.language)

    if success:
        await callback.message.edit_text(
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_039').format(v0=message),
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_072'),
                            callback_data='backup_list',
                        )
                    ]
                ]
            ),
        )
    else:
        await callback.message.edit_text(
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_040').format(v0=message),
            parse_mode='HTML',
            reply_markup=get_backup_manage_keyboard(filename, language=db_user.language),
        )

    await callback.answer()


@admin_required
@error_handler
async def restore_backup_start(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    if callback.data.startswith('backup_restore_file_'):
        # Восстановление из конкретного файла
        filename = callback.data.replace('backup_restore_file_', '')

        text = get_texts(db_user.language).t('ADMIN_BACKUP_UI_015')
        text += get_texts(db_user.language).t('ADMIN_BACKUP_UI_016').format(v0=filename)
        text += get_texts(db_user.language).t('ADMIN_BACKUP_UI_017')
        text += get_texts(db_user.language).t('ADMIN_BACKUP_UI_018')
        text += get_texts(db_user.language).t('ADMIN_BACKUP_UI_019')
        text += get_texts(db_user.language).t('ADMIN_BACKUP_UI_020')
        text += get_texts(db_user.language).t('ADMIN_BACKUP_UI_021')

        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_068'),
                        callback_data=f'backup_restore_execute_{filename}',
                    ),
                    InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_069'),
                        callback_data=f'backup_restore_clear_{filename}',
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_066'),
                        callback_data=f'backup_manage_{filename}',
                    )
                ],
            ]
        )
    else:
        text = get_texts(db_user.language).t('ADMIN_BACKUP_UI_022')

        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_070'),
                        callback_data='backup_list',
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_066'),
                        callback_data='backup_panel',
                    )
                ],
            ]
        )

        await state.set_state(BackupStates.waiting_backup_file)

    await callback.message.edit_text(text, parse_mode='HTML', reply_markup=keyboard)
    await callback.answer()


@admin_required
@error_handler
async def restore_backup_execute(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    if callback.data.startswith('backup_restore_execute_'):
        filename = callback.data.replace('backup_restore_execute_', '')
        clear_existing = False
    elif callback.data.startswith('backup_restore_clear_'):
        filename = callback.data.replace('backup_restore_clear_', '')
        clear_existing = True
    else:
        await callback.answer(get_texts(db_user.language).t('ADMIN_BACKUP_UI_051'), show_alert=True)
        return

    await callback.answer(get_texts(db_user.language).t('ADMIN_BACKUP_UI_030'))

    # Показываем прогресс
    action_text = (
        get_texts(db_user.language).t('ADMIN_BACKUP_UI_023')
        if clear_existing
        else get_texts(db_user.language).t('ADMIN_BACKUP_UI_024')
    )
    progress_msg = await callback.message.edit_text(
        get_texts(db_user.language).t('ADMIN_BACKUP_UI_031').format(v0=action_text, v1=filename),
        parse_mode='HTML',
    )

    backup_path = backup_service.backup_dir / filename

    success, message = await backup_service.restore_backup(str(backup_path), clear_existing=clear_existing)
    message = _localize_backup_message(message, db_user.language)

    if success:
        await progress_msg.edit_text(
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_041').format(v0=message),
            parse_mode='HTML',
            reply_markup=get_backup_main_keyboard(db_user.language),
        )
    else:
        await progress_msg.edit_text(
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_042').format(v0=message),
            parse_mode='HTML',
            reply_markup=get_backup_manage_keyboard(filename, language=db_user.language),
        )


@admin_required
@error_handler
async def handle_backup_file_upload(message: types.Message, db_user: User, db: AsyncSession, state: FSMContext):
    if not message.document:
        await message.answer(
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_043'),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_073'),
                            callback_data='backup_panel',
                        )
                    ]
                ]
            ),
        )
        return

    document = message.document
    allowed_extensions = ('.json', '.json.gz', '.tar.gz', '.tar')

    if not document.file_name or not any(document.file_name.endswith(ext) for ext in allowed_extensions):
        await message.answer(
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_044'),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_073'),
                            callback_data='backup_panel',
                        )
                    ]
                ]
            ),
        )
        return

    if document.file_size > 50 * 1024 * 1024:
        await message.answer(
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_045'),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_073'),
                            callback_data='backup_panel',
                        )
                    ]
                ]
            ),
        )
        return

    try:
        file = await message.bot.get_file(document.file_id)

        # Имя файла уходит в callback_data (до 64 байт), поэтому своё и короткое, а не присланное.
        suffix = next(ext for ext in ('.json.gz', '.tar.gz', '.json', '.tar') if document.file_name.endswith(ext))
        temp_path = backup_service.backup_dir / f'uploaded_{datetime.now(UTC):%Y%m%d_%H%M%S}{suffix}'

        await message.bot.download_file(file.file_path, temp_path)

        text = (
            get_texts(db_user.language)
            .t('ADMIN_BACKUP_UI_025')
            .format(v0=document.file_name, v1=document.file_size / 1024 / 1024)
        )

        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_071'),
                        callback_data=f'backup_restore_execute_{temp_path.name}',
                    ),
                    InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_069'),
                        callback_data=f'backup_restore_clear_{temp_path.name}',
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_066'),
                        callback_data='backup_panel',
                    )
                ],
            ]
        )

        await message.answer(text, parse_mode='HTML', reply_markup=keyboard)
        await state.clear()

    except Exception as e:
        logger.error('Ошибка загрузки файла бекапа', error=e)
        await message.answer(
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_052').format(v0=e),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BACKUP_UI_073'),
                            callback_data='backup_panel',
                        )
                    ]
                ]
            ),
        )


@admin_required
@error_handler
async def show_backup_settings(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    settings_obj = await backup_service.get_backup_settings()

    text = (
        get_texts(db_user.language)
        .t('ADMIN_BACKUP_UI_005')
        .format(
            v0=get_texts(db_user.language).t('ADMIN_BACKUP_UI_007')
            if settings_obj.auto_backup_enabled
            else get_texts(db_user.language).t('ADMIN_BACKUP_UI_008'),
            v1=settings_obj.backup_interval_hours,
            v2=settings_obj.backup_time,
            v3=settings_obj.max_backups_keep,
            v4=get_texts(db_user.language).t('ADMIN_BACKUP_UI_009')
            if settings_obj.compression_enabled
            else get_texts(db_user.language).t('ADMIN_BACKUP_UI_010'),
            v5=get_texts(db_user.language).t('ADMIN_BACKUP_UI_046')
            if settings_obj.include_logs
            else get_texts(db_user.language).t('ADMIN_BACKUP_UI_047'),
            v6=settings_obj.backup_location,
        )
    )

    await callback.message.edit_text(
        text, parse_mode='HTML', reply_markup=get_backup_settings_keyboard(settings_obj, language=db_user.language)
    )
    await callback.answer()


@admin_required
@error_handler
async def toggle_backup_setting(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    settings_obj = await backup_service.get_backup_settings()

    if callback.data == 'backup_toggle_auto':
        new_value = not settings_obj.auto_backup_enabled
        await backup_service.update_backup_settings(auto_backup_enabled=new_value)
        status = (
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_032')
            if new_value
            else get_texts(db_user.language).t('ADMIN_BACKUP_UI_033')
        )
        await callback.answer(get_texts(db_user.language).t('ADMIN_BACKUP_UI_048').format(v0=status))

    elif callback.data == 'backup_toggle_compression':
        new_value = not settings_obj.compression_enabled
        await backup_service.update_backup_settings(compression_enabled=new_value)
        status = (
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_049')
            if new_value
            else get_texts(db_user.language).t('ADMIN_BACKUP_UI_050')
        )
        await callback.answer(get_texts(db_user.language).t('ADMIN_BACKUP_UI_053').format(v0=status))

    elif callback.data == 'backup_toggle_logs':
        new_value = not settings_obj.include_logs
        await backup_service.update_backup_settings(include_logs=new_value)
        status = (
            get_texts(db_user.language).t('ADMIN_BACKUP_UI_032')
            if new_value
            else get_texts(db_user.language).t('ADMIN_BACKUP_UI_033')
        )
        await callback.answer(get_texts(db_user.language).t('ADMIN_BACKUP_UI_055').format(v0=status))

    await show_backup_settings(callback, db_user, db)


def register_handlers(dp: Dispatcher):
    dp.callback_query.register(show_backup_panel, F.data == 'backup_panel')

    dp.callback_query.register(create_backup_handler, F.data == 'backup_create')

    dp.callback_query.register(show_backup_list, F.data.startswith('backup_list'))

    dp.callback_query.register(manage_backup_file, F.data.startswith('backup_manage_'))

    dp.callback_query.register(
        delete_backup_confirm, F.data.startswith('backup_delete_') & ~F.data.startswith('backup_delete_confirm_')
    )

    dp.callback_query.register(delete_backup_execute, F.data.startswith('backup_delete_confirm_'))

    dp.callback_query.register(
        restore_backup_start, F.data.in_(['backup_restore']) | F.data.startswith('backup_restore_file_')
    )

    dp.callback_query.register(
        restore_backup_execute,
        F.data.startswith('backup_restore_execute_') | F.data.startswith('backup_restore_clear_'),
    )

    dp.callback_query.register(show_backup_settings, F.data == 'backup_settings')

    dp.callback_query.register(
        toggle_backup_setting, F.data.in_(['backup_toggle_auto', 'backup_toggle_compression', 'backup_toggle_logs'])
    )

    dp.message.register(handle_backup_file_upload, BackupStates.waiting_backup_file)
