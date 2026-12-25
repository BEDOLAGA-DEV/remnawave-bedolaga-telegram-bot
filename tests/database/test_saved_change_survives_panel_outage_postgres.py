"""Once money or an entitlement is saved, a panel failure only delays its delivery."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, func, select

from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
from app.cabinet.routes.subscription_modules import daily, servers
from app.config import settings
from app.database.crud.user import get_user_by_id
from app.database.crud.yookassa import create_yookassa_payment
from app.database.models import (
    CasheraSubscription,
    LavaSubscription,
    PlategaSubscription,
    PromoCode,
    ServerSquad,
    Subscription,
    SubscriptionServer,
    Tariff,
    Transaction,
    User,
)
from app.handlers import menu, simple_subscription, stars_payments
from app.handlers.admin import users as admin_users
from app.handlers.subscription import countries, devices, tariff_purchase
from app.localization.texts import get_texts
from app.services import (
    daily_subscription_service as nightly,
    remnawave_retry_queue as retry,
    subscription_auto_purchase_service as auto,
)
from app.services.payment.cashera import CasheraPaymentMixin
from app.services.payment.lava import LavaPaymentMixin
from app.services.payment.platega import PlategaPaymentMixin
from app.services.payment_service import PaymentService
from app.services.promocode_service import PromoCodeService
from app.services.subscription_service import SubscriptionService
from app.services.traffic_accounting import AccountingConflict
from app.services.wheel_service import FortuneWheelService
from app.webapi.routes import miniapp, subscriptions as api
from app.webapi.schemas.miniapp import MiniAppDailySubscriptionToggleRequest
from app.webapi.schemas.subscriptions import SubscriptionDevicesRequest, SubscriptionTrafficRequest
from tests.database.test_site_payment_survives_panel_outage_postgres import customer


pytestmark = pytest.mark.postgres

OUTAGES = ['answers nothing', 'raises']


def _outage(monkeypatch, kind):
    """`customer` already refuses for real (rollback and None); a managed account raises instead."""
    if kind == 'raises':
        for name in ('create_remnawave_user', 'update_remnawave_user'):
            monkeypatch.setattr(SubscriptionService, name, AsyncMock(side_effect=AccountingConflict('migration')))


def _tap(data, message_id=5):
    callback = MagicMock(data=data, answer=AsyncMock(), bot=AsyncMock())
    callback.message.message_id = message_id
    callback.message.edit_text = AsyncMock()
    callback.message.answer = AsyncMock()
    return callback


def _state(**data):
    state = AsyncMock()
    state.get_data.return_value = data
    state.get_state.return_value = None
    return state


def _shown(callback):
    calls = callback.message.edit_text.await_args_list + callback.answer.await_args_list
    return [str(call.args[0] if call.args else call.kwargs.get('text', '')) for call in calls]


async def _edit(shop, model, key, **values):
    async with shop.maker() as db:
        row = await db.get(model, key)
        for name, value in values.items():
            setattr(row, name, value)
        await db.commit()


async def _payments(shop):
    async with shop.maker() as db:
        rows = (await db.scalars(select(Transaction).where(Transaction.amount_kopeks != 0))).all()
        spent = 100000 - (await db.get(User, 1)).balance_kopeks
        return len(rows), spent, sum(abs(row.amount_kopeks) for row in rows)


def _queued():
    return [(item.subscription_id, item.action, item.reset_traffic) for item in retry.remnawave_retry_queue._queue]


async def _site(shop, router, path, **kwargs):
    async with shop.maker() as db:
        app = FastAPI()
        app.include_router(router)
        user = await get_user_by_id(db, 1)
        app.dependency_overrides[get_current_cabinet_user] = lambda: user
        app.dependency_overrides[get_cabinet_db] = lambda: db
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            return await client.post(path, **kwargs)


# --- devices -------------------------------------------------------------------------------------


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize(
    ('handler', 'data'),
    [('confirm_add_devices', 'add_devices_1'), ('execute_change_devices', 'change_devices_confirm_2')],
)
async def test_bot_devices(postgres_database, monkeypatch, handler, data, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        _outage(monkeypatch, outage)
        callback = _tap(data)
        async with shop.maker() as db:
            await getattr(devices, handler)(callback, await get_user_by_id(db, 1), db, _state())
        assert get_texts('ru').ERROR not in _shown(callback)
        count, spent, recorded = await _payments(shop)
        assert (count, spent) == (1, recorded)
        assert spent > 0
        async with shop.maker() as db:
            assert (await db.get(Subscription, 1)).device_limit == 2
        assert _queued() == [(1, 'update', False)]


async def test_two_taps_on_one_add_devices_message_buy_once(postgres_database, monkeypatch):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:

        async def tap():
            async with shop.maker() as db:
                await devices.confirm_add_devices(_tap('add_devices_1'), await get_user_by_id(db, 1), db, _state())

        await asyncio.gather(tap(), tap())
        assert (await _payments(shop))[0] == 1
        async with shop.maker() as db:
            assert (await db.get(Subscription, 1)).device_limit == 2


DEVICE_CART = {
    'cart_mode': 'add_devices',
    'subscription_id': 1,
    'tariff_id': 7,
    'devices_to_add': 1,
    'price_kopeks': 10000,
    'description': 'saved',
}


@pytest.mark.parametrize('surface', ['bot add', 'bot change', 'site', 'site, new page', 'app', 'saved cart'])
async def test_recurring_bindings_follow_the_new_device_price(postgres_database, monkeypatch, surface):
    """Every surface treats a binding with the old amount as the site does when devices are removed."""
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        seen = []

        async def stage(db, subscription_id, *, reason):
            seen.append(('stage', subscription_id, reason))

        async def sync(db, subscription_id):
            seen.append(('sync', subscription_id))

        monkeypatch.setattr('app.services.cispay_recurrent_guard.stage_cispay_cancellation', stage)
        monkeypatch.setattr('app.services.recurrent_amount.sync_recurrent_bindings_after_price_change', sync)
        if surface.startswith('bot'):
            handler, data = {
                'bot add': (devices.confirm_add_devices, 'add_devices_1'),
                'bot change': (devices.execute_change_devices, 'change_devices_confirm_2'),
            }[surface]
            async with shop.maker() as db:
                await handler(_tap(data), await get_user_by_id(db, 1), db, _state())
        elif surface == 'saved cart':
            monkeypatch.setattr(auto.user_cart_service, 'delete_processed_cart', AsyncMock(return_value=True))
            async with shop.maker() as db:
                assert await auto._process_single_cart(db, await get_user_by_id(db, 1), DEVICE_CART) is True
        elif surface == 'app':
            body = miniapp.MiniAppSubscriptionDevicesUpdateRequest(initData='x', devices=2)
            await shop.pay(miniapp.update_subscription_devices_endpoint, body)
        else:
            path = '/devices' if surface == 'site' else '/devices/purchase'
            assert (await shop.pay(path, {'devices': 1})).status_code == 200
        assert seen == [('stage', 1, 'price_changed'), ('sync', 1)]


# --- servers -------------------------------------------------------------------------------------


@asynccontextmanager
async def _server_shop(postgres_database, monkeypatch):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
        monkeypatch.setattr(countries, 'save_subscription_checkout_draft', AsyncMock())
        offered = [
            {'uuid': uuid, 'name': uuid, 'price_kopeks': price, 'is_available': True}
            for uuid, price in (('test-squad', 0), ('paid-squad', 9000))
        ]
        monkeypatch.setattr(countries, '_get_available_countries', AsyncMock(return_value=offered))
        async with shop.maker() as db:
            for row in offered:
                squad = ServerSquad(squad_uuid=row['uuid'], display_name=row['name'], price_kopeks=row['price_kopeks'])
                db.add(squad)
            (await db.get(Subscription, 1)).tariff_id = None
            await db.commit()

        async def buy(surface):
            if surface == 'site':
                reply = await _site(
                    shop, servers.router, '/countries', json={'countries': ['test-squad', 'paid-squad']}
                )
                assert reply.status_code == 200, reply.text
                return None
            callback = _tap('countries_apply')
            async with shop.maker() as db:
                chosen = _state(countries=['test-squad', 'paid-squad'])
                await countries.apply_countries_changes(callback, await get_user_by_id(db, 1), db, chosen)
            assert get_texts('ru').ERROR not in _shown(callback)
            return callback

        shop.buy = buy
        yield shop


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize('surface', ['bot', 'site'])
async def test_servers(postgres_database, monkeypatch, surface, outage):
    async with _server_shop(postgres_database, monkeypatch) as shop:
        _outage(monkeypatch, outage)
        await shop.buy(surface)
        count, spent, recorded = await _payments(shop)
        assert (count, spent) == (1, recorded)
        async with shop.maker() as db:
            assert (await db.get(Subscription, 1)).connected_squads == ['test-squad', 'paid-squad']
        assert _queued() == [(1, 'update', False)]


@pytest.mark.parametrize('surfaces', [('bot', 'bot'), ('site', 'site'), ('bot', 'site')], ids='+'.join)
async def test_the_same_server_bought_twice_at_once_is_charged_once(postgres_database, monkeypatch, surfaces):
    async with _server_shop(postgres_database, monkeypatch) as shop:
        await asyncio.gather(*(shop.buy(surface) for surface in surfaces))
        assert (await _payments(shop))[0] == 1
        async with shop.maker() as db:
            assert await db.scalar(select(func.count()).select_from(SubscriptionServer)) == 1


# --- daily tariffs -------------------------------------------------------------------------------


async def _make_daily(shop, **subscription):
    await _edit(shop, Tariff, 7, is_daily=True, daily_price_kopeks=1000, period_prices={})
    if subscription:
        await _edit(shop, Subscription, 1, **subscription)


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize('surface', ['site', 'app'])
async def test_daily_resume_keeps_the_paid_traffic_reset(postgres_database, monkeypatch, surface, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', True)
        yesterday = datetime.now(UTC) - timedelta(days=1)
        await _make_daily(shop, status='disabled', end_date=yesterday)
        _outage(monkeypatch, outage)
        if surface == 'site':
            reply = await _site(shop, daily.router, '/pause', params={'paused': False})
            assert reply.status_code == 200, reply.text
        else:
            body = MiniAppDailySubscriptionToggleRequest(init_data='x', subscription_id=1)
            assert (await shop.pay(miniapp.toggle_daily_subscription_pause_endpoint, body)).success is True
        assert (await _payments(shop))[:2] == (1, 1000)
        assert _queued() == [(1, 'update', True)]


@pytest.mark.parametrize('outage', OUTAGES)
async def test_daily_tariff_from_a_saved_cart(postgres_database, monkeypatch, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        await _make_daily(shop, status='expired', end_date=datetime.now(UTC) - timedelta(days=1))
        _outage(monkeypatch, outage)
        monkeypatch.setattr(auto.user_cart_service, 'delete_processed_cart', AsyncMock(return_value=True))
        monkeypatch.setattr(auto, '_delete_cart_for_subscription', AsyncMock())
        cart = {'cart_mode': 'daily_tariff_purchase', 'tariff_id': 7, 'subscription_id': 1, 'daily_price_kopeks': 1000}
        async with shop.maker() as db:
            assert await auto._auto_purchase_daily_tariff(db, await get_user_by_id(db, 1), cart) is True
        assert (await _payments(shop))[:2] == (1, 1000)
        assert _queued() == [(1, 'update', True)]


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize('action', ['purchase', 'switch'])
async def test_daily_tariff_in_the_bot(postgres_database, monkeypatch, action, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        await _edit(shop, Tariff, 8, is_daily=True, daily_price_kopeks=1000, period_prices={})
        if action == 'purchase':
            await _edit(shop, Subscription, 1, status='expired', end_date=datetime.now(UTC) - timedelta(days=1))
        _outage(monkeypatch, outage)
        monkeypatch.setattr(tariff_purchase, 'mutate_fsm_if_current', AsyncMock(return_value=True))
        handler, data = {
            'purchase': (tariff_purchase.confirm_daily_tariff_purchase, 'daily_tariff_confirm:8'),
            'switch': (tariff_purchase.confirm_daily_tariff_switch, 'daily_tariff_switch_confirm:8'),
        }[action]
        callback = _tap(data)
        async with shop.maker() as db:
            await handler(callback, await get_user_by_id(db, 1), db, _state())
        if action == 'switch':  # the first tap shows the terms, the button under them confirms
            keyboard = callback.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard
            buttons = [button.callback_data for row in keyboard for button in row]
            callback = _tap(next(item for item in buttons if item.startswith(data)))
            async with shop.maker() as db:
                await handler(callback, await get_user_by_id(db, 1), db, _state())
        shown = _shown(callback)
        assert get_texts('ru').t('TARIFF_PURCHASE_ERROR') not in shown, shown
        assert (await _payments(shop))[:2] == (1, 1000), shown
        assert [row[:2] for row in _queued()] == [(1, 'update')]
        assert _queued()[0][2] is True


# --- purchases that create the subscription ------------------------------------------------------


async def _without_subscription(shop):
    async with shop.maker() as db:
        await db.execute(delete(Subscription))
        await db.commit()


@pytest.mark.parametrize('outage', OUTAGES)
async def test_quick_activation_from_the_menu(postgres_database, monkeypatch, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
        await _without_subscription(shop)
        async with shop.maker() as db:
            db.add(ServerSquad(squad_uuid='test-squad', display_name='Free', price_kopeks=0))
            await db.commit()
        _outage(monkeypatch, outage)
        callback = _tap('activate_button')
        async with shop.maker() as db:
            await menu.handle_activate_button(callback, await get_user_by_id(db, 1), db)
        assert get_texts('ru').t('ACTIVATION_ERROR') not in _shown(callback)
        count, spent, recorded = await _payments(shop)
        assert (count, spent) == (1, recorded), _shown(callback)
        async with shop.maker() as db:
            sub = await db.scalar(select(Subscription))
        assert _queued() == [(sub.id, 'update', False)]


@pytest.mark.parametrize('outage', OUTAGES)
async def test_trial_paid_with_stars(postgres_database, monkeypatch, outage):
    async with customer(postgres_database, monkeypatch, multi=True, known_to_panel=False) as shop:
        await _edit(shop, Subscription, 1, status='pending', is_trial=True)
        _outage(monkeypatch, outage)
        message = MagicMock(answer=AsyncMock(), bot=AsyncMock())
        async with shop.maker() as db:
            user, texts = await get_user_by_id(db, 1), get_texts('ru')
            assert await stars_payments._handle_trial_payment(message, db, user, 10, 'trial_1', texts) is True
        assert message.answer.await_args.args[0] != get_texts('ru').t('STARS_TRIAL_ACTIVATION_ERROR')
        async with shop.maker() as db:
            assert (await db.get(Subscription, 1)).status in ('active', 'trial')
        assert _queued() == [(1, 'create', False)]


# --- token API and the administrator --------------------------------------------------------------


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize('action', ['traffic', 'devices'])
async def test_token_api(postgres_database, monkeypatch, action, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        monkeypatch.setattr('app.services.traffic_purchase_service.prepare_traffic_purchase', _no_accounting)
        _outage(monkeypatch, outage)
        async with shop.maker() as db:
            if action == 'traffic':
                answer = await api.add_subscription_traffic_endpoint(1, SubscriptionTrafficRequest(gb=10), None, db)
                assert answer.traffic_limit_gb == 110
            else:
                answer = await api.add_subscription_devices_endpoint(1, SubscriptionDevicesRequest(devices=1), None, db)
                assert answer.device_limit == 2
        assert _queued() == [(1, 'update', False)]


@pytest.mark.parametrize('outage', OUTAGES)
async def test_app_change_leaves_the_rows_readable(postgres_database, monkeypatch, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        _outage(monkeypatch, outage)
        async with shop.maker() as db:
            user, sub = await get_user_by_id(db, 1), await db.get(Subscription, 1)
            await miniapp._push_subscription_update_or_enqueue(db, sub, user_id=user.id)
            assert (user.language, sub.device_limit) == ('ru', 1)  # the notification reads them next
        assert _queued() == [(1, 'update', False)]


async def _no_accounting(db, subscription, *args, **kwargs):
    return subscription, None


ADMIN = {
    'days': (admin_users._extend_subscription_by_days, (1, 5, 99)),
    'traffic': (admin_users._add_subscription_traffic, (1, 10, 99)),
    'activation': (admin_users._activate_user_subscription, (1, 99)),
    'type': (admin_users._change_subscription_type, (1, 'trial', 99)),
    'trial': (admin_users._grant_trial_subscription, (1, 99)),
    'paid': (admin_users._grant_paid_subscription, (1, 30, 99)),
}


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize('action', ADMIN)
async def test_administrator_change(postgres_database, monkeypatch, action, outage):
    change, arguments = ADMIN[action]
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        monkeypatch.setattr('app.services.traffic_purchase_service.prepare_traffic_purchase', _no_accounting)
        if action in ('trial', 'paid'):
            await _without_subscription(shop)
        _outage(monkeypatch, outage)
        async with shop.maker() as db:
            assert await change(db, *arguments) is True
        assert [row[1:] for row in _queued()] == [('update', False)]


@pytest.mark.parametrize('outage', OUTAGES)
async def test_administrator_changes_the_tariff(postgres_database, monkeypatch, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        monkeypatch.setattr('app.services.traffic_purchase_service.prepare_user_tariff_switch', _no_accounting)
        _outage(monkeypatch, outage)
        callback = _tap('admin_sub_tariff_confirm_8_1')
        async with shop.maker() as db:
            await unwrap(admin_users.confirm_admin_tariff_change)(callback, await get_user_by_id(db, 1), db)
        assert 'Bigger' in ' '.join(_shown(callback)), _shown(callback)
        async with shop.maker() as db:
            assert (await db.get(Subscription, 1)).tariff_id == 8
        assert _queued() == [(1, 'update', True)]


# --- payment providers ---------------------------------------------------------------------------


def _binding(provider):
    common = {'user_id': 1, 'subscription_id': 1, 'tariff_id': 7, 'charge_days': 30, 'amount_kopeks': 30000}
    if provider == 'platega':
        return PlategaSubscription(platega_subscription_id='bound', interval=3, status='ACTIVE', **common)
    if provider == 'lava':
        return LavaSubscription(lava_product_id='product', order_id='bound', status='ACTIVE', **common)
    return CasheraSubscription(
        cashera_subscription_uuid='bound', external_id='bound', interval='monthly', status='ACTIVE', **common
    )


async def _charge(provider, db):
    if provider == 'platega':
        payload = {'Status': 'CONFIRMED', 'Id': 'charge', 'SubscriptionId': 'bound'}
        return await PlategaPaymentMixin().process_platega_subscription_callback(db, payload)
    if provider == 'lava':
        payload = {'order_id': 'bound', 'invoice_id': 'charge', 'status': 'success', 'amount': '300.00'}
        return await LavaPaymentMixin().process_lava_subscription_callback(db, payload)
    record = await db.scalar(select(CasheraSubscription))
    charge = {'status': 'paid', 'uuid': 'charge', 'amount': 30000}
    return await CasheraPaymentMixin()._apply_cashera_charge(db, record, charge, source='webhook')


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize('provider', ['platega', 'lava', 'cashera'])
async def test_recurring_charge_keeps_the_paid_traffic_reset(postgres_database, monkeypatch, provider, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        _outage(monkeypatch, outage)
        async with shop.maker() as db:
            db.add(_binding(provider))
            await db.commit()
        async with shop.maker() as db:
            await _charge(provider, db)
        async with shop.maker() as db:
            assert (await db.get(Subscription, 1)).end_date > datetime.now(UTC) + timedelta(days=58)
            assert len((await db.scalars(select(Transaction))).all()) == 1
        assert _queued() == [(1, 'update', True)]


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize('kind', ['trial', 'simple_subscription_purchase'])
async def test_subscription_paid_through_yookassa(postgres_database, monkeypatch, kind, outage):
    async with customer(postgres_database, monkeypatch, known_to_panel=False) as shop:
        await _edit(shop, Subscription, 1, status='pending', is_trial=kind == 'trial')
        _outage(monkeypatch, outage)
        metadata = (
            {'type': 'trial', 'subscription_id': '1'}
            if kind == 'trial'
            else {'payment_purpose': kind, 'subscription_period': '30', 'order_id': '1'}
        )
        bot = AsyncMock()
        service = PaymentService.__new__(PaymentService)
        service.bot, service.nalogo_service, service.yookassa_service = bot, None, None
        async with shop.maker() as db:
            payment = await create_yookassa_payment(
                db,
                user_id=1,
                yookassa_payment_id='masked-payment',
                amount_kopeks=30000,
                currency='RUB',
                description='Test',
                status='succeeded',
                metadata_json=metadata,
            )
            payment.is_paid = True
            await db.commit()
            assert await service._process_successful_yookassa_payment(db, payment) is True
        bot.send_message.assert_awaited()  # the customer is told that the subscription is active
        async with shop.maker() as db:
            assert (await db.get(Subscription, 1)).status in ('active', 'trial')
        assert _queued() == [(1, 'create', False)]


# --- bonuses -------------------------------------------------------------------------------------


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize('code', ['balance_and_days', 'subscription_days'])
async def test_promo_code_gives_every_bonus(postgres_database, monkeypatch, code, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        _outage(monkeypatch, outage)
        async with shop.maker() as db:
            bonus = 5000 if code == 'balance_and_days' else 0
            db.add(
                PromoCode(
                    code='GIFT', type=code, subscription_days=5, balance_bonus_kopeks=bonus, max_uses=1, is_active=True
                )
            )
            await db.commit()
        async with shop.maker() as db:
            answer = await PromoCodeService().activate_promocode(db, 1, 'GIFT')
        assert answer['success'] is True, answer
        async with shop.maker() as db:
            assert (await db.get(User, 1)).balance_kopeks == 100000 + bonus
            assert (await db.get(Subscription, 1)).end_date > datetime.now(UTC) + timedelta(days=34)
        assert _queued() == [(1, 'update', False)]


@pytest.mark.parametrize('outage', OUTAGES)
async def test_wheel_days_are_delivered_later(postgres_database, monkeypatch, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        _outage(monkeypatch, outage)
        monkeypatch.setattr('app.database.database.AsyncSessionLocal', shop.maker)
        user, prize = SimpleNamespace(id=1), SimpleNamespace(prize_type='subscription_days')
        await FortuneWheelService()._sync_subscription_after_spin(user, prize)
        assert _queued() == [(1, 'update', False)]


# --- the nightly daily charge --------------------------------------------------------------------


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize('job', ['charges', 'disabled', 'expired'])
async def test_one_failed_delivery_does_not_stop_the_other_daily_charges(postgres_database, monkeypatch, job, outage):
    async with customer(postgres_database, monkeypatch, multi=True) as shop:
        yesterday = datetime.now(UTC) - timedelta(days=2)
        await _make_daily(
            shop,
            status={'charges': 'active'}.get(job, job),
            end_date=yesterday,
            last_daily_charge_at=yesterday,
        )
        async with shop.maker() as db:
            for number in (2, 3):
                db.add(User(id=number, telegram_id=100 + number, language='ru', status='active', balance_kopeks=100000))
            await db.flush()
            first = await db.get(Subscription, 1)
            for number in (2, 3):
                db.add(
                    Subscription(
                        id=number,
                        user_id=number,
                        tariff_id=7,
                        status=first.status,
                        is_trial=False,
                        start_date=first.start_date,
                        end_date=yesterday,
                        last_daily_charge_at=yesterday,
                        traffic_limit_gb=100,
                        device_limit=1,
                        connected_squads=['test-squad'],
                        remnawave_id=9001 + number,
                        remnawave_short_id=f'short{number}',
                    )
                )
            await db.commit()
        _outage(monkeypatch, outage)
        monkeypatch.setattr(nightly, 'AsyncSessionLocal', shop.maker)
        service = nightly.DailySubscriptionService()
        service.set_bot(AsyncMock())
        told = AsyncMock()
        monkeypatch.setattr(nightly.notification_delivery_service, 'notify_daily_debit', told)
        stats = await (service.process_daily_charges() if job == 'charges' else service.process_auto_resume())
        assert stats['errors'] == 0
        assert stats[{'charges': 'charged', 'disabled': 'resumed', 'expired': 'recovered'}[job]] == 3
        assert told.await_count == 3
        async with shop.maker() as db:
            assert {user.balance_kopeks for user in await db.scalars(select(User))} == {99000}
        assert [row[:2] for row in _queued()] == [(1, 'update'), (2, 'update'), (3, 'update')]


@pytest.mark.parametrize('outage', OUTAGES)
async def test_traffic_from_a_saved_cart(postgres_database, monkeypatch, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        monkeypatch.setattr('app.services.traffic_purchase_service.prepare_traffic_purchase', _no_accounting)
        _outage(monkeypatch, outage)
        monkeypatch.setattr(auto.user_cart_service, 'delete_processed_cart', AsyncMock(return_value=True))
        cart = {'cart_mode': 'add_traffic', 'subscription_id': 1, 'traffic_gb': 10, 'price_kopeks': 5000}
        async with shop.maker() as db:
            assert await auto._auto_add_traffic(db, await get_user_by_id(db, 1), cart) is True
        assert (await _payments(shop))[0] == 1
        assert _queued() == [(1, 'update', False)]


@pytest.mark.parametrize('outage', OUTAGES)
@pytest.mark.parametrize(
    'flow', ['confirm_simple_subscription_purchase', 'handle_simple_subscription_pay_with_balance']
)
async def test_simple_purchase(postgres_database, monkeypatch, flow, outage):
    async with customer(postgres_database, monkeypatch, multi=False) as shop:
        monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
        monkeypatch.setattr(settings, 'SIMPLE_SUBSCRIPTION_ENABLED', True)
        squad, price = AsyncMock(return_value='test-squad'), AsyncMock(return_value=(300, {}))
        monkeypatch.setattr(simple_subscription, '_ensure_simple_subscription_squad_uuid', squad)
        monkeypatch.setattr(simple_subscription, '_calculate_simple_subscription_price', price)
        await _edit(shop, Subscription, 1, status='expired', end_date=datetime.now(UTC) - timedelta(days=1))
        _outage(monkeypatch, outage)
        params = {'period_days': 30, 'traffic_limit_gb': 100, 'device_limit': 1, 'squad_uuid': 'test-squad'}
        callback = _tap('simple')
        async with shop.maker() as db:
            state = _state(subscription_params=params)
            await getattr(simple_subscription, flow)(callback, await get_user_by_id(db, 1), state, db)
        assert get_texts('ru').t('SUBSCRIPTION_UI_ACTIVATED_TITLE') in ' '.join(_shown(callback)), _shown(callback)
        assert (await _payments(shop))[:2] == (1, 300)
        assert _queued() == [(1, 'update', True)]
