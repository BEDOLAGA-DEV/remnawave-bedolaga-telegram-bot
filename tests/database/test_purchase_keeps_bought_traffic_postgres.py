"""Classic re-purchase keeps active packages and stages a base that follows the setting (#3384)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.config import settings
from app.database.crud import transaction as transaction_crud, user as user_crud
from app.database.crud.subscription import _housekeep_expired_purchases
from app.database.models import Base, Subscription, TrafficBaseGrantIntent, TrafficPurchase, User
from app.services import subscription_purchase_service as purchase
from app.services.traffic_accounting import Allowance, TrafficAccount
from app.services.traffic_accounting_store import initialize_account
from tests.fixtures.postgres_db import postgres_session


pytestmark = pytest.mark.postgres
GIB = 1024**3


@pytest.mark.parametrize('reset_on_payment', [False, True])
async def test_expired_managed_repurchase_keeps_packages_and_base(postgres_database, monkeypatch, reset_on_payment):
    monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', reset_on_payment)
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False)
    monkeypatch.setattr(transaction_crud, 'emit_transaction_side_effects', AsyncMock())
    panel = SimpleNamespace(
        create_remnawave_user=AsyncMock(), update_remnawave_user=AsyncMock(), disable_remnawave_user=AsyncMock()
    )
    monkeypatch.setattr(purchase, 'SubscriptionService', lambda: panel)
    now = datetime.now(UTC)
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        user = User(id=42, telegram_id=42, first_name='Test', language='ru', status='active', balance_kopeks=100000)
        sub = Subscription(
            id=7,
            user_id=42,
            is_trial=False,
            status='expired',
            start_date=now - timedelta(days=40),
            end_date=now - timedelta(days=1),
            traffic_limit_gb=140,
            purchased_traffic_gb=40,
            traffic_reset_at=now + timedelta(days=20),
            device_limit=2,
            connected_squads=['test-squad'],
            traffic_accounting_mode='managed',
        )
        db.add_all([user, sub])
        await db.flush()
        db.add_all(
            [
                TrafficPurchase(subscription_id=7, traffic_gb=20, expires_at=now + timedelta(days=20)),
                TrafficPurchase(subscription_id=7, traffic_gb=20, expires_at=now + timedelta(days=27)),
            ]
        )
        state = await initialize_account(
            db,
            7,
            TrafficAccount('masked-panel', 10, 10, (Allowance('base:old', 100 * GIB, now + timedelta(days=30)),)),
            strategy='NO_RESET',
            timezone='UTC',
            anchor=now,
            next_refresh_at=None,
        )
        state.phase = 'ready'
        state.base_budget_bytes = 100 * GIB
        await db.commit()

        locked_user = await user_crud.lock_user_for_pricing(db, 42)
        context = SimpleNamespace(user=locked_user, subscription=sub, payload={})
        pricing = SimpleNamespace(
            final_total=1000,
            base_original_total=1000,
            promo_discount_value=0,
            server_ids=[],
            server_prices_for_period=[],
            months=1,
            selection=SimpleNamespace(
                period=SimpleNamespace(days=30), traffic_value=100, devices=2, servers=['test-squad']
            ),
        )
        await purchase.MiniAppSubscriptionPurchaseService().submit_purchase(db, context, pricing)

        stored = await db.get(Subscription, 7, populate_existing=True)
        assert (stored.traffic_limit_gb, stored.purchased_traffic_gb) == (140, 40)
        intents = list(await db.scalars(select(TrafficBaseGrantIntent)))
        assert len(intents) == 1
        assert intents[0].base_bytes == 100 * GIB
        assert intents[0].reset_base is reset_on_payment
        assert (await db.get(User, 42, populate_existing=True)).balance_kopeks == 99000

        # Both packages expire: the base derived from the invariant stays 100.
        await _housekeep_expired_purchases(db, stored, now=now + timedelta(days=28))
        await db.commit()
        stored = await db.get(Subscription, 7, populate_existing=True)
        assert (stored.traffic_limit_gb, stored.purchased_traffic_gb) == (100, 0)
        assert list(await db.scalars(select(TrafficPurchase))) == []
