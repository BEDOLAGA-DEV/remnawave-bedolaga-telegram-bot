"""A panel outage after the payment is a delay for the customer, not an error or a lost change."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select

from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
from app.cabinet.routes.subscription_modules import devices, purchase, tariff_switch, traffic
from app.config import settings
from app.database.crud.user import get_user_by_id
from app.database.models import PromoGroup, Subscription, Tariff, TrafficPurchase, Transaction, User, UserPromoGroup
from app.external.remnawave_api import RemnaWaveAPIError
from app.services import remnawave_retry_queue as retry, subscription_auto_purchase_service as auto
from app.services.admin_notification_service import AdminNotificationService
from app.services.remnawave_service import RemnaWaveService
from app.services.subscription_service import SubscriptionService
from app.webapi.routes import miniapp
from tests.database.test_tariff_purchase_devices_postgres import checkout_context


pytestmark = pytest.mark.postgres

PANEL_ID = 9001
# checkout_context replaces these with mocks; the outage has to go through the real rollback and what follows it.
REAL = [
    (service, name, getattr(service, name))
    for service, name in (
        (SubscriptionService, 'create_remnawave_user'),
        (SubscriptionService, 'update_remnawave_user'),
        (AdminNotificationService, 'send_subscription_purchase_notification'),
    )
]

# path or endpoint, body, does this payment also reset the used traffic
ACTIONS = {
    'site switch': ('/tariff/switch', {'tariff_id': 8, 'period_days': 30}, True),
    'site renewal': ('/purchase-tariff', {'tariff_id': 7, 'period_days': 30}, True),
    'site devices': ('/devices', {'devices': 1}, False),
    'site devices, new page': ('/devices/purchase', {'devices': 1}, False),
    'app switch': (
        miniapp.switch_tariff_endpoint,
        miniapp.MiniAppTariffSwitchRequest(init_data='x', tariff_id=8),
        True,
    ),
    'app renewal': (
        miniapp.purchase_tariff_endpoint,
        miniapp.MiniAppTariffPurchaseRequest(initData='x', tariffId=7, periodDays=30),
        True,
    ),
    'app devices': (
        miniapp.update_subscription_devices_endpoint,
        miniapp.MiniAppSubscriptionDevicesUpdateRequest(initData='x', devices=2),
        False,
    ),
}
# These ask the panel before the payment: buying traffic, and a switch by a customer who has bought some.
ASKS_FIRST = {
    'site traffic': ('/traffic', {'gb': 10}),
    'app traffic': (miniapp.purchase_traffic_topup_endpoint, miniapp.MiniAppTrafficTopupRequest(initData='x', gb=10)),
    'site switch': ACTIONS['site switch'][:2],
    'app switch': ACTIONS['app switch'][:2],
}
CARTS = {
    'renewal': ({'cart_mode': 'extend', 'total_price': 30000}, True),
    'tariff': ({'cart_mode': 'tariff_purchase', 'total_price': 30000}, True),
    'devices': ({'cart_mode': 'add_devices', 'devices_to_add': 1, 'price_kopeks': 10000}, False),
}


@asynccontextmanager
async def _panel_refuses(self):
    raise RemnaWaveAPIError('panel is restarting', 502)
    yield


@asynccontextmanager
async def _panel_hangs(self):
    await asyncio.sleep(60)
    yield


@asynccontextmanager
async def customer(postgres_database, monkeypatch, *, multi=True, known_to_panel=True, panel=_panel_refuses):
    async with checkout_context(postgres_database, monkeypatch) as checkout:
        monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', multi)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_TARIFF_SWITCH', True)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', True)
        for service, name, method in REAL:
            monkeypatch.setattr(service, name, method)
        for service in (RemnaWaveService, SubscriptionService):
            monkeypatch.setattr(service, 'get_api_client', panel)
        # The same limit covers the database work before the payment, so it leaves room for a slow disk.
        for module in (devices, purchase, tariff_switch, traffic, miniapp):
            monkeypatch.setattr(module, 'REMNAWAVE_SYNC_TIMEOUT', 6.0)
        monkeypatch.setattr(retry, 'remnawave_retry_queue', retry.RemnaWaveRetryQueue())
        monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
        monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', True)
        monkeypatch.setattr('app.bot_factory.create_bot', lambda: AsyncMock())
        told = AsyncMock(return_value=True)
        monkeypatch.setattr(AdminNotificationService, '_is_enabled', lambda self: True)
        monkeypatch.setattr(AdminNotificationService, '_send_message', told)
        async with checkout.maker() as db:
            first = await db.get(Tariff, 7)
            first.traffic_topup_enabled, first.traffic_topup_packages = True, {'10': 5000}
            db.add(
                Tariff(
                    id=8,
                    name='Bigger',
                    is_active=True,
                    is_daily=False,
                    device_limit=3,
                    traffic_limit_gb=500,
                    period_prices={'30': 60000},
                    allowed_squads=['test-squad'],
                )
            )
            db.add(PromoGroup(id=1, name='Friends', period_discounts={'30': 10}))
            await db.flush()
            db.add(UserPromoGroup(user_id=1, promo_group_id=1, assigned_by='system'))
            if known_to_panel and not multi:
                (await db.get(User, 1)).remnawave_id = PANEL_ID
            db.add(
                Subscription(
                    id=1,
                    user_id=1,
                    tariff_id=7,
                    status='active',
                    is_trial=False,
                    start_date=datetime.now(UTC),
                    end_date=datetime.now(UTC) + timedelta(days=30),
                    traffic_limit_gb=100,
                    traffic_used_gb=50,
                    device_limit=1,
                    connected_squads=['test-squad'],
                    remnawave_id=PANEL_ID if known_to_panel else None,
                )
            )
            await db.commit()

        async def pay(target, body):
            async with checkout.maker() as db:
                if callable(target):
                    user = await get_user_by_id(db, 1)
                    monkeypatch.setattr(miniapp, '_authorize_miniapp_user', AsyncMock(return_value=user))
                    return await target(body, db)
                app = FastAPI()
                for module in (tariff_switch, purchase, traffic, devices):
                    app.include_router(module.router)
                user = await get_user_by_id(db, 1)
                app.dependency_overrides[get_current_cabinet_user] = lambda: user
                app.dependency_overrides[get_cabinet_db] = lambda: db
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    reply = await client.post(target, json=body)
                return reply

        yield SimpleNamespace(pay=pay, maker=checkout.maker, told=told)


async def _paid_once(shop):
    async with shop.maker() as db:
        (payment,) = await db.scalars(select(Transaction))
        assert (await db.get(User, 1)).balance_kopeks == 100000 - abs(payment.amount_kopeks) < 100000
        sub = await db.get(Subscription, 1)
        return sub.tariff_id, sub.device_limit, (sub.end_date - datetime.now(UTC)).days


@pytest.mark.parametrize('known_to_panel', [True, False], ids=['known', 'new'])
@pytest.mark.parametrize('multi', [True, False], ids=['multi', 'single'])
@pytest.mark.parametrize('panel', [_panel_refuses, _panel_hangs], ids=['refuses', 'hangs'])
@pytest.mark.parametrize('action', ACTIONS)
async def test_paid_change_is_confirmed_and_queued(
    postgres_database, monkeypatch, action, panel, multi, known_to_panel
):
    target, body, reset_traffic = ACTIONS[action]
    async with customer(
        postgres_database, monkeypatch, multi=multi, known_to_panel=known_to_panel, panel=panel
    ) as shop:
        async with asyncio.timeout(25):  # the site gives up at 30 seconds
            answer = await shop.pay(target, body)
        if callable(target):
            assert answer.success is True
        else:
            assert answer.status_code == 200, answer.text
            shop.told.assert_awaited_once()  # the administrators still hear about the payment
            assert answer.json().get('promo_group_name') == ('Friends' if action == 'site renewal' else None)
        expected = {'switch': (8, 3, 29), 'renewal': (7, 1, 59), 'devices': (7, 2, 29)}
        assert await _paid_once(shop) == next(row for word, row in expected.items() if word in action)
        (item,) = retry.remnawave_retry_queue._queue
        assert (item.subscription_id, item.action) == (1, 'update' if known_to_panel else 'create')
        assert item.reset_traffic is reset_traffic


@pytest.mark.parametrize('panel', [_panel_refuses, _panel_hangs], ids=['refuses', 'hangs'])
@pytest.mark.parametrize('action', ASKS_FIRST)
async def test_nothing_is_charged_when_the_panel_is_asked_first(postgres_database, monkeypatch, action, panel):
    target, body = ASKS_FIRST[action]
    async with customer(postgres_database, monkeypatch, panel=panel) as shop:
        async with shop.maker() as db:
            month = datetime.now(UTC) + timedelta(days=30)
            db.add(TrafficPurchase(subscription_id=1, traffic_gb=10, expires_at=month))
            await db.commit()
        async with asyncio.timeout(25):
            if callable(target):
                with pytest.raises(HTTPException) as refused:
                    await shop.pay(target, body)
                status, detail = refused.value.status_code, refused.value.detail
            else:
                answer = await shop.pay(target, body)
                status, detail = answer.status_code, answer.json()['detail']
        assert (status, 'No funds were charged' in detail) == (409, True)
        async with shop.maker() as db:
            assert (await db.get(Subscription, 1)).tariff_id == 7
            assert (await db.get(User, 1)).balance_kopeks == 100000
            assert (await db.scalars(select(Transaction))).all() == []


@pytest.mark.parametrize('multi', [True, False], ids=['multi', 'single'])
@pytest.mark.parametrize('kind', CARTS)
async def test_automatic_purchase_is_finished_and_not_repeated(postgres_database, monkeypatch, kind, multi):
    fields, reset_traffic = CARTS[kind]
    cart = {'subscription_id': 1, 'tariff_id': 7, 'period_days': 30, 'description': 'saved'} | fields
    async with customer(postgres_database, monkeypatch, multi=multi) as shop:
        drop = AsyncMock(return_value=True)
        monkeypatch.setattr(auto.user_cart_service, 'delete_processed_cart', drop)
        async with shop.maker() as db:
            held = await db.get(Tariff, 8)  # as the top-up that starts the purchase holds its own payment row
            assert await auto._process_single_cart(db, await get_user_by_id(db, 1), cart) is True
            assert held.name == 'Bigger'
        drop.assert_awaited_once()  # a cart that stays is bought again by the next top-up
        assert await _paid_once(shop) == ((7, 2, 29) if kind == 'devices' else (7, 1, 59))
        (item,) = retry.remnawave_retry_queue._queue
        assert (item.subscription_id, item.action, item.reset_traffic) == (1, 'update', reset_traffic)


@pytest.mark.parametrize('action', ['site switch', 'app switch'])
async def test_a_reason_the_customer_can_fix_is_shown(postgres_database, monkeypatch, action):
    target, body = ASKS_FIRST[action]
    async with customer(postgres_database, monkeypatch) as shop:
        reason = AsyncMock(side_effect=ValueError('switch the autopayment off first'))
        monkeypatch.setattr('app.services.traffic_purchase_service.prepare_user_tariff_switch', reason)
        if callable(target):
            with pytest.raises(HTTPException) as refused:
                await shop.pay(target, body)
            answer = refused.value.status_code, refused.value.detail
        else:
            reply = await shop.pay(target, body)
            answer = reply.status_code, reply.json()['detail']
        assert answer == (409, 'switch the autopayment off first')


async def test_a_row_deleted_meanwhile_does_not_lose_the_retry(postgres_database, monkeypatch):
    async with customer(postgres_database, monkeypatch) as shop:
        async with shop.maker() as db, shop.maker() as admin:
            user, sub, held = await get_user_by_id(db, 1), await db.get(Subscription, 1), await db.get(Tariff, 8)
            await admin.delete(await admin.get(Tariff, held.id))
            await admin.commit()
            await retry.finish_paid_sync(db, None, sub, user, reset_traffic=True)
            assert (sub.tariff_id, user.id) == (7, 1)
        (item,) = retry.remnawave_retry_queue._queue
        assert item.reset_traffic is True


async def test_new_payment_gets_all_the_attempts_and_the_periodic_scan_does_not(postgres_database, monkeypatch):
    async with customer(postgres_database, monkeypatch) as shop:
        async with shop.maker() as db:
            sub = await db.get(Subscription, 1)
            sub.pending_panel_expire_at = sub.end_date
            await db.commit()
        monkeypatch.setattr(retry, 'AsyncSessionLocal', shop.maker)
        queue = retry.RemnaWaveRetryQueue()
        await queue._recover_pending_expiries()
        (item,) = queue._queue
        item.attempts = 4  # the panel has been down for a while
        await queue._recover_pending_expiries()
        assert item.attempts == 4  # otherwise 'Retry exhausted' never reaches the log
        queue.enqueue(1, 1, 'update', reset_traffic=True)
        assert item.attempts == 4  # a repeat enqueue from a webhook or scheduler keeps the count
        # A new paid change (finish_paid_sync) restarts the budget.
        queue.enqueue(1, 1, 'update', reset_traffic=True, reset_attempts=True)
        assert (item.attempts, item.reset_traffic, len(queue._queue)) == (0, True, 1)
