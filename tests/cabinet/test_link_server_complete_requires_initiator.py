"""Привязка соцсети через внешний браузер завершается только самим инициатором.

``/auth/account/link/server-complete`` вызывает браузер, прошедший вход у
провайдера, без сессии кабинета. Состояние привязки знает лишь, КТО её начал, а
не КАКОЙ браузер её завершает: ссылку провайдера, выданную одному человеку,
может открыть другой. Поэтому server-complete только запоминает результат и
показывает код в завершившем браузере, а привязывает соцсеть
``/link/server-confirm`` — из сессии того, кто начал привязку, и только с этим
кодом.

Отдельно: привязка никогда не записывает на аккаунт адрес из ADMIN_EMAILS и не
запускает выдачу по адресу (подписка из панели и прочее) для адреса, полученного
от провайдера при привязке.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.cabinet.auth import oauth_providers
from app.cabinet.routes import account_linking
from app.config import settings
from app.database.models import User
from app.services.rbac_bootstrap_service import is_user_admin_by_env


class _FakeCache:
    def __init__(self) -> None:
        self.data: dict = {}

    async def set(self, key, value, expire=None):
        self.data[key] = value
        return True

    async def get(self, key):
        return self.data.get(key)

    async def getdel(self, key):
        return self.data.pop(key, None)

    async def delete(self, key):
        return self.data.pop(key, None) is not None


class _Google:
    def __init__(self, *, provider_id: str, email: str) -> None:
        self._info = oauth_providers.OAuthUserInfo(
            provider='google', provider_id=provider_id, email=email, email_verified=True
        )

    def prepare_auth_state(self):
        return {}

    def get_authorization_url(self, state, **kwargs):
        return f'https://accounts.google.com/o/oauth2/v2/auth?state={state}'

    async def exchange_code(self, code, **kwargs):
        return {'access_token': 'token'}

    async def get_user_info(self, token_data):
        return self._info


def _telegram_user(user_id: int) -> User:
    return User(
        id=user_id,
        telegram_id=700_000_000 + user_id,
        auth_type='telegram',
        status='active',
        email=None,
        email_verified=False,
        cabinet_auth_version=0,
    )


@pytest.fixture
def linking(monkeypatch):
    """Состояние привязки в общем фейковом Redis, провайдер и база — заглушки."""
    fake_cache = _FakeCache()
    monkeypatch.setattr(oauth_providers, 'cache', fake_cache)
    monkeypatch.setattr(account_linking, 'cache', fake_cache, raising=False)
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'owner@example.com', raising=False)
    monkeypatch.setattr(account_linking, 'get_client_ip', MagicMock(return_value='198.51.100.7'))
    monkeypatch.setattr(account_linking, 'resolve_oauth_redirect_uri', MagicMock(return_value='https://c/cb'))
    monkeypatch.setattr(account_linking.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(account_linking.RateLimitCache, 'is_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(account_linking, 'get_user_by_oauth_provider', AsyncMock(return_value=None))
    monkeypatch.setattr(account_linking, 'get_user_by_email', AsyncMock(return_value=None))

    async def set_provider(db, user, provider, provider_id):
        setattr(user, f'{provider}_id', provider_id)

    monkeypatch.setattr(account_linking, 'set_user_oauth_provider_id', set_provider)
    complete = AsyncMock(return_value=None)
    monkeypatch.setattr(account_linking, '_complete_email_proof', complete)

    users: dict[int, User] = {}
    monkeypatch.setattr(account_linking, 'get_user_by_id', AsyncMock(side_effect=lambda db, uid: users.get(uid)))

    def use_provider(*, provider_id: str, email: str) -> None:
        monkeypatch.setattr(
            account_linking,
            'get_provider',
            lambda name, redirect_uri=None: _Google(provider_id=provider_id, email=email),
        )

    return SimpleNamespace(users=users, complete=complete, use_provider=use_provider, cache=fake_cache)


async def _start(user: User) -> str:
    init = await account_linking.link_provider_init(
        provider='google',
        http_request=SimpleNamespace(headers={}),  # type: ignore[arg-type]
        user=user,
        session_method='telegram',
    )
    return init.state


async def _complete(state: str):
    db = MagicMock()
    db.commit = AsyncMock()
    return await account_linking.link_server_complete(
        request=account_linking.ServerCompleteRequest(code='PROVIDER_CODE', state=state),
        raw_request=MagicMock(),
        db=db,
    )


async def _confirm(user: User, state: str, code: str):
    db = MagicMock()
    db.commit = AsyncMock()
    return await account_linking.link_server_confirm(
        request=account_linking.ServerConfirmRequest(state=state, code=code),
        user=user,
        db=db,
    )


@pytest.mark.asyncio
async def test_completion_in_another_browser_does_not_link_the_initiator(linking) -> None:
    initiator = _telegram_user(1001)
    linking.users[initiator.id] = initiator
    linking.use_provider(provider_id='g-other', email='owner@example.com')

    state = await _start(initiator)
    result = await _complete(state)

    assert result.success is False
    assert result.confirmation_required is True
    assert result.confirmation_code
    assert getattr(initiator, 'google_id', None) is None
    assert initiator.email is None
    assert not is_user_admin_by_env(initiator).is_admin
    linking.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_initiator_session_without_the_code_cannot_finish_the_link(linking) -> None:
    initiator = _telegram_user(1002)
    linking.users[initiator.id] = initiator
    linking.use_provider(provider_id='g-other', email='other@example.com')

    state = await _start(initiator)
    await _complete(state)

    with pytest.raises(HTTPException) as refused:
        await _confirm(initiator, state, 'AAAA-AAAA')

    assert refused.value.status_code == 400
    assert getattr(initiator, 'google_id', None) is None
    assert initiator.email is None


@pytest.mark.asyncio
async def test_initiator_with_the_code_from_the_browser_finishes_the_link(linking) -> None:
    initiator = _telegram_user(1003)
    linking.users[initiator.id] = initiator
    linking.use_provider(provider_id='g-own', email='Me@Example.com')

    state = await _start(initiator)
    shown = await _complete(state)
    result = await _confirm(initiator, state, shown.confirmation_code.lower())

    assert result.success is True
    assert result.provider == 'google'
    assert result.provider_email == 'Me@Example.com'
    assert initiator.google_id == 'g-own'
    assert initiator.email == 'me@example.com'
    # Адрес, полученный при привязке, не запускает выдачу по адресу.
    linking.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_another_signed_in_user_cannot_finish_someone_elses_link(linking) -> None:
    initiator = _telegram_user(1004)
    stranger = _telegram_user(1005)
    linking.users.update({initiator.id: initiator, stranger.id: stranger})
    linking.use_provider(provider_id='g-own', email='me@example.com')

    state = await _start(initiator)
    shown = await _complete(state)

    with pytest.raises(HTTPException) as refused:
        await _confirm(stranger, state, shown.confirmation_code)

    assert refused.value.status_code == 400
    assert getattr(stranger, 'google_id', None) is None
    assert getattr(initiator, 'google_id', None) is None


@pytest.mark.asyncio
async def test_confirmation_is_single_use(linking) -> None:
    initiator = _telegram_user(1006)
    linking.users[initiator.id] = initiator
    linking.use_provider(provider_id='g-own', email='me@example.com')

    state = await _start(initiator)
    shown = await _complete(state)
    await _confirm(initiator, state, shown.confirmation_code)

    with pytest.raises(HTTPException) as refused:
        await _confirm(initiator, state, shown.confirmation_code)
    assert refused.value.status_code == 400


@pytest.mark.asyncio
async def test_confirmation_after_sessions_were_ended_is_refused(linking) -> None:
    initiator = _telegram_user(1007)
    linking.users[initiator.id] = initiator
    linking.use_provider(provider_id='g-own', email='me@example.com')

    state = await _start(initiator)
    shown = await _complete(state)
    initiator.cabinet_auth_version = 1  # сброс пароля или передача аккаунта

    with pytest.raises(HTTPException) as refused:
        await _confirm(initiator, state, shown.confirmation_code)
    assert refused.value.status_code == 400
    assert getattr(initiator, 'google_id', None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['google', 'discord', 'yandex'])
@pytest.mark.parametrize('typed', ['owner@example.com', 'OWNER@example.com', 'ｏｗｎｅｒ@example.com'])
async def test_link_never_fills_in_an_admin_address(monkeypatch, provider, typed) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'owner@example.com', raising=False)
    account = SimpleNamespace(
        id=9,
        telegram_id=700100900,
        email=None,
        email_verified=False,
        cabinet_auth_version=0,
        **{f'{provider}_id': None},
    )
    oauth = MagicMock(
        exchange_code=AsyncMock(return_value={}),
        get_user_info=AsyncMock(return_value=SimpleNamespace(provider_id='p-1', email=typed, email_verified=True)),
    )
    monkeypatch.setattr(account_linking, 'get_provider', MagicMock(return_value=oauth))
    monkeypatch.setattr(account_linking, 'get_user_by_oauth_provider', AsyncMock(return_value=None))
    monkeypatch.setattr(account_linking, 'get_user_by_email', AsyncMock(return_value=None))
    set_id = AsyncMock()
    monkeypatch.setattr(account_linking, 'set_user_oauth_provider_id', set_id)
    complete = AsyncMock()
    monkeypatch.setattr(account_linking, '_complete_email_proof', complete)

    result = await account_linking._exchange_and_link_oauth(
        db=AsyncMock(),
        user=account,
        provider=provider,
        code='c',
        state='s',
        state_data={'provider': provider, 'auth_method': 'telegram'},
        device_id=None,
        log_context='test',
    )

    assert result.success is True
    set_id.assert_awaited_once()  # соцсеть привязана
    assert account.email is None  # а адрес администратора — нет
    assert not is_user_admin_by_env(account).is_admin
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_address_filled_in_by_a_link_hands_out_nothing_by_that_address(monkeypatch) -> None:
    account = SimpleNamespace(id=10, telegram_id=700100901, email=None, email_verified=False, google_id=None)
    oauth = MagicMock(
        exchange_code=AsyncMock(return_value={}),
        get_user_info=AsyncMock(
            return_value=SimpleNamespace(provider_id='g-10', email='someone@example.com', email_verified=True)
        ),
    )
    monkeypatch.setattr(account_linking, 'get_provider', MagicMock(return_value=oauth))
    monkeypatch.setattr(account_linking, 'get_user_by_oauth_provider', AsyncMock(return_value=None))
    monkeypatch.setattr(account_linking, 'get_user_by_email', AsyncMock(return_value=None))
    monkeypatch.setattr(account_linking, 'set_user_oauth_provider_id', AsyncMock())
    complete = AsyncMock()
    monkeypatch.setattr(account_linking, '_complete_email_proof', complete)

    await account_linking._exchange_and_link_oauth(
        db=AsyncMock(),
        user=account,
        provider='google',
        code='c',
        state='s',
        state_data={'provider': 'google', 'auth_method': 'telegram'},
        device_id=None,
        log_context='test',
    )

    assert account.email == 'someone@example.com'
    complete.assert_not_awaited()
