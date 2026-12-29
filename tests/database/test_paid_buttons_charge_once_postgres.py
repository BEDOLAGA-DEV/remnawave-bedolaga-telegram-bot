"""Кнопка оплаты списывает деньги один раз, а оплаченное доходит до клиента — на настоящем PostgreSQL."""

import asyncio
import inspect
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.database.crud import user as user_crud
from app.database.crud.user import get_user_by_id
from app.database.models import Subscription, Tariff, TrafficPurchase, Transaction, User
from app.handlers.subscription import common, tariff_purchase as telegram, traffic
from app.handlers.subscription.addon_cart import resume_addon_cart_from_button
from app.localization.texts import get_texts
from app.services import remnawave_retry_queue as retry, subscription_auto_purchase_service as auto
from app.services.subscription_service import SubscriptionService
from app.services.traffic_accounting import TrafficAccount
from app.services.traffic_accounting_delivery import deliver_account_projection
from app.services.traffic_accounting_service import change_managed_tariff_locked, lock_accounting_subscription
from app.services.traffic_accounting_store import initialize_account, load_account
from tests.database.test_quick_tariff_renewal_postgres import checkout as renewal_context
from tests.fixtures.postgres_db import wait_for_lock_waiter
from tests.services import test_traffic_accounting_service as accounting
from tests.services.test_traffic_accounting_store import database as accounting_database


pytestmark = pytest.mark.postgres


class _Carts:
    """Сохранённая корзина в памяти; забрать её может только одно нажатие, как и в Redis."""

    def __init__(self, cart=None):
        self.cart = cart

    async def get_user_cart(self, user_id):
        return self.cart

    async def delete_processed_cart(self, user_id, cart):
        mine = self.cart is not None and self.cart is cart
        if mine:
            self.cart = None
        return mine

    async def delete_user_cart(self, user_id):
        self.cart = None


@asynccontextmanager
async def _shop(postgres_database, monkeypatch, *, tariff_id=1, cart=None, fixed_terms=True):
    """Клиент с тарифом и деньгами; настоящие списание и учёт трафика, поддельны только панель и Telegram."""
    for module in (telegram, traffic, auto):
        monkeypatch.setattr(module, 'SubscriptionService', lambda: AsyncMock())
    if fixed_terms:
        monkeypatch.setattr('app.services.tariff_switch_policy.TariffSwitchLimits.terms', lambda *_: 'shown')
    carts = _Carts(cart)
    for name in ('get_user_cart', 'delete_processed_cart', 'delete_user_cart'):
        monkeypatch.setattr(auto.user_cart_service, name, getattr(carts, name))
    monkeypatch.setattr(telegram, 'should_create_panel_account', AsyncMock(return_value=False))
    monkeypatch.setattr(telegram, '_reject_unavailable_checkout_squads', AsyncMock(return_value=False))
    monkeypatch.setattr(
        'app.services.remnawave_service.RemnaWaveService',
        lambda: SimpleNamespace(get_api_client=Mock(return_value=AsyncMock())),
    )
    account = SimpleNamespace(
        id=9001,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        traffic_limit_strategy='NO_RESET',
        traffic_limit_bytes=100 * 1024**3,
        user_traffic=SimpleNamespace(used_traffic_bytes=0, lifetime_used_traffic_bytes=0),
    )

    @asynccontextmanager
    async def panel(self):
        yield AsyncMock(get_user_by_id=AsyncMock(return_value=account), update_user=AsyncMock(return_value=account))

    async with renewal_context(postgres_database, monkeypatch) as c:
        monkeypatch.setattr(SubscriptionService, 'get_api_client', panel)
        monkeypatch.setattr(settings, 'TARIFF_SWITCH_UPGRADE_ENABLED', True)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', True)
        tariff = await c.db.get(Tariff, 1)
        tariff.traffic_topup_enabled, tariff.traffic_topup_packages = True, {'10': 5000}
        c.sub.tariff_id = tariff_id
        c.db.add(
            Tariff(
                id=2,
                name='Bigger',
                is_active=True,
                traffic_limit_gb=200,
                device_limit=2,
                period_prices={'30': 90000},
                allowed_squads=['test-squad'],
            )
        )
        await c.db.commit()

        async def press(handler, data, screen=None):
            callback = SimpleNamespace(
                data=data,
                answer=AsyncMock(),
                bot=None,
                message=SimpleNamespace(edit_text=screen or AsyncMock(), answer=AsyncMock()),
            )
            async with AsyncSession(c.db.bind, expire_on_commit=False, autoflush=False) as db:  # как AsyncSessionLocal
                await inspect.unwrap(handler)(callback, await get_user_by_id(db, 1), db, c.state)
                await db.commit()  # так делает AuthMiddleware после каждого нажатия
            return callback

        async def state():
            async with AsyncSession(c.db.bind) as db:
                sub, user = await db.get(Subscription, 10), await db.get(User, 1)
                paid = [abs(t.amount_kopeks) for t in await db.scalars(select(Transaction))]
                assert user.balance_kopeks == 400000 - sum(paid)
                return SimpleNamespace(
                    end=sub.end_date,
                    gb=sub.traffic_limit_gb,
                    devices=sub.device_limit,
                    tariff=sub.tariff_id,
                    payments=len(paid),
                )

        async def twice(handler, data, together):
            if not together:
                return [await press(handler, data), await press(handler, data)]
            first = []

            def charge_when_the_other_press_waits(original):
                async def charge(*args, **kwargs):
                    if not first:
                        first.append(1)
                        async with AsyncSession(c.db.bind) as observer:
                            await wait_for_lock_waiter(observer)
                    return await original(*args, **kwargs)

                return charge

            for module in (telegram, traffic, user_crud):
                original = module.subtract_user_balance
                monkeypatch.setattr(module, 'subtract_user_balance', charge_when_the_other_press_waits(original))
            return await asyncio.gather(press(handler, data), press(handler, data))

        yield SimpleNamespace(c=c, carts=carts, press=press, state=state, twice=twice, used=account.user_traffic)


