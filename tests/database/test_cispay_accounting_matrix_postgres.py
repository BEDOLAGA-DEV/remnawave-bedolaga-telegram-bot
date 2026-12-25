"""CisPay from the provider's callback to the panel, for every state of traffic accounting."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.config import settings
from app.database.models import (
    CisPayPayment,
    CisPaySubscription,
    Subscription,
    Tariff,
    TrafficPurchase,
    Transaction,
    User,
)
from app.services import subscription_auto_purchase_service as auto
from app.services.payment import common
from app.services.payment.cispay import CisPayPaymentMixin
from tests.database.test_cispay_payments_postgres import payload
from tests.database.test_cispay_recurrent_charges_postgres import REMOTE, payment as charge
from tests.database.test_managed_traffic_paid_access_postgres import GIB, _deliver, _row, _shop
from tests.database.test_topup_classic_cart_postgres import cart_service  # noqa: F401


pytestmark = pytest.mark.postgres
MODES = [('ready', 'managed'), ('prepared', 'migrating'), (None, 'legacy')]
PRICE = 10001


@pytest.fixture
def cashier(monkeypatch, cart_service):
    for module in (common, auto):
        monkeypatch.setattr(module, 'user_cart_service', cart_service)
    monkeypatch.setattr(auto, 'clear_subscription_checkout_draft', AsyncMock())
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    monkeypatch.setattr(settings, 'CISPAY_SHOP_ID', 'masked-shop')
    monkeypatch.setattr(settings, 'CISPAY_API_KEY', 'cis_sec_example')
    monkeypatch.setattr(settings, 'CISPAY_ENABLED', True)
    actor = CisPayPaymentMixin()
    monkeypatch.setattr(actor, '_send_payment_success_notification', AsyncMock(), raising=False)
    return SimpleNamespace(actor=actor, carts=cart_service)


async def _invoice(shop, cashier, *, subscription_status='active', cart=None):
    async with shop.maker() as db:
        user = await db.get(User, 1)
        user.balance_kopeks = 0
        tariff = await db.get(Tariff, 7)
        tariff.period_prices = {'30': PRICE}
        tariff.traffic_topup_enabled = True
        tariff.traffic_topup_packages = {'5': PRICE}
        subscription = await db.get(Subscription, 1)
        if subscription_status == 'expired':
            subscription.status = 'expired'
            subscription.end_date = shop.now - timedelta(days=1)
        db.add(
            CisPayPayment(
                user_id=1,
                order_id='masked-order',
                amount_kopeks=PRICE,
                cispay_payment_id='masked-invoice',
                payment_method='CARD',
                currency='RUB',
                metadata_json={'store_id': 'masked-shop'},
            )
        )
        await db.commit()
    if cart is not None:
        assert await cashier.carts.save_user_cart(1, cart)


async def _callback(shop, cashier):
    async with shop.maker() as db:
        return await cashier.actor.process_cispay_callback(db, payload())


async def _money(shop):
    async with shop.maker() as db:
        balance = (await db.get(User, 1)).balance_kopeks
        rows = (await db.scalars(select(Transaction).where(Transaction.user_id == 1))).all()
        return balance, sorted(row.type for row in rows if row.amount_kopeks)


def _extend_cart():
    return {
        'cart_mode': 'extend',
        'tariff_id': 7,
        'subscription_id': 1,
        'period_days': 30,
        'total_price': PRICE,
        'user_id': 1,
        'return_to_cart': True,
        'traffic_limit_gb': 1,
        'device_limit': 1,
        'allowed_squads': ['a'],
    }


def _traffic_cart():
    return {
        'cart_mode': 'add_traffic',
        'subscription_id': 1,
        'traffic_gb': 5,
        'price_kopeks': PRICE,
        'base_price_kopeks': PRICE,
        'return_to_cart': True,
    }


def _days(subscription, since):
    return round((subscription.end_date - since).total_seconds() / 86400)


@pytest.mark.parametrize(('phase', 'mode'), MODES)
@pytest.mark.parametrize('status', ['active', 'expired'])
@pytest.mark.parametrize('callbacks', ['once', 'twice', 'together'])
async def test_renewal_paid_with_cispay(postgres_database, monkeypatch, cashier, phase, mode, status, callbacks):
    async with _shop(postgres_database, monkeypatch, phase=phase, mode=mode) as shop:
        await _invoice(shop, cashier, subscription_status=status, cart=_extend_cart())
        if callbacks == 'together':
            assert all(await asyncio.gather(_callback(shop, cashier), _callback(shop, cashier)))
        else:
            assert await _callback(shop, cashier)
            if callbacks == 'twice':
                assert await _callback(shop, cashier)

        balance, kinds = await _money(shop)
        subscription, _ = await _row(shop)
        cart_left = await cashier.carts.get_user_cart(1) is not None
        if balance:  # nothing was sold: the whole payment stays on the balance and the order is kept
            assert mode == 'migrating'
            assert (balance, kinds, cart_left) == (PRICE, ['deposit'], True)
            assert _days(subscription, shop.now) == (30 if status == 'active' else -1)
            return
        assert (kinds, cart_left) == (['deposit', 'subscription_payment'], False)
        assert (subscription.status, _days(subscription, shop.now)) == ('active', 60 if status == 'active' else 30)
        assert subscription.purchased_traffic_gb == 1
        assert subscription.traffic_limit_gb == 2


@pytest.mark.parametrize(('phase', 'mode'), MODES)
@pytest.mark.parametrize('callbacks', ['once', 'twice', 'together'])
async def test_traffic_package_paid_with_cispay(postgres_database, monkeypatch, cashier, phase, mode, callbacks):
    async with _shop(postgres_database, monkeypatch, phase=phase, mode=mode) as shop:
        await _invoice(shop, cashier, cart=_traffic_cart())
        if callbacks == 'together':
            assert all(await asyncio.gather(_callback(shop, cashier), _callback(shop, cashier)))
        else:
            for _ in range(2 if callbacks == 'twice' else 1):
                assert await _callback(shop, cashier)

        balance, kinds = await _money(shop)
        async with shop.maker() as db:
            packages = [row.traffic_gb for row in await db.scalars(select(TrafficPurchase))]
        cart_left = await cashier.carts.get_user_cart(1) is not None
        if balance:
            assert (balance, kinds, packages, cart_left) == (PRICE, ['deposit'], [1], True)
        else:
            assert (kinds, sorted(packages), cart_left) == (['deposit', 'subscription_payment'], [1, 5], False)
            subscription, _ = await _row(shop)
            assert subscription.traffic_limit_gb == 7


@pytest.mark.parametrize('mode', ['managed', 'legacy'])
async def test_renewal_reaches_the_panel_after_an_outage(postgres_database, monkeypatch, cashier, mode):
    from app.services.remnawave_retry_queue import remnawave_retry_queue

    queued = []
    monkeypatch.setattr(remnawave_retry_queue, 'enqueue', lambda **kwargs: queued.append(kwargs))
    async with _shop(postgres_database, monkeypatch, phase='ready' if mode == 'managed' else None, mode=mode) as shop:
        await _invoice(shop, cashier, subscription_status='expired', cart=_extend_cart())
        works = shop.api.update_user, shop.api.get_user_by_id
        shop.api.update_user = shop.api.get_user_by_id = AsyncMock(side_effect=TimeoutError('panel is down'))
        assert await _callback(shop, cashier)

        assert await _money(shop) == (0, ['deposit', 'subscription_payment'])
        subscription, _ = await _row(shop)
        assert (subscription.status, _days(subscription, shop.now)) == ('active', 30)
        assert queued or mode == 'managed'

        shop.api.update_user, shop.api.get_user_by_id = works
        await _deliver(shop)
        assert abs(shop.api.account.expire_at - subscription.end_date) < timedelta(minutes=1)
        assert (shop.api.account.status, shop.api.account.traffic_limit_bytes >= 2 * GIB) == ('ACTIVE', True)


@pytest.mark.parametrize(('phase', 'mode'), MODES)
@pytest.mark.parametrize('status', ['active', 'expired'])
async def test_recurring_charge_keeps_the_paid_month(postgres_database, monkeypatch, phase, mode, status):
    from app.services import cispay_recurrent_service as service
    from app.services.cispay_recurrent import cispay_tariff_terms

    monkeypatch.setattr(service, 'deliver_cispay_charge', AsyncMock())
    async with _shop(postgres_database, monkeypatch, phase=phase, mode=mode) as shop:
        async with shop.maker() as db:
            subscription = await db.get(Subscription, 1)
            if status == 'expired':
                subscription.status = 'expired'
                subscription.end_date = shop.now - timedelta(days=1)
            tariff = await db.get(Tariff, 7)
            tariff.period_prices = {'30': 10000}
            db.add(
                CisPaySubscription(
                    id=1,
                    user_id=1,
                    owner_id=1,
                    subscription_id=1,
                    shop_id='shop',
                    provider_id=REMOTE,
                    checkout_id='00000000-0000-4000-8000-000000000001',
                    status='ACTIVE',
                    purpose='Test',
                    snapshot={
                        'tariff_id': 7,
                        'device_limit': 1,
                        'period_days': 30,
                        'amount_kopeks': 10000,
                        'tariff_terms': cispay_tariff_terms(tariff),
                    },
                )
            )
            await db.commit()

        async def pay():
            async with shop.maker() as db:
                await service.process_cispay_subscription_charge(db, charge(paid_at=datetime.now(UTC).isoformat()))

        await asyncio.gather(pay(), pay())
        await pay()

        subscription, _ = await _row(shop)
        assert (subscription.status, _days(subscription, shop.now)) == ('active', 60 if status == 'active' else 30)
        assert subscription.purchased_traffic_gb == 1
        assert (await _money(shop))[0] == 100_000
