"""Покупка с лендинга на адрес, записанный на аккаунт без подтверждённой почты.

* Оформление такой покупки идёт так же, как на любой адрес (отказ до оплаты выдавал
  бы, что адрес зарегистрирован; см. ``test_replies_do_not_reveal_registered_emails``).
* При доставке покупатель получает подписку
  на отдельном аккаунте без почты и вход в него автовходом; аккаунт с
  неподтверждённым адресом покупку не получает. Повторная доставка берёт тот же
  отдельный аккаунт.
* Владелец существующего аккаунта, на который зачислена покупка, получает
  уведомление: в Telegram — кнопка кабинета, на почту — только на подтверждённый
  адрес; ни ссылки подписки, ни входа в сообщениях нет.
* Метка источника, Yandex CID и кампания с лендинга достаются только аккаунту,
  заведённому покупкой.
* PayHot считает покупку, ждущую владельца существующего аккаунта, завершённой.
"""

from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.cabinet.auth.jwt_handler import get_token_payload
from app.cabinet.routes import landing
from app.config import settings
from app.database.models import GuestPurchase, GuestPurchaseStatus, LandingPage, Tariff, User
from app.services import guest_purchase_service as service
from app.services.payment import payhot_fulfillment
from app.services.registration_access_service import RegistrationAccessDecision, RegistrationAccessReason
from tests.fixtures.sqlite_memory import memory_session


ALLOWED = RegistrationAccessDecision(True, RegistrationAccessReason.EXISTING_ACTIVE)
TABLES = [User.__table__, GuestPurchase.__table__, Tariff.__table__, LandingPage.__table__]


def _unconfirmed(**overrides) -> SimpleNamespace:
    base = dict(
        id=42,
        email='owner@example.com',
        email_verified=True,
        email_verification_source='guest_purchase',
        telegram_id=None,
        language='ru',
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _confirmed(**overrides) -> SimpleNamespace:
    return _unconfirmed(email_verification_source='cabinet', **overrides)


@pytest.fixture
def open_gate(monkeypatch):
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(landing, 'get_client_ip', lambda _request: '203.0.113.7')
    monkeypatch.setattr(landing.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))


async def _create(recipient):
    landing_page = SimpleNamespace(gift_enabled=True, payment_methods=[{'method_id': 'yookassa'}])
    create = AsyncMock(side_effect=RuntimeError('purchase record created'))
    with (
        patch.object(landing, 'get_active_landing_by_slug', AsyncMock(return_value=landing_page)),
        patch.object(landing, '_get_method_defaults', MagicMock(return_value={})),
        patch.object(
            landing,
            'validate_and_calculate',
            AsyncMock(return_value=(SimpleNamespace(show_in_gift=True, name='T'), 100)),
        ),
        patch.object(landing, 'evaluate_guest_purchase_registration', AsyncMock(return_value=(recipient, ALLOWED))),
        patch.object(landing, 'create_purchase', create),
    ):
        request = landing.PurchaseRequest(
            tariff_id=1,
            period_days=30,
            payment_method='yookassa',
            contact_type='email',
            contact_value='Owner@Example.com',
        )
        try:
            await landing.create_landing_purchase('main', request, MagicMock(cookies={}), AsyncMock())
        except RuntimeError:
            pass
    return create


# --------------------------------------------------------------------------- оформление


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'recipient', [None, _confirmed(), _unconfirmed()], ids=['new-address', 'confirmed-account', 'unconfirmed-account']
)
async def test_purchase_goes_to_payment_for_any_address(open_gate, recipient) -> None:
    create = await _create(recipient)

    create.assert_awaited_once()


# --------------------------------------------------------------------------- доставка


