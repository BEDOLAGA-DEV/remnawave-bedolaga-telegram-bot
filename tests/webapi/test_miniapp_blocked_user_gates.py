"""Каждый маршрут Mini App проходит те же ворота, что и кабинет.

Промокоды, офферы и удаление устройств разбирали initData сами и пускали даже
заблокированного; общие ворота не знали ни чёрного списка, ни техработ, ни
обязательных каналов. Запрет покупок действовал не на всех платных маршрутах.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.config import settings
from app.database.models import Subscription, User
from app.webapi.schemas.miniapp import (
    MiniAppDeviceRemovalRequest,
    MiniAppPromoCodeActivationRequest,
    MiniAppPromoOfferClaimRequest,
    MiniAppSubscriptionDevicesUpdateRequest,
    MiniAppTariffSwitchRequest,
    MiniAppTrafficTopupRequest,
)
from tests.fixtures.miniapp_seed import (
    SUBSCRIPTION_ID,
    TABLES,
    TELEGRAM_ID,
    USER_ID,
    load_user,
    miniapp_session,
    paid_tariff,
    subscriber,
    subscription,
    transaction_count,
)
from tests.fixtures.sqlite_memory import memory_session


@pytest.fixture(autouse=True)
def tariffs_mode(monkeypatch):
    from app.services.blacklist_service import blacklist_service
    from app.services.maintenance_service import maintenance_service
    from app.webapi.routes import miniapp

    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'CHANNEL_IS_REQUIRED_SUB', False)
    monkeypatch.setattr(settings, 'ADMIN_IDS', '')
    monkeypatch.setattr(miniapp, 'parse_webapp_init_data', lambda init_data, token: {'user': {'id': TELEGRAM_ID}})
    monkeypatch.setattr(blacklist_service, 'is_user_blacklisted', AsyncMock(return_value=(False, None)))
    monkeypatch.setattr(maintenance_service, 'is_maintenance_active', lambda: False)


async def _activate_promo(db):
    from app.webapi.routes import miniapp

    return await miniapp.activate_promo_code(
        MiniAppPromoCodeActivationRequest(initData='signed', code='BONUS'), http_request=MagicMock(), db=db
    )


async def _claim_offer(db):
    from app.webapi.routes import miniapp

    return await miniapp.claim_promo_offer(1, MiniAppPromoOfferClaimRequest(initData='signed'), db=db)


async def _remove_device(db):
    from app.webapi.routes import miniapp

    return await miniapp.remove_connected_device(MiniAppDeviceRemovalRequest(initData='signed', hwid='hw-1'), db=db)


@pytest.mark.parametrize(
    'call', [_activate_promo, _claim_offer, _remove_device], ids=['promo_code', 'promo_offer', 'device_removal']
)
async def test_miniapp_blocked_user_cannot_use_self_parsed_routes(monkeypatch, call):
    from app.webapi.routes import miniapp

    activate = AsyncMock(return_value={'success': True})
    monkeypatch.setattr(miniapp.PromoCodeService, 'activate_promocode', activate)
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(subscriber(status='blocked', balance_kopeks=0))
        await db.commit()

        with pytest.raises(HTTPException) as exc:
            await call(db)

        assert exc.value.status_code == 403
        assert (await db.get(User, USER_ID)).balance_kopeks == 0
    activate.assert_not_awaited()


async def test_miniapp_blacklisted_user_is_refused(monkeypatch):
    from app.services.blacklist_service import blacklist_service

    monkeypatch.setattr(blacklist_service, 'is_user_blacklisted', AsyncMock(return_value=(True, 'abuse')))
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(subscriber())
        await db.commit()

        with pytest.raises(HTTPException) as exc:
            await _activate_promo(db)

    assert exc.value.status_code == 403
    assert exc.value.detail['code'] == 'blacklisted'


async def test_miniapp_maintenance_admits_only_admins(monkeypatch):
    from app.services.maintenance_service import maintenance_service
    from app.webapi.routes import miniapp

    monkeypatch.setattr(maintenance_service, 'is_maintenance_active', lambda: True)
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(subscriber())
        await db.commit()

        with pytest.raises(HTTPException) as exc:
            await miniapp._authorize_miniapp_user('signed', db)
        assert exc.value.status_code == 503

        monkeypatch.setattr(settings, 'ADMIN_IDS', str(TELEGRAM_ID))
        user = await miniapp._authorize_miniapp_user('signed', db)
        assert user.id == USER_ID


async def test_miniapp_maintenance_status_stays_reachable(monkeypatch):
    from app.services.maintenance_service import maintenance_service
    from app.webapi.routes import miniapp
    from app.webapi.schemas.miniapp import MiniAppSubscriptionRequest

    monkeypatch.setattr(maintenance_service, 'is_maintenance_active', lambda: True)
    monkeypatch.setattr(maintenance_service, 'get_status_info', lambda: {'is_active': True, 'reason': 'works'})
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(subscriber())
        await db.commit()

        response = await miniapp.get_maintenance_status(MiniAppSubscriptionRequest(initData='signed'), db=db)

    assert response.is_active is True


async def test_miniapp_required_channel_is_enforced(monkeypatch):
    from app.services.channel_subscription_service import channel_subscription_service
    from app.webapi.routes import miniapp

    monkeypatch.setattr(settings, 'CHANNEL_IS_REQUIRED_SUB', True)
    monkeypatch.setattr(
        channel_subscription_service,
        'get_channels_with_status',
        AsyncMock(return_value=[{'channel_id': '-100', 'is_subscribed': False}]),
    )
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(subscriber())
        await db.commit()

        with pytest.raises(HTTPException) as exc:
            await miniapp._authorize_miniapp_user('signed', db)

    assert exc.value.status_code == 403
    assert exc.value.detail['code'] == 'channel_subscription_required'


@pytest.mark.parametrize(
    ('endpoint', 'payload'),
    [
        (
            'update_subscription_devices_endpoint',
            MiniAppSubscriptionDevicesUpdateRequest(initData='stub', subscription_id=SUBSCRIPTION_ID, devices=3),
        ),
        (
            'purchase_traffic_topup_endpoint',
            MiniAppTrafficTopupRequest(initData='stub', gb=10, subscriptionId=SUBSCRIPTION_ID),
        ),
        ('switch_tariff_endpoint', MiniAppTariffSwitchRequest(init_data='stub', tariff_id=1)),
    ],
)
async def test_miniapp_purchase_restriction_applies_to_paid_changes(monkeypatch, endpoint, payload):
    from app.webapi.routes import miniapp

    rows = [subscriber(balance_kopeks=500_000, restriction_subscription=True), paid_tariff(), subscription()]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await getattr(miniapp, endpoint)(payload, db=db)

        assert exc.value.status_code == 403
        assert exc.value.detail['code'] == 'subscription_restricted'
        assert (await db.get(Subscription, SUBSCRIPTION_ID)).device_limit == 1
        assert (await load_user(db)).balance_kopeks == 500_000
        assert await transaction_count(db) == 0
