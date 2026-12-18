"""Mini App продаёт тариф только на предложенный период.

Без проверки ``periodDays: 3650`` у тарифа с периодами 30/90 давал цену 0,
и тариф выдавался на десять лет бесплатно.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.config import settings
from app.database.models import Subscription, User
from app.webapi.schemas.miniapp import MiniAppTariffPurchaseRequest
from tests.fixtures.miniapp_seed import (
    PAID_TARIFF_ID,
    USER_ID,
    miniapp_session,
    paid_tariff,
    subscriber,
    transaction_count,
)


@pytest.fixture(autouse=True)
def tariffs_mode(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)


async def _purchase(db, period_days: int):
    from app.webapi.routes import miniapp

    return await miniapp.purchase_tariff_endpoint(
        MiniAppTariffPurchaseRequest(initData='stub', tariffId=PAID_TARIFF_ID, periodDays=period_days),
        db=db,
    )


@pytest.mark.parametrize('period_days', [3650, 31, 0, -30])
async def test_miniapp_tariff_period_must_be_offered(monkeypatch, period_days):
    async with miniapp_session(monkeypatch, [subscriber(), paid_tariff()]) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await _purchase(db, period_days)

        assert exc.value.status_code == 400
        assert exc.value.detail['code'] == 'period_unavailable'
        assert (await db.get(User, USER_ID)).balance_kopeks == 0
        assert await db.get(Subscription, 10) is None
        assert await transaction_count(db) == 0


async def test_miniapp_tariff_offered_period_is_priced(monkeypatch):
    """Предложенный период доходит до цены: без денег — 402, а не бесплатная выдача."""
    async with miniapp_session(monkeypatch, [subscriber(), paid_tariff()]) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await _purchase(db, 90)

        assert exc.value.status_code == 402
        assert exc.value.detail['missing_amount'] == 269000


async def test_miniapp_tariff_custom_days_within_range_are_offered(monkeypatch):
    tariff = paid_tariff(custom_days_enabled=True, price_per_day_kopeks=1000, min_days=7, max_days=60)
    async with miniapp_session(monkeypatch, [subscriber(), tariff]) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await _purchase(db, 45)

        assert exc.value.status_code == 402
        assert exc.value.detail['missing_amount'] == 45000
