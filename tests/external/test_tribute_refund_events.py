"""Отмены и возвраты Tribute не списывают баланс.

По документации вебхуков (wiki.tribute.tg/ru/api-dokumentaciya/vebkhuki) у донатов
нет события возврата: ``cancelled_donation`` — «Уведомление об отмене регулярного
доната» (будущих списаний не будет, деньги не возвращаются), ``cancelled_subscription``
— отмена подписки пользователем. Возврат есть только у цифровых товаров
(``digital_product_refunded``), а их бот не зачисляет на баланс — значит, и
списывать по нему нечего. Ветка возврата в tribute_service этими событиями не
вызывается; тест фиксирует это, чтобы её не «подключили» к чужим деньгам.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from app.external.tribute import TributeService as TributeAPI
from app.services.tribute_service import TributeService


EVENTS = {
    'cancelled_donation': {
        'donation_request_id': 156031,
        'donation_name': 'Пополнение баланса',
        'period': 'monthly',
        'amount': 15000,
        'currency': 'rub',
        'anonymously': False,
        'user_id': 1,
        'trb_user_id': 'trb_abc',
        'telegram_user_id': 111,
    },
    'cancelled_subscription': {
        'subscription_id': 7,
        'period_id': 1,
        'period': 'monthly',
        'price': 15000,
        'amount': 15000,
        'currency': 'rub',
        'user_id': 1,
        'trb_user_id': 'trb_abc',
        'telegram_user_id': 111,
        'cancel_reason': 'user',
    },
    'digital_product_refunded': {
        'product_id': 42,
        'product_name': 'Ключ',
        'amount': 15000,
        'currency': 'rub',
        'user_id': 1,
        'trb_user_id': 'trb_abc',
        'telegram_user_id': 111,
        'purchase_id': 9001,
        'transaction_id': 9002,
        'refund_reason': 'telegram_refund',
    },
}


def _webhook(name: str) -> dict:
    return {
        'name': name,
        'created_at': '2026-12-24T10:00:00Z',
        'sent_at': '2026-12-24T10:00:01Z',
        'payload': dict(EVENTS[name]),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('name', sorted(EVENTS))
async def test_cancel_and_refund_events_are_neither_payments_nor_refunds(name: str) -> None:
    parsed = await TributeAPI().process_webhook(_webhook(name))

    assert parsed is not None
    assert parsed['status'] != 'paid'
    assert parsed['event_type'] != 'refund'


@pytest.mark.asyncio
@pytest.mark.parametrize('name', sorted(EVENTS))
async def test_cancel_and_refund_events_do_not_touch_the_balance(name: str, monkeypatch) -> None:
    service = TributeService(bot=None)  # type: ignore[arg-type]
    handlers = {
        handler: AsyncMock() for handler in ('_handle_successful_payment', '_handle_failed_payment', '_handle_refund')
    }
    for handler, mock in handlers.items():
        monkeypatch.setattr(service, handler, mock)

    await service.process_webhook(json.dumps(_webhook(name)))

    for mock in handlers.values():
        mock.assert_not_awaited()
