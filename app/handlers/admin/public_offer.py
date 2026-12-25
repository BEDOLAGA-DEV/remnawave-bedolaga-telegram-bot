import html
from datetime import datetime

import structlog
from aiogram import Dispatcher, F, types
from aiogram.fsm.context import FSMContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import User
from app.handlers.admin.display_mode_button import cycle_display_mode_setting
from app.localization.texts import get_texts
from app.services.public_offer_service import PublicOfferService
from app.states import AdminStates
from app.utils.decorators import admin_required, error_handler
from app.utils.display_mode import display_mode_label
from app.utils.telegram_html import stored_html_to_telegram_pages
from app.utils.timezone import format_local_datetime
from app.utils.validators import get_html_help_text, validate_html_tags


logger = structlog.get_logger(__name__)


def _format_timestamp(value: datetime | None) -> str:
    if not value:
        return ''
    try:
        return format_local_datetime(value, '%d.%m.%Y %H:%M')
    except Exception:
        return ''


async def _build_overview(
    db_user: User,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    offer = await PublicOfferService.get_offer(
        db,
        db_user.language,
        fallback=False,
    )

    normalized_language = PublicOfferService.normalize_language(db_user.language)
    has_content = bool(offer and offer.content and offer.content.strip())

    description = texts.t('ADMIN_PUBLIC_OFFER_DESCRIPTION')

    status_text = texts.t('ADMIN_PUBLIC_OFFER_STATUS_DISABLED')
    if offer and offer.is_enabled and has_content:
        status_text = texts.t('ADMIN_PUBLIC_OFFER_STATUS_ENABLED')
    elif offer and offer.is_enabled:
        status_text = texts.t('ADMIN_PUBLIC_OFFER_STATUS_ENABLED_EMPTY')

    updated_at = _format_timestamp(getattr(offer, 'updated_at', None))
    updated_block = ''
    if updated_at:
        updated_block = texts.t('ADMIN_PUBLIC_OFFER_UPDATED_AT').format(timestamp=updated_at)

    preview_block = texts.t('ADMIN_PUBLIC_OFFER_PREVIEW_EMPTY')
    if has_content:
        preview_title = texts.t('ADMIN_PUBLIC_OFFER_PREVIEW_TITLE')
        preview_raw = offer.content.strip()
        preview_trimmed = preview_raw[:400]
        if len(preview_raw) > 400:
            preview_trimmed += '...'
        preview_block = f'{preview_title}\n<code>{html.escape(preview_trimmed)}</code>'

    language_block = texts.t('ADMIN_PUBLIC_OFFER_LANGUAGE').format(lang=normalized_language)

    header = texts.t('ADMIN_PUBLIC_OFFER_HEADER')
    actions_prompt = texts.t('ADMIN_PUBLIC_OFFER_ACTION_PROMPT')

    message_parts = [
        header,
        description,
        language_block,
        status_text,
    ]

    if updated_block:
        message_parts.append(updated_block)

    message_parts.append(preview_block)
    message_parts.append(actions_prompt)

    overview_text = '\n\n'.join(part for part in message_parts if part)

    buttons: list[list[types.InlineKeyboardButton]] = []

    buttons.append(
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_PUBLIC_OFFER_EDIT_BUTTON'),
                callback_data='admin_public_offer_edit',
            )
        ]
    )

    if has_content:
        buttons.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_PUBLIC_OFFER_VIEW_BUTTON'),
                    callback_data='admin_public_offer_view',
                )
            ]
        )

    toggle_text = texts.t('ADMIN_PUBLIC_OFFER_ENABLE_BUTTON')
    if offer and offer.is_enabled:
        toggle_text = texts.t('ADMIN_PUBLIC_OFFER_DISABLE_BUTTON')

    buttons.append(
        [
            types.InlineKeyboardButton(
                text=toggle_text,
                callback_data='admin_public_offer_toggle',
            )
        ]
    )

    buttons.append(
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_PUBLIC_OFFER_DISPLAY_MODE_BUTTON').format(
                    mode=display_mode_label(settings.PUBLIC_OFFER_DISPLAY_MODE, language=db_user.language)
                ),
                callback_data='admin_public_offer_display_mode',
            )
        ]
    )

    buttons.append(
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_PUBLIC_OFFER_HTML_HELP'),
                callback_data='admin_public_offer_help',
            )
        ]
    )

    buttons.append(
        [
            types.InlineKeyboardButton(
                text=texts.BACK,
                callback_data='admin_submenu_settings',
            )
        ]
    )

    return overview_text, types.InlineKeyboardMarkup(inline_keyboard=buttons), offer


