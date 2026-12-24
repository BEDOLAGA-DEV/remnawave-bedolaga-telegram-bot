"""Покупка с лендинга и подарок на существующий аккаунт: оплата зачисляется, но выдаётся только владельцу.

Контакт покупки (почта или @username) может принадлежать аккаунту, который
существовал до неё. Тогда:

* оплата применяется к этому аккаунту, а покупатель получает лишь «оплачено,
  войдите в кабинет или бот» — без ссылки подписки, крипто-ссылки, пароля и
  входа в аккаунт (ни в статусе, ни в активации, ни в приёме подарка);
* аккаунту не ставится пароль и не меняется отметка email;
* покупку, ждущую активации, активирует только вошедший владелец; публичная
  ссылка /landing/activate/{token} для неё отвечает ``account_login_required``,
  а таймер повторов её не трогает;
* подарок по ссылке на существующую почту не принимается: владелец принимает его
  сам из кабинета или бота.

Новый аккаунт, созданный покупкой, по-прежнему получает пароль и вход, но его
адрес помечен источником ``guest_purchase``: подтверждённым он не считается.
Адреса из ADMIN_EMAILS не принимаются ни при оформлении, ни при доставке, ни при
приёме подарка, а одноразовый вход не открывает аккаунты с ролью в кабинете.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.cabinet.routes import landing
from app.config import settings
from app.database.models import GuestPurchase, GuestPurchaseStatus, User
from app.services import guest_purchase_service as service
from app.services.rbac_bootstrap_service import has_proven_email, is_user_admin_by_env
from app.services.registration_access_service import RegistrationAccessDecision, RegistrationAccessReason
from tests.fixtures.sqlite_memory import memory_session


EXISTING = service.EXISTING_ACCOUNT_WARNING


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalars(self):
        return self

    def first(self):
        return self._value


@asynccontextmanager
async def _unreachable_bot():
    raise RuntimeError('Bot API is not reachable in tests')
    yield  # pragma: no cover


@pytest.fixture
def account_defaults(monkeypatch):
    monkeypatch.setattr(service, '_get_or_create_default_promo_group', AsyncMock(return_value=SimpleNamespace(id=1)))
    monkeypatch.setattr(service, 'create_unique_referral_code', AsyncMock(return_value='REFCODE'))


# --------------------------------------------------------------------------- _find_or_create_user


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('auth_type', 'email_verified', 'source'),
    [
        ('google', True, 'oauth_google'),  # вход только через Google, пароля нет
        ('email', False, None),  # регистрация, не подтверждённая письмом
        ('telegram', True, None),
    ],
)
async def test_existing_account_gets_no_password_and_keeps_its_email_mark(
    monkeypatch, account_defaults, auth_type, email_verified, source
) -> None:
    async with memory_session(monkeypatch, [User.__table__]) as db:
        owner = User(
            auth_type=auth_type,
            email='owner@example.com',
            email_verified=email_verified,
            email_verification_source=source,
            password_hash=None,
            promo_group_id=1,
            referral_code='OWN',
        )
        db.add(owner)
        await db.commit()
        purchase = SimpleNamespace(cabinet_password=None)

        user, created = await service._find_or_create_user(db, 'email', 'Owner@Example.com', purchase=purchase)

        assert user.id == owner.id, 'тот же ящик в другом регистре — тот же аккаунт'
        assert created is False
        assert user.password_hash is None
        assert purchase.cabinet_password is None
        assert user.email_verified is email_verified
        assert user.email_verification_source == source


@pytest.mark.asyncio
async def test_new_email_account_signs_in_by_password_but_its_address_is_not_confirmed(
    monkeypatch, account_defaults
) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'buyer@example.com', raising=False)
    async with memory_session(monkeypatch, [User.__table__]) as db:
        purchase = SimpleNamespace(cabinet_password=None)

        user, created = await service._find_or_create_user(db, 'email', 'Buyer@Example.com', purchase=purchase)

        assert created is True
        assert user.email == 'buyer@example.com'
        assert user.password_hash and purchase.cabinet_password
        assert user.email_verified is True
        assert user.email_verification_source == service.GUEST_PURCHASE_EMAIL_SOURCE
        assert not has_proven_email(user)
        assert not is_user_admin_by_env(user).is_admin, 'адрес покупателя не даёт прав администратора'


@pytest.mark.asyncio
async def test_new_telegram_recipient_is_reported_as_created(monkeypatch, account_defaults) -> None:
    from app import bot_factory

    monkeypatch.setattr(bot_factory, 'create_bot', lambda *a, **k: _unreachable_bot())
    async with memory_session(monkeypatch, [User.__table__]) as db:
        db.add(User(auth_type='telegram', telegram_id=1, username='taken_name', promo_group_id=1, referral_code='R'))
        await db.commit()

        _, existing_created = await service._find_or_create_user(db, 'telegram', '@Taken_Name')
        _, new_created = await service._find_or_create_user(db, 'telegram', '@fresh_name')

    assert existing_created is False
    assert new_created is True


# --------------------------------------------------------------------------- status page


def _purchase(**overrides) -> SimpleNamespace:
    now = datetime.now(UTC)
    base = dict(
        id=5,
        token='t' * 64,
        status=GuestPurchaseStatus.DELIVERED.value,
        delivered_at=now,
        paid_at=now,
        subscription_url='https://panel.example/sub/owner',
        subscription_crypto_link='happ://crypt/owner',
        is_gift=False,
        contact_type='email',
        contact_value='owner@example.com',
        gift_recipient_type=None,
        gift_recipient_value=None,
        gift_message=None,
        period_days=30,
        tariff=SimpleNamespace(name='Base'),
        cabinet_password='plain',
        auto_login_token='auto-login-jwt',
        recipient_warning=None,
        user=None,
        user_id=42,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.parametrize(
    'overrides',
    [
        {},
        {'status': GuestPurchaseStatus.PENDING_ACTIVATION.value, 'delivered_at': None},
        {'contact_type': 'telegram', 'contact_value': '@owner'},
    ],
    ids=['delivered', 'pending-activation', 'telegram-contact'],
)
def test_status_of_a_purchase_for_an_existing_account_shows_only_login_required(overrides) -> None:
    response = landing._build_purchase_status_response(_purchase(recipient_warning=EXISTING, **overrides))

    assert response.account_login_required is True
    assert response.subscription_url is None
    assert response.subscription_crypto_link is None
    assert response.cabinet_email is None
    assert response.cabinet_password is None
    assert response.auto_login_token is None
    assert response.tariff_name == 'Base' and response.period_days == 30


def test_status_of_a_new_account_purchase_still_carries_its_access() -> None:
    response = landing._build_purchase_status_response(_purchase())

    assert response.account_login_required is False
    assert response.subscription_url == 'https://panel.example/sub/owner'
    assert response.cabinet_email == 'owner@example.com'
    assert response.auto_login_token == 'auto-login-jwt'


def test_signed_in_owner_sees_the_link_but_no_credentials() -> None:
    response = landing._build_purchase_status_response(_purchase(recipient_warning=EXISTING), viewer_is_owner=True)

    assert response.account_login_required is False
    assert response.subscription_url == 'https://panel.example/sub/owner'
    assert response.cabinet_password is None
    assert response.auto_login_token is None


# --------------------------------------------------------------------------- fulfilment


@pytest.mark.asyncio
async def test_fulfilment_refuses_an_admin_address_before_touching_accounts(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'Owner@Example.com', raising=False)
    purchase = _purchase(
        status=GuestPurchaseStatus.PAID.value, contact_value='owner@example.com', tariff_id=1, user_id=None
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult(purchase))
    allowed = RegistrationAccessDecision(True, RegistrationAccessReason.EXISTING_ACTIVE)
    lookup = AsyncMock(side_effect=AssertionError('account lookup must not run'))

    with (
        patch.object(service, 'evaluate_guest_purchase_registration', AsyncMock(return_value=(None, allowed))),
        patch.object(service, '_find_or_create_user', lookup),
    ):
        with pytest.raises(service.GuestPurchaseError) as refused:
            await service.fulfill_purchase(db, purchase.token)

    assert refused.value.status_code == 403
    lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_fulfilment_marks_a_purchase_for_an_existing_account_and_issues_no_login(monkeypatch) -> None:
    """Аккаунт был до покупки: отметка на покупке, вход покупателю не выдаётся."""
    purchase = _purchase(
        status=GuestPurchaseStatus.PAID.value, tariff_id=1, user_id=None, auto_login_token=None, cabinet_password=None
    )
    owner = SimpleNamespace(
        id=42,
        language='ru',
        telegram_id=None,
        email='owner@example.com',
        email_verified=True,
        email_verification_source='cabinet',
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult(purchase))
    allowed = RegistrationAccessDecision(True, RegistrationAccessReason.EXISTING_ACTIVE)
    active = SimpleNamespace(is_active=True)
    tariff = SimpleNamespace(id=1, name='Base', get_price_for_period=lambda _days: 100)
    guest_notice = AsyncMock()
    owner_notice = AsyncMock()

    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    with (
        patch.object(service, 'evaluate_guest_purchase_registration', AsyncMock(return_value=(owner, allowed))),
        patch.object(service, 'find_guest_purchase_user', AsyncMock(return_value=owner)),
        patch.object(service, '_find_or_create_user', AsyncMock(return_value=(owner, False))),
        patch.object(service, 'get_tariff_by_id', AsyncMock(return_value=tariff)),
        patch.object(service, 'get_subscription_by_user_id', AsyncMock(return_value=active)),
        patch.object(service, 'send_guest_notification', guest_notice),
        patch.object(service, 'notify_owner_about_credited_purchase', owner_notice),
        patch.object(service, '_send_admin_notification', AsyncMock()),
        patch.object(service, '_create_nalogo_receipt_for_purchase', AsyncMock()),
        patch.object(service, '_attribute_purchase_campaign', AsyncMock()) as attribute_campaign,
    ):
        await service.fulfill_purchase(db, purchase.token)

    assert purchase.status == GuestPurchaseStatus.PENDING_ACTIVATION.value
    assert purchase.user_id == 42
    assert purchase.recipient_warning == EXISTING
    assert purchase.auto_login_token is None
    # Письмо со ссылкой на страницу покупки не уходит: владельцу — своё уведомление.
    guest_notice.assert_not_awaited()
    owner_notice.assert_awaited_once()
    assert owner_notice.await_args.args[0].email == 'owner@example.com'
    assert owner_notice.await_args.kwargs['is_pending_activation'] is True
    # Кампания с лендинга не переписывает кампанию и пригласившего существующего аккаунта.
    attribute_campaign.assert_not_awaited()


# --------------------------------------------------------------------------- activation


@pytest.mark.asyncio
async def test_public_link_cannot_activate_a_purchase_for_an_existing_account() -> None:
    purchase = _purchase(status=GuestPurchaseStatus.PENDING_ACTIVATION.value, recipient_warning=EXISTING)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult(purchase))

    with pytest.raises(service.GuestPurchaseLoginRequiredError):
        await service.activate_purchase(db, purchase.token, by_link_only=True)

    assert purchase.status == GuestPurchaseStatus.PENDING_ACTIVATION.value


@pytest.mark.asyncio
@pytest.mark.parametrize('overrides', [{'user_id': 99}, {'is_gift': True}], ids=['someone-else', 'gift'])
async def test_signed_in_user_activates_only_own_purchase(overrides) -> None:
    purchase = _purchase(status=GuestPurchaseStatus.PENDING_ACTIVATION.value, recipient_warning=EXISTING, **overrides)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult(purchase))

    with pytest.raises(service.GuestPurchaseError) as refused:
        await service.activate_purchase(db, purchase.token, owner_user_id=42)

    assert refused.value.status_code == 404


@pytest.fixture
def open_gate(monkeypatch):
    monkeypatch.setattr(landing, 'get_client_ip', lambda _request: '203.0.113.7')
    monkeypatch.setattr(landing.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(landing.RateLimitCache, 'is_rate_limited', AsyncMock(return_value=False))


@pytest.mark.asyncio
async def test_public_activate_route_answers_login_required(monkeypatch, open_gate) -> None:
    monkeypatch.setattr(
        landing, 'activate_guest_purchase', AsyncMock(side_effect=service.GuestPurchaseLoginRequiredError())
    )

    with pytest.raises(HTTPException) as refused:
        await landing.activate_purchase('t' * 64, raw_request=MagicMock(), db=AsyncMock())

    assert refused.value.status_code == 403
    assert refused.value.detail['code'] == 'account_login_required'
    assert landing.activate_guest_purchase.await_args.kwargs == {
        'by_link_only': True,
        'as_copy': False,
        'ask_tariff_choice': False,
    }


@pytest.mark.asyncio
async def test_owner_activation_route_returns_the_owner_view(monkeypatch, open_gate) -> None:
    purchase = _purchase(recipient_warning=EXISTING)
    activate = AsyncMock(return_value=purchase)
    monkeypatch.setattr(landing, 'activate_guest_purchase', activate)

    response = await landing.activate_my_purchase('t' * 64, user=SimpleNamespace(id=42), db=AsyncMock())

    assert activate.await_args.kwargs == {
        'owner_user_id': 42,
        'target_subscription_id': None,
        'as_copy': False,
        'ask_tariff_choice': False,
    }
    assert response.subscription_url == 'https://panel.example/sub/owner'
    assert response.account_login_required is False
    assert response.auto_login_token is None


@pytest.mark.asyncio
async def test_owner_activation_route_passes_the_chosen_subscription(monkeypatch, open_gate) -> None:
    activate = AsyncMock(return_value=_purchase(recipient_warning=EXISTING))
    monkeypatch.setattr(landing, 'activate_guest_purchase', activate)

    await landing.activate_my_purchase(
        't' * 64,
        body=landing.ActivateMyPurchaseRequest(target_subscription_id=7, ask_tariff_choice=True),
        user=SimpleNamespace(id=42),
        db=AsyncMock(),
    )

    assert activate.await_args.kwargs == {
        'owner_user_id': 42,
        'target_subscription_id': 7,
        'as_copy': False,
        'ask_tariff_choice': True,
    }


@pytest.mark.asyncio
async def test_owner_activation_question_lists_the_owners_subscriptions(monkeypatch, open_gate) -> None:
    live = SimpleNamespace(id=7, end_date=datetime(2027, 1, 1, tzinfo=UTC), tariff_id=3)
    monkeypatch.setattr(
        landing,
        'activate_guest_purchase',
        AsyncMock(side_effect=service.TariffChoiceRequiredError(purchase_id=5, subscriptions=[live])),
    )

    with pytest.raises(HTTPException) as asked:
        await landing.activate_my_purchase(
            't' * 64,
            body=landing.ActivateMyPurchaseRequest(ask_tariff_choice=True),
            user=SimpleNamespace(id=42),
            db=AsyncMock(),
        )

    assert asked.value.status_code == 409
    assert asked.value.detail['code'] == 'tariff_choice_required'
    assert asked.value.detail['subscriptions']


def test_owner_activation_choice_is_one_of_extend_or_copy() -> None:
    with pytest.raises(ValueError):
        landing.ActivateMyPurchaseRequest(target_subscription_id=7, as_copy=True)


@pytest.mark.asyncio
async def test_retry_timer_leaves_purchases_for_existing_accounts_to_their_owner(monkeypatch) -> None:
    from app.database.models import LandingPage, Tariff

    activate = AsyncMock()
    monkeypatch.setattr(service, 'activate_purchase', activate)
    monkeypatch.setattr(service, '_increment_retry_count', AsyncMock())
    monkeypatch.setattr(service, '_fail_exhausted_purchases_batch', AsyncMock())
    old = datetime.now(UTC) - timedelta(minutes=30)
    async with memory_session(
        monkeypatch, [User.__table__, GuestPurchase.__table__, Tariff.__table__, LandingPage.__table__]
    ) as db:
        db.add(User(id=42, email='owner@example.com', language='ru', status='active'))
        for token, warning in (('a' * 64, EXISTING), ('b' * 64, None)):
            db.add(
                GuestPurchase(
                    token=token,
                    tariff_id=None,
                    period_days=30,
                    amount_kopeks=100,
                    contact_type='email',
                    contact_value='owner@example.com',
                    payment_method='test',
                    status=GuestPurchaseStatus.PENDING_ACTIVATION.value,
                    user_id=42,
                    paid_at=old,
                    recipient_warning=warning,
                )
            )
        await db.commit()

        @asynccontextmanager
        async def same_session():
            yield db

        from app.database import database

        monkeypatch.setattr(database, 'AsyncSessionLocal', same_session)
        await service.retry_stuck_pending_activation(db)

    assert [call.args[1] for call in activate.await_args_list] == ['b' * 64]


# --------------------------------------------------------------------------- web gift claim


def _confirmed_owner(user_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id, email='owner@example.com', email_verified=True, email_verification_source='cabinet'
    )


def _unconfirmed_owner(user_id: int) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, email='owner@example.com', email_verified=True, email_verification_source=None)


def _gift(**overrides) -> SimpleNamespace:
    base = dict(
        id=8,
        token='G' * 64,
        is_gift=True,
        status=GuestPurchaseStatus.PAID.value,
        buyer_user_id=None,
        user_id=None,
        tariff_id=1,
        period_days=30,
        subscription_url='https://panel.example/sub/claimed',
        subscription_crypto_link=None,
        cabinet_password=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


async def _claim(gift, email: str, **patches):
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult(gift))
    defaults = {
        'get_client_ip': MagicMock(return_value='203.0.113.9'),
        'get_tariff_by_id': AsyncMock(return_value=SimpleNamespace(name='Gift')),
        'evaluate_public_registration': AsyncMock(
            return_value=RegistrationAccessDecision(True, RegistrationAccessReason.EXISTING_ACTIVE)
        ),
        'raise_for_registration_decision': MagicMock(),
    }
    defaults.update(patches)
    with (
        patch.object(landing.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False)),
        patch.object(landing.RateLimitCache, 'is_subject_rate_limited', AsyncMock(return_value=False)),
        patch.multiple(landing, **defaults),
    ):
        return await landing.claim_gift(gift.token, landing.GiftClaimRequest(email=email), MagicMock(), db)


@pytest.mark.asyncio
async def test_gift_for_an_existing_address_waits_for_its_owner(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    gift = _gift()
    claim = AsyncMock(side_effect=AssertionError('the gift must not be claimed here'))
    create = AsyncMock(side_effect=AssertionError('no account work for an existing address'))

    response = await _claim(
        gift,
        'owner@example.com',
        get_user_by_email=AsyncMock(return_value=_confirmed_owner(42)),
        claim_gift_for_user=claim,
        _find_or_create_user=create,
    )

    assert response.account_login_required is True
    assert response.subscription_url is None and response.auto_login_token is None
    assert gift.user_id is None and gift.status == GuestPurchaseStatus.PAID.value


@pytest.mark.asyncio
async def test_gift_for_an_unconfirmed_address_waits_like_any_existing_account(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    gift = _gift()

    response = await _claim(
        gift,
        'owner@example.com',
        get_user_by_email=AsyncMock(return_value=_unconfirmed_owner(42)),
        claim_gift_for_user=AsyncMock(side_effect=AssertionError('must not claim')),
        _find_or_create_user=AsyncMock(side_effect=AssertionError('no account work')),
    )

    assert response.account_login_required is True
    assert response.subscription_url is None and response.auto_login_token is None
    assert gift.user_id is None and gift.status == GuestPurchaseStatus.PAID.value


@pytest.mark.asyncio
async def test_gift_accepted_into_a_new_account_signs_the_claimer_in(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    gift = _gift()
    delivered = _gift(status=GuestPurchaseStatus.DELIVERED.value, user_id=55)

    response = await _claim(
        gift,
        'new@example.com',
        get_user_by_email=AsyncMock(return_value=None),
        _find_or_create_user=AsyncMock(return_value=(SimpleNamespace(id=55), True)),
        claim_gift_for_user=AsyncMock(return_value=delivered),
    )

    from app.cabinet.auth.jwt_handler import get_token_payload

    assert response.account_login_required is False
    assert response.subscription_url == 'https://panel.example/sub/claimed'
    assert get_token_payload(response.auto_login_token, expected_type='auto_login')['sub'] == '55'


@pytest.mark.asyncio
async def test_gift_address_taken_at_the_same_moment_is_not_claimed(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    gift = _gift()

    response = await _claim(
        gift,
        'race@example.com',
        get_user_by_email=AsyncMock(return_value=None),
        _find_or_create_user=AsyncMock(return_value=(_confirmed_owner(56), False)),
        claim_gift_for_user=AsyncMock(side_effect=AssertionError('must not claim')),
    )

    assert response.account_login_required is True
    assert response.auto_login_token is None


@pytest.mark.asyncio
async def test_gift_address_taken_at_the_same_moment_by_an_unconfirmed_account_is_not_claimed(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)

    response = await _claim(
        _gift(),
        'race@example.com',
        get_user_by_email=AsyncMock(return_value=None),
        _find_or_create_user=AsyncMock(return_value=(_unconfirmed_owner(56), False)),
        claim_gift_for_user=AsyncMock(side_effect=AssertionError('must not claim')),
    )

    assert response.account_login_required is True
    assert response.auto_login_token is None


@pytest.mark.asyncio
async def test_gift_cannot_be_claimed_with_an_admin_address(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'owner@example.com', raising=False)

    with pytest.raises(HTTPException) as refused:
        await _claim(
            _gift(),
            'OWNER@example.com',
            get_user_by_email=AsyncMock(side_effect=AssertionError('refused before the lookup')),
        )

    assert refused.value.status_code == 403


# --------------------------------------------------------------------------- creation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'body',
    [
        dict(contact_type='email', contact_value='owner@example.com'),
        dict(
            contact_type='email',
            contact_value='buyer@example.com',
            is_gift=True,
            gift_recipient_type='email',
            gift_recipient_value='Owner@Example.com',
        ),
    ],
    ids=['self-purchase', 'gift'],
)
async def test_purchase_for_an_admin_address_is_refused_before_payment(monkeypatch, open_gate, body) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'owner@example.com', raising=False)
    landing_page = SimpleNamespace(gift_enabled=True, payment_methods=[{'method_id': 'yookassa'}])
    create = AsyncMock(side_effect=AssertionError('no purchase record for an admin address'))
    with (
        patch.object(landing, 'get_active_landing_by_slug', AsyncMock(return_value=landing_page)),
        patch.object(landing, '_get_method_defaults', MagicMock(return_value={})),
        patch.object(
            landing,
            'validate_and_calculate',
            AsyncMock(return_value=(SimpleNamespace(show_in_gift=True, name='T'), 100)),
        ),
        patch.object(landing, 'create_purchase', create),
    ):
        with pytest.raises(HTTPException) as refused:
            await landing.create_landing_purchase(
                'main',
                landing.PurchaseRequest(tariff_id=1, period_days=30, payment_method='yookassa', **body),
                MagicMock(),
                AsyncMock(),
            )

    assert refused.value.status_code == 403
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_list_shows_only_own_purchases_waiting_for_activation(monkeypatch) -> None:
    from app.database.models import LandingPage, Tariff

    async with memory_session(
        monkeypatch, [User.__table__, GuestPurchase.__table__, Tariff.__table__, LandingPage.__table__]
    ) as db:
        db.add_all(
            [
                User(id=42, email='owner@example.com', language='ru', status='active'),
                User(id=43, email='other@example.com', language='ru', status='active'),
            ]
        )
        rows = [
            ('a' * 64, 42, False, GuestPurchaseStatus.PENDING_ACTIVATION.value),
            ('b' * 64, 43, False, GuestPurchaseStatus.PENDING_ACTIVATION.value),
            ('c' * 64, 42, True, GuestPurchaseStatus.PENDING_ACTIVATION.value),
            ('d' * 64, 42, False, GuestPurchaseStatus.DELIVERED.value),
        ]
        for token, user_id, is_gift, status in rows:
            db.add(
                GuestPurchase(
                    token=token,
                    period_days=30,
                    amount_kopeks=100,
                    contact_type='email',
                    contact_value='x@example.com',
                    payment_method='test',
                    status=status,
                    user_id=user_id,
                    is_gift=is_gift,
                )
            )
        await db.commit()

        pending = await landing.list_my_pending_purchases(user=SimpleNamespace(id=42), db=db)

    assert [item.token for item in pending] == ['a' * 64]
