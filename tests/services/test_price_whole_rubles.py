"""PRICE_WHOLE_RUBLES_ENABLED: цены без копеек.

PRICE_ROUNDING_ENABLED округляет только показ, поэтому «59 ₽» на экране могли
списываться как 59,50 ₽ и пользователю «не хватало 0.5 ₽» при балансе 59 ₽.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.services.pricing_engine import PricingEngine
from app.utils.pricing_utils import calculate_period_device_cost, calculate_prorated_price
from app.utils.whole_rubles import drop_kopeks


@pytest.fixture
def whole_rubles(monkeypatch):
    monkeypatch.setattr(settings, 'PRICE_WHOLE_RUBLES_ENABLED', True)


@pytest.fixture
def exact_kopeks(monkeypatch):
    monkeypatch.setattr(settings, 'PRICE_WHOLE_RUBLES_ENABLED', False)


def test_disabled_keeps_kopeks(exact_kopeks):
    assert drop_kopeks(5950) == 5950
    assert PricingEngine.apply_discount(9900, 50) == 4950
    assert calculate_period_device_cost(5000, 1, 7) == 1166


@pytest.mark.parametrize(
    ('price', 'expected'),
    [(0, 0), (50, 50), (99, 99), (100, 100), (199, 100), (4950, 4900), (5900, 5900)],
)
def test_drop_kopeks_never_turns_price_into_zero(whole_rubles, price, expected):
    assert drop_kopeks(price) == expected


def test_discounted_price_is_whole(whole_rubles):
    assert PricingEngine.apply_discount(9900, 50) == 4900
    # Без скидки заданную админом цену не трогаем.
    assert PricingEngine.apply_discount(9950, 0) == 9950
    # Полная скидка по-прежнему даёт ноль.
    assert PricingEngine.apply_discount(9900, 100) == 0


def test_stacked_discounts_add_up(whole_rubles):
    final, group_discount, offer_discount = PricingEngine.apply_stacked_discounts(9900, 50, 15)

    assert final == 4100
    assert final + group_discount + offer_discount == 9900


def test_prorated_price_is_whole(whole_rubles):
    price, days = calculate_prorated_price(5000, datetime.now(UTC) + timedelta(days=7) - timedelta(hours=1))

    assert days == 7
    assert price == 1100


def test_period_device_cost_is_whole(whole_rubles):
    assert calculate_period_device_cost(5000, 1, 7) == 1100
