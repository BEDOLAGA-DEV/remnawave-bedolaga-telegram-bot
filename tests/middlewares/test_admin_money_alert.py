"""Тревога о возврате приходит с суммой, пользователем и номером платежа, а не как «ошибка во время работы»."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import app.middlewares.global_error as ge
from app.config import settings
from app.logging_handler import TelegramNotifierProcessor


EVENT = {
    'event': 'Возврат платежа у провайдера: на балансе не хватило денег — разобрать вручную',
    'logger': 'app.payment_refund_alert',
    'level': 'error',
    'provider': 'yookassa',
    'order_id': 'order-<77>',
    'user_id': 42,
    'refund_kopeks': 50050,
    'debited_kopeks': 30000,
    'shortfall_kopeks': 20050,
    'platega_transaction_id': 'pl-9',
    'email': 'person@example.com',
    'phone': '+79990001122',
    'api_key': 'live-key',
    'payload': {'card': '4111'},
}


@pytest.fixture
def chat(monkeypatch):
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', True)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_CHAT_ID', '-100500')
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ERRORS_TOPIC_ID', 7)
    monkeypatch.setattr(ge, '_last_error_notification', ge.datetime.now(tz=ge.UTC))
    return MagicMock(send_message=AsyncMock())


@pytest.mark.asyncio
async def test_refund_alert_shows_money_user_and_payment(chat):
    """Идёт сразу, даже когда отчёты об ошибках придержаны троттлингом."""
    await TelegramNotifierProcessor._send(chat, dict(EVENT), None)

    kwargs = chat.send_message.await_args.kwargs
    text = kwargs['text']
    assert kwargs['message_thread_id'] == 7
    assert 'не хватило денег' in text
    assert 'Ошибка во время работы' not in text
    for part in ('yookassa', 'order-&lt;77&gt;', 'Пользователь: 42', '500.50 ₽', '300.00 ₽', '200.50 ₽', 'pl-9'):
        assert part in text


@pytest.mark.asyncio
async def test_refund_alert_hides_personal_data_and_secrets(chat):
    await TelegramNotifierProcessor._send(chat, dict(EVENT), None)

    text = chat.send_message.await_args.kwargs['text']
    for part in ('person@example.com', '7999', 'live-key', '4111'):
        assert part not in text


@pytest.mark.asyncio
async def test_tribute_alert_names_the_payer_and_the_failure(chat):
    event = {
        'event': 'Tribute: оплата зачислена, но обработка после зачисления упала',
        'logger': 'app.tribute_alert',
        'level': 'error',
        'user_telegram_id': 555,
        'trb_user_id': 'trb-1',
        'amount_minor': 1500,
        'error': ValueError('person@example.com'),
    }
    await TelegramNotifierProcessor._send(chat, event, None)

    text = chat.send_message.await_args.kwargs['text']
    for part in ('555', 'trb-1', '1500', 'ValueError'):
        assert part in text
    assert 'person@example.com' not in text


def test_two_refunds_of_different_payments_are_not_duplicates():
    compute = TelegramNotifierProcessor._compute_hash

    assert compute(dict(EVENT)) == compute(dict(EVENT))
    assert compute(dict(EVENT)) != compute({**EVENT, 'order_id': 'other'})


@pytest.mark.asyncio
async def test_ordinary_error_still_goes_through_the_error_report(chat, monkeypatch):
    report = AsyncMock(return_value='sent')
    monkeypatch.setattr(ge, 'send_error_to_admin_chat', report)

    await TelegramNotifierProcessor._send(chat, {**EVENT, 'logger': 'app.services.x'}, None)

    report.assert_awaited_once()
    chat.send_message.assert_not_awaited()
