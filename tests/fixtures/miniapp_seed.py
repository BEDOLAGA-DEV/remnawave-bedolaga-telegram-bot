"""Небольшой набор строк для тестов маршрутов Mini App на SQLite в памяти."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database.models import (
    Base,
    Subscription,
    SubscriptionStatus,
    Tariff,
    Transaction,
    User,
)
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)

USER_ID = 1
TELEGRAM_ID = 1001
SUBSCRIPTION_ID = 10
PAID_TARIFF_ID = 1
DAILY_TARIFF_ID = 2


def paid_tariff(**overrides) -> Tariff:
    values = {
        'id': PAID_TARIFF_ID,
        'name': 'Premium',
        'description': '',
        'is_active': True,
        'is_daily': False,
        'period_prices': {'30': 99000, '90': 269000},
        'traffic_limit_gb': 100,
        'device_limit': 1,
        'device_price_kopeks': 10000,
        'allowed_squads': ['squad-basic'],
        'display_order': 1,
    }
    values.update(overrides)
    return Tariff(**values)


def daily_tariff(**overrides) -> Tariff:
    values = {
        'id': DAILY_TARIFF_ID,
        'name': 'Daily',
        'description': '',
        'is_active': True,
        'is_daily': True,
        'daily_price_kopeks': 1500,
        'period_prices': {},
        'traffic_limit_gb': 100,
        'device_limit': 1,
        'allowed_squads': ['squad-basic'],
        'display_order': 2,
    }
    values.update(overrides)
    return Tariff(**values)


def subscriber(**overrides) -> User:
    values = {
        'id': USER_ID,
        'telegram_id': TELEGRAM_ID,
        'first_name': 'U',
        'language': 'ru',
        'status': 'active',
        'balance_kopeks': 0,
        'remnawave_id': None,
    }
    values.update(overrides)
    return User(**values)


def subscription(**overrides) -> Subscription:
    now = datetime.now(UTC)
    values = {
        'id': SUBSCRIPTION_ID,
        'remnawave_short_id': 'sub1',
        'user_id': USER_ID,
        'status': SubscriptionStatus.ACTIVE.value,
        'is_trial': False,
        'start_date': now - timedelta(days=1),
        'end_date': now + timedelta(days=20),
        'traffic_limit_gb': 100,
        'traffic_used_gb': 0.0,
        'device_limit': 1,
        'tariff_id': PAID_TARIFF_ID,
        'connected_squads': ['squad-basic'],
    }
    values.update(overrides)
    return Subscription(**values)


async def load_user(db: AsyncSession) -> User:
    result = await db.execute(
        select(User)
        .options(selectinload(User.subscriptions).selectinload(Subscription.tariff))
        .where(User.id == USER_ID)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def transaction_count(db: AsyncSession) -> int:
    return len((await db.execute(select(Transaction))).scalars().all())


@contextlib.asynccontextmanager
async def miniapp_session(monkeypatch, rows) -> AsyncIterator[tuple[AsyncSession, User]]:
    """SQLite с переданными строками; ``_authorize_miniapp_user`` отдаёт этого пользователя."""
    from app.webapi.routes import miniapp

    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all(rows)
        await db.commit()
        user = await load_user(db)

        async def _authorize(init_data, session):
            return user

        monkeypatch.setattr(miniapp, '_authorize_miniapp_user', _authorize)
        yield db, user
