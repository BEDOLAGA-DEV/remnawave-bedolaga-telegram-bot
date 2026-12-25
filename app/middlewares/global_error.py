import html
import traceback
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import structlog
from aiogram import BaseMiddleware, Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, TelegramObject
from sqlalchemy.exc import InterfaceError, OperationalError

from app.config import settings
from app.logging_safety import redact_callback_data
from app.services.startup_notification_service import _get_error_recommendations
from app.utils.rich_admin import RICH_TEXT_LIMIT, rich_footer_now, rich_traceback_details, try_send_rich_admin_message
from app.utils.telegram_delivery import BOT_BLOCKED_PHRASE, CHAT_NOT_FOUND_PHRASE, USER_DEACTIVATED_PHRASE
from app.utils.telegram_errors import STALE_CALLBACK_QUERY_PHRASES
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)

# Константы
ERROR_NOTIFICATION_COOLDOWN_MINUTES: Final[int] = 5
ERROR_BUFFER_MAX_SIZE: Final[int] = 10
ERROR_MESSAGE_MAX_LENGTH: Final[int] = 500
REPORT_SEPARATOR_WIDTH: Final[int] = 50
DATETIME_FORMAT: Final[str] = '%d.%m.%Y %H:%M:%S'
DATETIME_FORMAT_FILENAME: Final[str] = '%Y%m%d_%H%M%S'
DEVELOPER_CONTACT_URL: Final[str] = 'https://t.me/fringg'

# Фразы ошибок Telegram API
OLD_QUERY_PHRASES: Final[tuple[str, ...]] = STALE_CALLBACK_QUERY_PHRASES
BAD_REQUEST_PHRASES: Final[tuple[str, ...]] = (
    'message not found',
    'chat not found',
    'bot was blocked by the user',
    'user is deactivated',
)
TOPIC_ERROR_PHRASES: Final[tuple[str, ...]] = (
    'topic must be specified',
    'topic_closed',
    'topic_deleted',
    'forum_closed',
)
MESSAGE_NOT_MODIFIED_PHRASE: Final[str] = 'message is not modified'
# Маркеры недоступности пользователя — один источник: app.utils.telegram_delivery.
MESSAGE_NOT_FOUND_PHRASE: Final[str] = 'message not found'

# Троттлинг для предотвращения спама ошибками
_last_error_notification: datetime | None = None
_error_notification_cooldown = timedelta(minutes=ERROR_NOTIFICATION_COOLDOWN_MINUTES)
_error_buffer: list[tuple[str, str, str]] = []  # (error_type, error_message, traceback)


class GlobalErrorMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        try:
            return await handler(event, data)
        except TelegramBadRequest as e:
            return await self._handle_telegram_error(event, e, data)
        except (InterfaceError, OperationalError) as e:
            # Ошибки соединения с БД (таймаут после долгих операций) - логируем, но не спамим админам
            logger.warning('⚠️ Ошибка соединения с БД в GlobalErrorMiddleware', e=e)
            raise
        except Exception as e:
            user_info = self._get_user_info(event)
            logger.error('Неожиданная ошибка в GlobalErrorMiddleware', user_info=user_info, e=e, exc_info=True)
            raise

    async def _handle_telegram_error(self, event: TelegramObject, error: TelegramBadRequest, data: dict[str, Any]):
        error_message = str(error).lower()

        if self._is_old_query_error(error_message):
            return await self._handle_old_query(event, error)
        if self._is_message_not_modified_error(error_message):
            return await self._handle_message_not_modified(event, error, data)
        if self._is_topic_required_error(error_message):
            # Канал с топиками — просто игнорируем
            logger.debug('[GlobalErrorMiddleware] Игнорируем ошибку топика', error=error)
            return None
        if self._is_bad_request_error(error_message):
            return await self._handle_bad_request(event, error, data)

        # Неизвестная ошибка — логируем
        user_info = self._get_user_info(event)
        logger.error('Неизвестная Telegram API ошибка', user_info=user_info, error=error)
        raise error

    def _is_old_query_error(self, error_message: str) -> bool:
        return any(phrase in error_message for phrase in OLD_QUERY_PHRASES)

    def _is_message_not_modified_error(self, error_message: str) -> bool:
        return MESSAGE_NOT_MODIFIED_PHRASE in error_message

    def _is_bad_request_error(self, error_message: str) -> bool:
        return any(phrase in error_message for phrase in BAD_REQUEST_PHRASES)

    def _is_topic_required_error(self, error_message: str) -> bool:
        return any(phrase in error_message for phrase in TOPIC_ERROR_PHRASES)

    async def _handle_old_query(self, event: TelegramObject, error: TelegramBadRequest):
        if isinstance(event, CallbackQuery):
            user_info = self._get_user_info(event)
            logger.warning(
                '[GlobalErrorMiddleware] Игнорируем устаревший callback',
                event_data=redact_callback_data(event.data),
                user_info=user_info,
            )
        else:
            logger.warning('[GlobalErrorMiddleware] Игнорируем устаревший запрос', error=error)

    async def _handle_message_not_modified(
        self, event: TelegramObject, error: TelegramBadRequest, data: dict[str, Any]
    ):
        logger.debug('[GlobalErrorMiddleware] Сообщение не было изменено', error=error)

        if isinstance(event, CallbackQuery):
            try:
                await event.answer()
                logger.debug("Успешно ответили на callback после 'message not modified'")
            except TelegramBadRequest as answer_error:
                if not self._is_old_query_error(str(answer_error).lower()):
                    logger.warning('Ошибка при ответе на callback', answer_error=answer_error)

    async def _handle_bad_request(self, event: TelegramObject, error: TelegramBadRequest, data: dict[str, Any]):
        error_message = str(error).lower()

        if BOT_BLOCKED_PHRASE in error_message:
            user_info = self._get_user_info(event) if hasattr(event, 'from_user') else 'Unknown'
            logger.info('[GlobalErrorMiddleware] Бот заблокирован пользователем', user_info=user_info)
            return
        if USER_DEACTIVATED_PHRASE in error_message:
            user_info = self._get_user_info(event) if hasattr(event, 'from_user') else 'Unknown'
            logger.info('[GlobalErrorMiddleware] Пользователь деактивирован', user_info=user_info)
            return
        if CHAT_NOT_FOUND_PHRASE in error_message or MESSAGE_NOT_FOUND_PHRASE in error_message:
            logger.warning('[GlobalErrorMiddleware] Чат или сообщение не найдено', error=error)
            return
        user_info = self._get_user_info(event)
        logger.error('[GlobalErrorMiddleware] Неизвестная bad request ошибка', user_info=user_info, error=error)
        raise error

    def _get_user_info(self, event: TelegramObject) -> str:
        if hasattr(event, 'from_user') and event.from_user:
            if event.from_user.username:
                return f'@{event.from_user.username}'
            return f'ID:{event.from_user.id}'
        return 'Unknown'


class ErrorStatisticsMiddleware(BaseMiddleware):
    def __init__(self):
        self.error_counts = {
            'old_queries': 0,
            'message_not_modified': 0,
            'bot_blocked': 0,
            'user_deactivated': 0,
            'other_errors': 0,
        }

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        try:
            return await handler(event, data)
        except TelegramBadRequest as e:
            self._count_error(e)
            raise

    def _count_error(self, error: TelegramBadRequest):
        error_message = str(error).lower()

        if OLD_QUERY_PHRASES[0] in error_message:
            self.error_counts['old_queries'] += 1
        elif MESSAGE_NOT_MODIFIED_PHRASE in error_message:
            self.error_counts['message_not_modified'] += 1
        elif BOT_BLOCKED_PHRASE in error_message:
            self.error_counts['bot_blocked'] += 1
        elif USER_DEACTIVATED_PHRASE in error_message:
            self.error_counts['user_deactivated'] += 1
        else:
            self.error_counts['other_errors'] += 1

    def get_statistics(self) -> dict:
        return self.error_counts.copy()

    def reset_statistics(self):
        for key in self.error_counts:
            self.error_counts[key] = 0


def _looks_like_traceback(text: str) -> bool:
    return text.lstrip().startswith('Traceback') or '\n  File ' in text


