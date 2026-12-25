"""Deep-link login: the bot shows who asked, only the requesting browser can poll,
and administrator accounts cannot be signed in this way.

Before the fix the poll needed only the public token from the t.me link, the
prompt said nothing about the requester, and an ADMIN_IDS account confirmed in
the bot handed a full admin session to whoever created the link.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.cabinet.routes import auth as auth_routes
from app.cabinet.schemas.auth import DeepLinkPollRequest
from app.handlers import start as start_handlers
from app.localization.texts import get_texts
from app.services import web_auth_service


class _FakeCache:
    def __init__(self):
        self.data: dict = {}

    async def set(self, key, value, expire=None):
        self.data[key] = value
        return True

    async def get(self, key):
        return self.data.get(key)

    async def getdel(self, key):
        return self.data.pop(key, None)


@pytest.fixture
def cache(monkeypatch):
    fake = _FakeCache()
    monkeypatch.setattr(web_auth_service, 'cache', fake)
    return fake


@pytest.fixture
def poll_env(monkeypatch):
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes, 'get_client_ip', lambda _r: '198.51.100.7')
    monkeypatch.setattr(
        auth_routes, '_create_auth_response', AsyncMock(return_value=SimpleNamespace(refresh_token='r'))
    )
    monkeypatch.setattr(auth_routes, '_store_refresh_token', AsyncMock())
    monkeypatch.setattr(auth_routes, '_process_campaign_bonus', AsyncMock(return_value=None))


def _raw():
    return SimpleNamespace(headers={'user-agent': 'UA'})


async def test_request_stores_requester_context(cache):
    token, poll_secret = await web_auth_service.create_web_auth_token(
        requester_ip='198.51.100.7', requester_user_agent='Mozilla/5.0 <script>'
    )
    data = await web_auth_service.get_pending_web_auth_request(token)
    assert data['requester_ip'] == '198.51.100.7'
    assert poll_secret not in str(data)  # only the hash is stored

    text = web_auth_service.format_web_auth_request(get_texts('ru'), data)
    assert '198.51.100.7' in text
    assert '&lt;script&gt;' in text and '<script>' not in text


@pytest.mark.parametrize('lang', ['ru', 'en', 'ua', 'zh', 'fa'])
def test_request_details_render_in_every_locale(lang):
    data = {'requester_ip': '1.2.3.4', 'requester_user_agent': 'UA', 'created_at': '2026-12-18T10:00:00+00:00'}
    text = web_auth_service.format_web_auth_request(get_texts(lang), data)
    assert '1.2.3.4' in text and '2026-12-18 10:00 UTC' in text
    assert get_texts(lang).t('WEB_AUTH_ADMIN_FORBIDDEN', '') != ''


async def test_poll_without_the_secret_is_refused(cache, poll_env, monkeypatch):
    token, _secret = await web_auth_service.create_web_auth_token(requester_ip='198.51.100.7')
    await web_auth_service.link_web_auth_token(token, telegram_id=1, user_id=5)
    user = SimpleNamespace(id=5, telegram_id=1, status='active')
    monkeypatch.setattr(auth_routes, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(auth_routes, 'is_administrator_account', AsyncMock(return_value=False))

    with pytest.raises(HTTPException) as refused:
        await auth_routes.poll_deep_link_token(
            DeepLinkPollRequest(token=token, poll_secret='x' * 32), _raw(), db=SimpleNamespace(commit=AsyncMock())
        )
    assert refused.value.status_code == 410
    # The link stays collectable by its requester.
    assert await web_auth_service.poll_web_auth_token(token)


async def test_poll_with_the_secret_signs_in(cache, poll_env, monkeypatch):
    token, secret = await web_auth_service.create_web_auth_token(requester_ip='198.51.100.7')
    await web_auth_service.link_web_auth_token(token, telegram_id=1, user_id=5)
    user = SimpleNamespace(id=5, telegram_id=1, status='active')
    monkeypatch.setattr(auth_routes, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(auth_routes, 'is_administrator_account', AsyncMock(return_value=False))

    response = await auth_routes.poll_deep_link_token(
        DeepLinkPollRequest(token=token, poll_secret=secret), _raw(), db=SimpleNamespace(commit=AsyncMock())
    )
    assert response.refresh_token == 'r'


async def test_poll_refuses_administrator_accounts(cache, poll_env, monkeypatch):
    token, secret = await web_auth_service.create_web_auth_token(requester_ip='198.51.100.7')
    await web_auth_service.link_web_auth_token(token, telegram_id=1, user_id=5)
    user = SimpleNamespace(id=5, telegram_id=1, status='active')
    monkeypatch.setattr(auth_routes, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(auth_routes, 'is_administrator_account', AsyncMock(return_value=True))

    with pytest.raises(HTTPException) as refused:
        await auth_routes.poll_deep_link_token(
            DeepLinkPollRequest(token=token, poll_secret=secret), _raw(), db=SimpleNamespace(commit=AsyncMock())
        )
    assert refused.value.status_code == 403
    auth_routes._create_auth_response.assert_not_awaited()


async def test_administrator_check_covers_env_and_rbac(monkeypatch):
    from app.database.crud import rbac
    from app.services import rbac_bootstrap_service

    db = object()
    user = SimpleNamespace(id=5)
    monkeypatch.setattr(rbac_bootstrap_service, 'is_user_admin_by_env', lambda _u: SimpleNamespace(is_admin=False))
    monkeypatch.setattr(rbac.UserRoleCRUD, 'get_user_roles', AsyncMock(return_value=[]))
    assert await web_auth_service.is_administrator_account(db, user) is False
    monkeypatch.setattr(rbac.UserRoleCRUD, 'get_user_roles', AsyncMock(return_value=[object()]))
    assert await web_auth_service.is_administrator_account(db, user) is True
    monkeypatch.setattr(rbac_bootstrap_service, 'is_user_admin_by_env', lambda _u: SimpleNamespace(is_admin=True))
    monkeypatch.setattr(rbac.UserRoleCRUD, 'get_user_roles', AsyncMock(return_value=[]))
    assert await web_auth_service.is_administrator_account(db, user) is True


async def test_bot_confirm_refuses_administrators(monkeypatch):
    link = AsyncMock(return_value=True)
    monkeypatch.setattr(start_handlers, 'link_web_auth_token', link)
    monkeypatch.setattr(start_handlers, 'is_administrator_account', AsyncMock(return_value=True))
    user = SimpleNamespace(id=5, status='active', language='ru')
    monkeypatch.setattr(start_handlers, 'get_user_by_telegram_id', AsyncMock(return_value=user))
    message = start_handlers.types.Message.model_construct(edit_text=AsyncMock())
    callback = SimpleNamespace(
        answer=AsyncMock(),
        message=message,
        data='webauth_confirm:' + 'a' * 32,
        from_user=SimpleNamespace(id=1, language_code='ru'),
    )
    object.__setattr__(message, 'edit_text', AsyncMock())

    await start_handlers.process_webauth_confirm(callback, db=object(), db_user=user)

    link.assert_not_awaited()
    message.edit_text.assert_awaited_once()
