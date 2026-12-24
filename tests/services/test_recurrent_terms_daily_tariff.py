"""Lava-продукт на суточном тарифе оценивается как charge_days суточных цен.

PricingEngine считает суточный тариф только за один день, поэтому шаг продукта
(например, 30 дней) складывается из суточных цен, а не из period_prices.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.database.models import Tariff
from app.services import recurrent_purchase_selection as service


def _daily_tariff() -> Tariff:
    return Tariff(
        id=1,
        name='Daily',
        is_active=True,
        is_daily=True,
        daily_price_kopeks=1000,
        device_limit=1,
        device_price_kopeks=0,
        period_prices={'30': 30000},
        lava_product_id='example',
    )


@pytest.mark.asyncio
async def test_lava_terms_for_daily_tariff_use_daily_price_per_charge_day(monkeypatch):
    monkeypatch.setattr(
        service,
        'resolve_lava_purchase_product',
        AsyncMock(return_value={'price': '500', 'periodDays': 30, 'period': 'one_month'}),
        raising=False,
    )

    terms = await service.calculate_recurrent_purchase_terms(_daily_tariff(), 'lava', 1)

    assert terms['charge_days'] == 30
    assert terms['amount_kopeks'] == 50000


@pytest.mark.asyncio
async def test_lava_terms_for_daily_tariff_reject_product_cheaper_than_daily_days(monkeypatch):
    monkeypatch.setattr(
        service,
        'resolve_lava_purchase_product',
        AsyncMock(return_value={'price': '200', 'periodDays': 30, 'period': 'one_month'}),
        raising=False,
    )

    with pytest.raises(ValueError, match='дешевле'):
        await service.calculate_recurrent_purchase_terms(_daily_tariff(), 'lava', 1)
