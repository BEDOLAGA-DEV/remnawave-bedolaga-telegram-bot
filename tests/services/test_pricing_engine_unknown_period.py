"""PricingEngine не превращает неизвестный период тарифа в бесплатный.

Раньше ``period_prices.get(str(days), 0)`` давал базу 0 для любого периода,
которого у тарифа нет, а суточный тариф на 30+ дней стоил столько же. Любая
поверхность без своей проверки продавала такой период даром.
"""

from __future__ import annotations

import pytest

from app.database.models import Tariff
from app.services.pricing_engine import pricing_engine
from app.services.tariff_period_validation import TariffPeriodError


def _tariff(**overrides) -> Tariff:
    values = {
        'id': 1,
        'name': 'Premium',
        'is_active': True,
        'is_daily': False,
        'period_prices': {'30': 99000, '90': 269000},
        'device_limit': 1,
        'device_price_kopeks': None,
        'custom_days_enabled': False,
        'price_per_day_kopeks': 0,
        'min_days': 1,
        'max_days': 365,
        'daily_price_kopeks': 0,
    }
    values.update(overrides)
    return Tariff(**values)


async def test_pricing_rejects_period_missing_from_tariff():
    with pytest.raises(TariffPeriodError) as exc:
        await pricing_engine.calculate_tariff_purchase_price(_tariff(), 3650)

    assert exc.value.code == 'period_unavailable'


async def test_pricing_rejects_multi_day_period_of_daily_tariff():
    daily = _tariff(is_daily=True, period_prices={}, daily_price_kopeks=1500)

    with pytest.raises(TariffPeriodError) as exc:
        await pricing_engine.calculate_tariff_purchase_price(daily, 180)

    assert exc.value.code == 'daily_tariff_period'


async def test_pricing_keeps_configured_periods_daily_day_and_custom_days():
    assert (await pricing_engine.calculate_tariff_purchase_price(_tariff(), 30)).final_total == 99000

    daily = _tariff(is_daily=True, period_prices={}, daily_price_kopeks=1500)
    assert (await pricing_engine.calculate_tariff_purchase_price(daily, 1)).final_total == 1500

    custom = _tariff(custom_days_enabled=True, price_per_day_kopeks=1000, min_days=7, max_days=60)
    assert (await pricing_engine.calculate_tariff_purchase_price(custom, 45)).final_total == 45000
    with pytest.raises(TariffPeriodError):
        await pricing_engine.calculate_tariff_purchase_price(custom, 61)


async def test_pricing_keeps_explicitly_free_period():
    free = _tariff(period_prices={'30': 0})

    pricing = await pricing_engine.calculate_tariff_purchase_price(free, 30)

    assert pricing.final_total == 0
