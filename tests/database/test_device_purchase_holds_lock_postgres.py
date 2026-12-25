"""Cabinet device purchases hold the user/subscription locks across the charge (GAP-04).

The charge used to commit first, which released the locks: a parallel request
passed the limit check, both were charged and one got a REFUND while its
SUBSCRIPTION_PAYMENT stayed completed. Every such cycle counted as "spent" for
promo-group auto-assignment. Now the second request waits for the first one
and is rejected before any money moves.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.cabinet.routes.subscription_modules import devices
from app.cabinet.schemas.subscription import DevicePurchaseRequest
from app.config import settings
from app.database.crud import transaction as transaction_crud
from app.database.crud.transaction import get_user_total_spent_kopeks
from app.database.models import Base, Subscription, Transaction, User
from app.services.subscription_service import SubscriptionService
from tests.fixtures.postgres_db import postgres_sessions, wait_for_lock_waiter


pytestmark = pytest.mark.postgres


@pytest.mark.parametrize('entry', ['purchase', 'legacy'])
async def test_parallel_purchase_waits_and_is_rejected_without_charge(postgres_database, monkeypatch, entry):
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'PRICE_PER_DEVICE', 1000)
    monkeypatch.setattr(settings, 'MAX_DEVICES_LIMIT', 4)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False, raising=False)
    monkeypatch.setattr(devices, 'user_cart_service', SimpleNamespace(save_user_cart=AsyncMock()))
    monkeypatch.setattr(SubscriptionService, 'update_remnawave_user', AsyncMock())
    monkeypatch.setattr(SubscriptionService, 'create_remnawave_user', AsyncMock())

    handler = {'purchase': devices.purchase_devices, 'legacy': devices.purchase_devices_legacy}[entry]
    first_inside = asyncio.Event()
    release_first = asyncio.Event()
    original_create = transaction_crud.create_transaction
    calls = 0

    async def create_transaction_pausing_first(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = await original_create(*args, **kwargs)
        if calls == 1:
            first_inside.set()
            await release_first.wait()
        return result

    monkeypatch.setattr(transaction_crud, 'create_transaction', create_transaction_pausing_first)

    async with postgres_sessions(postgres_database, list(Base.metadata.sorted_tables), count=3) as (a, b, observer):
        a.add(User(id=1, telegram_id=100001, language='ru', status='active', balance_kopeks=100000))
        await a.flush()
        a.add(
            Subscription(
                id=1,
                user_id=1,
                status='active',
                is_trial=False,
                device_limit=3,
                end_date=datetime.now(UTC) + timedelta(days=30),
                traffic_limit_gb=100,
            )
        )
        await a.commit()

        async def buy(session):
            user = await session.get(User, 1)
            try:
                return await handler(request=DevicePurchaseRequest(devices=1), subscription_id=1, user=user, db=session)
            except HTTPException:
                # get_cabinet_db ends the request's transaction; without it the
                # rejected request would keep its row locks for the whole test.
                await session.rollback()
                raise

        first = asyncio.create_task(buy(a))
        await asyncio.wait_for(first_inside.wait(), 10)
        second = asyncio.create_task(buy(b))
        # The second request queues behind the first one's row locks.
        await wait_for_lock_waiter(observer)
        release_first.set()

        await first
        with pytest.raises(HTTPException) as rejected:
            await second
        assert rejected.value.status_code == 400

        await observer.rollback()
        user = await observer.get(User, 1)
        subscription = await observer.get(Subscription, 1)
        rows = list(await observer.scalars(select(Transaction).order_by(Transaction.id)))
        assert subscription.device_limit == 4
        assert [row.type for row in rows] == ['subscription_payment']
        assert user.balance_kopeks == 100000 - abs(rows[0].amount_kopeks)
        assert await get_user_total_spent_kopeks(observer, 1) == abs(rows[0].amount_kopeks)
