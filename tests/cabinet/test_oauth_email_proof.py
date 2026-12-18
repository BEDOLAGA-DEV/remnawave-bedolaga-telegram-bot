"""Вход и привязка через соцсеть: когда адрес подтверждается и какой адрес записывается.

* Вход через уже привязанные Google/Discord с тем же адресом, что на аккаунте,
  подтверждает адрес: это вход изнутри аккаунта.
* Переход аккаунта к владельцу ящика по входу через Google/Discord идёт под
  блокировкой строки, гасит прежние входы, снимает пригласившего и кампанию,
  выбранные до подтверждения, и меняет ссылки подписок.
* Новый аккаунт получает адрес от соцсети, только если она его подтвердила и он
  свободен; адрес из ADMIN_EMAILS от VK и Yandex не записывается.
* Привязка Google/Discord с тем же адресом подтверждает его — у аккаунта с
  Telegram только если привязку начали из входа через Telegram или соцсеть.
"""

from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.cabinet.routes import account_linking
from app.cabinet.routes.oauth import oauth_callback
from app.config import settings
from app.database.models import UserStatus


OAUTH = 'app.cabinet.routes.oauth'


def _user_info(*, email: str | None = 'alice@example.com', email_verified: bool = True) -> MagicMock:
    info = MagicMock()
    info.provider_id = 'provider-uid-1'
    info.email = email
    info.email_verified = email_verified
    info.first_name = 'Alice'
    info.last_name = None
    info.username = 'alice'
    return info


def _account(**overrides) -> SimpleNamespace:
    base = dict(
        id=300,
        telegram_id=None,
        email='alice@example.com',
        email_verified=True,
        email_verification_source=None,
        email_verified_at=None,
        email_verification_token=None,
        email_verification_expires=None,
        password_hash='typed-at-sign-up',
        password_reset_token=None,
        password_reset_expires=None,
        google_id=None,
        yandex_id=None,
        discord_id=None,
        vk_id=None,
        status=UserStatus.ACTIVE.value,
        referred_by_id=77,
        pending_campaign_slug='spring',
        cabinet_auth_version=0,
        updated_at=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _request() -> MagicMock:
    request = MagicMock()
    request.code = 'code'
    request.state = 'state'
    request.device_id = None
    request.campaign_slug = None
    request.referral_code = None
    return request


def _callback(stack: ExitStack, *, info, by_provider=None, by_email=None, **extra) -> SimpleNamespace:
    mocks = SimpleNamespace(
        finalize=AsyncMock(return_value=MagicMock(campaign_bonus=None)),
        complete=AsyncMock(return_value=None),
        rotate=AsyncMock(),
        link=AsyncMock(),
        create=AsyncMock(),
        lock=AsyncMock(return_value=by_email),
    )
    targets = {
        'validate_oauth_state': AsyncMock(return_value={'linking': 'false'}),
        'get_provider': MagicMock(
            return_value=MagicMock(exchange_code=AsyncMock(return_value={}), get_user_info=AsyncMock(return_value=info))
        ),
        'get_user_by_oauth_provider': AsyncMock(return_value=by_provider),
        'get_user_by_email': AsyncMock(return_value=by_email),
        'set_user_oauth_provider_id': mocks.link,
        '_finalize_oauth_login': mocks.finalize,
        '_complete_email_proof': mocks.complete,
        '_user_to_response': MagicMock(),
        '_gate_oauth_identity': AsyncMock(),
        'lock_user_row': mocks.lock,
        'rotate_subscription_links': mocks.rotate,
        'create_user_by_oauth': mocks.create,
    }
    targets.update(extra)
    for name, value in targets.items():
        stack.enter_context(patch(f'{OAUTH}.{name}', value))
    return mocks


# --------------------------------------------------------------------------- вход через привязанную соцсеть


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['google', 'discord'])
async def test_sign_in_with_a_linked_trusted_provider_confirms_the_same_address(provider) -> None:
    account = _account(**{f'{provider}_id': 'provider-uid-1'})
    with ExitStack() as stack:
        mocks = _callback(stack, info=_user_info(email='Alice@Example.com'), by_provider=account)
        await oauth_callback(provider=provider, request=_request(), db=AsyncMock())

    assert account.email_verification_source == f'oauth_{provider}'
    assert account.password_hash == 'typed-at-sign-up', 'вход изнутри аккаунта ничего не отнимает'
    mocks.complete.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('provider', 'info'),
    [
        ('vk', _user_info()),
        ('google', _user_info(email='someone-else@example.com')),
        ('google', _user_info(email_verified=False)),
    ],
    ids=['unconfirming-provider', 'other-address', 'address-not-confirmed-by-provider'],
)
async def test_sign_in_with_a_linked_provider_confirms_nothing_else(provider, info) -> None:
    account = _account(**{f'{provider}_id': 'provider-uid-1'})
    with ExitStack() as stack:
        mocks = _callback(stack, info=info, by_provider=account)
        await oauth_callback(provider=provider, request=_request(), db=AsyncMock())

    assert account.email_verification_source is None
    mocks.complete.assert_not_awaited()


# --------------------------------------------------------------------------- переход аккаунта


