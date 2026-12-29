"""Admins are told about every gift twice: when it is paid and when it is activated.

A paid gift debits the buyer's balance but gives nobody a subscription until the
link is used. Without the first notice the admin chat shows a top-up and a zero
balance with nothing in between.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.database.crud.landing import generate_purchase_token
from app.database.models import (
    DiscountOffer,
    GuestPurchase,
    GuestPurchaseStatus,
    PaymentMethodConfig,
    PromoGroup,
    PromoOfferLog,
    ServerSquad,
    Subscription,
    SystemSetting,
    Tariff,
    Transaction,
    User,
    UserPromoGroup,
    Webhook,
    tariff_promo_groups,
)
from app.localization.texts import get_texts
from app.services import guest_purchase_service
from app.services.admin_notification_service import AdminNotificationService
from app.services.gift_claim_service import claim_gift_for_user
from app.services.gift_purchase_service import GIFT_ENABLED_KEY, purchase_gift_from_balance
from app.services.payment.common import try_fulfill_guest_purchase
from tests.fixtures.sqlite_memory import memory_session


_TABLES = [
    SystemSetting.__table__,
    Tariff.__table__,
    PromoGroup.__table__,
    tariff_promo_groups,
    UserPromoGroup.__table__,
    Subscription.__table__,
    User.__table__,
    GuestPurchase.__table__,
    Transaction.__table__,
    DiscountOffer.__table__,
    PromoOfferLog.__table__,
    PaymentMethodConfig.__table__,
    ServerSquad.__table__,
    Webhook.__table__,
]


def _gift(*, source: str, status: str, user: User | None = None) -> GuestPurchase:
    return GuestPurchase(
        id=1,
        token=generate_purchase_token(),
        contact_type='telegram',
        contact_value='11111',
        is_gift=True,
        status=status,
        source=source,
        period_days=365,
        amount_kopeks=200000,
        payment_method='balance',
        buyer=User(id=10, telegram_id=11111, username='buyer_login', first_name='Buyer'),
        user=user,
    )


async def _render(monkeypatch, purchase: GuestPurchase) -> str:
    service = AdminNotificationService(AsyncMock())
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(service, '_is_enabled', lambda: True)
    monkeypatch.setattr(service, '_notification_texts', AsyncMock(return_value=get_texts('ru')))
    monkeypatch.setattr(service, '_send_message', send)

    assert await service.send_guest_purchase_notification(purchase, 'Годовой')
    return send.await_args.args[0]


@pytest.mark.parametrize(
    ('source', 'title'),
    [('bot', 'ПОДАРОК КУПЛЕН В БОТЕ'), ('cabinet', 'ПОДАРОК ИЗ КАБИНЕТА')],
)
async def test_paid_gift_notice_names_the_buyer_and_waits_for_activation(monkeypatch, source, title):
    text = await _render(monkeypatch, _gift(source=source, status=GuestPurchaseStatus.PAID.value))

    assert title in text
    assert 'https://t.me/buyer_login' in text
    assert '11111' in text
    assert 'по коду активации' in text
    assert 'Годовой' in text
    assert '/buy/' not in text


@pytest.mark.parametrize('source', ['bot', 'cabinet'])
async def test_activated_gift_notice_names_the_activator(monkeypatch, source):
    activator = User(id=20, telegram_id=22222, username='friend_login', first_name='Friend')
    text = await _render(monkeypatch, _gift(source=source, status=GuestPurchaseStatus.DELIVERED.value, user=activator))

    assert 'ПОДАРОК АКТИВИРОВАН' in text
    assert 'https://t.me/buyer_login' in text
    assert 'https://t.me/friend_login' in text
    assert '22222' in text
    assert 'по коду активации' not in text
    assert '/buy/' not in text


async def _seed(db) -> tuple[Tariff, User, User]:
    tariff = Tariff(
        id=1,
        name='Standard Plan',
        is_active=True,
        show_in_gift=True,
        device_limit=2,
        traffic_limit_gb=50,
        period_prices={'30': 30000},
        display_order=1,
    )
    buyer = User(id=10, telegram_id=11111, username='buyer_login', balance_kopeks=100000)
    friend = User(id=20, telegram_id=22222, username='friend_login', balance_kopeks=0)
    db.add_all([SystemSetting(key=GIFT_ENABLED_KEY, value='true'), tariff, buyer, friend])
    await db.commit()
    return tariff, buyer, friend


@pytest.fixture
def admin_notice(monkeypatch):
    """Records what the notice knew at the moment it was sent."""
    seen: list[tuple[str, int | None, int | None]] = []

    async def record(purchase, tariff_name, **_kwargs):
        assert tariff_name == 'Standard Plan'
        seen.append(
            (
                purchase.status,
                purchase.buyer.id if purchase.buyer else None,
                purchase.user.id if purchase.user else None,
            )
        )

    monkeypatch.setattr(guest_purchase_service, '_send_admin_notification', record)
    return seen


@pytest.mark.parametrize('source', ['bot', 'cabinet'])
async def test_gift_bought_from_balance_is_reported_once_and_then_its_activation(monkeypatch, admin_notice, source):
    async with memory_session(monkeypatch, _TABLES) as db:
        tariff, buyer, friend = await _seed(db)
        request = {
            'buyer_id': buyer.id,
            'tariff_id': tariff.id,
            'period_days': 30,
            'expected_price_kopeks': 30000,
            'idempotency_key': 'notice_1',
            'source': source,
        }

        bought = await purchase_gift_from_balance(db, **request)
        replay = await purchase_gift_from_balance(db, **request)

        assert replay.is_idempotent_replay
        assert admin_notice == [(GuestPurchaseStatus.PAID.value, buyer.id, None)]

        with patch('app.services.subscription_service.SubscriptionService.create_remnawave_user', AsyncMock()):
            await claim_gift_for_user(db, claimant_user_id=friend.id, claim_input=bought.purchase.token)

        assert admin_notice[1:] == [(GuestPurchaseStatus.DELIVERED.value, buyer.id, friend.id)]


async def test_gift_paid_through_a_provider_is_reported_once(monkeypatch, admin_notice):
    monkeypatch.setattr(guest_purchase_service, 'notify_gift_claim_available', AsyncMock())
    monkeypatch.setattr(guest_purchase_service, '_create_nalogo_receipt_for_purchase', AsyncMock())
    async with memory_session(monkeypatch, _TABLES) as db:
        tariff, buyer, _ = await _seed(db)
        purchase = GuestPurchase(
            token=generate_purchase_token(),
            contact_type='telegram',
            contact_value=str(buyer.telegram_id),
            is_gift=True,
            status=GuestPurchaseStatus.PENDING.value,
            source='cabinet',
            tariff_id=tariff.id,
            period_days=30,
            amount_kopeks=30000,
            buyer_user_id=buyer.id,
        )
        db.add(purchase)
        await db.commit()

        for _ in range(2):  # the provider repeats its webhook
            assert await try_fulfill_guest_purchase(
                db,
                metadata={'purpose': 'guest_purchase', 'purchase_token': purchase.token},
                payment_amount_kopeks=30000,
                provider_payment_id='provider-1',
                provider_name='test',
            )

        assert admin_notice == [(GuestPurchaseStatus.PAID.value, buyer.id, None)]