@pytest.fixture
def delivery(monkeypatch):
    """Доставка до ветки «у аккаунта активная подписка»: без панели и платёжек."""
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(service, '_get_or_create_default_promo_group', AsyncMock(return_value=SimpleNamespace(id=1)))
    monkeypatch.setattr(service, 'create_unique_referral_code', AsyncMock(side_effect=['REF1', 'REF2', 'REF3']))
    monkeypatch.setattr(service, 'evaluate_guest_purchase_registration', AsyncMock(return_value=(None, ALLOWED)))
    tariff = SimpleNamespace(id=1, name='Base', allowed_promo_groups=[], get_price_for_period=lambda _days: 100)
    monkeypatch.setattr(service, 'get_tariff_by_id', AsyncMock(return_value=tariff))
    monkeypatch.setattr(service, 'get_subscription_by_user_id', AsyncMock(return_value=SimpleNamespace(is_active=True)))
    mocks = SimpleNamespace(
        guest_notice=AsyncMock(),
        owner_notice=AsyncMock(),
        campaign=AsyncMock(),
    )
    monkeypatch.setattr(service, 'send_guest_notification', mocks.guest_notice)
    monkeypatch.setattr(service, 'notify_owner_about_credited_purchase', mocks.owner_notice)
    monkeypatch.setattr(service, '_send_admin_notification', AsyncMock())
    monkeypatch.setattr(service, '_attribute_purchase_campaign', mocks.campaign)
    return mocks


def _paid_purchase(**overrides) -> GuestPurchase:
    fields = dict(
        token='p' * 64,
        tariff_id=1,
        period_days=30,
        amount_kopeks=100,
        contact_type='email',
        contact_value='owner@example.com',
        payment_method='test',
        status=GuestPurchaseStatus.PAID.value,
    )
    fields.update(overrides)
    return GuestPurchase(**fields)


def _account_without_confirmation() -> User:
    return User(
        id=42,
        auth_type='email',
        email='owner@example.com',
        email_verified=True,
        email_verification_source='guest_purchase',
        password_hash='set-by-someone',
        language='ru',
        status='active',
        promo_group_id=1,
        referral_code='OWNER',
    )


async def _purchase_state(db, token: str):
    purchase = (await db.execute(GuestPurchase.__table__.select().where(GuestPurchase.token == token))).first()
    account = (await db.execute(User.__table__.select().where(User.id == purchase.user_id))).first()
    return purchase, account


@pytest.mark.asyncio
async def test_address_taken_by_an_unconfirmed_account_gets_a_separate_account(monkeypatch, delivery) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_account_without_confirmation())
        db.add(_paid_purchase())
        await db.commit()

        await service.fulfill_purchase(db, 'p' * 64)
        purchase, account = await _purchase_state(db, 'p' * 64)
        squatter = await db.get(User, 42)

    assert purchase.user_id != 42
    assert purchase.recipient_warning == service.SEPARATE_ACCOUNT_WARNING
    assert purchase.status == GuestPurchaseStatus.PENDING_ACTIVATION.value
    assert account.email is None and account.password_hash is None
    assert purchase.cabinet_password is None
    payload = get_token_payload(purchase.auto_login_token, expected_type='auto_login')
    assert payload['sub'] == str(account.id)
    assert squatter.password_hash == 'set-by-someone'
    delivery.owner_notice.assert_not_awaited()
    assert delivery.guest_notice.await_args.kwargs['is_new_account'] is True
    delivery.campaign.assert_awaited_once()


@pytest.mark.asyncio
async def test_unconfirmed_account_appearing_during_delivery_does_not_get_the_purchase(monkeypatch, delivery) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_paid_purchase())
        await db.commit()
        squatter = _account_without_confirmation()

        async def appears_meanwhile(session, *_args, **_kwargs):
            session.add(squatter)
            await session.flush()
            return squatter, False

        monkeypatch.setattr(service, '_find_or_create_user', appears_meanwhile)
        await service.fulfill_purchase(db, 'p' * 64)
        purchase, account = await _purchase_state(db, 'p' * 64)

    assert purchase.user_id not in (None, 42)
    assert purchase.recipient_warning == service.SEPARATE_ACCOUNT_WARNING
    assert account.email is None


