"""Safe serialization at log output boundaries; never mutate live exceptions."""

from __future__ import annotations

import re
import traceback
from collections.abc import Mapping
from typing import Any

import aiohttp
import httpx


# expected/sign/signature: подписи вебхуков (верная подпись тела позволяет его переиграть);
# payload: тела вебхуков и запросов целиком — в них подписи, токены и персональные данные.
_SENSITIVE_KEY = re.compile(
    r'^(?:authorization|proxy.authorization|x.secret|x.merchantid|expected|sign|payload'
    r'|.*(?:api.?key|token|password|secret|signature|hmac))$',
    re.IGNORECASE,
)
# Defense for already interpolated header dictionaries / exception repr strings.
_HEADER_VALUE = re.compile(
    r"""(?i)(['"]?(?:authorization|proxy-authorization|x-secret|x-merchantid|api[_-]?key)['"]?\s*[:=]\s*)(['"])(.*?)\2"""
)


# Токены в ссылках и кнопках: по ним забирают подарок, купон или входят в кабинет.
_LINK_TOKEN = re.compile(r'(?i)(?<![a-z0-9])(giftclaim|gift|coupon|webauth|guest_purchase)([_-])[a-z0-9_-]{12,}')
_EVENT_NAME = re.compile(r'[a-z]{1,32}(?:_[a-z]{1,32}){1,5}')
_WEBHOOK_LOG_FIELDS = (
    'id',
    'name',
    'event',
    'type',
    'status',
    'operation_type',
    'transaction_id',
    'payment_transaction_id',
    'payment_id',
    'invoice_id',
    'donation_request_id',
    'amount',
    'currency',
)
_CONFIRM_TOKEN = re.compile(r'(?i)(webauth_confirm:)\S+')
_BOT_COMMAND = re.compile(r'/[A-Za-z0-9_]{1,32}(?:@\w+)?(?=\s|$)')


def redact_callback_data(value: str | None) -> str | None:
    """Callback data: токен носит только кнопка входа в кабинет, в остальных — номера тарифов и партий."""
    return _CONFIRM_TOKEN.sub(r'\1[REDACTED]', value) if value else value


def webhook_fields(data: Any) -> dict[str, Any]:
    """Что записать о вебхуке: номера, статус, сумма и имена полей — без email, карты и имён."""
    if not isinstance(data, Mapping):
        return {'body_type': type(data).__name__}
    fields: dict[str, Any] = {'field_names': sorted(map(str, data))}
    for source in (data, data.get('payload'), data.get('object')):
        if not isinstance(source, Mapping):
            continue
        for key in _WEBHOOK_LOG_FIELDS:
            value = source.get(key)
            # name у Tribute — имя события; у других провайдеров там может быть имя плательщика.
            if key == 'name' and not _EVENT_NAME.fullmatch(str(value)):
                continue
            if value is not None and isinstance(value, (str, int, float)):
                fields.setdefault(f'webhook_{key}', value)
    return fields


def redact_link_tokens(value: str | None) -> str | None:
    """Аргумент /start без токенов; префикс остаётся, чтобы лог был понятен."""
    if not value:
        return value
    return _LINK_TOKEN.sub(r'\1\2[REDACTED]', value)


def incoming_message_fields(message: Any, *, form_open: bool) -> dict[str, Any]:
    """Что из входящего сообщения можно записать в лог.

    Пока открыта форма (анкета, email, ключ провайдера в админке), текст — это данные
    пользователя: пишем только тип и длину. Команду внутри формы видно без аргументов.
    """
    text = message.text or message.caption or ''
    content_type = getattr(message.content_type, 'value', message.content_type)
    if not text:
        return {'content_type': content_type}
    if form_open:
        fields = {'content_type': content_type, 'text_length': len(text)}
        command = _BOT_COMMAND.match(text)
        if command and message.text:
            fields['command'] = command[0]
        return fields
    return {'text': redact_link_tokens(text)}


def redact_text(text: str) -> str:
    return _HEADER_VALUE.sub(lambda match: f'{match[1]}{match[2]}[REDACTED]{match[2]}', text)


def safe_exception_summary(error: BaseException) -> str:
    if isinstance(error, (aiohttp.ClientError, httpx.HTTPError)):
        status = getattr(error, 'status', None)
        suffix = f' (status={status})' if isinstance(status, int) else ''
        return f'{type(error).__name__}{suffix}'
    return redact_text(str(error))


def safe_value(value: Any, *, depth: int = 0) -> Any:
    """Copy containers so nested exceptions cannot fall back to credential-bearing repr."""
    if depth >= 12:
        return '[nested value omitted]'
    if isinstance(value, BaseException):
        return safe_exception_summary(value)
    if isinstance(value, aiohttp.RequestInfo):
        return '[HTTP request details omitted]'
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {
            str(key): '[REDACTED]' if _SENSITIVE_KEY.fullmatch(str(key)) else safe_value(item, depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list, set, frozenset)):
        return [safe_value(item, depth=depth + 1) for item in value]
    return value


def safe_event(event: dict[str, Any]) -> dict[str, Any]:
    # exc_info remains raw for internal exception classification, never for rendering.
    return {
        key: value if key in {'exc_info', '_record', '_from_structlog'} else safe_value({key: value})[key]
        for key, value in event.items()
    }


def safe_traceback(exc_info: tuple) -> str:
    """Keep frames, causes and exception groups, without HTTP request metadata."""
    rendered = traceback.TracebackException(*exc_info, capture_locals=False)
    seen: set[int] = set()

    def clean(node: traceback.TracebackException, error: BaseException) -> None:
        if id(node) in seen:
            return
        seen.add(id(node))
        # TracebackException has no public setter for the captured exception text.
        # Change only this detached rendering object, not the original exception.
        node._str = safe_exception_summary(error)
        if node.__notes__:
            node.__notes__ = [redact_text(note) for note in node.__notes__]
        for attr in ('__cause__', '__context__'):
            child, original = getattr(node, attr), getattr(error, attr)
            if child is not None and original is not None:
                clean(child, original)
        if isinstance(error, BaseExceptionGroup):
            for child, original in zip(node.exceptions or (), error.exceptions, strict=True):
                clean(child, original)

    if exc_info[1] is not None:
        clean(rendered, exc_info[1])
    return redact_text(''.join(rendered.format()))


def sanitize_log_event(logger: Any, method_name: str, event: dict[str, Any]) -> dict[str, Any]:
    return safe_event(event)


def render_safe_exception(logger: Any, method_name: str, event: dict[str, Any]) -> dict[str, Any]:
    exc_info = event.pop('exc_info', None)
    if isinstance(exc_info, BaseException):
        exc_info = (type(exc_info), exc_info, exc_info.__traceback__)
    if isinstance(exc_info, tuple) and exc_info[0] is not None:
        event['exception'] = safe_traceback(exc_info)
    return safe_event(event)
