"""Введённые в формы данные и токены из ссылок не попадают в журнал."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from aiogram.types import CallbackQuery, Chat, Message, User
from structlog.testing import capture_logs

from app.logging_safety import redact_callback_data, redact_link_tokens, webhook_fields
from app.middlewares.logging import LoggingMiddleware


USER = User(id=5, is_bot=False, first_name='Test')


def _message(text: str | None = None, **kwargs) -> Message:
    return Message(
        message_id=1, date=datetime.now(UTC), chat=Chat(id=5, type='private'), from_user=USER, text=text, **kwargs
    )


async def _log(event, **data) -> dict:
    with capture_logs() as records:
        await LoggingMiddleware()(AsyncMock(return_value=None), event, data)
    return next(record for record in records if 'Входящ' in record['event'])


def _state(**data) -> AsyncMock:
    state = AsyncMock()
    state.get_data.return_value = data
    return state


@pytest.mark.asyncio
async def test_text_typed_into_a_form_is_not_logged():
    record = await _log(_message('+79990001122 Иванов Иван'), raw_state='RaffleForm:phone', state=_state())

    assert '7999' not in json.dumps(record, ensure_ascii=False) and 'Иванов' not in str(record)
    assert record['text_length'] == 24
    assert record['content_type'] == 'text'


@pytest.mark.asyncio
async def test_command_inside_a_form_is_logged_without_arguments():
    record = await _log(_message('/start secret-value'), raw_state='RaffleForm:phone', state=_state())

    assert record['command'] == '/start'
    assert 'secret-value' not in str(record)


@pytest.mark.asyncio
async def test_password_that_looks_like_a_path_is_not_a_command():
    record = await _log(_message('/pa$$w0rd/!'), raw_state='BotConfigStates:waiting_for_value', state=_state())

    assert 'command' not in record
    assert 'w0rd' not in str(record)


@pytest.mark.asyncio
async def test_repeated_setting_value_without_a_state_is_not_logged():
    """После сохранения настройки бот принимает новое значение и без состояния FSM."""
    record = await _log(_message('live_api_key_123'), raw_state=None, state=_state(setting_key='YOOKASSA_SECRET_KEY'))

    assert 'live_api_key' not in str(record)


@pytest.mark.asyncio
async def test_unknown_state_is_treated_as_an_open_form():
    assert 'text' not in await _log(_message('что-то личное'))


@pytest.mark.asyncio
async def test_plain_text_outside_forms_is_still_logged():
    record = await _log(_message('привет'), raw_state=None, state=_state())

    assert record['text'] == 'привет'


@pytest.mark.asyncio
@pytest.mark.parametrize('prefix', ['GIFT_', 'giftclaim_', 'coupon_', 'webauth_'])
async def test_start_token_is_masked(prefix):
    record = await _log(_message(f'/start {prefix}0123456789abcdef'), raw_state=None, state=_state())

    assert record['text'] == f'/start {prefix}[REDACTED]'


@pytest.mark.asyncio
async def test_web_login_button_token_is_masked():
    event = CallbackQuery(id='1', from_user=USER, chat_instance='x', data='webauth_confirm:0123456789abcdef')
    record = await _log(event)

    assert record['event_data'] == 'webauth_confirm:[REDACTED]'


@pytest.mark.parametrize(
    'value', [None, '', 'ads_1', 'refABC123', 'trial', 'webauth_deny', 'gift_menu', 'menu_balance', 'tariff_select:12']
)
def test_ordinary_payloads_stay_readable(value):
    assert redact_link_tokens(value) == value


@pytest.mark.parametrize(
    'value',
    [
        'admin_coupon_delete_confirm_123456',
        'coupon_batch_tariff_12',
        'gift_period:12:30',
        'gift_activate:991:t10',
        'admin_tariff_toggle_gift:7',
    ],
)
def test_ids_in_button_names_stay_readable(value):
    assert redact_callback_data(value) == value


def test_webhook_fields_keep_ids_and_drop_personal_data():
    body = {
        'invoice_id': 'inv-1',
        'transaction_id': 77,
        'status': 'Completed',
        'amount': 100.5,
        'email': 'person@example.com',
        'card_last_four': '4242',
        'payload': {'name': 'new_donation', 'username': 'vasya'},
    }
    fields = webhook_fields(body)

    assert (fields['webhook_invoice_id'], fields['webhook_transaction_id'], fields['webhook_amount']) == (
        'inv-1',
        77,
        100.5,
    )
    assert 'email' in fields['field_names']
    for personal in ('person@example.com', '4242', 'vasya'):
        assert personal not in str(fields)
