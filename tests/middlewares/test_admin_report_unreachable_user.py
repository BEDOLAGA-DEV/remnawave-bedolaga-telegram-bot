"""Фильтрация ожидаемых отказов доставки в админский чат."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

import app.middlewares.global_error as ge
from app.logging_handler import TelegramNotifierProcessor


@pytest.mark.parametrize(
    ('error', 'suppressed'),
    [
        (TelegramForbiddenError(method=MagicMock(), message='Forbidden: bot was blocked by the user'), True),
        (TelegramForbiddenError(method=MagicMock(), message='Forbidden: user is deactivated'), True),
        (TelegramBadRequest(method=MagicMock(), message='Bad Request: user is deactivated'), True),
        (TelegramForbiddenError(method=MagicMock(), message='Forbidden: bot was kicked from the channel'), False),
        (ValueError('user is deactivated'), False),
    ],
)
def test_unreachable_accounts_are_recorded_but_not_sent(monkeypatch, error, suppressed):
    statuses = []
    sent = []
    monkeypatch.setattr('app.logging_handler._record_error_event', lambda *_: 'uid')
    monkeypatch.setattr('app.logging_handler._mark_error_event', lambda _uid, status: statuses.append(status))
    monkeypatch.setattr(TelegramNotifierProcessor, '_schedule_send', lambda *args: sent.append(args))
    processor = TelegramNotifierProcessor()
    processor.set_bot(MagicMock())
    event = {'event': 'Ошибка отправки', 'logger': 'app.services.referral_service', 'level': 'error', 'error': error}

    processor(None, 'error', event)

    assert bool(sent) is not suppressed
    assert statuses == (['suppressed'] if suppressed else [])


@pytest.mark.asyncio
async def test_real_errors_still_carry_the_traceback(monkeypatch):
    sent = AsyncMock(return_value='sent')
    monkeypatch.setattr(ge, 'send_error_to_admin_chat', sent)
    try:
        raise ValueError('boom')
    except ValueError as error:
        exc_info = (type(error), error, error.__traceback__)
    event = {'event': 'сломалось', 'logger': 'app.x', 'level': 'error', 'exc_info': exc_info}

    await TelegramNotifierProcessor._send(MagicMock(), event, None)

    assert 'Traceback (most recent call last)' in sent.await_args.kwargs['tb_override']