def _refused(callback):
    return callback.answer.await_args_list[-1].args == (get_texts('ru').t('PAYMENT_BUTTON_USED'),)


def _confirm(flow, end):
    end = int(end.timestamp())
    return {
        'renewal': (telegram.confirm_tariff_extend, f'tariff_ext_confirm:10:1:30:{end}'),
        'move to a tariff': (telegram.confirm_tariff_switch, f'tariff_sw_confirm:1:30:{end}:shown'),
        'instant switch': (telegram.confirm_instant_switch, 'instant_sw_confirm:2:shown'),
        'traffic': (traffic.add_traffic, 'add_traffic_10_100'),
    }[flow]


def _saved_cart_button(callback, user, db, state):
    return resume_addon_cart_from_button(callback, user, db, callback.data)


@pytest.mark.parametrize('together', [False, True])
@pytest.mark.parametrize('flow', ['renewal', 'move to a tariff', 'saved cart', 'traffic'])
async def test_second_press_of_a_paid_button_is_not_charged(postgres_database, monkeypatch, flow, together):
    cart = {'cart_mode': 'extend', 'tariff_id': 1, 'subscription_id': 10, 'period_days': 30}
    screen, opens, confirm, prefix = {
        'renewal': (
            telegram.select_tariff_extend_period,
            'tariff_extend:10:1:30',
            telegram.confirm_tariff_extend,
            'tariff_ext_confirm:',
        ),
        'move to a tariff': (
            telegram.select_tariff_switch_period,
            'tariff_sw_period:1:30',
            telegram.confirm_tariff_switch,
            'tariff_sw_confirm:',
        ),
        'saved cart': (
            lambda callback, user, db, state: telegram.return_to_saved_tariff_cart(callback, state, user, db, cart),
            'return_to_saved_cart',
            telegram.confirm_tariff_extend,
            'tariff_ext_confirm:',
        ),
        'traffic': (traffic.handle_add_traffic, 'buy_traffic', traffic.add_traffic, 'add_traffic_10_'),
    }[flow]
    async with _shop(postgres_database, monkeypatch, tariff_id=None if flow == 'move to a tariff' else 1) as shop:

        async def paid_button():
            rows = (await shop.press(screen, opens)).message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard
            return next(b.callback_data for row in rows for b in row if (b.callback_data or '').startswith(prefix))

        start, button = await shop.state(), await paid_button()
        assert len(button.encode()) <= 64
        # У смены тарифа за версией стоит ещё отпечаток показанных условий.
        tail = 2 if flow == 'move to a tariff' else 1
        without_version = button.rsplit('_' if flow == 'traffic' else ':', tail)[0]
        assert _refused(await shop.press(confirm, without_version))
        assert await shop.state() == start

        assert sorted(map(_refused, await shop.twice(confirm, button, together))) == [False, True]
        once = await shop.state()
        assert once.payments == 1
        assert (once.end - start.end, once.gb - start.gb) == (
            (timedelta(0), 10) if flow == 'traffic' else (timedelta(days=30), 0)
        )

        # Осознанная вторая покупка с заново открытого экрана проходит.
        if flow == 'move to a tariff':
            return
        assert not _refused(await shop.press(confirm, await paid_button()))
        assert (await shop.state()).payments == 2