@admin_required
@error_handler
async def show_public_offer_management(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    overview_text, markup, _ = await _build_overview(db_user, db)

    await callback.message.edit_text(
        overview_text,
        reply_markup=markup,
    )
    await callback.answer()


@admin_required
@error_handler
async def toggle_public_offer(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    updated_offer = await PublicOfferService.toggle_enabled(db, db_user.language)
    logger.info(
        'Админ %s переключил показ публичной оферты: %s',
        db_user.telegram_id,
        'enabled' if updated_offer.is_enabled else 'disabled',
    )
    status_message = (
        texts.t('ADMIN_PUBLIC_OFFER_ENABLED') if updated_offer.is_enabled else texts.t('ADMIN_PUBLIC_OFFER_DISABLED')
    )

    overview_text, markup, _ = await _build_overview(db_user, db)
    await callback.message.edit_text(
        overview_text,
        reply_markup=markup,
    )
    await callback.answer(status_message)


@admin_required
@error_handler
async def cycle_public_offer_display_mode(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    new_mode = await cycle_display_mode_setting(callback, db, 'PUBLIC_OFFER_DISPLAY_MODE', language=db_user.language)
    if new_mode is None:
        return

    overview_text, markup, _ = await _build_overview(db_user, db)
    await callback.message.edit_text(
        overview_text,
        reply_markup=markup,
    )
    await callback.answer(
        texts.t('ADMIN_DISPLAY_MODE_CHANGED').format(mode=display_mode_label(new_mode, language=db_user.language))
    )


@admin_required
@error_handler
async def start_edit_public_offer(
    callback: types.CallbackQuery,
    db_user: User,
    state: FSMContext,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)

    offer = await PublicOfferService.get_offer(
        db,
        db_user.language,
        fallback=False,
    )

    current_preview = ''
    if offer and offer.content:
        preview = offer.content.strip()[:400]
        if len(offer.content.strip()) > 400:
            preview += '...'
        current_preview = texts.t('ADMIN_PUBLIC_OFFER_CURRENT_PREVIEW') + f'\n<code>{html.escape(preview)}</code>\n\n'

    prompt = texts.t('ADMIN_PUBLIC_OFFER_EDIT_PROMPT')

    hint = texts.t('ADMIN_PUBLIC_OFFER_EDIT_HINT')

    message_text = f'📝 <b>{texts.t("ADMIN_PUBLIC_OFFER_EDIT_TITLE")}</b>\n\n{current_preview}{prompt}\n\n{hint}'

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_PUBLIC_OFFER_HTML_HELP'),
                    callback_data='admin_public_offer_help',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_PUBLIC_OFFER_CANCEL'),
                    callback_data='admin_public_offer_cancel',
                )
            ],
        ]
    )

    await callback.message.edit_text(message_text, reply_markup=keyboard)
    await state.set_state(AdminStates.editing_public_offer)
    await callback.answer()


@admin_required
@error_handler
async def cancel_edit_public_offer(
    callback: types.CallbackQuery,
    db_user: User,
    state: FSMContext,
    db: AsyncSession,
):
    await state.clear()
    overview_text, markup, _ = await _build_overview(db_user, db)
    await callback.message.edit_text(
        overview_text,
        reply_markup=markup,
    )
    await callback.answer(get_texts(db_user.language).t('ADMIN_PUBLIC_OFFER_EDIT_CANCELLED'))