def _build_rich_error_report(now: datetime, error_type: str, context: str) -> str | None:
    """Rich-отчёт об ошибках: шапка + сворачиваемые трейсбеки всех ошибок буфера.

    None — отчёт не влезает в лимит rich-сообщения (классический путь отправит
    его .txt-файлом без потерь).
    """
    blocks = [
        '<h6>⚠️ Ошибка во время работы</h6><hr/>',
        f'<p><b>Тип:</b> <code>{html.escape(error_type)}</code> · <b>Ошибок в отчёте:</b> {len(_error_buffer)}</p>',
    ]
    if context:
        blocks.append(f'<p><b>Контекст:</b> {context}</p>')

    recommendations = _get_error_recommendations(_error_buffer[-1][1] if _error_buffer else '')
    if recommendations:
        blocks.append(f'<blockquote>{recommendations}</blockquote>')

    # Последняя (свежая) ошибка — развёрнута, остальные из буфера — свёрнуты.
    # Запись без трейса (ожидаемый отказ доставки, «traceback недоступен») —
    # обычный абзац, а не блок кода с одной строкой.
    for index, (err_type, err_msg, err_tb) in enumerate(reversed(_error_buffer)):
        summary = f'📋 {err_type}: {err_msg[:80]}' if err_msg else f'📋 {err_type}'
        if _looks_like_traceback(err_tb):
            blocks.append(rich_traceback_details(summary, err_tb, open_by_default=index == 0))
        else:
            blocks.append(f'<p>{html.escape(summary)}<br/>{html.escape(err_tb)}</p>')

    blocks.append('<hr/>')
    blocks.append(rich_footer_now())

    rich_html = ''.join(blocks)
    if len(rich_html) > RICH_TEXT_LIMIT:
        return None
    return rich_html


async def send_alert_to_admin_chat(bot: Bot, title: str, details: list[str]) -> str:
    """Денежная тревога: заголовок и поля прямо в сообщении, без отчёта о сбое.

    Троттлинг отчётов об ошибках сюда не относится: отложенная тревога пришла бы
    неизвестно когда, а повторы одного события отсекает TelegramNotifierProcessor.
    Возвращает те же исходы, что и ``send_error_to_admin_chat``.
    """
    chat_id = settings.ADMIN_NOTIFICATIONS_CHAT_ID
    if not settings.ADMIN_NOTIFICATIONS_ENABLED or not chat_id:
        return 'skipped'
    topic_id = settings.ADMIN_NOTIFICATIONS_ERRORS_TOPIC_ID or settings.ADMIN_NOTIFICATIONS_TOPIC_ID
    lines = [f'⚠️ <b>{html.escape(title[:ERROR_MESSAGE_MAX_LENGTH])}</b>']
    if details:
        lines += ['', *(html.escape(line) for line in details)]
    message_kwargs: dict[str, Any] = {'message_thread_id': topic_id} if topic_id else {}
    try:
        await bot.send_message(chat_id=chat_id, text='\n'.join(lines), parse_mode=ParseMode.HTML, **message_kwargs)
        return 'sent'
    except Exception as error:
        logger.error('Не удалось отправить тревогу в админ-чат', error=error, _admin_notified=True)
        return 'failed'


