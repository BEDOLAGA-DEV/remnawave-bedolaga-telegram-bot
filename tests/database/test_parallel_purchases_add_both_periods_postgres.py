"""Two purchases paid at the same moment add two periods, not one."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.cabinet.routes.subscription_modules import purchase
from app.config import settings
from app.database.crud.subscription import extend_subscription
from app.database.models import Subscription, Transaction, User
from tests.database.test_tariff_purchase_devices_postgres import checkout_context


pytestmark = pytest.mark.postgres


async def _subscription(checkout, **fields):
    end = datetime.now(UTC) + timedelta(days=10)
    async with checkout.maker() as db:
        row = {
            'user_id': 1,
            'tariff_id': 7,
            'status': 'active',
            'is_trial': False,
            'start_date': datetime.now(UTC),
            'end_date': end,
            'traffic_limit_gb': 100,
            'device_limit': 1,
            'connected_squads': ['test-squad'],
        } | fields
        db.add(Subscription(**row))
        await db.commit()
    return row['end_date']


def _meet_before_extension(monkeypatch):
    """Both requests are charged and hold the old row before either extends it."""
    barrier, extend = asyncio.Barrier(2), purchase.extend_subscription

    async def extend_together(*args, **kwargs):
        await asyncio.wait_for(barrier.wait(), 10)
        return await extend(*args, **kwargs)

    monkeypatch.setattr(purchase, 'extend_subscription', extend_together)


@pytest.mark.parametrize('multi', [False, True])
@pytest.mark.parametrize('expired', [False, True])
async def test_two_paid_renewals_at_once_add_both_periods(postgres_database, monkeypatch, expired, multi):
    async with checkout_context(postgres_database, monkeypatch) as checkout:
        monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', multi)
        if expired:
            await _subscription(checkout, status='expired', end_date=datetime.now(UTC) - timedelta(days=2))
            end = datetime.now(UTC)
        else:
            end = await _subscription(checkout)
        _meet_before_extension(monkeypatch)
        body = {'tariff_id': 7, 'period_days': 30}
        replies = await asyncio.gather(*(checkout.send('/purchase-tariff', body) for _ in range(2)))
        assert [reply.status_code for reply in replies] == [200, 200], [reply.text for reply in replies]
        async with checkout.maker() as db:
            assert (await db.get(User, 1)).balance_kopeks == 100000 - 2 * 30000
            assert len(list(await db.scalars(select(Transaction)))) == 2
            sub = (await db.scalars(select(Subscription))).one()
            assert abs(sub.end_date - end - timedelta(days=60)) < timedelta(minutes=1)
            assert sub.status == 'active'


@pytest.mark.parametrize('multi', [False, True])
async def test_two_paid_conversions_of_a_trial_add_both_periods(postgres_database, monkeypatch, multi):
    async with checkout_context(postgres_database, monkeypatch) as checkout:
        monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', multi)
        await _subscription(checkout, is_trial=True, status='trial', end_date=datetime.now(UTC) + timedelta(hours=5))
        _meet_before_extension(monkeypatch)
        body = {'tariff_id': 7, 'period_days': 30}
        replies = await asyncio.gather(*(checkout.send('/purchase-tariff', body) for _ in range(2)))
        assert [reply.status_code for reply in replies] == [200, 200], [reply.text for reply in replies]
        async with checkout.maker() as db:
            sub = (await db.scalars(select(Subscription))).one()
            assert not sub.is_trial
            left = sub.end_date - datetime.now(UTC)
            assert timedelta(days=59) < left < timedelta(days=61)


async def test_disabled_in_the_panel_meanwhile_stays_disabled(postgres_database, monkeypatch):
    async with checkout_context(postgres_database, monkeypatch) as checkout:
        end = await _subscription(checkout)
        async with checkout.maker() as db, checkout.maker() as webhook:
            stale = (await db.scalars(select(Subscription))).one()
            row = (await webhook.scalars(select(Subscription))).one()
            row.panel_disabled_at = datetime.now(UTC)
            row.status = 'disabled'
            await webhook.commit()
            await extend_subscription(db, stale, 30)
        async with checkout.maker() as db:
            sub = (await db.scalars(select(Subscription))).one()
            assert (sub.status, sub.end_date - end) == ('disabled', timedelta(days=30))
