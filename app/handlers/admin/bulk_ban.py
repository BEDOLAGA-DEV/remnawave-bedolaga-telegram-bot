"""
Обработчики команд для массовой блокировки пользователей
"""

import structlog
from aiogram import types
from aiogram.fsm.context import FSMContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import User
from app.localization.texts import get_texts
from app.services.bulk_ban_service import bulk_ban_service
from app.states import AdminStates
from app.utils.decorators import admin_required, error_handler


logger = structlog.get_logger(__name__)


@admin_required
@error_handler
async def start_bulk_ban_process(callback: types.CallbackQuery, db_user: User, state: FSMContext):
    """
    Начало процесса массовой блокировки пользователей
    """
    await callback.message.edit_text(
        get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_006'),
        parse_mode='HTML',
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_017'),
                        callback_data='admin_users',
                    )
                ]
            ]
        ),
    )

    await state.set_state(AdminStates.waiting_for_bulk_ban_list)
    await callback.answer()


@admin_required
@error_handler
async def process_bulk_ban_list(message: types.Message, db_user: User, state: FSMContext, db: AsyncSession):
    """
    Обработка списка Telegram ID и выполнение массовой блокировки
    """
    if not message.text:
        await message.answer(
            get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_009'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_018'),
                            callback_data='admin_users',
                        )
                    ]
                ]
            ),
        )
        return

    input_text = message.text.strip()

    if not input_text:
        await message.answer(
            get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_010'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_018'),
                            callback_data='admin_users',
                        )
                    ]
                ]
            ),
        )
        return

    # Парсим ID из текста
    try:
        telegram_ids = await bulk_ban_service.parse_telegram_ids_from_text(input_text)
    except Exception as e:
        logger.error('Ошибка парсинга Telegram ID', error=e)
        await message.answer(
            get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_014'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_018'),
                            callback_data='admin_users',
                        )
                    ]
                ]
            ),
        )
        return

    if not telegram_ids:
        await message.answer(
            get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_011'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_018'),
                            callback_data='admin_users',
                        )
                    ]
                ]
            ),
        )
        return

    if len(telegram_ids) > 1000:  # Ограничение на количество ID за раз
        await message.answer(
            get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_012').format(v0=len(telegram_ids)),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_018'),
                            callback_data='admin_users',
                        )
                    ]
                ]
            ),
        )
        return

    # Выполняем массовую блокировку
    try:
        successfully_banned, not_found, error_ids = await bulk_ban_service.ban_users_by_telegram_ids(
            db=db,
            admin_user_id=db_user.id,
            telegram_ids=telegram_ids,
            reason='Массовая блокировка администратором',
            bot=message.bot,
            notify_admin=True,
            admin_name=db_user.full_name,
        )

        # Подготавливаем сообщение с результатами
        result_text = get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_000')
        result_text += get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_001')
        result_text += get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_002').format(v0=successfully_banned)
        result_text += get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_003').format(v0=not_found)
        result_text += get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_004').format(v0=len(error_ids))
        result_text += get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_005').format(v0=len(telegram_ids))

        if successfully_banned > 0:
            result_text += (
                get_texts(db_user.language)
                .t('ADMIN_BULK_BAN_UI_007')
                .format(v0=round(successfully_banned / len(telegram_ids) * 100, 1))
            )

        # Добавляем информацию об ошибках, если есть
        if error_ids:
            result_text += get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_008')
            result_text += f'<code>{", ".join(map(str, error_ids[:10]))}</code>'  # Показываем первые 10
            if len(error_ids) > 10:
                result_text += get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_013').format(v0=len(error_ids) - 10)

        await message.answer(
            result_text,
            parse_mode='HTML',
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_019'),
                            callback_data='admin_users',
                        )
                    ]
                ]
            ),
        )

    except Exception as e:
        logger.error('Ошибка при выполнении массовой блокировки', error=e)
        await message.answer(
            get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_016'),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=get_texts(db_user.language).t('ADMIN_BULK_BAN_UI_018'),
                            callback_data='admin_users',
                        )
                    ]
                ]
            ),
        )

    await state.clear()


def register_bulk_ban_handlers(dp):
    """
    Регистрация обработчиков команд для массовой блокировки
    """
    # Обработчик команды начала массовой блокировки
    dp.callback_query.register(start_bulk_ban_process, lambda c: c.data == 'admin_bulk_ban_start')

    # Обработчик текстового сообщения с ID для блокировки
    dp.message.register(process_bulk_ban_list, AdminStates.waiting_for_bulk_ban_list)
