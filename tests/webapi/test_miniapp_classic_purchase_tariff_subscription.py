"""Классическая покупка не переписывает тарифную подписку и в режиме classic.

Подписка, оставшаяся с режима тарифов, продлевается тарифным flow (так делает
бот). Классическая покупка поверх неё ставила безлимит, любые устройства и
продлевала срок по классическим ценам.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.config import settings
from app.database.models import ServerSquad, Subscription, User
from app.webapi.schemas.miniapp import MiniAppSubscriptionPurchaseRequest
from tests.fixtures.miniapp_seed import (
    SUBSCRIPTION_ID,
    USER_ID,
    miniapp_session,
    paid_tariff,
    subscriber,
    subscription,
    transaction_count,
)


@pytest.fixture(autouse=True)
def classic_mode(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False)


async def test_miniapp_classic_purchase_rejects_tariff_subscription(monkeypatch):
    from app.webapi.routes import miniapp

    rows = [
        subscriber(balance_kopeks=5_000_000),
        paid_tariff(),
        subscription(),
        ServerSquad(id=1, squad_uuid='squad-basic', display_name='Basic', is_available=True, price_kopeks=0),
    ]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        original_end = (await db.get(Subscription, SUBSCRIPTION_ID)).end_date
        request = MiniAppSubscriptionPurchaseRequest(
            initData='stub', periodDays=30, servers=['squad-basic'], trafficValue=0, devices=3
        )
        with pytest.raises(HTTPException) as exc:
            await miniapp.subscription_purchase_endpoint(request, db=db)

        assert exc.value.status_code == 400
        assert exc.value.detail['code'] == 'tariff_subscription'
        sub = await db.get(Subscription, SUBSCRIPTION_ID)
        assert sub.traffic_limit_gb == 100
        assert sub.device_limit == 1
        assert sub.end_date == original_end
        assert (await db.get(User, USER_ID)).balance_kopeks == 5_000_000
        assert await transaction_count(db) == 0
