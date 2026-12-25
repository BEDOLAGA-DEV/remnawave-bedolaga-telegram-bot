"""Реанимация истёкшей управляемой подписки выдаёт базу один раз.

Намерение на базу ставит и сама реанимация, и вызвавшая её покупка: в одной транзакции их
два. После доставки база одна, докупленный пакет цел, ожидающих намерений нет.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.database.crud.subscription import create_paid_subscription
from app.database.crud.user import get_user_by_id
from app.database.models import Base, Subscription, Tariff, TrafficBaseGrantIntent, TrafficPurchase, User
from app.services import subscription_auto_purchase_service as auto
from app.services.traffic_accounting import Allowance, TrafficAccount
from app.services.traffic_accounting_delivery import deliver_account_projection
from app.services.traffic_accounting_service import read_counters
from app.services.traffic_accounting_store import initialize_account, load_account
from app.services.traffic_base_grant_service import stage_paid_base_grant
from tests.database import test_switch_bills_only_bought_devices_postgres as switches
from tests.fixtures.postgres_db import postgres_session


pytestmark = pytest.mark.postgres
GIB = 1024**3


async def _saved_daily_copy(db):
    """Автопокупка копии суточного тарифа реанимирует истёкшую подписку."""
    user = await get_user_by_id(db, 1)
    cart = {'cart_mode': 'daily_tariff_purchase', 'tariff_id': 1, 'copy_key': 'copy-1'}
    assert await auto._auto_purchase_daily_tariff(db, user, cart)


def _caller_grant(reset_base):
    async def buy(db):
        sub = await create_paid_subscription(
            db,
            1,
            30,
            traffic_limit_gb=100,
            device_limit=1,
            connected_squads=['squad'],
            tariff_id=1,
            commit=False,
            copy_key='copy-1',
        )
        await stage_paid_base_grant(db, sub, operation_key='purchase:1', reset_base=reset_base)
        await db.commit()

    return buy


@pytest.mark.parametrize(
    'buy',
    [_saved_daily_copy, _caller_grant(True), _caller_grant(False)],
    ids=['saved daily copy', 'caller resets base', 'caller keeps consumption'],
)
async def test_two_grants_of_one_revival_give_one_base(postgres_database, monkeypatch, buy):
    switches._quiet(monkeypatch)
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', True)
    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH')
    now = datetime.now(UTC)
    counters = SimpleNamespace(used_traffic_bytes=70 * GIB, lifetime_used_traffic_bytes=70 * GIB)
    panel = SimpleNamespace(
        id=9010,
        created_at=now - timedelta(days=60),
        status='EXPIRED',
        traffic_limit_strategy='NO_RESET',
        traffic_limit_bytes=150 * GIB,
        expire_at=now - timedelta(days=1),
        hwid_device_limit=1,
        active_internal_squads=[],
        user_traffic=counters,
    )

    async def update_user(*_args, **kwargs):
        panel.traffic_limit_bytes = kwargs.get('traffic_limit_bytes', panel.traffic_limit_bytes)
        return panel

    api = AsyncMock()
    api.get_user_by_id = AsyncMock(return_value=panel)
    api.update_user = AsyncMock(side_effect=update_user)
    api.get_user_devices_all = AsyncMock(return_value={'devices': [], 'total': 0})

    def subscription(sub_id, status, end, **extra):
        return Subscription(
            id=sub_id,
            user_id=1,
            tariff_id=1,
            remnawave_id=9000 + sub_id,
            remnawave_short_id=f's{sub_id}',
            status=status,
            is_trial=False,
            start_date=now - timedelta(days=20),
            end_date=end,
            device_limit=1,
            connected_squads=['squad'],
            **extra,
        )

    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        db.add_all(
            [
                User(id=1, telegram_id=101, language='ru', status='active', balance_kopeks=switches.BALANCE),
                Tariff(
                    id=1,
                    name='T',
                    is_active=True,
                    traffic_limit_gb=100,
                    device_limit=1,
                    is_daily=True,
                    daily_price_kopeks=1000,
                    period_prices={},
                    allowed_squads=['squad'],
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                subscription(11, 'active', now + timedelta(days=5), traffic_limit_gb=100),
                subscription(
                    10,
                    'expired',
                    now - timedelta(days=1),
                    traffic_limit_gb=150,
                    purchased_traffic_gb=50,
                    traffic_used_gb=70,
                    traffic_accounting_mode='managed',
                ),
            ]
        )
        await db.flush()
        package_until = now + timedelta(days=50)
        db.add(TrafficPurchase(id=1, subscription_id=10, traffic_gb=50, expires_at=package_until))
        base_until = now + timedelta(days=10)
        state = await initialize_account(
            db,
            10,
            TrafficAccount(
                read_counters(panel).identity,
                70 * GIB,
                70 * GIB,
                (
                    Allowance('base:migration', 30 * GIB, base_until, 100 * GIB),
                    Allowance('purchase:1', 50 * GIB, package_until, 50 * GIB),
                ),
            ),
            strategy='MONTH',
            timezone='UTC',
            anchor=now - timedelta(days=20),
            next_refresh_at=base_until,
        )
        state.phase = 'ready'
        state.base_budget_bytes = 100 * GIB
        await db.commit()

        await buy(db)
        intents = list(await db.scalars(select(TrafficBaseGrantIntent).order_by(TrafficBaseGrantIntent.id)))
        assert [(item.subscription_id, item.state) for item in intents] == [(10, 'pending')] * 2

        # Панель досчитала ещё 10 ГБ до доставки: это расход прошлой базы, а не новой.
        counters.used_traffic_bytes = counters.lifetime_used_traffic_bytes = 80 * GIB
        maker = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        for _delivery in range(2):  # повтор доставки ничего не добавляет
            await deliver_account_projection(maker, api, 10)
            async with maker() as fresh:
                account, _ = await load_account(fresh, 10)
                at = datetime.now(UTC)
                left = {a.key: a.remaining_bytes for a in account.allowances if a.remaining_bytes and a.expires_at > at}
                bought = left.pop('purchase:1')
                assert (bought, list(left.values())) == (50 * GIB, [100 * GIB])
                assert (account.used_bytes, account.remaining_bytes(at)) == (80 * GIB, 150 * GIB)
                assert panel.traffic_limit_bytes == (80 + 150) * GIB
                states = list(await fresh.scalars(select(TrafficBaseGrantIntent.state)))
                assert len(states) == 2 and 'pending' not in states
                sub = await fresh.get(Subscription, 10)
                assert (sub.status, sub.traffic_limit_gb, sub.purchased_traffic_gb) == ('active', 150, 50)
                package = await fresh.get(TrafficPurchase, 1)
                assert package is not None and package.traffic_gb == 50
