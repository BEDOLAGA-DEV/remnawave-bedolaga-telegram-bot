"""Handler for Lolzteam Market balance top-up (prod-api.lzt.market/invoice)."""

import html

import structlog
from aiogram import types
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import User
from app.keyboards.inline import get_back_keyboard
from app.keyboards.topup_amounts import get_topup_amount_keyboard
from app.localization.loader import DEFAULT_LANGUAGE
from app.localization.texts import get_texts
from app.services.payment_service import PaymentService
from app.states import BalanceStates
from app.utils.decorators import error_handler
from app.utils.topup_retry import format_topup_amount_retry


logger = structlog.get_logger(__name__)


def _check_topup_restriction(db_user: User, texts) -> InlineKeyboardMarkup | None:
    """Проверяет ограничение на пополнение."""
    if not getattr(db_user, 'restriction_topup', False):
        return None

    keyboard = []
    support_url = settings.get_support_contact_url()
    if support_url:
        keyboard.append([InlineKeyboardButton(text=texts.t('USER_RESTRICTION_APPEAL_BUTTON'), url=support_url)])
    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='menu_balance')])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


async def _create_lolzteam_payment_and_respond(
    message_or_callback,
    db_user: User,
    db: AsyncSession,
    amount_kopeks: int,
    edit_message: bool = False,
):
    """Создаёт инвойс Lolzteam Market и отправляет покупателю ссылку и кнопку проверки оплаты."""
    texts = get_texts(db_user.language)
    amount_units = amount_kopeks / 100

    bot = getattr(message_or_callback, 'bot', None)
    payment_service = PaymentService(bot)
    description = settings.get_balance_payment_description(
        amount_kopeks,
        telegram_user_id=db_user.telegram_id,
        user_db_id=db_user.id,
    )

    result = await payment_service.create_lolzteam_payment(
        db=db,
        user_id=db_user.id,
        amount_kopeks=amount_kopeks,
        description=description,
        language=db_user.language,
    )

    if not result or not result.get('payment_url'):
        error_text = texts.t('PAYMENT_CREATE_ERROR')
        if edit_message:
            await message_or_callback.edit_text(
                error_text,
                reply_markup=get_back_keyboard(db_user.language),
                parse_mode='HTML',
            )
        else:
            await message_or_callback.answer(error_text, parse_mode='HTML')
        return

    payment_url = result['payment_url']
    local_payment_id = result['local_payment_id']
    display_name = settings.get_lolzteam_display_name_html()
    currency_code = result.get('currency') or settings.get_lolzteam_currency().upper()

    pay_button_text = texts.t('PAY_BUTTON').format(amount=f'{amount_units:.0f}')

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=pay_button_text, url=payment_url)],
            [
                InlineKeyboardButton(
                    text=texts.t('CHECK_STATUS_BUTTON'),
                    callback_data=f'check_lolzteam_{local_payment_id}',
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.t('BACK_BUTTON'),
                    callback_data='menu_balance',
                )
            ],
        ]
    )

    response_text = texts.t('LOLZTEAM_PAYMENT_CREATED').format(
        name=display_name,
        amount=f'{amount_units:.2f}',
        currency=currency_code,
    )

    if edit_message:
        await message_or_callback.edit_text(response_text, reply_markup=keyboard, parse_mode='HTML')
    else:
        await message_or_callback.answer(response_text, reply_markup=keyboard, parse_mode='HTML')

    logger.info(
        'Lolzteam payment created',
        telegram_id=db_user.telegram_id,
        amount=amount_units,
        currency=currency_code,
    )


@error_handler
async def process_lolzteam_payment_amount(
    message: types.Message,
    db_user: User,
    db: AsyncSession,
    amount_kopeks: int,
    state: FSMContext,
):
    """Обрабатывает сумму, введённую пользователем для Lolzteam."""
    texts = get_texts(db_user.language)

    restriction_kb = _check_topup_restriction(db_user, texts)
    if restriction_kb:
        reason = html.escape(getattr(db_user, 'restriction_reason', None) or texts.t('USER_RESTRICTION_DEFAULT_REASON'))
        await message.answer(
            texts.t('USER_RESTRICTION_TOPUP_BLOCKED_SHORT').format(reason=reason),
            parse_mode='HTML',
            reply_markup=restriction_kb,
        )
        await state.clear()
        return

    min_amount = settings.LOLZTEAM_MIN_AMOUNT_KOPEKS
    max_amount = settings.LOLZTEAM_MAX_AMOUNT_KOPEKS

    if amount_kopeks < min_amount:
        await message.answer(
            format_topup_amount_retry(db_user.language, min_amount, max_amount, too_low=True),
            reply_markup=get_back_keyboard(db_user.language, callback_data='balance_topup'),
        )
        return

    if amount_kopeks > max_amount:
        await message.answer(
            format_topup_amount_retry(db_user.language, min_amount, max_amount, too_low=False),
            reply_markup=get_back_keyboard(db_user.language, callback_data='balance_topup'),
        )
        return

    await state.clear()

    await _create_lolzteam_payment_and_respond(
        message_or_callback=message,
        db_user=db_user,
        db=db,
        amount_kopeks=amount_kopeks,
        edit_message=False,
    )