@pytest.mark.parametrize('together', [False, True])
@pytest.mark.parametrize('flow', ['instant switch', 'saved traffic cart', 'saved devices cart'])
async def test_second_press_during_the_first_is_not_charged(postgres_database, monkeypatch, flow, together):
    cart = {
        'saved traffic cart': {'cart_mode': 'add_traffic', 'traffic_gb': 10, 'price_kopeks': 5000},
        'saved devices cart': {'cart_mode': 'add_devices', 'devices_to_add': 1, 'price_kopeks': 5000},
    }.get(flow)
    async with _shop(postgres_database, monkeypatch, cart=cart) as shop:
        handler = _saved_cart_button if cart else telegram.confirm_instant_switch
        presses = await shop.twice(handler, cart or 'instant_sw_confirm:2:shown', together)
        assert sorted(map(_refused, presses)) == [False, True]
        after = await shop.state()
        assert after.payments == 1
        assert (after.tariff, after.gb, after.devices) == {
            'instant switch': (2, 200, 3),
            'saved traffic cart': (1, 110, 3),
            'saved devices cart': (1, 100, 4),
        }[flow]


@pytest.mark.parametrize('together', [False, True])
@pytest.mark.parametrize('counted', [False, True])
async def test_switch_between_daily_tariffs_is_charged_once(postgres_database, monkeypatch, counted, together):
    async with _shop(postgres_database, monkeypatch) as shop:
        if counted:
            await shop.press(traffic.add_traffic, 'add_traffic_10_100')
        for tariff in await shop.c.db.scalars(select(Tariff).where(Tariff.id.in_((1, 2)))):
            tariff.is_daily, tariff.daily_price_kopeks = True, 1000
        await shop.c.db.commit()
        paid = (await shop.state()).payments
        presses = await shop.twice(telegram.confirm_instant_switch, 'instant_sw_confirm:2:shown', together)
        assert sorted(map(_refused, presses)) == [False, True]
        after = await shop.state()
        assert (after.tariff, after.gb, after.payments) == (2, 210 if counted else 200, paid + 1)


@pytest.mark.parametrize('mode', ['add_traffic', 'extend'])
async def test_direct_traffic_purchase_drops_only_the_postponed_one(postgres_database, monkeypatch, mode):
    cart = {'cart_mode': mode, 'subscription_id': 10, 'traffic_gb': 10, 'price_kopeks': 5000}
    async with _shop(postgres_database, monkeypatch, cart=cart) as shop:
        await shop.press(traffic.add_traffic, 'add_traffic_10_100')
        assert (await shop.state()).payments == 1
        assert shop.carts.cart is (None if mode == 'add_traffic' else cart)


