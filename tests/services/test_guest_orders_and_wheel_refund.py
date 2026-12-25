"""Гости лендинга различимы для шлюза, Stars без спина возвращаются."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest

from app.config import settings
from app.handlers import stars_payments
from app.localization.texts import get_texts
from app.services.cloudpayments_service import CloudPaymentsService
from app.services.payment.etoplatezhi import EtoplatezhiPaymentMixin


async def _etoplatezhi_order(monkeypatch, user_id):
    for name, value in {
        'ETOPLATEZHI_PROJECT_ID': 1,
        'ETOPLATEZHI_SECRET_KEY': 'test',
        'ETOPLATEZHI_MIN_AMOUNT_KOPEKS': 100,
        'ETOPLATEZHI_MAX_AMOUNT_KOPEKS': 10**7,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(type(settings), 'is_etoplatezhi_enabled', lambda self: True)
    monkeypatch.setattr(
        'app.database.crud.etoplatezhi.create_etoplatezhi_payment', AsyncMock(return_value=SimpleNamespace(id=1))
    )
    result = await EtoplatezhiPaymentMixin().create_etoplatezhi_payment(None, user_id=user_id, amount_kopeks=10000)
    return result['order_id'], parse_qs(urlparse(result['payment_url']).query)['customer_id'][0]


async def test_etoplatezhi_guests_are_different_customers(monkeypatch):
    first, second = [await _etoplatezhi_order(monkeypatch, None) for _ in range(2)]
    assert first[1] != second[1]
    assert first[1].startswith('guest-') and first[0].startswith('etpguest_')
    # Аккаунт сохраняет прежний идентификатор.
    order_id, customer_id = await _etoplatezhi_order(monkeypatch, 42)
    assert customer_id == '42' and order_id.startswith('etp42_')


@pytest.mark.parametrize('user_id', [None, 42])
def test_cloudpayments_invoices_of_one_second_differ(user_id):
    service = CloudPaymentsService.__new__(CloudPaymentsService)
    numbers = {service.generate_invoice_id(user_id) for _ in range(20)}
    assert len(numbers) == 20
    assert all(number.startswith('cp_guest_' if user_id is None else 'cp_42_') for number in numbers)


@pytest.mark.parametrize(('enabled', 'key'), [(False, 'UNAVAILABLE_REFUND'), (True, 'NO_PRIZES')])
async def test_stars_paid_for_an_impossible_spin_return_to_the_balance(monkeypatch, enabled, key):
    wheel = 'app.database.crud.wheel.'
    config = SimpleNamespace(id=1, is_enabled=enabled, daily_spin_limit=0)
    monkeypatch.setattr(wheel + 'get_wheel_spin_by_charge_id', AsyncMock(return_value=None))
    monkeypatch.setattr(wheel + 'get_or_create_wheel_config', AsyncMock(return_value=config))
    monkeypatch.setattr(wheel + 'get_wheel_prizes', AsyncMock(return_value=[]))
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=SimpleNamespace(is_active=True)),
    )
    credit = AsyncMock(return_value=True)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', credit)
    monkeypatch.setattr(stars_payments.TelegramStarsService, 'calculate_rubles_from_stars', lambda stars: stars * 2)
    message, texts = SimpleNamespace(answer=AsyncMock()), get_texts('ru')

    handled = await stars_payments._handle_wheel_spin_payment(
        message, AsyncMock(), SimpleNamespace(id=1, telegram_id=1), 10, 'wheel', texts, charge_id='c'
    )

    assert handled is False
    credit.assert_awaited_once()
    assert credit.await_args.args[2] == 2000
    message.answer.assert_awaited_once_with(texts.t(f'STARS_WHEEL_{key}').format(stars=10, amount='20'))