@pytest.mark.asyncio
async def test_repeated_delivery_reuses_the_separate_account(monkeypatch, delivery) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_account_without_confirmation())
        db.add(User(id=77, auth_type='email', language='ru', status='active', promo_group_id=1, referral_code='SEP'))
        db.add(_paid_purchase(user_id=77, recipient_warning=service.SEPARATE_ACCOUNT_WARNING))
        await db.commit()
        monkeypatch.setattr(
            service, '_find_or_create_user', AsyncMock(side_effect=AssertionError('no new account lookup'))
        )

        await service.fulfill_purchase(db, 'p' * 64)
        purchase, _account = await _purchase_state(db, 'p' * 64)
        accounts = (await db.execute(User.__table__.select())).all()

    assert purchase.user_id == 77
    assert len(accounts) == 2


@pytest.mark.asyncio
async def test_own_account_from_an_earlier_delivery_attempt_is_not_treated_as_foreign(monkeypatch, delivery) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_account_without_confirmation())
        db.add(_paid_purchase(user_id=42))
        await db.commit()

        await service.fulfill_purchase(db, 'p' * 64)
        purchase, _account = await _purchase_state(db, 'p' * 64)

    assert purchase.user_id == 42
    assert purchase.recipient_warning is None


def test_status_of_a_separate_account_purchase_carries_login_but_no_address() -> None:
    purchase = SimpleNamespace(
        id=5,
        token='t' * 64,
        status=GuestPurchaseStatus.PENDING_ACTIVATION.value,
        delivered_at=None,
        paid_at=None,
        subscription_url=None,
        subscription_crypto_link=None,
        is_gift=False,
        contact_type='email',
        contact_value='owner@example.com',
        gift_recipient_type=None,
        gift_recipient_value=None,
        gift_message=None,
        period_days=30,
        tariff=SimpleNamespace(name='Base'),
        cabinet_password=None,
        auto_login_token='auto-login-jwt',
        recipient_warning=service.SEPARATE_ACCOUNT_WARNING,
        user=None,
        user_id=77,
    )

    response = landing._build_purchase_status_response(purchase)

    assert response.separate_account is True
    assert response.cabinet_email is None
    assert response.account_login_required is False


# --------------------------------------------------------------------------- существующий аккаунт: доставка


@pytest.mark.asyncio
async def test_existing_account_purchase_keeps_its_source_marks(monkeypatch) -> None:
    """Метка источника и CID с лендинга не переписывают метки существующего аккаунта."""
    from app.database.crud import yandex_client_id
    from app.services import s2s_postback_service, yandex_offline_conv_service
    from app.utils import cache as cache_module

    owner = SimpleNamespace(
        id=42,
        language='ru',
        telegram_id=None,
        email='owner@example.com',
        email_verified=True,
        email_verification_source='cabinet',
    )
    purchase = SimpleNamespace(
        id=5,
        token='p' * 64,
        status=GuestPurchaseStatus.PAID.value,
        is_gift=False,
        contact_type='email',
        contact_value='owner@example.com',
        gift_recipient_type=None,
        gift_recipient_value=None,
        tariff_id=1,
        period_days=30,
        amount_kopeks=100,
        payment_method='test',
        payment_id='pay-1',
        user_id=None,
        recipient_warning=None,
        cabinet_password=None,
        auto_login_token=None,
        subid=None,
    )
    result = MagicMock()
    result.scalars.return_value.first.return_value = purchase
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    subscription = SimpleNamespace(subscription_url='https://panel.example/sub/x', subscription_crypto_link=None)
    tariff = SimpleNamespace(
        id=1,
        name='Base',
        allowed_squads=['sq'],
        traffic_limit_gb=0,
        device_limit=1,
        get_price_for_period=lambda _days: 100,
    )
    marks = SimpleNamespace(subid=AsyncMock(), cid=AsyncMock(), campaign=AsyncMock())

    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    with ExitStack() as stack:
        for target, value in {
            'evaluate_guest_purchase_registration': AsyncMock(return_value=(owner, ALLOWED)),
            'find_guest_purchase_user': AsyncMock(return_value=owner),
            '_find_or_create_user': AsyncMock(return_value=(owner, False)),
            'get_tariff_by_id': AsyncMock(return_value=tariff),
            'get_subscription_by_user_id': AsyncMock(return_value=None),
            'create_paid_subscription': AsyncMock(return_value=subscription),
            'SubscriptionService': MagicMock(return_value=MagicMock(create_remnawave_user=AsyncMock())),
            'create_transaction': AsyncMock(),
            'notify_owner_about_credited_purchase': AsyncMock(),
            'send_guest_notification': AsyncMock(),
            '_send_admin_notification': AsyncMock(),
            '_create_nalogo_receipt_for_purchase': AsyncMock(),
            '_attribute_purchase_campaign': marks.campaign,
        }.items():
            stack.enter_context(patch.object(service, target, value))
        stack.enter_context(patch.object(cache_module.cache, 'get', AsyncMock(return_value='mark-1')))
        stack.enter_context(patch.object(yandex_client_id, 'upsert_subid', marks.subid))
        stack.enter_context(patch.object(yandex_client_id, 'get_subid', AsyncMock(return_value=None)))
        stack.enter_context(patch.object(yandex_offline_conv_service, 'store_cid', marks.cid))
        stack.enter_context(patch.object(s2s_postback_service, 'send_postback', AsyncMock()))
        await service.fulfill_purchase(db, purchase.token)

    assert purchase.status == GuestPurchaseStatus.DELIVERED.value
    assert purchase.recipient_warning == service.EXISTING_ACCOUNT_WARNING
    marks.subid.assert_not_awaited()
    marks.cid.assert_not_awaited()
    marks.campaign.assert_not_awaited()