@admin_required
@error_handler
async def process_public_offer_edit(
    message: types.Message,
    db_user: User,
    state: FSMContext,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    new_text = message.text or ''

    if len(new_text) > 4000:
        await message.answer(texts.t('ADMIN_PUBLIC_OFFER_TOO_LONG'))
        return

    is_valid, error_message = validate_html_tags(new_text)
    if not is_valid:
        await message.answer(texts.t('ADMIN_PUBLIC_OFFER_HTML_ERROR').format(error=error_message))
        return

    await PublicOfferService.save_offer(db, db_user.language, new_text)
    logger.info(
        'Админ обновил текст публичной оферты (символов)', telegram_id=db_user.telegram_id, new_text_count=len(new_text)
    )
    await state.clear()

    success_text = texts.t('ADMIN_PUBLIC_OFFER_SAVED')

    reply_markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_PUBLIC_OFFER_BACK_BUTTON'),
                    callback_data='admin_public_offer',
                )
            ]
        ]
    )

    await message.answer(success_text, reply_markup=reply_markup)


@admin_required
@error_handler
async def view_public_offer(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    offer = await PublicOfferService.get_offer(
        db,
        db_user.language,
        fallback=False,
    )

    if not offer or not offer.content or not offer.content.strip():
        await callback.answer(
            texts.t('ADMIN_PUBLIC_OFFER_PREVIEW_EMPTY_ALERT'),
            show_alert=True,
        )
        return

    # Как и на пользовательском экране: сырой HTML с <p> Telegram не разберёт.
    max_length = 3800
    pages = stored_html_to_telegram_pages(offer.content, max_length=max_length)

    if not pages:
        await callback.answer(
            texts.t('ADMIN_PUBLIC_OFFER_PREVIEW_EMPTY_ALERT'),
            show_alert=True,
        )
        return

    preview = pages[0]
    truncated = len(pages) > 1

    header = texts.t('ADMIN_PUBLIC_OFFER_VIEW_TITLE')

    note = ''
    if truncated:
        note = texts.t('ADMIN_PUBLIC_OFFER_VIEW_TRUNCATED')

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_PUBLIC_OFFER_BACK_BUTTON'),
                    callback_data='admin_public_offer',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_PUBLIC_OFFER_EDIT_BUTTON'),
                    callback_data='admin_public_offer_edit',
                )
            ],
        ]
    )

    await callback.message.edit_text(
        f'{header}\n\n{preview}{note}',
        reply_markup=keyboard,
    )
    await callback.answer()


@admin_required
@error_handler
async def show_public_offer_html_help(
    callback: types.CallbackQuery,
    db_user: User,
    state: FSMContext,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    help_text = get_html_help_text()

    current_state = await state.get_state()

    buttons: list[list[types.InlineKeyboardButton]] = []

    if current_state == AdminStates.editing_public_offer.state:
        buttons.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_PUBLIC_OFFER_RETURN_TO_EDIT'),
                    callback_data='admin_public_offer_edit',
                )
            ]
        )

    buttons.append(
        [
            types.InlineKeyboardButton(
                text=texts.t('ADMIN_PUBLIC_OFFER_BACK_BUTTON'),
                callback_data='admin_public_offer',
            )
        ]
    )

    await callback.message.edit_text(
        help_text,
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await callback.answer()


def register_handlers(dp: Dispatcher) -> None:
    dp.callback_query.register(
        show_public_offer_management,
        F.data == 'admin_public_offer',
    )
    dp.callback_query.register(
        toggle_public_offer,
        F.data == 'admin_public_offer_toggle',
    )
    dp.callback_query.register(
        cycle_public_offer_display_mode,
        F.data == 'admin_public_offer_display_mode',
    )
    dp.callback_query.register(
        start_edit_public_offer,
        F.data == 'admin_public_offer_edit',
    )
    dp.callback_query.register(
        cancel_edit_public_offer,
        F.data == 'admin_public_offer_cancel',
    )
    dp.callback_query.register(
        view_public_offer,
        F.data == 'admin_public_offer_view',
    )
    dp.callback_query.register(
        show_public_offer_html_help,
        F.data == 'admin_public_offer_help',
    )

    dp.message.register(
        process_public_offer_edit,
        AdminStates.editing_public_offer,
    )