@error_handler
async def start_lolzteam_topup(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    """Стартует FSM ввода суммы для Lolzteam."""
    texts = get_texts(db_user.language)

    restriction_kb = _check_topup_restriction(db_user, texts)
    if restriction_kb:
        reason = html.escape(getattr(db_user, 'restriction_reason', None) or texts.t('USER_RESTRICTION_DEFAULT_REASON'))
        await callback.message.edit_text(
            texts.t('USER_RESTRICTION_TOPUP_BLOCKED_SHORT').format(reason=reason),
            parse_mode='HTML',
            reply_markup=restriction_kb,
        )
        return

    if not settings.is_lolzteam_enabled():
        await callback.answer(texts.t('PAYMENT_UI_METHOD_UNAVAILABLE'), show_alert=True)
        return

    await state.set_state(BalanceStates.waiting_for_amount)
    await state.update_data(payment_method='lolzteam')

    min_amount = settings.LOLZTEAM_MIN_AMOUNT_KOPEKS // 100
    max_amount = settings.LOLZTEAM_MAX_AMOUNT_KOPEKS // 100

    display_name = settings.get_lolzteam_display_name_html()
    currency_code = settings.get_lolzteam_currency().upper()
    keyboard = await get_topup_amount_keyboard('lolzteam', db_user.language)

    await callback.message.edit_text(
        texts.t('LOLZTEAM_ENTER_AMOUNT').format(
            name=display_name,
            min_amount=min_amount,
            max_amount=f'{max_amount:,}'.replace(',', ' '),
            currency=currency_code,
        ),
        parse_mode='HTML',
        reply_markup=keyboard,
    )


@error_handler
async def check_lolzteam_payment_status(
    callback: types.CallbackQuery,
    db: AsyncSession,
    db_user: User | None = None,
):
    """Ручная проверка статуса инвойса Lolzteam по кнопке «Проверить оплату»."""
    texts = get_texts(
        getattr(db_user, 'language', None)
        or getattr(getattr(callback, 'from_user', None), 'language_code', None)
        or DEFAULT_LANGUAGE
    )
    if db_user is None:
        await callback.answer(texts.t('PAYMENT_UI_NOT_FOUND'), show_alert=True)
        return

    try:
        local_payment_id = int(callback.data.rsplit('_', 1)[-1])
    except ValueError:
        await callback.answer(texts.t('PAYMENT_UI_INVALID_ID'), show_alert=True)
        return

    try:
        from app.database.crud.lolzteam import get_lolzteam_payment_by_id

        payment = await get_lolzteam_payment_by_id(db, local_payment_id)
        if not payment or payment.user_id != db_user.id:
            await callback.answer(texts.t('PAYMENT_UI_NOT_FOUND'), show_alert=True)
            return

        status_info = await PaymentService(callback.bot).get_lolzteam_payment_status(db, local_payment_id)
    except Exception as error:
        logger.exception('Ошибка проверки статуса Lolzteam', error=error)
        await callback.answer(texts.t('PAYMENT_UI_STATUS_ERROR_WARNING'), show_alert=True)
        return

    if not status_info:
        await callback.answer(texts.t('PAYMENT_UI_NOT_FOUND_WARNING'), show_alert=True)
        return

    if status_info.get('is_paid'):
        await callback.answer(texts.t('LOLZTEAM_PAYMENT_CONFIRMED'), show_alert=True)
        return

    status_labels = {
        'pending': texts.t('LOLZTEAM_STATUS_PENDING'),
        'not_paid': texts.t('LOLZTEAM_STATUS_PENDING'),
        'expired': texts.t('LOLZTEAM_STATUS_EXPIRED'),
        'canceled': texts.t('LOLZTEAM_STATUS_CANCELED'),
        'amount_mismatch': texts.t('LOLZTEAM_STATUS_ERROR'),
    }
    status = status_info.get('status') or 'pending'
    await callback.answer(status_labels.get(status, texts.t('LOLZTEAM_STATUS_PENDING')), show_alert=True)
