"""Сохранённая корзина продлевает выбранную копию, даже если у другой дата позже.

Сверка с частичным индексом ``uq_subscriptions_user_tariff_active`` раньше брала
живую подписку тарифа с самой поздней датой и отказывала, если корзина указывала
на другую. С копиями живых строк тарифа несколько, и продление копии с не самой
поздней датой упиралось в отказ ещё до расчёта цены: деньги оставались на
балансе, продления не было.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.database.crud import subscription as sub_crud
from app.database.models import Base, Subscription, Tariff, User
from app.services import subscription_auto_purchase_service as auto
from app.services.pricing_engine import pricing_engine
from tests.fixtures.sqlite_memory import memory_session


_TABLES = list(Base.metadata.sorted_tables)
NOW = datetime.now(UTC)


class _ReachedPricing(Exception):
    pass


@pytest.fixture
def multi_tariff(monkeypatch):
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', True)
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')


def _row(
    sub_id: int, *, days: int, copy_key: str | None = None, status: str = 'active', paused: bool = False
) -> Subscription:
    return Subscription(
        id=sub_id,
        user_id=1,
        tariff_id=1,
        status=status,
        is_trial=False,
        start_date=NOW - timedelta(days=40),
        end_date=NOW + timedelta(days=days),
        device_limit=1,
        remnawave_short_id=f'row-{sub_id}',
        copy_key=copy_key,
        is_daily_paused=paused,
    )


async def _seed(db, *, daily: bool, rows: list[Subscription]) -> User:
    db.add_all(
        [
            User(id=1, telegram_id=101, balance_kopeks=100_000, status='active'),
            Tariff(
                id=1,
                name='Premium',
                is_active=True,
                is_daily=daily,
                daily_price_kopeks=100,
                device_limit=1,
                max_device_limit=10,
                period_prices={'30': 300},
            ),
            *rows,
        ]
    )
    await db.commit()
    return await db.get(User, 1)


@pytest.mark.parametrize('daily', [False, True])
async def test_cart_renews_the_copy_with_an_earlier_end_date(monkeypatch, multi_tariff, daily):
    quote = AsyncMock(side_effect=_ReachedPricing())
    monkeypatch.setattr(pricing_engine, 'calculate_tariff_purchase_price', quote)
    handler = auto._auto_purchase_daily_tariff if daily else auto._auto_purchase_tariff
    async with memory_session(monkeypatch, _TABLES) as db:
        # Обычная подписка тарифа до +5 дней, копия до +25 дней; корзина — на обычную.
        # Суточную продлевают, когда она на паузе: активную суточная покупка не трогает.
        user = await _seed(db, daily=daily, rows=[_row(10, days=5, paused=daily), _row(11, days=25, copy_key='c' * 32)])
        cart = {'tariff_id': 1, 'period_days': 1 if daily else 30, 'subscription_id': 10}

        with pytest.raises(_ReachedPricing):
            await handler(db, user, cart)

        quote.assert_awaited_once()


async def test_conflict_ignores_copies_and_the_chosen_live_row(monkeypatch, multi_tariff):
    async with memory_session(monkeypatch, _TABLES) as db:
        await _seed(
            db,
            daily=False,
            rows=[
                _row(10, days=5),
                _row(11, days=25, copy_key='c' * 32),
                _row(12, days=-3, status='expired'),
                _row(13, days=-3, status='expired', copy_key='d' * 32),
            ],
        )
        ordinary = await db.get(Subscription, 10)
        live_copy = await db.get(Subscription, 11)
        expired_ordinary = await db.get(Subscription, 12)
        expired_copy = await db.get(Subscription, 13)

        assert await sub_crud.find_tariff_purchase_conflict(db, 1, 1, ordinary) is None
        assert await sub_crud.find_tariff_purchase_conflict(db, 1, 1, live_copy) is None
        assert await sub_crud.find_tariff_purchase_conflict(db, 1, 1, expired_copy) is None
        # Истёкшая обычная оживёт рядом с живой обычной — индекс её не пустит.
        conflict = await sub_crud.find_tariff_purchase_conflict(db, 1, 1, expired_ordinary)
        assert conflict is not None and conflict.id == 10
        # Новая обычная вставка рядом с любой живой строкой тарифа — отказ, как раньше.
        assert await sub_crud.find_tariff_purchase_conflict(db, 1, 1, None) is not None
        assert await sub_crud.find_tariff_purchase_conflict(db, 1, 1, None, as_copy=True) is None


@pytest.mark.parametrize('daily', [False, True])
async def test_copy_cart_at_the_subscription_limit_stops_before_pricing(monkeypatch, multi_tariff, daily):
    monkeypatch.setattr(settings, 'MAX_ACTIVE_SUBSCRIPTIONS', 2)
    quote = AsyncMock(side_effect=_ReachedPricing())
    monkeypatch.setattr(pricing_engine, 'calculate_tariff_purchase_price', quote)
    handler = auto._auto_purchase_daily_tariff if daily else auto._auto_purchase_tariff
    async with memory_session(monkeypatch, _TABLES) as db:
        user = await _seed(db, daily=daily, rows=[_row(10, days=5), _row(11, days=25, copy_key='c' * 32)])
        cart = {'tariff_id': 1, 'period_days': 1 if daily else 30, 'copy_key': 'n' * 32}

        assert await handler(db, user, cart) is False

        quote.assert_not_awaited()