@pytest.mark.parametrize(
    ('bought_from', 'multi', 'source', 'kept'),
    [
        ('storefront', False, 10, False),
        ('storefront', True, 10, False),
        ('storefront', True, None, False),
        ('storefront', True, 99, True),
        ('saved cart', False, 10, True),
        ('saved cart', True, 10, True),
    ],
)
async def test_tariff_purchase_drops_only_an_older_cart(
    postgres_database, monkeypatch, bought_from, multi, source, kept
):
    other = {'cart_mode': 'tariff_purchase', 'tariff_id': 1, 'period_days': 30, 'subscription_id': source}
    async with _shop(postgres_database, monkeypatch, tariff_id=None, cart=other) as shop:
        shop.c.state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))
        monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', multi)
        own = AsyncMock()
        monkeypatch.setattr(auto.user_cart_service, 'delete_subscription_cart', own)
        await shop.c.state.update_data(target_subscription_id=10, active_subscription_id=10)
        if bought_from == 'storefront':
            shown = await shop.press(telegram.select_tariff_period, 'tariff_period:1:30')
        else:  # корзину с экрана уже забрали, а эта сохранена позже: она клиенту ещё нужна
            mine = other | {'_cart_revision': 'older', 'total_price': 30000}
            shown = await shop.press(
                lambda callback, user, db, state: telegram.return_to_saved_tariff_cart(callback, state, user, db, mine),
                'return_to_saved_cart',
            )
        rows = shown.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard
        button = next(b.callback_data for row in rows for b in row if (b.callback_data or '').startswith('tariff_conf'))
        await shop.press(telegram.confirm_tariff_purchase, button)
        assert (await shop.state()).payments == 1
        assert shop.carts.cart is (other if kept else None)
        assert own.await_args_list == ([call(1, 10)] if multi and bought_from == 'storefront' else [])


async def test_new_payment_gets_all_the_delivery_attempts(monkeypatch):
    queue = retry.RemnaWaveRetryQueue()
    monkeypatch.setattr(retry, 'remnawave_retry_queue', queue)
    change = {'subscription_id': 1, 'user_id': 1, 'action': 'update'}
    await common.finish_paid_sync(AsyncMock(), None, change)
    queue._queue[0].attempts = 4  # панель уже давно не отвечает
    await common.finish_paid_sync(AsyncMock(), None, change | {'reset_traffic': True})
    (item,) = queue._queue
    assert (item.attempts, item.reset_traffic) == (0, True)


@pytest.mark.parametrize('flow', ['renewal', 'move to a tariff', 'instant switch', 'traffic'])
async def test_failure_before_the_payment_takes_no_money_and_says_so(postgres_database, monkeypatch, flow):
    boom = Mock(side_effect=RuntimeError('boom'))
    monkeypatch.setattr('app.services.tariff_switch_policy.lift_traffic_limit_after_switch', boom)
    for module, name in ((telegram, 'extend_subscription'), (traffic, 'add_subscription_traffic')):
        monkeypatch.setattr(module, name, boom)
    async with _shop(postgres_database, monkeypatch, tariff_id=None if flow == 'move to a tariff' else 1) as shop:
        before = await shop.state()
        pressed = await shop.press(*_confirm(flow, shop.c.end))
        boom.assert_called_once()
        assert await shop.state() == before
        assert 'ошибка' in pressed.message.edit_text.await_args.args[0].lower()
        pressed.message.answer.assert_not_awaited()


@pytest.mark.parametrize('counted', [True, False])
async def test_instant_switch_gives_the_new_limit_after_bought_traffic(postgres_database, monkeypatch, counted):
    async with _shop(postgres_database, monkeypatch) as shop:
        if counted:
            await shop.press(traffic.add_traffic, 'add_traffic_10_100')
        else:  # пакет есть, а учёт его ещё не принял: перенос идёт отдельной сессией и не должен ждать нашу
            shop.c.db.add(TrafficPurchase(subscription_id=10, traffic_gb=10, expires_at=shop.c.end))
            await shop.c.db.commit()
        paid = (await shop.state()).payments
        shop.used.used_traffic_bytes = shop.used.lifetime_used_traffic_bytes = 30 * 1024**3
        await asyncio.wait_for(shop.press(telegram.confirm_instant_switch, 'instant_sw_confirm:2:shown'), 15)
        after = await shop.state()
        # Пакет сохранился; 30 ГБ расхода сначала потратили его, поэтому остаток — новая база.
        assert (after.tariff, after.gb, after.payments) == (2, 210, paid + 1)
        async with AsyncSession(shop.c.db.bind) as db:
            account, _ = await load_account(db, 10)
            assert account.remaining_bytes(datetime.now(UTC)) == 200 * 1024**3


