"""На любом пути смены тарифа человек платит не больше чем за докупленные устройства.

Включённые в прежний тариф устройства на новом платными не становятся (решение владельца
24.12.2026). Каждый путь проверяется целиком: лимит, списание и цена следующего продления.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.cabinet.routes.subscription_modules import purchase as cabinet_purchase, tariff_switch as cabinet_switch
from app.cabinet.schemas.subscription import TariffPurchaseRequest
from app.config import settings
from app.database.crud.user import get_user_by_id
from app.database.models import Base, Subscription, Tariff, Transaction, User
from app.handlers.subscription import tariff_purchase as tp
from app.localization.texts import get_texts
from app.services import subscription_auto_purchase_service as auto
from app.services.pricing_engine import PricingEngine, pricing_engine
from app.services.subscription_service import SubscriptionService
from app.webapi.routes import miniapp
from app.webapi.schemas.miniapp import MiniAppTariffPurchaseRequest, MiniAppTariffSwitchRequest
from tests.fixtures.postgres_db import postgres_session


pytestmark = [pytest.mark.asyncio, pytest.mark.postgres]

BALANCE = 1_000_000
# (включено в старый, докуплено, включено в новый, лимит после смены)
CASES = [(5, 0, 1, 1), (5, 1, 1, 2), (2, 1, 4, 4), (1, 3, 2, 4)]


def _callback(data: str) -> SimpleNamespace:
    return SimpleNamespace(
        data=data, answer=AsyncMock(), bot=None, message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock())
    )


def _state(**data) -> AsyncMock:
    state = AsyncMock()
    state.get_state.return_value = None
    state.get_data.return_value = {'active_subscription_id': 10, 'current_tariff_id': 1, 'remaining_days': 10, **data}
    return state


async def _shown_switch(handler, data, db, user) -> tuple[str, str]:
    """Текст экрана и callback его кнопки подтверждения."""
    screen = _callback(data)
    await handler(screen, user, db, _state())
    shown = screen.message.edit_text.await_args
    return shown.args[0], shown.kwargs['reply_markup'].inline_keyboard[0][0].callback_data


async def bot_instant(db, user):
    shown, button = await _shown_switch(tp.preview_instant_switch, 'instant_sw_preview:2', db, user)
    await tp.confirm_instant_switch(_callback(button), user, db, _state())
    return shown


async def bot_period(db, user):
    screen = _callback('tariff_sw_period:2:30')
    await tp.select_tariff_switch_period(screen, user, db, _state())
    confirm = screen.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
    await tp.confirm_tariff_switch(_callback(confirm), user, db, _state())
    return screen.message.edit_text.await_args.args[0]


async def bot_daily(db, user):
    shown, button = await _shown_switch(tp.select_tariff_switch, 'tariff_sw_select:2', db, user)
    await tp.confirm_daily_tariff_switch(_callback(button), user, db, _state())
    return shown


async def bot_buy_daily(db, user):
    await tp.confirm_daily_tariff_purchase(_callback('daily_tariff_confirm:2'), user, db, _state())


async def auto_period(db, user):
    cart = {'cart_mode': 'tariff_purchase', 'tariff_id': 2, 'period_days': 30, 'subscription_id': 10}
    assert await auto._auto_purchase_tariff(db, user, {**cart, 'tariff_checkout_id': 'c-1'})


async def auto_daily(db, user):
    cart = {'cart_mode': 'daily_tariff_purchase', 'tariff_id': 2, 'subscription_id': 10}
    assert await auto._auto_purchase_daily_tariff(db, user, cart)


async def _cabinet_switch(db, user):
    request = TariffPurchaseRequest(tariff_id=2, period_days=30)
    preview = await cabinet_switch.preview_tariff_switch(request, user, db, None)
    result = await cabinet_switch.switch_tariff(request, user, db, None)
    assert preview['upgrade_cost_kopeks'] == result['charged_kopeks']
    return preview


async def _miniapp_switch(db, user):
    request = MiniAppTariffSwitchRequest(init_data='x', tariff_id=2, subscriptionId=10)
    preview = await miniapp.preview_tariff_switch_endpoint(request, db)
    result = await miniapp.switch_tariff_endpoint(request, db)
    assert preview.upgrade_cost_kopeks == result.charged_kopeks
    return preview.model_dump()


async def cabinet_buy(db, user):
    await cabinet_purchase.purchase_tariff(TariffPurchaseRequest(tariff_id=2, period_days=30), user, db)


async def cabinet_buy_daily(db, user):
    await cabinet_purchase.purchase_tariff(TariffPurchaseRequest(tariff_id=2, period_days=1), user, db)


async def miniapp_buy(db, user):
    await miniapp.purchase_tariff_endpoint(MiniAppTariffPurchaseRequest(initData='x', tariffId=2, periodDays=30), db)


async def miniapp_buy_daily(db, user):
    await miniapp.purchase_tariff_endpoint(MiniAppTariffPurchaseRequest(initData='x', tariffId=2, periodDays=1), db)


# путь: (действие, старый тариф, новый тариф, что покупает смена)
PATHS = {
    'bot instant': (bot_instant, 'period', 'period', None),
    'bot instant to daily': (bot_instant, 'period', 'daily', 'day'),
    'bot instant from daily': (bot_instant, 'daily', 'period', 'period'),
    'bot new period': (bot_period, 'period', 'period', 'period'),
    'bot legacy to period': (bot_period, 'legacy', 'period', 'period'),
    'bot to daily': (bot_daily, 'period', 'daily', 'day'),
    'bot legacy to daily': (bot_daily, 'legacy', 'daily', 'day'),
    'bot buys daily': (bot_buy_daily, 'period', 'daily', 'day'),
    'auto period': (auto_period, 'period', 'period', 'period'),
    'auto legacy to period': (auto_period, 'legacy', 'period', 'period'),
    'auto period from daily': (auto_period, 'daily', 'period', 'period'),
    'auto daily': (auto_daily, 'period', 'daily', 'day'),
    'cabinet switch': (_cabinet_switch, 'period', 'period', None),
    'cabinet switch to daily': (_cabinet_switch, 'period', 'daily', 'day'),
    'cabinet switch from daily': (_cabinet_switch, 'daily', 'period', 'period'),
    'cabinet buys': (cabinet_buy, 'period', 'period', 'period'),
    'cabinet buys from daily': (cabinet_buy, 'daily', 'period', 'period'),
    'cabinet buys daily': (cabinet_buy_daily, 'period', 'daily', 'day'),
    'miniapp switch': (_miniapp_switch, 'period', 'period', None),
    'miniapp switch to daily': (_miniapp_switch, 'period', 'daily', 'day'),
    'miniapp switch from daily': (_miniapp_switch, 'daily', 'period', 'period'),
    'miniapp buys': (miniapp_buy, 'period', 'period', 'period'),
    'miniapp buys from daily': (miniapp_buy, 'daily', 'period', 'period'),
    'miniapp buys daily': (miniapp_buy_daily, 'period', 'daily', 'day'),
}


def _quiet(monkeypatch):
    for name, value in {
        'SALES_MODE': 'tariffs',
        'MULTI_TARIFF_ENABLED': False,
        'ADMIN_NOTIFICATIONS_ENABLED': False,
        'TARIFF_SWITCH_UPGRADE_ENABLED': True,
        'TARIFF_SWITCH_DOWNGRADE_ENABLED': True,
        'TARIFF_SWITCH_RESET_FREE_DAYS': False,
        'MAX_DEVICES_LIMIT': 20,
    }.items():
        monkeypatch.setattr(settings, name, value)
    panel_user = SimpleNamespace(id=1)
    for name in ('update_remnawave_user', 'create_remnawave_user', 'sync_remnawave_user'):
        monkeypatch.setattr(SubscriptionService, name, AsyncMock(return_value=panel_user))
    for module in (tp, auto, cabinet_switch, cabinet_purchase, miniapp):
        monkeypatch.setattr(module, 'finish_paid_sync', AsyncMock(), raising=False)
    monkeypatch.setattr(tp, 'should_create_panel_account', AsyncMock(return_value=False))
    monkeypatch.setattr(tp, '_reject_unavailable_checkout_squads', AsyncMock(return_value=False))
    monkeypatch.setattr(auto, '_reject_unavailable_saved_squads', AsyncMock(return_value=False))
    monkeypatch.setattr(auto, '_delete_cart_for_subscription', AsyncMock())
    monkeypatch.setattr(auto, 'clear_subscription_checkout_draft', AsyncMock())
    monkeypatch.setattr('app.services.checkout_squad_validation.validate_checkout_squads', AsyncMock())
    monkeypatch.setattr('app.services.yandex_offline_conv_service.store_cid_only', AsyncMock())
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr('app.services.subscription_renewal_service.with_admin_notification_service', AsyncMock())
    monkeypatch.setattr(tp.AdminNotificationService, 'send_subscription_purchase_notification', AsyncMock())


@asynccontextmanager
async def _shop(dsn, monkeypatch, *, source: str, target: str, included: int, bought: int, new_included: int):
    _quiet(monkeypatch)
    monkeypatch.setattr(settings, 'DEFAULT_DEVICE_LIMIT', included if source == 'legacy' else 1)
    now = datetime.now(UTC)

    def tariff(tariff_id: int, kind: str, devices: int, price: int) -> Tariff:
        daily = kind == 'daily'
        return Tariff(
            id=tariff_id,
            name=f'T{tariff_id}',
            is_active=True,
            traffic_limit_gb=100,
            device_limit=devices,
            device_price_kopeks=3000,
            is_daily=daily,
            daily_price_kopeks=1000 if daily else 0,
            period_prices={} if daily else {'30': price},
            allowed_squads=['squad'],
        )

    async with postgres_session(dsn, list(Base.metadata.sorted_tables)) as db:
        db.add_all(
            [
                User(id=1, telegram_id=101, language='ru', status='active', balance_kopeks=BALANCE),
                tariff(1, source, included, 30000),
                tariff(2, target, new_included, 60000),
            ]
        )
        await db.flush()
        db.add(
            Subscription(
                id=10,
                user_id=1,
                tariff_id=None if source == 'legacy' else 1,
                remnawave_short_id='t-10',
                status='active',
                is_trial=False,
                start_date=now - timedelta(days=20),
                # Суточная ждёт списания: срок уже прошёл, но подписка не истекла.
                end_date=now + (timedelta(minutes=-5) if source == 'daily' else timedelta(days=10, hours=1)),
                traffic_limit_gb=100,
                device_limit=included + bought,
                connected_squads=['squad'],
            )
        )
        await db.commit()
        maker = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        async with maker() as session:
            user = await get_user_by_id(session, 1)
            monkeypatch.setattr(miniapp, '_authorize_miniapp_user', AsyncMock(return_value=user))
            yield session, user, maker


@pytest.mark.parametrize('case', CASES, ids=lambda case: '-'.join(map(str, case)))
@pytest.mark.parametrize('path', PATHS)
async def test_switch_and_renewal_bill_only_bought_devices(postgres_database, monkeypatch, path, case):
    act, source, target, buys = PATHS[path]
    included, bought, new_included, expected = case
    async with _shop(
        postgres_database,
        monkeypatch,
        source=source,
        target=target,
        included=included,
        bought=bought,
        new_included=new_included,
    ) as (session, user, maker):
        shown = await act(session, user)
        await session.commit()

        async with maker() as db:
            user = await get_user_by_id(db, 1)
            sub = user.subscriptions[0]
            extra = PricingEngine.extra_devices(sub.tariff, sub.device_limit)
            assert (sub.tariff_id, sub.device_limit) == (2, expected)
            assert extra <= bought
            if source == 'daily':
                assert abs(sub.end_date - datetime.now(UTC) - timedelta(days=30)) < timedelta(minutes=1)
                assert sub.last_daily_charge_at is None and not sub.is_daily_paused

            # Списано: цена срока, который купила смена, и доп. устройства за тот же срок.
            charged = BALANCE - user.balance_kopeks
            payments = [abs(value) for value in await db.scalars(select(Transaction.amount_kopeks))]
            assert charged == sum(payments)
            assert charged == {None: 10000, 'day': 1000 + extra * 100, 'period': 60000 + extra * 3000}[buys]

            # Следующее списание считает те же устройства.
            if target == 'daily':
                assert PricingEngine.daily_subscription_price(sub, sub.tariff, user) == 1000 + extra * 100
            else:
                renewal = await pricing_engine.calculate_renewal_price(db, sub, 30, user=user)
                assert renewal.final_total == 60000 + extra * 3000

        # Экран подтверждения обещал тот же лимит.
        if isinstance(shown, dict):
            assert (shown['new_device_limit'], shown['extra_devices']) == (expected, extra)
            assert shown['current_device_limit'] == included + bought
            assert shown['extra_devices_cost_kopeks'] == {None: 0, 'day': extra * 100, 'period': extra * 3000}[buys]
        elif shown is not None:
            assert f'Устройств: {expected}' in shown


def _alerted(callback) -> bool:
    return any(
        call.args == (get_texts('ru').t('CISREC_ERROR_QUOTECHANGED'),) for call in callback.answer.await_args_list
    )


@pytest.mark.parametrize(
    ('target', 'open_screen', 'confirm'),
    [
        ('period', (tp.preview_instant_switch, 'instant_sw_preview:2'), tp.confirm_instant_switch),
        ('period', (tp.select_tariff_switch_period, 'tariff_sw_period:2:30'), tp.confirm_tariff_switch),
        ('daily', (tp.preview_instant_switch, 'instant_sw_preview:2'), tp.confirm_instant_switch),
        ('daily', (tp.select_tariff_switch, 'tariff_sw_select:2'), tp.confirm_daily_tariff_switch),
    ],
)
@pytest.mark.parametrize('change', ['devices', 'price'])
async def test_changed_terms_are_shown_again_and_not_charged(
    postgres_database, monkeypatch, target, open_screen, confirm, change
):
    async with _shop(
        postgres_database, monkeypatch, source='period', target=target, included=1, bought=3, new_included=1
    ) as (session, user, maker):
        _, button = await _shown_switch(*open_screen, session, user)
        assert len(button.encode()) <= 64
        await session.commit()
        async with maker() as other:
            if change == 'devices':
                (await other.get(Subscription, 10)).device_limit = 1
            else:
                tariff = await other.get(Tariff, 2)
                tariff.daily_price_kopeks = tariff.daily_price_kopeks and 1500
                tariff.period_prices = tariff.period_prices and {'30': 90000}
            await other.commit()
        session.expire_all()
        user = await get_user_by_id(session, 1)

        pressed = _callback(button)
        await confirm(pressed, user, session, _state())
        await session.commit()

        async with maker() as db:
            fresh = await get_user_by_id(db, 1)
            # На instant без смены срока устройства в цену не входят, но лимит на экране другой.
            assert _alerted(pressed)
            assert (fresh.balance_kopeks, fresh.subscriptions[0].tariff_id) == (BALANCE, 1)

        # Экран перерисован, и его новая кнопка уже проходит.
        again = pressed.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
        assert again != button
        session.expire_all()
        await confirm(_callback(again), await get_user_by_id(session, 1), session, _state())
        await session.commit()
        async with maker() as db:
            assert (await get_user_by_id(db, 1)).subscriptions[0].tariff_id == 2


async def test_api_switch_refuses_terms_other_than_shown(postgres_database, monkeypatch):
    async with _shop(
        postgres_database, monkeypatch, source='period', target='period', included=1, bought=3, new_included=1
    ) as (session, user, maker):
        cabinet = TariffPurchaseRequest(tariff_id=2, period_days=30, expected_device_limit=1)
        mini = MiniAppTariffSwitchRequest(
            init_data='x', tariff_id=2, subscriptionId=10, expectedUpgradeCostKopeks=1, expectedDeviceLimit=4
        )
        for call in (
            lambda: cabinet_switch.switch_tariff(cabinet, user, session, None),
            lambda: miniapp.switch_tariff_endpoint(mini, session),
        ):
            with pytest.raises(HTTPException) as refused:
                await call()
            assert refused.value.status_code == 409
            assert refused.value.detail['code'] == 'switch_terms_changed'
            await session.rollback()
            user = await get_user_by_id(session, 1)
            monkeypatch.setattr(miniapp, '_authorize_miniapp_user', AsyncMock(return_value=user))
        async with maker() as db:
            assert (await get_user_by_id(db, 1)).balance_kopeks == BALANCE


@pytest.mark.parametrize('discount', [0, 20])
async def test_miniapp_shows_the_daily_price_it_charges(postgres_database, monkeypatch, discount):
    async with _shop(
        postgres_database, monkeypatch, source='period', target='daily', included=1, bought=3, new_included=1
    ) as (session, user, maker):
        if discount:
            user.promo_offer_discount_percent = discount
            user.promo_offer_discount_expires_at = datetime.now(UTC) + timedelta(days=1)
            await session.commit()
        listed = await miniapp.get_tariffs_endpoint(SimpleNamespace(init_data='x'), session)
        shown = next(tariff.daily_price_kopeks for tariff in listed.tariffs if tariff.id == 2)
        assert shown == 1300 * (100 - discount) // 100

        await miniapp_buy_daily(session, user)
        await session.commit()
        async with maker() as db:
            assert BALANCE - (await get_user_by_id(db, 1)).balance_kopeks == shown


@pytest.mark.parametrize('switch', [_cabinet_switch, _miniapp_switch])
async def test_free_switch_between_daily_tariffs_gives_no_free_day(postgres_database, monkeypatch, switch):
    async with _shop(
        postgres_database, monkeypatch, source='daily', target='daily', included=1, bought=0, new_included=1
    ) as (session, user, maker):
        sub = user.subscriptions[0]
        sub.last_daily_charge_at = datetime.now(UTC) - timedelta(days=1, minutes=5)
        await session.commit()
        before = (sub.end_date, sub.last_daily_charge_at)

        await switch(session, user)
        await session.commit()

        async with maker() as db:
            fresh = await get_user_by_id(db, 1)
            sub = fresh.subscriptions[0]
            assert (sub.tariff_id, fresh.balance_kopeks) == (2, BALANCE)
            assert (sub.end_date, sub.last_daily_charge_at) == before
