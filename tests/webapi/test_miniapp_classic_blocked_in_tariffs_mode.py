"""Классическая покупка Mini App закрыта в режиме тарифов, как в кабинете.

Иначе пользователь дешёвого тарифа покупал «классику» с любыми серверами и
безлимитом поверх своей тарифной подписки по ценам из .env.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.config import settings
from app.database.models import Subscription, User
from app.webapi.schemas.miniapp import (
    MiniAppSubscriptionPurchaseOptionsRequest,
    MiniAppSubscriptionPurchasePreviewRequest,
    MiniAppSubscriptionPurchaseRequest,
)
from tests.fixtures.miniapp_seed import (
    SUBSCRIPTION_ID,
    USER_ID,
    miniapp_session,
    paid_tariff,
    subscriber,
    subscription,
    transaction_count,
)


SELECTION = {'periodDays': 30, 'servers': ['squad-premium'], 'trafficValue': 0, 'devices': 3}


@pytest.fixture(autouse=True)
def tariffs_mode(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)


@pytest.mark.parametrize(
    ('endpoint', 'request_model', 'body'),
    [
        ('get_subscription_purchase_options_endpoint', MiniAppSubscriptionPurchaseOptionsRequest, {}),
        ('subscription_purchase_preview_endpoint', MiniAppSubscriptionPurchasePreviewRequest, SELECTION),
        ('subscription_purchase_endpoint', MiniAppSubscriptionPurchaseRequest, SELECTION),
    ],
)
async def test_miniapp_classic_purchase_is_closed_in_tariffs_mode(monkeypatch, endpoint, request_model, body):
    from app.webapi.routes import miniapp

    rows = [subscriber(balance_kopeks=500_000), paid_tariff(), subscription()]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await getattr(miniapp, endpoint)(request_model(initData='stub', **body), db=db)

        assert exc.value.status_code == 400
        assert exc.value.detail['code'] == 'tariffs_mode_enabled'
        sub = await db.get(Subscription, SUBSCRIPTION_ID)
        assert sub.connected_squads == ['squad-basic']
        assert sub.device_limit == 1
        assert (await db.get(User, USER_ID)).balance_kopeks == 500_000
        assert await transaction_count(db) == 0