# --------------------------------------------------------------------------- уведомление владельца


def test_owner_notice_keeps_only_a_confirmed_address() -> None:
    assert service._OwnerNotice.of(_confirmed(telegram_id=700100900)).email == 'owner@example.com'
    assert service._OwnerNotice.of(_unconfirmed(telegram_id=700100900)).email is None


class _Bot:
    def __init__(self, *, fail: bool = False):
        self.sent: list[dict] = []
        self._fail = fail

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send_message(self, **kwargs):
        if self._fail:
            raise RuntimeError('chat not found')
        self.sent.append(kwargs)


def _notice(**overrides) -> service._OwnerNotice:
    fields = dict(user_id=42, telegram_id=700100900, email=None, language='ru')
    fields.update(overrides)
    return service._OwnerNotice(**fields)


@pytest.mark.asyncio
async def test_owner_gets_a_telegram_message_with_only_a_cabinet_button(monkeypatch) -> None:
    from app import bot_factory
    from app.utils import miniapp_buttons

    bot = _Bot()
    monkeypatch.setattr(settings, 'BOT_TOKEN', '123:test', raising=False)
    monkeypatch.setattr(bot_factory, 'create_bot', lambda: bot)
    monkeypatch.setattr(miniapp_buttons, 'build_cabinet_url', lambda _path: 'https://cabinet.example/')

    await service.notify_owner_about_credited_purchase(
        _notice(), tariff_name='<b>Pro</b>', period_days=30, is_pending_activation=True
    )

    [message] = bot.sent
    assert message['chat_id'] == 700100900
    assert '&lt;b&gt;Pro&lt;/b&gt;' in message['text']
    [[button]] = message['reply_markup'].inline_keyboard
    assert button.web_app.url == 'https://cabinet.example/'
    assert button.url is None


@pytest.mark.asyncio
async def test_owner_email_goes_only_to_a_confirmed_address_and_carries_no_links(monkeypatch) -> None:
    from app.cabinet.services.email_service import email_service

    sent: list[dict] = []
    monkeypatch.setattr(email_service, 'is_configured', lambda: True)
    monkeypatch.setattr(email_service, 'send_email', lambda **kwargs: sent.append(kwargs) or True)

    await service.notify_owner_about_credited_purchase(
        _notice(telegram_id=None, email='owner@example.com'),
        tariff_name='Pro',
        period_days=30,
        is_pending_activation=False,
    )
    await service.notify_owner_about_credited_purchase(
        _notice(telegram_id=None, email=None), tariff_name='Pro', period_days=30, is_pending_activation=False
    )

    [email] = sent
    assert email['to_email'] == 'owner@example.com'
    assert 'Pro' in email['body_html']
    assert '/buy/success/' not in email['body_html']
    assert 'token' not in email['body_html'].lower()


