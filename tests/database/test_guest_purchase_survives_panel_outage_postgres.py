"""A paid landing purchase or gift is delivered once and in full even when the panel is down."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.config import settings
from app.database.models import Base, GuestPurchase, GuestPurchaseStatus, Subscription, Tariff, Transaction, User
from app.external.remnawave_api import RemnaWaveAPIError
from app.services import guest_purchase_service as guest, remnawave_retry_queue as retry
from app.services.registration_access_service import RegistrationAccessDecision, RegistrationAccessReason
from app.services.subscription_service import SubscriptionService
from app.services.traffic_accounting import AccountingConflict
from app.utils.cache import cache
from tests.fixtures.postgres_db import postgres_session


pytestmark = pytest.mark.postgres


@asynccontextmanager
async def _panel_refuses(self):
    raise RemnaWaveAPIError('panel is restarting', 502)
    yield


@pytest.fixture(params=['answers with None', 'raises'])
def panel_down(request, monkeypatch):
    if request.param == 'raises':  # packaged traffic accounting reports an outage as an exception
        monkeypatch.setattr(
            SubscriptionService, 'create_remnawave_user', AsyncMock(side_effect=AccountingConflict('panel is down'))
        )
    monkeypatch.setattr(SubscriptionService, 'get_api_client', _panel_refuses)


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False)
    monkeypatch.setattr(cache, 'get', AsyncMock(return_value=None))
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr(retry, 'remnawave_retry_queue', retry.RemnaWaveRetryQueue())
    for name in (
        'send_guest_notification',
        '_send_admin_notification',
        '_create_nalogo_receipt_for_purchase',
        '_attribute_purchase_campaign',
    ):
        monkeypatch.setattr(guest, name, AsyncMock())


async def _seed(db, *, status, days_left, gift=False):
    now = datetime.now(UTC)
    user = User(id=42, telegram_id=42, language='ru', auth_type='telegram', status='active', remnawave_id=123)
    db.add_all(
        [
            user,
            Tariff(
                id=1,
                name='Test',
                is_active=True,
                traffic_limit_gb=100,
                device_limit=2,
                period_prices={'30': 300},
                allowed_squads=['test-squad'],
            ),
        ]
    )
    await db.flush()
    if days_left is not None:
        db.add(
            Subscription(
                id=7,
                user_id=42,
                tariff_id=1,
                is_trial=False,
                status='active' if days_left > 0 else 'expired',
                start_date=now - timedelta(days=25),
                end_date=now + timedelta(days=days_left),
                traffic_limit_gb=100,
                device_limit=2,
                connected_squads=['test-squad'],
                remnawave_id=123,
            )
        )
    db.add(
        GuestPurchase(
            token='p' * 64,
            contact_type='telegram',
            contact_value='@buyer',
            tariff_id=1,
            period_days=30,
            amount_kopeks=300,
            status=status,
            is_gift=gift,
            user_id=42,
            payment_method='tabpay',
            payment_id='pay-1',
            paid_at=now,
        )
    )
    await db.commit()
    return user


async def _assert_delivered_with(db, days):
    await db.rollback()
    db.expire_all()
    (purchase,) = await db.scalars(select(GuestPurchase))
    (subscription,) = await db.scalars(select(Subscription))
    assert purchase.status == GuestPurchaseStatus.DELIVERED.value
    assert round((subscription.end_date - datetime.now(UTC)).total_seconds() / 86400) == days
    (item,) = retry.remnawave_retry_queue._queue
    assert item.subscription_id == subscription.id
    return purchase, subscription


@pytest.mark.parametrize('multi', [False, True], ids=['single', 'multi'])
@pytest.mark.parametrize(('days_left', 'expected'), [(5, 35), (-1, 30), (None, 30)], ids=['live', 'expired', 'new'])
@pytest.mark.parametrize('gift', [False, True], ids=['purchase', 'gift'])
async def test_activation_keeps_the_paid_period(
    postgres_database, monkeypatch, panel_down, multi, days_left, expected, gift
):
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', multi)
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        await _seed(db, status=GuestPurchaseStatus.PENDING_ACTIVATION.value, days_left=days_left, gift=gift)

        await guest.activate_purchase(db, 'p' * 64)

        await _assert_delivered_with(db, expected)
        assert len((await db.scalars(select(Transaction))).all()) == (0 if gift else 1)


@pytest.mark.parametrize('multi', [False, True], ids=['single', 'multi'])
@pytest.mark.parametrize('days_left', [-1, None], ids=['expired', 'new'])
async def test_landing_delivery_is_not_repeated(postgres_database, monkeypatch, panel_down, multi, days_left):
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', multi)
    monkeypatch.setattr(
        guest,
        'evaluate_guest_purchase_registration',
        AsyncMock(
            return_value=(None, RegistrationAccessDecision(True, RegistrationAccessReason.INVITE_ONLY_DISABLED))
        ),
    )
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        user = await _seed(db, status=GuestPurchaseStatus.PAID.value, days_left=days_left)
        monkeypatch.setattr(guest, '_find_or_create_user', AsyncMock(return_value=(user, False)))

        await guest.fulfill_purchase(db, 'p' * 64)
        await guest.fulfill_purchase(db, 'p' * 64)  # the retry job or a repeated webhook

        purchase, subscription = await _assert_delivered_with(db, 30)
        assert len((await db.scalars(select(Transaction))).all()) == 1

        # The queue creates the panel account later; the success page then shows its link.
        assert purchase.subscription_url is None
        subscription.subscription_url = 'https://sub.example/abc'
        await db.commit()
        await guest.fill_missing_delivery_links(db, purchase)
        assert purchase.subscription_url == 'https://sub.example/abc'


async def test_links_of_a_gift_are_not_filled():
    purchase = SimpleNamespace(
        status=GuestPurchaseStatus.DELIVERED.value, subscription_url=None, is_gift=True, user_id=42
    )
    db = AsyncMock()
    await guest.fill_missing_delivery_links(db, purchase)
    db.scalar.assert_not_awaited()
