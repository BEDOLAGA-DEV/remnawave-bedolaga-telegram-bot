"""Версия входов: всё, что выдано до сброса пароля или передачи аккаунта, недействительно.

Каждый токен кабинета несёт ``cv`` — ``users.cabinet_auth_version`` на момент
выдачи. Сброс пароля и переход аккаунта к владельцу ящика увеличивают версию, и
токен доступа, refresh-токен, автовход со страницы покупки и начатая привязка
соцсети с прежней версией больше не принимаются. Токены, выданные до появления
версии, считаются выданными с нулевой: у аккаунта, где версия не поднималась,
они продолжают работать.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from fastapi import HTTPException

from app.cabinet import dependencies
from app.cabinet.auth import jwt_handler
from app.cabinet.auth.jwt_handler import (
    create_access_token,
    create_refresh_token,
    get_token_payload,
    token_auth_method,
    token_matches_auth_version,
)
from app.cabinet.routes import account_linking, auth as auth_routes
from app.cabinet.schemas.auth import RefreshTokenRequest
from app.config import settings


def _user(version: int = 0, **overrides) -> SimpleNamespace:
    base = dict(
        id=41,
        telegram_id=None,
        status='active',
        cabinet_auth_version=version,
        email='member@example.com',
        email_verified=True,
        email_verification_source='cabinet',
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _legacy_access_token(user_id: int) -> str:
    """Токен в прежнем формате: без ``cv`` и ``am``."""
    payload = {
        'sub': str(user_id),
        'type': 'access',
        'exp': datetime.now(UTC) + timedelta(minutes=5),
        'iat': datetime.now(UTC),
    }
    return jwt.encode(payload, settings.get_cabinet_jwt_secret(), algorithm=jwt_handler.JWT_ALGORITHM)


@pytest.mark.parametrize(
    ('token_version', 'user_version', 'valid'),
    [(0, 0, True), (2, 2, True), (0, 1, False), (1, 2, False), (3, 2, False)],
)
def test_token_is_valid_only_for_the_current_version(token_version, user_version, valid) -> None:
    payload = get_token_payload(create_access_token(41, auth_version=token_version), expected_type='access')

    assert token_matches_auth_version(payload, _user(user_version)) is valid


def test_token_issued_before_versions_counts_as_version_zero() -> None:
    payload = get_token_payload(_legacy_access_token(41), expected_type='access')

    assert token_matches_auth_version(payload, _user(0)) is True
    assert token_matches_auth_version(payload, _user(1)) is False
    assert token_auth_method(payload) is None


def test_refresh_and_access_tokens_carry_how_the_session_was_opened() -> None:
    access = get_token_payload(create_access_token(41, auth_method='telegram'), expected_type='access')
    refresh = get_token_payload(create_refresh_token(41, auth_method='oauth'), expected_type='refresh')

    assert token_auth_method(access) == 'telegram'
    assert token_auth_method(refresh) == 'oauth'


# --------------------------------------------------------------------------- зависимости кабинета


def _request() -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(), headers={}, method='GET', url=SimpleNamespace(path='/x'))


@pytest.mark.asyncio
async def test_current_user_rejects_an_access_token_of_an_earlier_version(monkeypatch) -> None:
    monkeypatch.setattr(dependencies, 'get_user_by_id', AsyncMock(return_value=_user(1)))
    credentials = SimpleNamespace(credentials=create_access_token(41, auth_version=0))

    with pytest.raises(HTTPException) as refused:
        await dependencies.get_current_cabinet_user(_request(), credentials, AsyncMock())

    assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_optional_user_ignores_an_access_token_of_an_earlier_version(monkeypatch) -> None:
    monkeypatch.setattr(dependencies, 'get_user_by_id', AsyncMock(return_value=_user(1)))
    credentials = SimpleNamespace(credentials=create_access_token(41, auth_version=0))

    assert await dependencies.get_optional_cabinet_user(_request(), credentials, AsyncMock()) is None


@pytest.mark.asyncio
async def test_optional_user_reports_how_the_session_was_opened(monkeypatch) -> None:
    user = _user(2)
    monkeypatch.setattr(dependencies, 'get_user_by_id', AsyncMock(return_value=user))
    request = _request()
    credentials = SimpleNamespace(credentials=create_access_token(41, auth_version=2, auth_method='oauth'))

    assert await dependencies.get_optional_cabinet_user(request, credentials, AsyncMock()) is user
    assert dependencies.current_cabinet_auth_method(request) == 'oauth'


def test_auth_method_is_unknown_without_a_session() -> None:
    assert dependencies.current_cabinet_auth_method(_request()) is None


# --------------------------------------------------------------------------- /refresh


class _Rows:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


@pytest.mark.asyncio
@pytest.mark.parametrize(('token_version', 'accepted'), [(0, False), (1, True)])
async def test_refresh_token_of_an_earlier_version_is_refused(monkeypatch, token_version, accepted) -> None:
    refresh = create_refresh_token(41, auth_version=token_version, auth_method='telegram')
    record = SimpleNamespace(
        id=9,
        user_id=41,
        revoked_at=None,
        expires_at=datetime.now(UTC) + timedelta(days=1),
        is_valid=True,
        token_hash=hashlib.sha256(refresh.encode()).hexdigest(),
    )
    db = MagicMock()
    db.execute = AsyncMock(return_value=_Rows(record))
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    monkeypatch.setattr(auth_routes, 'get_user_by_id', AsyncMock(return_value=_user(1)))
    monkeypatch.setattr(auth_routes.UserRoleCRUD, 'get_user_permissions', AsyncMock(return_value=([], [], 0)))

    call = auth_routes.refresh_token(request=RefreshTokenRequest(refresh_token=refresh), db=db)
    if not accepted:
        with pytest.raises(HTTPException) as refused:
            await call
        assert refused.value.status_code == 401
        return

    response = await call
    payload = get_token_payload(response.access_token, expected_type='access')
    assert payload['cv'] == 1
    assert token_auth_method(payload) == 'telegram', 'способ входа переходит в новые токены'


# --------------------------------------------------------------------------- привязка соцсети


@pytest.mark.asyncio
async def test_link_started_before_a_handover_is_not_completed(monkeypatch) -> None:
    monkeypatch.setattr(account_linking, 'get_client_ip', MagicMock(return_value='203.0.113.50'))
    monkeypatch.setattr(account_linking.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(
        account_linking,
        'validate_oauth_state',
        AsyncMock(
            return_value={
                'provider': 'google',
                'linking': 'true',
                'user_id': '41',
                'auth_version': '0',
                'auth_method': 'telegram',
            }
        ),
    )
    monkeypatch.setattr(account_linking, 'get_user_by_id', AsyncMock(return_value=_user(1)))
    exchange = AsyncMock(side_effect=AssertionError('the link must not be completed'))
    monkeypatch.setattr(account_linking, '_exchange_and_link_oauth', exchange)

    with pytest.raises(HTTPException) as refused:
        await account_linking.link_server_complete(
            request=account_linking.ServerCompleteRequest(code='c', state='s'),
            raw_request=MagicMock(),
            db=AsyncMock(),
        )

    assert refused.value.status_code == 400
    exchange.assert_not_awaited()


@pytest.mark.asyncio
async def test_link_state_records_the_session_that_started_it(monkeypatch) -> None:
    stored: dict = {}

    async def generate(provider, extra_data=None):
        stored.update(extra_data or {})
        return 'state'

    provider = MagicMock(
        prepare_auth_state=MagicMock(return_value=None), get_authorization_url=MagicMock(return_value='u')
    )
    monkeypatch.setattr(account_linking, 'get_provider', MagicMock(return_value=provider))
    monkeypatch.setattr(account_linking, 'generate_oauth_state', generate)
    monkeypatch.setattr(account_linking, 'resolve_oauth_redirect_uri', MagicMock(return_value='https://c/cb'))

    await account_linking.link_provider_init(
        provider='google',
        http_request=SimpleNamespace(headers={}),  # type: ignore[arg-type]
        user=_user(4, google_id=None),  # type: ignore[arg-type]
        session_method='telegram',
    )

    assert stored['auth_version'] == '4'
    assert stored['auth_method'] == 'telegram'


# --------------------------------------------------------------------------- вход по паролю


class _UserRow:
    def __init__(self, user) -> None:
        self._user = user

    def scalar_one_or_none(self):
        return self._user


async def _password_login(monkeypatch, stale, locked):
    from app.cabinet.schemas.auth import EmailLoginRequest

    monkeypatch.setattr(settings, 'TEST_EMAIL', '', raising=False)
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', False, raising=False)
    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.9'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes, 'verify_password_async', AsyncMock(return_value=True))
    monkeypatch.setattr(auth_routes, 'lock_user_row', AsyncMock(return_value=locked))
    issue = AsyncMock(return_value=SimpleNamespace(refresh_token='r', campaign_bonus=None, user=None))
    monkeypatch.setattr(auth_routes, '_create_auth_response', issue)
    monkeypatch.setattr(auth_routes, '_store_refresh_token', AsyncMock())
    monkeypatch.setattr(auth_routes, '_process_campaign_bonus', AsyncMock(return_value=None))
    db = MagicMock()
    db.execute = AsyncMock(return_value=_UserRow(stale))
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    await auth_routes.login_email(
        request=EmailLoginRequest(email=stale.email, password='old-password'),
        raw_request=SimpleNamespace(client=SimpleNamespace(host='203.0.113.9'), headers={}),  # type: ignore[arg-type]
        db=db,
    )
    return issue


@pytest.mark.asyncio
async def test_password_login_finished_after_a_reset_is_refused(monkeypatch) -> None:
    """Пароль проверен по строке до сброса, а сброс успел завершиться: входа нет."""
    stale = _user(0, password_hash='old', pending_campaign_slug=None, cabinet_last_login=None)
    locked = _user(1, password_hash='new', pending_campaign_slug=None, cabinet_last_login=None)

    with pytest.raises(HTTPException) as refused:
        await _password_login(monkeypatch, stale, locked)

    assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_password_login_carries_the_version_it_was_checked_at(monkeypatch) -> None:
    user = _user(2, password_hash='h', pending_campaign_slug=None, cabinet_last_login=None)

    issue = await _password_login(monkeypatch, user, user)

    assert issue.await_args.kwargs == {'auth_method': 'email', 'auth_version': 2}