@pytest.mark.asyncio
async def test_owner_notice_failures_are_only_logged(monkeypatch) -> None:
    from app import bot_factory
    from app.cabinet.services.email_service import email_service

    monkeypatch.setattr(settings, 'BOT_TOKEN', '123:test', raising=False)
    monkeypatch.setattr(bot_factory, 'create_bot', lambda: _Bot(fail=True))
    monkeypatch.setattr(email_service, 'is_configured', lambda: True)
    monkeypatch.setattr(email_service, 'send_email', MagicMock(side_effect=OSError('smtp down')))
    warnings: list[str] = []
    monkeypatch.setattr(service.logger, 'warning', lambda message, **_kw: warnings.append(message))
    monkeypatch.setattr(service.logger, 'exception', MagicMock(side_effect=AssertionError('warning only')))
    monkeypatch.setattr(service.logger, 'error', MagicMock(side_effect=AssertionError('warning only')))

    await service.notify_owner_about_credited_purchase(
        _notice(email='owner@example.com'), tariff_name='Pro', period_days=30, is_pending_activation=False
    )

    assert len(warnings) == 2


# --------------------------------------------------------------------------- PayHot


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('status', 'warning', 'completes'),
    [
        (GuestPurchaseStatus.PENDING_ACTIVATION.value, service.EXISTING_ACCOUNT_WARNING, True),
        (GuestPurchaseStatus.DELIVERED.value, None, True),
        (GuestPurchaseStatus.PENDING_ACTIVATION.value, None, False),
    ],
    ids=['waits-for-owner', 'delivered', 'pending-own-account'],
)
async def test_payhot_completes_a_purchase_waiting_for_the_account_owner(monkeypatch, status, warning, completes):
    payment = SimpleNamespace(
        id=7, is_paid=True, status='paid', order_id='ord-1', fulfillment_state={'kind': 'guest', 'target_id': 1}
    )
    purchase = SimpleNamespace(id=1, token='t' * 64, payment_id='ord-1', is_gift=False)
    fulfilled = SimpleNamespace(is_gift=False, status=status, recipient_warning=warning)
    db = SimpleNamespace(get=AsyncMock(return_value=payment), scalar=AsyncMock(return_value=purchase))
    complete = AsyncMock()
    monkeypatch.setattr(payhot_fulfillment, '_complete', complete)
    monkeypatch.setattr(service, 'fulfill_purchase', AsyncMock(return_value=fulfilled))

    if completes:
        await payhot_fulfillment.fulfill_payhot_payment(db, SimpleNamespace(), 7)
        complete.assert_awaited_once_with(db, 7, 'guest')
    else:
        with pytest.raises(RuntimeError):
            await payhot_fulfillment.fulfill_payhot_payment(db, SimpleNamespace(), 7)
        complete.assert_not_awaited()


@pytest.mark.parametrize(
    ('purchase_status', 'refunded_kopeks', 'expected'),
    [('failed', 10_000, True), ('failed', 0, False), ('failed', 9_999, False), ('delivered', 10_000, False)],
)
def test_status_tells_a_refund_from_a_failed_payment(purchase_status, refunded_kopeks, expected):
    purchase = GuestPurchase(
        token='r' * 64,
        status=purchase_status,
        contact_type='email',
        contact_value='buyer@example.com',
        period_days=30,
        amount_kopeks=10_000,
        refunded_kopeks=refunded_kopeks,
        is_gift=False,
    )
    assert landing._build_purchase_status_response(purchase).refunded is expected
