"""Подтверждение оплаты от Telegram (``successful_payment``).

К моменту, когда оно приходит, деньги уже списаны, а принятое ботом сообщение
Telegram не повторяет. Поэтому это не обычное сообщение пользователя: фильтры,
которые вправе отбросить сообщение, подтверждение оплаты пропускают к обработчику.
"""

from aiogram.types import SuccessfulPayment, TelegramObject


def is_payment_confirmation(event: TelegramObject) -> bool:
    return isinstance(getattr(event, 'successful_payment', None), SuccessfulPayment)
