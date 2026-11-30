"""Payred hosted crypto checkout from Telegram."""

from aiogram import types
from aiogram.fsm.context import FSMContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.payred import get_payred_payment_by_id
from app.database.models import User
from app.keyboards.topup_amounts import get_topup_amount_keyboard
from app.localization.texts import get_texts
from app.services.payment_method_config_service import get_payred_checkout_policy
from app.services.payment_service import PaymentService
from app.states import BalanceStates
from app.utils.decorators import error_handler
from app.utils.topup_retry import format_topup_amount_retry


@error_handler
async def start_payred_payment(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    policy = await get_payred_checkout_policy(db, db_user)
    if policy is None:
        await callback.answer(texts.t('PAYMENT_UNAVAILABLE', 'Способ оплаты недоступен'), show_alert=True)
        return
    low, high = policy['min_amount_kopeks'], policy['max_amount_kopeks']
    await state.update_data(payment_method='payred')
    await state.set_state(BalanceStates.waiting_for_amount)
    await callback.message.edit_text(
        texts.t('PAYRED_AMOUNT_PROMPT', 'Введите сумму пополнения через Payred от {minimum} до {maximum}.').format(
            minimum=settings.format_price(low), maximum=settings.format_price(high)
        ),
        reply_markup=await get_topup_amount_keyboard('payred', db_user.language, db=db, min_amount_kopeks=low),
    )
    await callback.answer()


async def process_payred_payment_amount(
    message: types.Message, db_user: User, db: AsyncSession, amount_kopeks: int, state: FSMContext
):
    texts = get_texts(db_user.language)
    policy = await get_payred_checkout_policy(db, db_user)
    if policy is None:
        await state.clear()
        await message.answer(texts.t('PAYMENT_UNAVAILABLE', 'Способ оплаты недоступен'))
        return
    low, high = policy['min_amount_kopeks'], policy['max_amount_kopeks']
    if not low <= amount_kopeks <= high:
        await message.answer(format_topup_amount_retry(db_user.language, low, high, too_low=amount_kopeks < low))
        return

    result = await PaymentService().create_payred_payment(db, user_id=db_user.id, amount_kopeks=amount_kopeks)
    await state.clear()
    if not result:
        await message.answer(texts.t('PAYMENT_CREATE_ERROR', 'Не удалось создать платёж. Попробуйте позже.'))
        return
    await message.answer(
        texts.t(
            'PAYRED_PAYMENT_CREATED',
            'Оплата через Payred — {amount}. Баланс пополнится после подтверждения оплаты.',
        ).format(amount=settings.format_price(amount_kopeks)),
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=texts.t('PAYRED_OPEN_CHECKOUT', 'Перейти к оплате'), url=result['payment_url']
                    )
                ],
                [
                    types.InlineKeyboardButton(
                        text=texts.t('PAYRED_CHECK_PAYMENT', 'Проверить оплату'),
                        callback_data=f'check_payred_{result["local_payment_id"]}',
                    )
                ],
                [types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_balance')],
            ]
        ),
    )


@error_handler
async def check_payred_payment_status(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    raw = (callback.data or '').removeprefix('check_payred_')
    payment = (
        await get_payred_payment_by_id(db, int(raw))
        if raw.isascii() and raw.isdigit() and len(raw) <= 10 and 0 < int(raw) <= 2**31 - 1
        else None
    )
    if payment is None or payment.user_id != db_user.id:
        await callback.answer(texts.t('PAYRED_NOT_FOUND', 'Счёт не найден'), show_alert=True)
        return
    result = await PaymentService(callback.bot).check_payred_payment_status(db, payment.id)
    statuses = {
        'paid': texts.t('PAYRED_PAID', 'Платёж подтверждён'),
        'expired': texts.t('PAYRED_EXPIRED', 'Срок оплаты истёк'),
        'cancelled': texts.t('PAYRED_CANCELLED', 'Счёт отменён'),
    }
    await callback.answer(
        statuses.get(result['status'] if result else '', texts.t('PAYRED_PENDING', 'Ожидаем подтверждение оплаты')),
        show_alert=True,
    )
