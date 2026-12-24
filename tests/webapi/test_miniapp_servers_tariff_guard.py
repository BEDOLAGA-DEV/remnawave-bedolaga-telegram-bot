"""Классические докупки Mini App не трогают тарифные и пробные подписки.

Серверы и трафик тарифной подписки задаёт тариф: раньше /subscription/servers
подключал к ней (и к триалу) любой сквад промогруппы бесплатно. Устройства
тарифной подписки докупаются, но бесплатная база — лимит тарифа, а не
DEFAULT_DEVICE_LIMIT. Изменение, уже оплаченное и закоммиченное, доезжает до
панели через очередь ретраев, если панель ответила ``None``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.config import settings
from app.database.models import ServerSquad, Subscription, User
from app.webapi.schemas.miniapp import (
    MiniAppSubscriptionDevicesUpdateRequest,
    MiniAppSubscriptionServersUpdateRequest,
    MiniAppSubscriptionTrafficUpdateRequest,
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


@pytest.fixture(autouse=True)
def tariffs_mode(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False)


def _squads() -> list[ServerSquad]:
    return [
        ServerSquad(id=1, squad_uuid='squad-basic', display_name='Basic', is_available=True, price_kopeks=0),
        ServerSquad(id=2, squad_uuid='squad-premium', display_name='Premium', is_available=True, price_kopeks=0),
    ]


def _servers_request() -> MiniAppSubscriptionServersUpdateRequest:
    return MiniAppSubscriptionServersUpdateRequest(
        initData='stub', subscription_id=SUBSCRIPTION_ID, servers=['squad-basic', 'squad-premium']
    )


async def test_miniapp_servers_rejects_tariff_subscription(monkeypatch):
    from app.webapi.routes import miniapp

    rows = [subscriber(), paid_tariff(), subscription(), *_squads()]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await miniapp.update_subscription_servers_endpoint(_servers_request(), db=db)

        assert exc.value.status_code == 400
        assert exc.value.detail['code'] == 'tariff_subscription'
        assert (await db.get(Subscription, SUBSCRIPTION_ID)).connected_squads == ['squad-basic']


# Триал хранится как status=active + is_trial — так его и пропускали.
async def test_miniapp_servers_rejects_trial_subscription(monkeypatch):
    from app.webapi.routes import miniapp

    rows = [subscriber(), paid_tariff(), subscription(is_trial=True), *_squads()]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await miniapp.update_subscription_servers_endpoint(_servers_request(), db=db)

        assert exc.value.status_code == 403
        assert (await db.get(Subscription, SUBSCRIPTION_ID)).connected_squads == ['squad-basic']


async def test_miniapp_traffic_rejects_tariff_subscription(monkeypatch):
    from app.webapi.routes import miniapp

    monkeypatch.setattr(type(settings), 'is_traffic_topup_blocked', lambda *_: False)
    rows = [subscriber(balance_kopeks=500_000), paid_tariff(), subscription()]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await miniapp.update_subscription_traffic_endpoint(
                MiniAppSubscriptionTrafficUpdateRequest(initData='stub', subscription_id=SUBSCRIPTION_ID, traffic=0),
                db=db,
            )

        assert exc.value.status_code == 400
        assert (await db.get(Subscription, SUBSCRIPTION_ID)).traffic_limit_gb == 100
        assert (await db.get(User, USER_ID)).balance_kopeks == 500_000


async def test_miniapp_devices_rejects_trial_subscription(monkeypatch):
    from app.webapi.routes import miniapp

    rows = [subscriber(balance_kopeks=500_000), paid_tariff(), subscription(is_trial=True)]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        with pytest.raises(HTTPException) as exc:
            await miniapp.update_subscription_devices_endpoint(
                MiniAppSubscriptionDevicesUpdateRequest(initData='stub', subscription_id=SUBSCRIPTION_ID, devices=3),
                db=db,
            )

        assert exc.value.status_code == 403
        assert (await db.get(Subscription, SUBSCRIPTION_ID)).device_limit == 1


class _PanelDown:
    """Панель не ответила: update_remnawave_user вернул None."""

    update_remnawave_user = AsyncMock(return_value=None)


async def test_miniapp_devices_charge_above_tariff_limit_and_queue_panel_retry(monkeypatch):
    from app.services import remnawave_retry_queue as retry_module
    from app.webapi.routes import miniapp

    # Тариф включает 1 устройство, а DEFAULT_DEVICE_LIMIT — 3: оба новых
    # устройства платные, бесплатная база — лимит тарифа.
    monkeypatch.setattr(settings, 'DEFAULT_DEVICE_LIMIT', 3)
    monkeypatch.setattr(miniapp, 'SubscriptionService', _PanelDown)
    monkeypatch.setattr(miniapp, 'with_admin_notification_service', AsyncMock())
    enqueue = []
    monkeypatch.setattr(retry_module.remnawave_retry_queue, 'enqueue', lambda **kwargs: enqueue.append(kwargs))

    rows = [subscriber(balance_kopeks=500_000), paid_tariff(device_price_kopeks=10000), subscription()]
    async with miniapp_session(monkeypatch, rows) as (db, _):
        await miniapp.update_subscription_devices_endpoint(
            MiniAppSubscriptionDevicesUpdateRequest(initData='stub', subscription_id=SUBSCRIPTION_ID, devices=3),
            db=db,
        )

        assert (await db.get(Subscription, SUBSCRIPTION_ID)).device_limit == 3
        assert (await db.get(User, USER_ID)).balance_kopeks < 500_000
        assert await transaction_count(db) == 1

    # У пользователя ещё нет аккаунта в панели: повтор создаст его; новое оплаченное
    # изменение начинает счёт попыток заново.
    assert enqueue == [
        {
            'subscription_id': SUBSCRIPTION_ID,
            'user_id': USER_ID,
            'action': 'create',
            'reset_traffic': False,
            'reset_reason': None,
            'reset_attempts': True,
        }
    ]
