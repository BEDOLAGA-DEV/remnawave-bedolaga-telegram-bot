"""Mini App продлевает подписку только на периоды её тарифа.

У суточного тарифа периодов нет: раньше подставлялись глобальные 30/60/90/180,
PricingEngine оценивал их в 0, и суточный тариф продлевался на полгода даром.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.config import settings
from app.database.models import Subscription, User
from app.webapi.schemas.miniapp import MiniAppSubscriptionRenewalOptionsRequest, MiniAppSubscriptionRenewalRequest
from tests.fixtures.miniapp_seed import (
    DAILY_TARIFF_ID,
    SUBSCRIPTION_ID,
    USER_ID,
    daily_tariff,
    miniapp_session,
    paid_tariff,
    subscriber,
    subscription,
    transaction_count,
)


@pytest.fixture(autouse=True)
def tariffs_mode(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)


async def _renew(db, period_days: int):
    from app.webapi.routes import miniapp

    return await miniapp.submit_subscription_renewal_endpoint(
        MiniAppSubscriptionRenewalRequest(initData='stub', subscriptionId=SUBSCRIPTION_ID, periodDays=period_days),
        db=db,
    )


@pytest.mark.parametrize('period_days', [30, 180])
async def test_miniapp_daily_tariff_is_not_renewed_by_period(monkeypatch, period_days):
    rows = [subscriber(), daily_tariff(), subscription(tariff_id=DAILY_TARIFF_ID)]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        before = (await db.get(Subscription, SUBSCRIPTION_ID)).end_date

        with pytest.raises(HTTPException) as exc:
            await _renew(db, period_days)

        assert exc.value.status_code == 400
        assert exc.value.detail['code'] == 'daily_tariff_period'
        assert (await db.get(Subscription, SUBSCRIPTION_ID)).end_date == before
        assert (await db.get(User, USER_ID)).balance_kopeks == 0
        assert await transaction_count(db) == 0


async def test_miniapp_daily_tariff_renewal_options_are_empty(monkeypatch):
    from app.webapi.routes import miniapp

    rows = [subscriber(), daily_tariff(), subscription(tariff_id=DAILY_TARIFF_ID)]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        response = await miniapp.get_subscription_renewal_options_endpoint(
            MiniAppSubscriptionRenewalOptionsRequest(initData='stub', subscriptionId=SUBSCRIPTION_ID), db=db
        )

    assert response.periods == []


async def test_miniapp_renewal_period_must_belong_to_tariff(monkeypatch):
    rows = [subscriber(), paid_tariff(), subscription()]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await _renew(db, 180)

        assert exc.value.status_code == 400
        assert exc.value.detail['code'] == 'period_unavailable'


async def test_miniapp_unpriced_trial_tariff_is_not_renewed(monkeypatch):
    """Активный триальный тариф без цен не превращается в платную подписку даром."""
    rows = [
        subscriber(),
        paid_tariff(period_prices={}),
        subscription(is_trial=True, status='trial'),
    ]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await _renew(db, 30)

        assert exc.value.status_code == 400
        assert (await db.get(Subscription, SUBSCRIPTION_ID)).is_trial is True


async def test_miniapp_renewal_options_list_tariff_periods(monkeypatch):
    from app.webapi.routes import miniapp

    rows = [subscriber(), paid_tariff(), subscription()]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        response = await miniapp.get_subscription_renewal_options_endpoint(
            MiniAppSubscriptionRenewalOptionsRequest(initData='stub', subscriptionId=SUBSCRIPTION_ID), db=db
        )

    assert [(period.days, period.price_kopeks) for period in response.periods] == [(30, 99000), (90, 269000)]
