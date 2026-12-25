"""#2985: a paid landing purchase must reach the existing email owner's subscription.

The payment is applied to the account that already holds the address, but the
buyer only sees «paid, sign in»: no subscription link, password or one-click
login for that account, and its password and email mark stay untouched.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.cabinet.routes.landing import _build_purchase_status_response
from app.config import settings
from app.database.models import Base, EtoplatezhiPayment, GuestPurchase, Subscription, Tariff, Transaction, User
from app.services import guest_purchase_service as guest
from app.services.payment.etoplatezhi import EtoplatezhiPaymentMixin
from app.utils.cache import cache
from tests.fixtures.postgres_db import postgres_session


pytestmark = pytest.mark.postgres


@pytest.mark.parametrize('multi', [False, True])
@pytest.mark.parametrize(
    ('history', 'old_tariff', 'owner_auth'),
    [
        ('expired_trial', None, 'email'),
        ('expired_trial', 1, 'email'),
        ('expired_paid', 1, 'email'),
        ('active_paid', 1, 'email'),
        ('new', None, 'email'),
        ('expired_trial', None, 'telegram'),
        ('active_paid', 1, 'telegram'),
        ('expired_paid', 1, 'google'),
        ('active_paid', 1, 'google'),
    ],
)
async def test_etoplatezhi_guest_purchase_reaches_email_owner(
    postgres_database, monkeypatch, multi, history, old_tariff, owner_auth
):
    # Catches identity duplication, skipped trial conversion, wrong owner and duplicate delivery/ledger.
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', multi)
    monkeypatch.setattr(settings, 'RESET_DEVICES_ON_RENEWAL', False)
    monkeypatch.setattr(cache, 'get', AsyncMock(return_value=None))
    for name in ['send_guest_notification', '_send_admin_notification', '_create_nalogo_receipt_for_purchase']:
        monkeypatch.setattr(guest, name, AsyncMock())

    async def provision(_self, db, subscription, **kwargs):
        # External panel boundary only: preserve real identity resolution and subscription CRUD.
        subscription.subscription_url = 'https://vpn.example/sub/test'
        await db.commit()
        return SimpleNamespace(id=9001)

    monkeypatch.setattr(guest.SubscriptionService, 'create_remnawave_user', provision)
    now = datetime.now(UTC)
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        tariff = Tariff(
            id=1,
            name='Test',
            is_active=True,
            traffic_limit_gb=100,
            device_limit=2,
            period_prices={'30': 29900},
            allowed_squads=['test-squad'],
        )
        db.add(tariff)
        if history != 'new':
            db.add(
                User(
                    id=42,
                    email='buyer@example.com',
                    auth_type=owner_auth,
                    telegram_id=101 if owner_auth == 'telegram' else None,
                    google_id='google-uid-1' if owner_auth == 'google' else None,
                    # Вход только через Google: пароля у аккаунта нет.
                    password_hash=None if owner_auth == 'google' else 'test-only-hash',
                    email_verified=True,
                    email_verification_source='oauth_google' if owner_auth == 'google' else 'cabinet',
                    language='ru',
                    status='active',
                    balance_kopeks=500,
                )
            )
            await db.commit()
            db.add(
                Subscription(
                    id=7,
                    user_id=42,
                    tariff_id=old_tariff,
                    is_trial=history == 'expired_trial',
                    status='active' if history == 'active_paid' else 'expired',
                    start_date=now - timedelta(days=31),
                    end_date=now + timedelta(days=5 if history == 'active_paid' else -1),
                    traffic_limit_gb=10,
                    device_limit=1,
                    connected_squads=['test-squad'],
                )
            )
        purchase = GuestPurchase(
            token='p' * 64,
            tariff_id=1,
            period_days=30,
            amount_kopeks=29900,
            contact_type='email',
            contact_value='buyer@example.com',
            is_gift=False,
            payment_method='etoplatezhi',
            status='pending',
        )
        payment = EtoplatezhiPayment(
            order_id='test-guest-payment',
            amount_kopeks=29900,
            status='success',
            is_paid=True,
            metadata_json={'purpose': 'guest_purchase', 'purchase_token': purchase.token},
        )
        db.add_all([purchase, payment])
        await db.commit()
        handler = EtoplatezhiPaymentMixin()
        for _ in range(2):
            locked = await db.scalar(
                select(EtoplatezhiPayment).where(EtoplatezhiPayment.id == payment.id).with_for_update()
            )
            assert await handler._finalize_etoplatezhi_payment(db, locked, trigger='test')
        await db.refresh(purchase, attribute_names=['user', 'tariff'])
        users = (await db.scalars(select(User))).all()
        assert len(users) == 1
        owner = users[0]
        assert owner.email == 'buyer@example.com' and owner.status == 'active'
        assert purchase.user_id == owner.id
        if history != 'new':
            assert owner.id == 42 and owner.balance_kopeks == 500
            # Аккаунт существовал до покупки: покупатель не получает ни входа, ни ссылки.
            assert owner.password_hash == (None if owner_auth == 'google' else 'test-only-hash')
            assert owner.email_verification_source == ('oauth_google' if owner_auth == 'google' else 'cabinet')
            assert purchase.recipient_warning == guest.EXISTING_ACCOUNT_WARNING
            assert purchase.auto_login_token is None and purchase.cabinet_password is None
        else:
            assert purchase.recipient_warning is None
            assert owner.email_verification_source == guest.GUEST_PURCHASE_EMAIL_SOURCE
        subscriptions = (await db.scalars(select(Subscription))).all()
        transactions = (await db.scalars(select(Transaction))).all()
        response = _build_purchase_status_response(purchase)
        assert response.account_login_required is (history != 'new')
        if history != 'new':
            assert response.subscription_url is None and response.subscription_crypto_link is None
            assert response.cabinet_email is None and response.cabinet_password is None
            assert response.auto_login_token is None
        if history == 'active_paid':
            assert purchase.status == response.status == 'pending_activation'
            assert len(subscriptions) == 1 and subscriptions[0].id == 7
            assert subscriptions[0].end_date == now + timedelta(days=5)
            assert transactions == []
            with pytest.raises(guest.GuestPurchaseLoginRequiredError):
                await guest.activate_purchase(db, purchase.token, by_link_only=True)
            with pytest.raises(guest.GuestPurchaseError):
                await guest.activate_purchase(db, purchase.token, owner_user_id=43)
            await guest.activate_purchase(db, purchase.token, owner_user_id=42)
            await guest.activate_purchase(db, purchase.token, owner_user_id=42)
            await db.refresh(subscriptions[0])
            assert purchase.status == 'delivered'
            assert subscriptions[0].end_date == now + timedelta(days=35)
            transactions = (await db.scalars(select(Transaction))).all()
            assert len(transactions) == 1
            assert transactions[0].user_id == 42 and transactions[0].amount_kopeks == -29900
        else:
            assert purchase.status == response.status == 'delivered'
            paid = [sub for sub in subscriptions if sub.status == 'active' and not sub.is_trial]
            assert len(paid) == 1 and paid[0].user_id == owner.id and paid[0].tariff_id == 1
            assert now + timedelta(days=29) < paid[0].end_date < now + timedelta(days=31)
            assert paid[0].traffic_limit_gb == 100 and paid[0].device_limit == 2
            if history == 'new':
                assert response.subscription_url == 'https://vpn.example/sub/test'
                assert response.cabinet_email == 'buyer@example.com'
            else:
                owner_view = _build_purchase_status_response(purchase, viewer_is_owner=True)
                assert owner_view.subscription_url == 'https://vpn.example/sub/test'
            assert len(transactions) == 1
            assert transactions[0].user_id == owner.id and transactions[0].amount_kopeks == -29900
            assert transactions[0].external_id == 'test-guest-payment'
            keeps_old_paid_row = multi and old_tariff is None and history not in ['new', 'expired_trial']
            assert len(subscriptions) == (2 if keeps_old_paid_row else 1)
            if history == 'expired_trial':
                assert paid[0].id == 7  # Convert the trial in place, including the legacy tariff-less case.
        await db.refresh(payment)
        assert payment.is_paid and payment.status == 'success'