async def send_error_to_admin_chat(
    bot: Bot, error: Exception, context: str = '', tb_override: str | None = None
) -> str:
    """
    Отправляет уведомление об ошибке в админский чат с троттлингом.

    Args:
        bot: Экземпляр бота
        error: Исключение
        context: Дополнительный контекст (например, информация о пользователе)
        tb_override: Готовый traceback (если вызывается не из except-блока)

    Returns:
        str: исход доставки — 'sent' | 'throttled' | 'skipped' | 'failed'.

        Раньше возвращался bool, но False означал сразу три разных вещи:
        уведомления выключены, сработал троттлинг, реальный провал отправки.
        Для записи в system_error_events их надо различать — иначе штатное
        подавление дубликата выглядит как авария.
    """
    global _last_error_notification

    chat_id = getattr(settings, 'ADMIN_NOTIFICATIONS_CHAT_ID', None)
    # Используем топик для ошибок, если настроен, иначе общий
    topic_id = getattr(settings, 'ADMIN_NOTIFICATIONS_ERRORS_TOPIC_ID', None) or getattr(
        settings, 'ADMIN_NOTIFICATIONS_TOPIC_ID', None
    )
    enabled = getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False)

    if not enabled or not chat_id:
        return 'skipped'

    error_type = type(error).__name__
    error_message = str(error)[:ERROR_MESSAGE_MAX_LENGTH]
    tb_str = tb_override or traceback.format_exc()
    if tb_str == 'NoneType: None\n' or tb_str == 'NoneType: None':
        tb_str = '(no traceback available)'

    # Добавляем в буфер
    _error_buffer.append((error_type, error_message, tb_str))
    if len(_error_buffer) > ERROR_BUFFER_MAX_SIZE:
        _error_buffer.pop(0)

    # Проверяем троттлинг
    now = datetime.now(tz=UTC)
    if _last_error_notification and (now - _last_error_notification) < _error_notification_cooldown:
        logger.debug('Ошибка добавлена в буфер, троттлинг активен', error_type=error_type)
        return 'throttled'

    _last_error_notification = now

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text='💬 Сообщить разработчику',
                    url=DEVELOPER_CONTACT_URL,
                ),
            ],
        ]
    )

    # Rich-вид (Bot API 10.1): трейсбеки инлайн в сворачиваемых блоках с
    # подсветкой — лимит rich-сообщения 32768 символов против 1024 у caption,
    # так что .txt-файл не нужен. При недоступности/переполнении — классический
    # путь с файлом ниже.
    try:
        rich_html = _build_rich_error_report(now, error_type, context)
        if rich_html and await try_send_rich_admin_message(
            bot, chat_id, rich_html, thread_id=topic_id, reply_markup=keyboard
        ):
            _error_buffer.clear()
            logger.info('Rich-уведомление об ошибке отправлено в чат', chat_id=chat_id)
            return 'sent'
    except Exception as rich_error:
        # warning + строка: error-уровень отсюда сам бы ушёл в этот конвейер
        logger.warning('Сбой rich-рендера отчёта об ошибке', error=str(rich_error))

    try:
        timestamp = format_local_datetime(now, DATETIME_FORMAT)
        separator = '=' * REPORT_SEPARATOR_WIDTH

        # Формируем лог-файл со всеми ошибками из буфера
        log_lines = [
            'ERROR REPORT',
            separator,
            f'Timestamp: {timestamp}',
            f'Errors in buffer: {len(_error_buffer)}',
            '',
        ]

        for i, (err_type, err_msg, err_tb) in enumerate(_error_buffer):
            log_lines.extend(
                [
                    separator,
                    f'ERROR #{i}: {err_type}',
                    separator,
                    f'Message: {err_msg}',
                    '',
                    'Traceback:',
                    err_tb,
                    '',
                ]
            )

        log_content = '\n'.join(log_lines)

        errors_count = len(_error_buffer)

        file_name = f'error_report_{now.strftime(DATETIME_FORMAT_FILENAME)}.txt'
        file = BufferedInputFile(
            file=log_content.encode('utf-8'),
            filename=file_name,
        )

        message_text = (
            f'<b>Remnawave Bedolaga Bot</b>\n\n'
            f'⚠️ Ошибка во время работы\n\n'
            f'<b>Тип:</b> <code>{html.escape(error_type)}</code>\n'
            f'<b>Ошибок в отчёте:</b> {errors_count}\n'
        )
        if context:
            message_text += f'<b>Контекст:</b> {context}\n'

        # Добавляем рекомендации если есть
        recommendations = _get_error_recommendations(error_message)
        if recommendations:
            message_text += f'\n{recommendations}\n'

        message_text += f'\n<i>{timestamp}</i>'

        message_kwargs: dict = {
            'chat_id': chat_id,
            'document': file,
            'caption': message_text,
            'parse_mode': ParseMode.HTML,
            'reply_markup': keyboard,
        }

        if topic_id:
            message_kwargs['message_thread_id'] = topic_id

        await bot.send_document(**message_kwargs)
        _error_buffer.clear()  # Clear only after successful send
        logger.info('Уведомление об ошибке отправлено в чат', chat_id=chat_id)
        return 'sent'

    except Exception as e:
        logger.error('Ошибка отправки уведомления об ошибке', e=e, _admin_notified=True)
        return 'failed'
