"""Managed traffic accounting: whatever was paid for reaches the panel, also after the account was off or gone."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.database.crud.subscription import extend_subscription
from app.database.models import (
    Base,
    Coupon,
    CouponBatch,
    DiscountOffer,
    Subscription,
    Tariff,
    TrafficAccountingState,
    TrafficPurchase,
    User,
)
from app.services import traffic_accounting_service as accounting
from app.services.subscription_service import SubscriptionService
from app.services.traffic_accounting import Allowance, TrafficAccount
from app.services.traffic_accounting_store import initialize_account
from app.services.traffic_accounting_worker import TrafficAccountingWorker
from tests.fixtures.postgres_db import postgres_engine
from tests.services.test_traffic_accounting_repurchase import Panel


pytestmark = pytest.mark.postgres
GIB = 1024**3


async def _finish_background_work():
    """Tasks started after a commit hold a connection; the next test could not clean the tables."""
    for _ in range(5):
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=5)
        for task in pending:
            task.cancel()


@asynccontextmanager
async def _shop(postgres_database, monkeypatch, *, phase='ready', mode='managed'):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'NO_RESET')
    monkeypatch.setattr(accounting, 'schedule_projection_after_commit', lambda *args: None)
    now = datetime.now(UTC)
    api = Panel(now)

    async def create_user(**kwargs):
        api.creates += 1
        api.account = SimpleNamespace(
            id=456,
            created_at=datetime.now(UTC),
            user_traffic=SimpleNamespace(used_traffic_bytes=0, lifetime_used_traffic_bytes=0),
            **{key: getattr(value, 'value', value) for key, value in kwargs.items()},
        )
        return api.account

    api.create_user = create_user

    @asynccontextmanager
    async def client(*_args):
        yield api

    monkeypatch.setattr(SubscriptionService, 'get_api_client', client)
    async with postgres_engine(postgres_database, list(Base.metadata.sorted_tables)) as engine:
        maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        monkeypatch.setattr('app.database.database.AsyncSessionLocal', maker)
        async with maker() as db:
            db.add(
                User(id=1, telegram_id=101, status='active', language='ru', balance_kopeks=100_000, remnawave_id=123)
            )
            db.add(
                Tariff(
                    id=7,
                    name='Base',
                    traffic_limit_gb=1,
                    device_limit=1,
                    period_prices={'30': 100},
                    allowed_squads=['a'],
                )
            )
            await db.flush()
            end = now + timedelta(days=30)
            db.add(
                Subscription(
                    id=1,
                    user_id=1,
                    status='active',
                    is_trial=False,
                    start_date=now,
                    end_date=end,
                    traffic_limit_gb=2,
                    purchased_traffic_gb=1,
                    device_limit=1,
                    connected_squads=['a'],
                    tariff_id=7,
                    remnawave_id=123,
                    remnawave_short_uuid='short',
                    traffic_accounting_mode=mode,
                )
            )
            await db.flush()
            package = TrafficPurchase(subscription_id=1, traffic_gb=1, expires_at=end)
            db.add(package)
            await db.flush()
            allowances = (
                ()
                if phase == 'prepared'
                else (Allowance('base:x', GIB, end, GIB), Allowance(f'purchase:{package.id}', GIB, end, GIB))
            )
            if mode != 'legacy':
                state = await initialize_account(
                    db,
                    1,
                    TrafficAccount(accounting.read_counters(api.account).identity, 100, 30, allowances),
                    strategy='NO_RESET',
                    timezone='UTC',
                    anchor=now,
                    next_refresh_at=None,
                )
                state.phase = phase
            await db.commit()
        worker = TrafficAccountingWorker(maker, lambda: SimpleNamespace(get_api_client=client))
        try:
            yield SimpleNamespace(maker=maker, api=api, now=now, worker=worker)
        finally:
            await _finish_background_work()


async def _pay_for_a_month(shop):
    async with shop.maker() as db:
        subscription = await db.get(Subscription, 1)
        await extend_subscription(db, subscription, 30, paid_traffic_reset=True, paid_period=True)


async def _deliver(shop):
    async with shop.maker() as db:
        return await SubscriptionService().update_remnawave_user(db, await db.get(Subscription, 1))


async def _row(shop):
    async with shop.maker() as db:
        return await db.get(Subscription, 1), await db.get(TrafficAccountingState, 1)


async def _panel_event(shop, event):
    from app.services.remnawave_webhook_service import RemnaWaveWebhookService

    RemnaWaveWebhookService._recent_recreations.clear()
    async with shop.maker() as db:
        assert await RemnaWaveWebhookService(AsyncMock()).process_event(
            db, event, {'id': 123, 'shortUuid': 'short', 'telegramId': 101, 'status': 'DISABLED'}
        )


async def test_payment_after_the_panel_account_was_deleted_creates_it_again(postgres_database, monkeypatch):
    async with _shop(postgres_database, monkeypatch) as shop:
        shop.api.account = None
        await _panel_event(shop, 'user.deleted')
        subscription, state = await _row(shop)
        assert (subscription.status, subscription.remnawave_id, state.phase) == ('expired', None, 'suspended')

        await _pay_for_a_month(shop)
        await _deliver(shop)

        subscription, _ = await _row(shop)
        assert (shop.api.creates, subscription.status, subscription.remnawave_id) == (1, 'active', 456)
        assert (shop.api.account.status, shop.api.account.traffic_limit_bytes) == ('ACTIVE', 2 * GIB)


@pytest.mark.parametrize('status', ['disabled', 'expired'])
async def test_payment_turns_on_the_account_the_bot_had_turned_off(postgres_database, monkeypatch, status):
    async with _shop(postgres_database, monkeypatch) as shop:
        shop.api.account.status = 'DISABLED'
        async with shop.maker() as db:
            subscription = await db.get(Subscription, 1)
            subscription.status = status
            subscription.end_date = shop.now - timedelta(days=1)
            await db.commit()

        await _pay_for_a_month(shop)
        await _deliver(shop)

        subscription, _ = await _row(shop)
        assert (subscription.status, shop.api.account.status) == ('active', 'ACTIVE')


async def test_payment_does_not_lift_a_disable_made_in_the_panel(postgres_database, monkeypatch):
    async with _shop(postgres_database, monkeypatch) as shop:
        shop.api.account.status = 'DISABLED'
        await _panel_event(shop, 'user.disabled')
        subscription, _ = await _row(shop)
        assert subscription.status == 'disabled'
        assert subscription.panel_disabled_at is not None

        await _pay_for_a_month(shop)
        await _deliver(shop)
        subscription, _ = await _row(shop)
        assert (subscription.status, shop.api.account.status) == ('disabled', 'DISABLED')

        shop.api.account.status = 'ACTIVE'
        await _panel_event(shop, 'user.enabled')
        await _deliver(shop)
        subscription, _ = await _row(shop)
        assert (subscription.status, subscription.panel_disabled_at) == ('active', None)


async def test_coupon_is_redeemed_for_a_managed_subscription(postgres_database, monkeypatch):
    from app.services.coupon_service import redeem_coupon

    async with _shop(postgres_database, monkeypatch) as shop:
        async with shop.maker() as db:
            db.add(CouponBatch(id=1, name='gift', tariff_id=7, period_days=30, coupons_total=1))
            await db.flush()
            db.add(Coupon(id=1, batch_id=1, token='a' * 32))
            await db.commit()
        async with shop.maker() as db:
            result = await redeem_coupon(db, 'a' * 32, await db.get(User, 1))
        assert result.renewed
        async with shop.maker() as db:
            assert await db.scalar(select(Coupon.status)) == 'redeemed'
        subscription, _ = await _row(shop)
        assert (subscription.end_date - shop.now).days == 60


async def test_coupon_stays_redeemed_when_the_panel_fails_after_the_grant_is_saved(postgres_database, monkeypatch):
    from app.services import traffic_accounting_delivery as delivery
    from app.services.coupon_service import redeem_coupon
    from app.services.remnawave_retry_queue import remnawave_retry_queue

    queued = []
    monkeypatch.setattr(remnawave_retry_queue, 'enqueue', lambda **kwargs: queued.append(kwargs))
    monkeypatch.setattr(delivery, 'deliver_account_projection', AsyncMock(side_effect=TimeoutError('panel is down')))
    async with _shop(postgres_database, monkeypatch) as shop:
        async with shop.maker() as db:
            db.add(CouponBatch(id=1, name='gift', tariff_id=7, period_days=30, coupons_total=1))
            await db.flush()
            db.add(Coupon(id=1, batch_id=1, token='a' * 32))
            await db.commit()
        async with shop.maker() as db:
            assert (await redeem_coupon(db, 'a' * 32, await db.get(User, 1))).period_days == 30
        subscription, _ = await _row(shop)
        assert (subscription.end_date - shop.now).days == 60
        assert [item['subscription_id'] for item in queued] == [1]


async def test_offer_test_access_works_for_a_managed_subscription(postgres_database, monkeypatch):
    from app.services.promo_offer_service import promo_offer_service

    async with _shop(postgres_database, monkeypatch) as shop:
        async with shop.maker() as db:
            offer = DiscountOffer(
                id=5,
                user_id=1,
                subscription_id=1,
                notification_type='x',
                discount_percent=0,
                bonus_amount_kopeks=0,
                expires_at=shop.now + timedelta(days=1),
                effect_type='test_access',
                extra_data={'test_squad_uuids': ['b'], 'test_duration_hours': 24},
            )
            db.add(offer)
            await db.commit()
            user = await db.get(User, 1)
            await db.refresh(user, ['subscriptions'])
            granted, added, _, code = await promo_offer_service.grant_test_access(db, user, offer)
        assert (granted, added, code) == (True, ['b'], 'ok')
        subscription, _ = await _row(shop)
        assert set(subscription.connected_squads) == {'a', 'b'}


async def test_refused_test_access_is_reported_as_not_granted(postgres_database, monkeypatch):
    from app.services.promo_offer_service import promo_offer_service

    async with _shop(postgres_database, monkeypatch, mode='legacy') as shop:
        shop.api.update_user = AsyncMock(side_effect=TimeoutError('panel is down'))
        async with shop.maker() as db:
            offer = DiscountOffer(
                id=5,
                user_id=1,
                subscription_id=1,
                notification_type='x',
                discount_percent=0,
                bonus_amount_kopeks=0,
                expires_at=shop.now + timedelta(days=1),
                effect_type='test_access',
                extra_data={'test_squad_uuids': ['b'], 'test_duration_hours': 24},
            )
            db.add(offer)
            await db.commit()
            user = await db.get(User, 1)
            await db.refresh(user, ['subscriptions'])
            result = await promo_offer_service.grant_test_access(db, user, offer)
            assert (result[0], result[3], user.telegram_id) == (False, 'remnawave_sync_failed', 101)
        subscription, _ = await _row(shop)
        assert subscription.connected_squads == ['a']


async def test_wheel_traffic_prize_is_usable_with_managed_accounting(postgres_database, monkeypatch):
    from app.services.wheel_service import FortuneWheelService

    async with _shop(postgres_database, monkeypatch) as shop:
        prize = SimpleNamespace(prize_type='traffic_gb', prize_value=10, prize_value_kopeks=1)
        async with shop.maker() as db:
            await FortuneWheelService()._apply_prize(
                db, await db.get(User, 1), prize, None, await db.get(Subscription, 1)
            )
            await db.commit()
        await _deliver(shop)
        subscription, _ = await _row(shop)
        assert (subscription.traffic_limit_gb, shop.api.account.traffic_limit_bytes) == (
            12,
            12 * GIB + 30,
        )  # 30 bytes were spent before


@pytest.mark.parametrize('lost', ['worker', 'webhook'])
async def test_migration_of_a_missing_account_is_dropped_and_payments_go_on(postgres_database, monkeypatch, lost):
    async with _shop(postgres_database, monkeypatch, phase='prepared', mode='migrating') as shop:
        shop.api.account = None
        if lost == 'worker':
            await shop.worker.run_once(now=shop.now + timedelta(hours=1))
        else:
            await _panel_event(shop, 'user.deleted')
        subscription, state = await _row(shop)
        assert (subscription.traffic_accounting_mode, state) == ('legacy', None)
        await _pay_for_a_month(shop)
        subscription, _ = await _row(shop)
        assert subscription.status == 'active'


async def test_cleanup_during_a_migration_does_not_block_the_next_purchase(postgres_database, monkeypatch):
    from app.services.traffic_accounting_lifecycle import retire_managed_account

    async with _shop(postgres_database, monkeypatch, phase='prepared', mode='migrating') as shop:
        async with shop.maker() as db:
            await retire_managed_account(db, 1)
            await db.commit()
        subscription, _ = await _row(shop)
        assert subscription.traffic_accounting_mode == 'managed'
        await _pay_for_a_month(shop)


@pytest.mark.parametrize('mode', ['migrating', 'managed'])
async def test_recurring_charge_keeps_its_period_during_a_migration(postgres_database, monkeypatch, mode):
    from app.database.models import TrafficBaseGrantIntent
    from app.services.traffic_base_grant_service import stage_collected_payment_grant

    phase = 'prepared' if mode == 'migrating' else 'ready'
    async with _shop(postgres_database, monkeypatch, phase=phase, mode=mode) as shop:
        async with shop.maker() as db:
            subscription = await db.get(Subscription, 1)
            subscription.extend_subscription(30)
            await stage_collected_payment_grant(db, subscription, operation_key='lava:payment:1', reset_base=True)
            await db.commit()
        subscription, _ = await _row(shop)
        assert (subscription.end_date - shop.now).days == 60
        async with shop.maker() as db:
            assert len(list(await db.scalars(select(TrafficBaseGrantIntent)))) == (mode == 'managed')