async def test_unlimited_tariff_brings_back_a_customer_without_traffic(monkeypatch):
    async with accounting_database(monkeypatch) as db:
        state = await initialize_account(
            db,
            1,
            TrafficAccount('123@2025-11-16T00:00:00+00:00', 100, 100, ()),
            strategy='NO_RESET',
            timezone='UTC',
            anchor=accounting.NOW,
            next_refresh_at=None,
        )
        state.phase, state.quota_disabled = 'ready', True
        sub = await db.get(Subscription, 1)
        sub.traffic_accounting_mode, sub.remnawave_id, sub.traffic_limit_gb, sub.status = 'managed', 123, 1, 'limited'
        await db.commit()
        panel = accounting.PanelDouble()
        panel.user = accounting.snapshot(used=100, lifetime=100, strategy='NO_RESET')
        panel.user.status = 'DISABLED'
        sub, _ = await lock_accounting_subscription(db, 1)
        sub.traffic_limit_gb = 0
        await change_managed_tariff_locked(
            db, sub, panel.user, operation_key='switch:1', reset_base=True, now=accounting.NOW
        )
        await db.commit()
        await deliver_account_projection(
            async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False), panel, 1, now=accounting.NOW
        )
        assert (panel.writes[-1]['status'].value, panel.writes[-1]['traffic_limit_bytes']) == ('ACTIVE', 0)
        await db.refresh(sub)
        assert sub.status == 'active'


@pytest.mark.parametrize('failure', ['rolled back', 'raised', 'no screen'])
@pytest.mark.parametrize('flow', ['renewal', 'move to a tariff', 'instant switch', 'traffic'])
async def test_panel_failure_after_payment_is_not_shown_as_an_error(postgres_database, monkeypatch, flow, failure):
    async def update_remnawave_user(db, *args, **kwargs):
        if failure == 'raised':
            raise RuntimeError('panel is down')
        await get_user_by_id(db, 1)  # так отвечает на отказ панели сам SubscriptionService: читает и откатывает
        await db.rollback()

    async with _shop(postgres_database, monkeypatch, tariff_id=None if flow == 'move to a tariff' else 1) as shop:
        for module in (telegram, traffic):
            monkeypatch.setattr(
                module,
                'SubscriptionService',
                lambda: AsyncMock(
                    update_remnawave_user=AsyncMock(
                        side_effect=None if failure == 'no screen' else update_remnawave_user
                    )
                ),
            )
        retry = Mock()
        monkeypatch.setattr('app.services.remnawave_retry_queue.remnawave_retry_queue.enqueue', retry)
        screen = AsyncMock(side_effect=ConnectionError('telegram timeout') if failure == 'no screen' else None)
        pressed = await shop.press(*_confirm(flow, shop.c.end), screen)
        screen.assert_awaited_once()  # второй вызов был бы экраном «ошибка» поверх оплаченной покупки
        shown = screen.await_args.args[0]
        assert 'успешно' in shown and 'Списано' in shown
        assert (await shop.state()).payments == 1
        assert pressed.message.answer.await_count == (failure == 'no screen')
        # Докупку повторяет воркер учёта; остальное — очередь, и оплаченный сброс трафика не теряется.
        if failure == 'no screen':
            retry.assert_not_called()
        elif flow != 'traffic':
            retry.assert_called_once()
            assert retry.call_args.kwargs['reset_traffic'] is True
