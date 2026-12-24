"""Автопродление из корзины: недавняя оплата до корзины не мешает, повтор этой же корзины невозможен."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.database.models import Base, Subscription, Tariff, Transaction, TransactionType, User
from app.services import subscription_auto_purchase_service as auto
from app.services.subscription_service import SubscriptionService
from app.services.user_cart_service import CART_SAVED_AT_KEY
from tests.fixtures.postgres_db import postgres_session


pytestmark = [pytest.mark.asyncio, pytest.mark.postgres]


async def _seed(db, *, end, payment_age: int | None):
    db.add_all(
        [
            User(id=1, telegram_id=101, language='ru', status='active', balance_kopeks=100000),
            Tariff(
                id=1, name='Test', is_active=True, period_prices={'30': 20000}, traffic_limit_gb=100, device_limit=1
            ),
        ]
    )
    await db.flush()
    db.add(
        Subscription(
            id=10,
            user_id=1,
            tariff_id=1,
            remnawave_short_id='t-10',
            status='active',
            is_trial=False,
            start_date=end - timedelta(days=30),
            end_date=end,
            traffic_limit_gb=100,
            device_limit=1,
            connected_squads=['squad'],
        )
    )
    if payment_age is not None:
        db.add(
            Transaction(
                user_id=1,
                type=TransactionType.SUBSCRIPTION_PAYMENT.value,
                amount_kopeks=-20000,
                description='previous payment',
                is_completed=True,
                created_at=datetime.now(UTC) - timedelta(seconds=payment_age),
            )
        )
    await db.commit()


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(SubscriptionService, 'update_remnawave_user', AsyncMock(return_value=SimpleNamespace(id=1)))
    monkeypatch.setattr(auto, 'finish_paid_sync', AsyncMock())
    monkeypatch.setattr(auto, '_delete_cart_for_subscription', AsyncMock())
    monkeypatch.setattr(auto, 'clear_subscription_checkout_draft', AsyncMock())
    monkeypatch.setattr(auto, '_reject_unavailable_saved_squads', AsyncMock(return_value=False))
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())


def _cart(saved_seconds_ago: int | None, *, with_subscription: bool = True) -> dict:
    cart = {'cart_mode': 'extend', 'period_days': 30, 'tariff_id': 1}
    if with_subscription:
        cart['subscription_id'] = 10
    if saved_seconds_ago is not None:
        cart[CART_SAVED_AT_KEY] = (datetime.now(UTC) - timedelta(seconds=saved_seconds_ago)).isoformat()
    return cart


@pytest.mark.parametrize(
    ('payment_age', 'saved_ago', 'renewed'),
    [
        (30, 10, True),  # оплатил, потом сохранил корзину
        (10, 30, False),  # оплата прошла уже после корзины
        (30, None, False),  # корзина без отметки — как раньше
        (120, None, True),
    ],
)
async def test_only_a_payment_made_after_the_cart_blocks_the_renewal(
    postgres_database,
    quiet,
    payment_age,
    saved_ago,
    renewed,
):
    end = datetime.now(UTC) + timedelta(days=5)
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        await _seed(db, end=end, payment_age=payment_age)

        assert await auto._process_single_cart(db, await db.get(User, 1), _cart(saved_ago)) is renewed

        saved_end = await db.scalar(select(Subscription.end_date).where(Subscription.id == 10))
        assert saved_end == (end + timedelta(days=30) if renewed else end)


@pytest.mark.parametrize('just_ended', [False, True])
@pytest.mark.parametrize('with_subscription', [True, False])
async def test_webhooks_with_the_same_cart_renew_once(postgres_database, quiet, with_subscription, just_ended):
    # Только что истёкшую подписку гасит само чтение: оно коммитит и отпускает кошелёк посреди продления.
    end = datetime.now(UTC) + (timedelta(seconds=-5) if just_ended else timedelta(days=5))
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        await _seed(db, end=end, payment_age=30)
        sessions = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        cart = _cart(10, with_subscription=with_subscription)

        async def webhook():
            async with sessions() as session:
                user = await session.get(User, 1)
                await asyncio.sleep(0)  # оба вебхука уже держат корзину и открытую транзакцию
                return await auto._process_single_cart(session, user, dict(cart))

        results = await asyncio.wait_for(asyncio.gather(*(webhook() for _ in range(4))), timeout=30)

        assert sorted(results) == [False, False, False, True]
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == 80000
        assert await db.scalar(select(func.count()).select_from(Transaction)) == 2


async def test_daily_purchase_over_a_just_ended_subscription_is_charged_once(postgres_database, quiet, monkeypatch):
    monkeypatch.setattr(SubscriptionService, 'create_remnawave_user', AsyncMock(return_value=SimpleNamespace(id=1)))
    end = datetime.now(UTC) - timedelta(seconds=5)
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        await _seed(db, end=end, payment_age=None)
        db.add(
            Tariff(
                id=2,
                name='Daily',
                is_active=True,
                is_daily=True,
                daily_price_kopeks=1000,
                period_prices={},
                traffic_limit_gb=50,
                device_limit=1,
                allowed_squads=['squad'],
            )
        )
        await db.commit()
        sessions = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)

        async def webhook():
            async with sessions() as session:
                user = await session.get(User, 1)
                await asyncio.sleep(0)
                return await auto._auto_purchase_daily_tariff(session, user, {'tariff_id': 2})

        results = await asyncio.wait_for(asyncio.gather(*(webhook() for _ in range(4))), timeout=30)

        assert sorted(results) == [False, False, False, True]
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == 99000
