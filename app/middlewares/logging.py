from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Any

import structlog
from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.logging_safety import incoming_message_fields, redact_callback_data


logger = structlog.get_logger(__name__)


async def _form_open(data: dict[str, Any]) -> bool:
    """Ждёт ли бот ввода. Если состояние неизвестно, считаем, что ждёт."""
    if 'raw_state' not in data or data['raw_state'] is not None:
        return True
    state = data.get('state')
    if state is None:
        return False
    try:
        # После сохранения настройки бот ещё пять минут принимает её новое значение без состояния
        # (BotConfigInputFilter): такое сообщение может быть ключом провайдера.
        return bool((await state.get_data()).get('setting_key'))
    except Exception:
        return True


class LoggingMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        start_time = monotonic()

        try:
            if isinstance(event, Message) and event.from_user:
                user_info = f'@{event.from_user.username}' if event.from_user.username else f'ID:{event.from_user.id}'
                fields = incoming_message_fields(event, form_open=await _form_open(data))
                logger.info('📩 Входящее сообщение', user_info=user_info, **fields)

            elif isinstance(event, CallbackQuery) and event.from_user:
                user_info = f'@{event.from_user.username}' if event.from_user.username else f'ID:{event.from_user.id}'
                logger.info('🔘 Входящий callback', user_info=user_info, event_data=redact_callback_data(event.data))

            result = await handler(event, data)

            execution_time = monotonic() - start_time
            if execution_time > 1.0:
                logger.warning('⏱️ Медленная операция', execution_time=round(execution_time, 2))

            return result

        except Exception as e:
            execution_time = monotonic() - start_time
            logger.exception('❌ Ошибка при обработке события', execution_time=round(execution_time, 2), error=e)
            raise