@pytest.mark.asyncio
async def test_handover_clears_what_was_chosen_before_the_address_was_confirmed() -> None:
    account = _account(email_verification_source='guest_purchase')
    db = AsyncMock()
    with ExitStack() as stack:
        mocks = _callback(stack, info=_user_info(), by_email=account)
        await oauth_callback(provider='google', request=_request(), db=db)

    mocks.lock.assert_awaited_once_with(db, account.id)
    assert account.email_verification_source == 'oauth_google'
    assert account.password_hash is None
    assert account.cabinet_auth_version == 1
    assert account.referred_by_id is None, 'пригласившего выбирал не владелец ящика'
    assert account.pending_campaign_slug is None
    tables = {getattr(call.args[0], 'table', None) for call in db.execute.await_args_list}
    assert {table.name for table in tables if table is not None} >= {
        'cabinet_refresh_tokens',
        'guest_purchases',
        'referral_earnings',
    }
    mocks.rotate.assert_awaited_once_with(db, account.id)
    mocks.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_account_with_its_own_sign_in_is_not_handed_over() -> None:
    account = _account(telegram_id=700100777)
    db = AsyncMock()
    with ExitStack() as stack:
        mocks = _callback(stack, info=_user_info(), by_email=account)
        with pytest.raises(Exception) as refused:
            await oauth_callback(provider='google', request=_request(), db=db)

    assert refused.value.status_code == 409
    assert refused.value.detail['code'] == 'email_unverified_local'
    assert 'contact support' in refused.value.detail['message']
    db.rollback.assert_awaited()
    assert account.password_hash == 'typed-at-sign-up'
    mocks.rotate.assert_not_awaited()


# --------------------------------------------------------------------------- новый аккаунт


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('provider', 'info', 'admin_emails', 'taken', 'stored'),
    [
        ('google', _user_info(), '', False, 'alice@example.com'),
        ('google', _user_info(email_verified=False), '', False, None),
        ('google', _user_info(), '', True, None),
        ('vk', _user_info(email='ａｄｍｉｎ@example.com'), 'admin@example.com', False, None),
        ('google', _user_info(email='admin@example.com'), 'admin@example.com', False, 'admin@example.com'),
    ],
    ids=['confirmed-free', 'not-confirmed', 'taken-meanwhile', 'admin-from-vk', 'admin-from-google'],
)
async def test_new_account_gets_only_a_confirmed_free_address(
    monkeypatch, provider, info, admin_emails, taken, stored
) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', admin_emails, raising=False)
    created = SimpleNamespace(
        id=501, email=stored, email_verified=bool(stored), email_verification_source=None, telegram_id=None
    )
    lookups = [None, SimpleNamespace(id=9)] if taken else [None, None]
    with ExitStack() as stack:
        mocks = _callback(
            stack,
            info=info,
            get_user_by_email=AsyncMock(side_effect=lookups),
            get_user_by_referral_code=AsyncMock(return_value=None),
        )
        mocks.create.return_value = created
        await oauth_callback(provider=provider, request=_request(), db=AsyncMock())

    kwargs = mocks.create.await_args.kwargs
    assert kwargs['email'] == stored
    assert kwargs['email_verified'] is bool(stored)


# --------------------------------------------------------------------------- привязка из профиля


async def _link(account, *, provider='google', info=None, auth_method='telegram'):
    oauth = MagicMock(exchange_code=AsyncMock(return_value={}), get_user_info=AsyncMock(return_value=info))
    complete = AsyncMock()
    db = AsyncMock()
    with (
        patch.object(account_linking, 'get_provider', MagicMock(return_value=oauth)),
        patch.object(account_linking, 'get_user_by_oauth_provider', AsyncMock(return_value=None)),
        patch.object(account_linking, 'get_user_by_email', AsyncMock(return_value=None)),
        patch.object(account_linking, 'set_user_oauth_provider_id', AsyncMock()),
        patch.object(account_linking, '_complete_email_proof', complete),
    ):
        await account_linking._exchange_and_link_oauth(
            db=db,
            user=account,
            provider=provider,
            code='c',
            state='s',
            state_data={'provider': provider, 'auth_method': auth_method},
            device_id=None,
            log_context='test',
        )
    return complete


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('account', 'auth_method', 'proven'),
    [
        (_account(), 'email', True),
        (_account(telegram_id=700100800), 'telegram', True),
        (_account(telegram_id=700100800), 'email', False),
        (_account(telegram_id=700100800), 'auto_login', False),
    ],
    ids=['email-only', 'telegram-from-telegram', 'telegram-from-password', 'telegram-from-purchase-login'],
)
async def test_linking_a_trusted_provider_with_the_same_address_confirms_it(account, auth_method, proven) -> None:
    complete = await _link(account, info=_user_info(email='ALICE@example.com'), auth_method=auth_method)

    assert (account.email_verification_source == 'oauth_google') is proven
    assert complete.await_count == (1 if proven else 0)


@pytest.mark.asyncio
async def test_linking_vk_with_an_admin_address_does_not_fill_the_email(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'admin@example.com', raising=False)
    account = _account(email=None, telegram_id=700100801)

    await _link(account, provider='vk', info=_user_info(email='Admin@Example.com'))

    assert account.email is None
