"""Одно нажатие — одно списание: повтор, параллельный платёж и сбой панели не портят оплату."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.crud.subscription import create_paid_subscription
from app.database.crud.user import get_user_by_id
from app.database.models import Base, Subscription, SubscriptionStatus, Tariff, TrafficPurchase, Transaction, User
from app.handlers.subscription import purchase
from app.localization.texts import get_texts
from app.services import remnawave_retry_queue as retry_module, traffic_purchase_service
from tests.database.test_quick_tariff_renewal_postgres import checkout
from tests.fixtures.postgres_db import lock_waiter_appeared, postgres_session


pytestmark = pytest.mark.postgres

PRICE = 1000
ORDER = {'period_days': 30, 'traffic_gb': 100, 'devices': 2, 'countries': ['test-squad'], 'total_price': PRICE}


class _Fsm:
    """Состояние заказа одного клиента, общее для двух нажатий."""

    def __init__(self, data):
        self.data = dict(data)

    async def get_data(self):
        return dict(self.data)

    async def clear(self):
        self.data = {}


class _DownPanel:
    """Панель недоступна: сервис откатывает сессию вызывающего и возвращает None."""

    async def update_remnawave_user(self, db, subscription, **kwargs):
        await db.rollback()

    create_remnawave_user = update_remnawave_user


def _callback(data=''):
    message = SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock())
    return SimpleNamespace(data=data, answer=AsyncMock(), bot=SimpleNamespace(), message=message)


@pytest.fixture
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr(retry_module.remnawave_retry_queue, 'enqueue', lambda **kwargs: calls.append(kwargs))
    return calls


async def _classic(c, monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
    monkeypatch.setattr(type(settings), 'get_available_renewal_periods', lambda self: [30])
    c.sub.tariff_id = None
    c.sub.traffic_limit_gb = 100
    await c.db.commit()
    c.db.expire_all()
    c.user = await get_user_by_id(c.db, 1)
    c.sub = c.user.subscription


def _checkout_patches(monkeypatch):
    from app.services.pricing_engine import PricingEngine, pricing_engine

    monkeypatch.setattr(purchase, 'save_subscription_checkout_draft', AsyncMock())
    monkeypatch.setattr(purchase, 'clear_subscription_checkout_draft', AsyncMock())
    monkeypatch.setattr(purchase, 'should_offer_checkout_resume', lambda *_: False)
    monkeypatch.setattr(purchase, 'AdminNotificationService', lambda bot: AsyncMock())
    monkeypatch.setattr('app.database.crud.server_squad.get_server_ids_by_uuids', AsyncMock(return_value=[]))
    price = SimpleNamespace(final_total=PRICE, promo_offer_discount=0, breakdown={})
    monkeypatch.setattr(pricing_engine, 'calculate_classic_new_subscription_price', AsyncMock(return_value=price))
    names = 'base_price_original base_price base_discount_total base_discount_percent'
    details = dict.fromkeys((*names.split(), 'total_traffic_price', 'total_servers_price', 'total_devices_price'), 0)
    details.update(servers_individual_prices=[], months_in_period=1)
    monkeypatch.setattr(PricingEngine, 'classic_pricing_to_purchase_details', lambda _: details)


async def _state(db):
    db.expire_all()
    user = await db.scalar(select(User).where(User.id == 1))
    sub = await db.scalar(select(Subscription).where(Subscription.user_id == 1))
    return user, sub, list(await db.scalars(select(Transaction)))


async def test_second_press_of_the_same_renewal_button_is_free(postgres_database, monkeypatch):
    async with checkout(postgres_database, monkeypatch) as c:
        await _classic(c, monkeypatch)
        button = f'extend_period_30_{int(c.sub.end_date.timestamp())}'
        maker = async_sessionmaker(c.db.bind, class_=AsyncSession, expire_on_commit=False, autoflush=False)
        presses = [_callback(button), _callback(button)]
        async with maker() as first, maker() as second:
            # Оба обработчика прочли подписку до оплаты, как при двойном нажатии.
            users = [await get_user_by_id(first, 1), await get_user_by_id(second, 1)]
            await second.commit()
            await purchase.confirm_extend_subscription(presses[0], users[0], first)
            await purchase.confirm_extend_subscription(presses[1], users[1], second)

        user, sub, payments = await _state(c.db)
        assert len(payments) == 1
        assert user.balance_kopeks == 400000 + payments[0].amount_kopeks
        assert sub.end_date == c.end + timedelta(days=30)
        presses[1].answer.assert_awaited_once_with(get_texts('ru').t('PAYMENT_BUTTON_USED'), show_alert=True)


async def test_renewal_button_without_a_term_only_reopens_the_screen(postgres_database, monkeypatch):
    async with checkout(postgres_database, monkeypatch) as c:
        await _classic(c, monkeypatch)
        press = _callback('extend_period_30')
        await purchase.confirm_extend_subscription(press, c.user, c.db)

        user, sub, payments = await _state(c.db)
        assert (user.balance_kopeks, sub.end_date, payments) == (400000, c.end, [])
        markup = press.message.edit_text.await_args.kwargs['reply_markup']
        fresh = markup.inline_keyboard[0][0].callback_data
        assert fresh == f'extend_period_30_{int(c.end.timestamp())}'
        assert len(fresh.encode()) <= 64


async def test_second_press_of_purchase_confirmation_is_free(postgres_database, monkeypatch):
    async with checkout(postgres_database, monkeypatch) as c:
        await _classic(c, monkeypatch)
        _checkout_patches(monkeypatch)
        order = _Fsm(ORDER)
        maker = async_sessionmaker(c.db.bind, class_=AsyncSession, expire_on_commit=False, autoflush=False)
        presses = [_callback(), _callback()]
        entered, proceed = asyncio.Event(), asyncio.Event()

        async def hold(*_args):
            entered.set()
            await proceed.wait()

        monkeypatch.setattr('app.services.grace_access_echo.undo_grace_overlay_echo', hold)
        async with maker() as first, maker() as second:
            users = [await get_user_by_id(first, 1), await get_user_by_id(second, 1)]
            await second.commit()
            paying = asyncio.create_task(purchase.confirm_purchase(presses[0], order, users[0], first))
            await entered.wait()
            repeat = asyncio.create_task(purchase.confirm_purchase(presses[1], order, users[1], second))
            await lock_waiter_appeared(c.db, timeout=2)
            proceed.set()
            await asyncio.gather(paying, repeat)

        user, sub, payments = await _state(c.db)
        assert user.balance_kopeks == 400000 - PRICE and len(payments) == 1
        assert sub.end_date == c.end + timedelta(days=30)


async def test_two_parallel_orders_give_two_periods(postgres_database, monkeypatch):
    async with checkout(postgres_database, monkeypatch) as c:
        await _classic(c, monkeypatch)
        _checkout_patches(monkeypatch)
        maker = async_sessionmaker(c.db.bind, class_=AsyncSession, expire_on_commit=False, autoflush=False)
        entered, proceed = asyncio.Event(), asyncio.Event()

        async def hold_first(*_args):
            if not entered.is_set():
                entered.set()
                await proceed.wait()

        monkeypatch.setattr('app.services.grace_access_echo.undo_grace_overlay_echo', hold_first)
        async with maker() as first, maker() as second:
            users = [await get_user_by_id(first, 1), await get_user_by_id(second, 1)]
            await second.commit()
            slow = asyncio.create_task(purchase.confirm_purchase(_callback(), _Fsm(ORDER), users[0], first))
            await entered.wait()
            other = asyncio.create_task(purchase.confirm_purchase(_callback(), _Fsm(ORDER), users[1], second))
            if not await lock_waiter_appeared(c.db, timeout=2):
                await other
            proceed.set()
            await asyncio.gather(slow, other)

        user, sub, payments = await _state(c.db)
        assert user.balance_kopeks == 400000 - 2 * PRICE and len(payments) == 2
        assert sub.end_date == c.end + timedelta(days=60)


@pytest.mark.parametrize('new_customer', [False, True])
async def test_purchase_survives_a_panel_outage(postgres_database, monkeypatch, queued, new_customer):
    async with checkout(postgres_database, monkeypatch) as c:
        await _classic(c, monkeypatch)
        _checkout_patches(monkeypatch)
        monkeypatch.setattr(purchase, 'SubscriptionService', _DownPanel)
        if new_customer:
            await c.db.delete(c.sub)
            await c.db.commit()
            c.db.expire_all()
            c.user = await get_user_by_id(c.db, 1)
        press = _callback()
        await purchase.confirm_purchase(press, _Fsm(ORDER), c.user, c.db)

        user, sub, payments = await _state(c.db)
        assert user.balance_kopeks == 400000 - PRICE and len(payments) == 1
        assert sub.status == 'active' and sub.end_date > datetime.now(UTC) + timedelta(days=29)
        assert [(call['subscription_id'], call['reset_traffic']) for call in queued] == [(sub.id, True)]
        shown = press.message.edit_text.await_args.args[0]
        assert shown != get_texts('ru').ERROR


async def test_order_without_servers_takes_no_money(postgres_database, monkeypatch):
    async with checkout(postgres_database, monkeypatch) as c:
        await _classic(c, monkeypatch)
        _checkout_patches(monkeypatch)
        c.sub.connected_squads = []
        await c.db.commit()
        await purchase.confirm_purchase(_callback(), _Fsm({**ORDER, 'countries': []}), c.user, c.db)
        await c.db.commit()

        user, sub, payments = await _state(c.db)
        assert (user.balance_kopeks, sub.end_date, payments) == (400000, c.end, [])


async def test_simple_renewal_survives_a_panel_outage(postgres_database, monkeypatch, queued):
    async with checkout(postgres_database, monkeypatch) as c:
        await _classic(c, monkeypatch)
        monkeypatch.setattr(purchase, '_calculate_simple_subscription_price', AsyncMock(return_value=(PRICE, {})))
        monkeypatch.setattr(purchase, 'AdminNotificationService', lambda bot: AsyncMock())
        monkeypatch.setattr('app.services.subscription_service.SubscriptionService', _DownPanel)
        press = _callback()
        await purchase._extend_existing_subscription(press, c.user, c.db, c.sub, 30, 3, 100, '')

        user, sub, payments = await _state(c.db)
        assert user.balance_kopeks == 400000 - PRICE and len(payments) == 1
        assert sub.end_date == c.end + timedelta(days=30)
        assert [call['action'] for call in queued] == ['update']
        press.message.edit_text.assert_awaited_once()


async def test_daily_resume_survives_a_panel_outage(postgres_database, monkeypatch, queued):
    async with checkout(postgres_database, monkeypatch) as c:
        tariff = await c.db.get(Tariff, 1)
        tariff.is_daily, tariff.daily_price_kopeks = True, PRICE
        c.sub.device_limit = 1
        c.sub.status = SubscriptionStatus.DISABLED.value
        c.sub.end_date = c.now - timedelta(days=1)
        await c.db.commit()
        c.db.expire_all()
        user = await get_user_by_id(c.db, 1)
        monkeypatch.setattr('app.services.subscription_service.SubscriptionService', _DownPanel)
        monkeypatch.setattr(purchase, 'show_subscription_info', AsyncMock())
        press = _callback('toggle_daily_subscription_pause')
        await purchase.handle_toggle_daily_subscription_pause(press, user, c.db)

        user, sub, payments = await _state(c.db)
        assert user.balance_kopeks == 400000 - PRICE and len(payments) == 1
        assert sub.status == 'active'
        assert [(call['subscription_id'], call['action']) for call in queued] == [(10, 'update')]


@pytest.mark.parametrize('mode', ['legacy', 'managed'])
async def test_revived_subscription_keeps_bought_traffic(postgres_database, monkeypatch, mode):
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', True)
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    staged = AsyncMock()
    monkeypatch.setattr('app.services.traffic_base_grant_service.stage_paid_base_grant', staged)
    now = datetime.now(UTC)
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        db.add_all(
            [
                User(id=1, telegram_id=101, language='ru', status='active', balance_kopeks=0),
                Tariff(id=1, name='T', is_active=True, traffic_limit_gb=100, device_limit=1, period_prices={'30': 1}),
            ]
        )
        await db.commit()
        db.add(
            Subscription(
                id=10,
                user_id=1,
                tariff_id=1,
                remnawave_short_id='s10',
                status='expired',
                is_trial=False,
                traffic_accounting_mode=mode,
                start_date=now - timedelta(days=31),
                end_date=now - timedelta(days=1),
                traffic_limit_gb=150,
                purchased_traffic_gb=50,
                device_limit=1,
                connected_squads=['test-squad'],
            )
        )
        await db.commit()
        db.add(TrafficPurchase(subscription_id=10, traffic_gb=50, expires_at=now + timedelta(days=10)))
        await db.commit()

        revived = await create_paid_subscription(
            db=db,
            user_id=1,
            duration_days=30,
            traffic_limit_gb=100,
            device_limit=1,
            connected_squads=['test-squad'],
            tariff_id=1,
        )
        await db.refresh(revived)
        assert revived.id == 10 and revived.status == 'active'
        assert (revived.traffic_limit_gb, revived.purchased_traffic_gb) == (150, 50)
        assert staged.await_count == (1 if mode == 'managed' else 0)
        if mode == 'managed':
            assert staged.await_args.kwargs['reset_base'] is True


async def test_switch_without_panel_account_leaves_callers_rows_readable(postgres_database, monkeypatch):
    from app.services.traffic_accounting_service import AccountingAccountMissing

    async with checkout(postgres_database, monkeypatch) as c:
        c.sub.traffic_limit_gb, c.sub.purchased_traffic_gb = 150, 50
        c.user.remnawave_id = 9001  # привязка есть, а аккаунта в панели уже нет
        c.db.add(TrafficPurchase(subscription_id=10, traffic_gb=50, expires_at=c.now + timedelta(days=10)))
        c.db.add(
            Tariff(id=2, name='Target', is_active=True, traffic_limit_gb=30, device_limit=1, period_prices={'30': 1})
        )
        await c.db.commit()
        tariff = await c.db.get(Tariff, 2)  # тариф, на который переходят
        subscription = await c.db.scalar(
            select(Subscription).where(Subscription.id == 10).options(selectinload(Subscription.tariff))
        )
        missing = AsyncMock(side_effect=AccountingAccountMissing('gone'))
        monkeypatch.setattr(traffic_purchase_service, 'prepare_traffic_purchase', missing)
        await traffic_purchase_service.prepare_user_tariff_switch(c.db, subscription)
        missing.assert_awaited_once()
        assert (tariff.id, tariff.name, c.user.language) == (2, 'Target', 'ru')


@pytest.mark.parametrize(
    ('bought', 'cart', 'expected'),
    [
        # Пакет докуплен после сохранения корзины: оплаченные гигабайты остаются.
        (40, {'traffic_limit_gb': 100}, (140, 40)),
        # Корзина помнит уже истёкший пакет: в базу он не возвращается.
        (0, {'traffic_limit_gb': 140}, (100, 0)),
        # «Простая покупка» заказывает свой пакет, докупки остаются поверх него.
        (40, {'traffic_limit_gb': 500, 'squad_uuid': ''}, (540, 40)),
    ],
)
async def test_saved_renewal_keeps_bought_traffic(postgres_database, monkeypatch, bought, cart, expected):
    from app.services import subscription_auto_purchase_service as auto

    monkeypatch.setattr(auto, '_delete_cart_for_subscription', AsyncMock())
    monkeypatch.setattr(auto, 'clear_subscription_checkout_draft', AsyncMock())
    async with checkout(postgres_database, monkeypatch) as c:
        await _classic(c, monkeypatch)
        if bought:
            c.sub.traffic_limit_gb, c.sub.purchased_traffic_gb = 100 + bought, bought
            c.db.add(TrafficPurchase(subscription_id=10, traffic_gb=bought, expires_at=c.now + timedelta(days=20)))
            await c.db.commit()
        saved = {'cart_mode': 'extend', 'subscription_id': 10, 'period_days': 30, **cart}
        assert await auto._auto_extend_subscription(c.db, c.user, saved)

        _user, sub, payments = await _state(c.db)
        assert len(payments) == 1 and sub.end_date == c.end + timedelta(days=30)
        assert (sub.traffic_limit_gb, sub.purchased_traffic_gb) == expected
