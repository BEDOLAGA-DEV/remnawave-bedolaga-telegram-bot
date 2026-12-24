"""Израсходованный докупленный трафик смена тарифа второй раз не выдаёт.

100 ГБ тарифа и пакет 100 ГБ: на новый тариф переходит только неизрасходованный остаток
пакета, каким бы путём ни меняли тариф, даже если подписку ещё не приняли в учёт трафика.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.cabinet.routes import admin_bulk_actions as bulk
from app.config import settings
from app.database.crud.tariff import get_tariff_by_id
from app.database.crud.user import get_user_by_id
from app.database.models import Base, Subscription, Tariff, TrafficPurchase, User
from app.handlers.subscription import tariff_purchase as tp
from app.services.subscription_service import SubscriptionService
from app.services.tariff_switch_policy import tariff_switch_limits
from app.services.traffic_accounting_delivery import deliver_account_projection
from app.services.traffic_accounting_store import load_account
from tests.database import test_switch_bills_only_bought_devices_postgres as switches
from tests.fixtures.postgres_db import postgres_session


pytestmark = [pytest.mark.asyncio, pytest.mark.postgres]
GIB = 1024**3


async def admin_bulk(db, user):
    result = await bulk._do_change_tariff(
        db, user, SimpleNamespace(), await get_tariff_by_id(db, 2), False, sub_override=user.subscriptions[0]
    )
    assert result.success


PATHS = {
    'bot instant': (switches.bot_instant, 'period'),
    'bot new period': (switches.bot_period, 'period'),
    'bot to daily': (switches.bot_daily, 'daily'),
    'bot buys daily': (switches.bot_buy_daily, 'daily'),
    'auto period': (switches.auto_period, 'period'),
    'auto daily': (switches.auto_daily, 'daily'),
    'cabinet switch': (switches._cabinet_switch, 'period'),
    'cabinet buys': (switches.cabinet_buy, 'period'),
    'miniapp switch': (switches._miniapp_switch, 'period'),
    'miniapp buys': (switches.miniapp_buy, 'period'),
    'admin bulk': (admin_bulk, 'period'),
}


@asynccontextmanager
async def _shop(dsn, monkeypatch, *, target: str, used: int, panel_fails: bool = False, panel_missing=False):
    switches._quiet(monkeypatch)
    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH')
    monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_TARIFF_SWITCH', True)
    monkeypatch.setattr(bulk, '_sync_subscription_to_panel', AsyncMock(return_value={}))
    now = datetime.now(UTC)
    panel = SimpleNamespace(
        id=9001,
        created_at=now - timedelta(days=60),
        status='ACTIVE',
        traffic_limit_strategy='MONTH',
        traffic_limit_bytes=200 * GIB,
        expire_at=now + timedelta(days=10),
        hwid_device_limit=1,
        active_internal_squads=[],
        user_traffic=SimpleNamespace(used_traffic_bytes=used * GIB, lifetime_used_traffic_bytes=used * GIB),
    )

    async def update_user(*_args, **kwargs):
        strategy = kwargs.get('traffic_limit_strategy')
        if strategy is not None:
            panel.traffic_limit_strategy = getattr(strategy, 'value', strategy)
        if kwargs.get('traffic_limit_bytes') is not None:
            panel.traffic_limit_bytes = kwargs['traffic_limit_bytes']
        return panel

    api = AsyncMock()
    api.get_user_by_id = AsyncMock(
        return_value=None if panel_missing else panel,
        side_effect=RuntimeError('panel is down') if panel_fails else None,
    )
    api.update_user = AsyncMock(side_effect=update_user)
    api.get_user_devices_all = AsyncMock(return_value={'devices': [], 'total': 0})

    @asynccontextmanager
    async def client(_self):
        yield api

    monkeypatch.setattr(SubscriptionService, 'get_api_client', client)
    daily = target == 'daily'
    async with postgres_session(dsn, list(Base.metadata.sorted_tables)) as db:
        db.add_all(
            [
                User(
                    id=1,
                    telegram_id=101,
                    language='ru',
                    status='active',
                    balance_kopeks=switches.BALANCE,
                    remnawave_id=9001,
                ),
                Tariff(
                    id=1,
                    name='Old',
                    is_active=True,
                    traffic_limit_gb=100,
                    device_limit=1,
                    period_prices={'30': 30000},
                    allowed_squads=['squad'],
                ),
                Tariff(
                    id=2,
                    name='New',
                    is_active=True,
                    traffic_limit_gb=30,
                    device_limit=1,
                    is_daily=daily,
                    daily_price_kopeks=1000 if daily else 0,
                    period_prices={} if daily else {'30': 60000},
                    allowed_squads=['squad'],
                ),
            ]
        )
        await db.flush()
        db.add(
            Subscription(
                id=10,
                user_id=1,
                tariff_id=1,
                remnawave_id=9001,
                remnawave_short_id='t-10',
                status='active',
                is_trial=False,
                start_date=now - timedelta(days=20),
                end_date=now + timedelta(days=10, hours=1),
                traffic_limit_gb=200,
                purchased_traffic_gb=100,
                traffic_used_gb=used,
                device_limit=1,
                connected_squads=['squad'],
            )
        )
        await db.flush()
        # Пакет истекает позже месячного обновления базы: расход сначала идёт на базу.
        db.add(TrafficPurchase(id=1, subscription_id=10, traffic_gb=100, expires_at=now + timedelta(days=40)))
        await db.commit()
        maker = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        async with maker() as session:
            user = await get_user_by_id(session, 1)
            monkeypatch.setattr(switches.miniapp, '_authorize_miniapp_user', AsyncMock(return_value=user))
            yield session, user, maker, api, panel


@pytest.mark.parametrize(('used', 'carried'), [(200, 0), (150, 50), (40, 100)])
@pytest.mark.parametrize('path', PATHS)
async def test_only_unspent_package_traffic_carries_over(postgres_database, monkeypatch, path, used, carried):
    act, target = PATHS[path]
    async with _shop(postgres_database, monkeypatch, target=target, used=used) as (session, user, maker, api, panel):
        promised = await tariff_switch_limits(session, user.subscriptions[0], await get_tariff_by_id(session, 2))
        await session.commit()
        await act(session, user)
        await session.commit()
        await deliver_account_projection(maker, api, 10)

        async with maker() as db:
            sub = (await get_user_by_id(db, 1)).subscriptions[0]
            account, _ = await load_account(db, 10)
            assert (sub.tariff_id, sub.traffic_accounting_mode) == (2, 'managed')
            # Доступно ровно столько: 30 ГБ нового тарифа и остаток пакета.
            assert account.remaining_bytes(datetime.now(UTC)) == (30 + carried) * GIB
            assert panel.traffic_limit_bytes == (used + 30 + carried) * GIB
        # И экран до оплаты обещал то же самое.
        assert (promised.traffic_limit_gb, promised.kept_traffic_gb) == (30 + carried, carried)


@pytest.mark.parametrize('path', ['bot new period', 'bot to daily', 'auto daily', 'cabinet buys', 'miniapp buys'])
async def test_unknown_usage_refuses_before_the_charge(postgres_database, monkeypatch, path):
    act, target = PATHS[path]
    async with _shop(postgres_database, monkeypatch, target=target, used=150, panel_fails=True) as (
        session,
        user,
        maker,
        _api,
        _panel,
    ):
        try:
            await act(session, user)
        except Exception as error:  # API отвечает 409, автопокупка — False
            assert getattr(error, 'status_code', 409) == 409
        await session.rollback()
        async with maker() as db:
            fresh = await get_user_by_id(db, 1)
            assert (fresh.balance_kopeks, fresh.subscriptions[0].tariff_id) == (switches.BALANCE, 1)


@pytest.mark.parametrize('panel_missing', [True, False])
@pytest.mark.parametrize(
    ('target', 'screen', 'data', 'confirm', 'price'),
    [
        ('period', tp.select_tariff_switch_period, 'tariff_sw_period:2:30', tp.confirm_tariff_switch, 60000),
        ('daily', tp.select_tariff_switch, 'tariff_sw_select:2', tp.confirm_daily_tariff_switch, 1000),
    ],
)
async def test_two_simultaneous_confirms_charge_once(
    postgres_database, monkeypatch, target, screen, data, confirm, price, panel_missing
):
    """Подготовка учёта отпускает блокировки — и когда аккаунта в панели уже нет, проверки идут заново."""
    async with _shop(postgres_database, monkeypatch, target=target, used=40, panel_missing=panel_missing) as (
        session,
        user,
        maker,
        _api,
        _panel,
    ):
        _, button = await switches._shown_switch(screen, data, session, user)
        await session.commit()

        async def tap():
            async with maker() as db:
                await confirm(switches._callback(button), await get_user_by_id(db, 1), db, switches._state())
                await db.commit()

        await asyncio.wait_for(asyncio.gather(tap(), tap()), timeout=60)

        async with maker() as db:
            fresh = await get_user_by_id(db, 1)
            assert (switches.BALANCE - fresh.balance_kopeks, fresh.subscriptions[0].tariff_id) == (price, 2)
