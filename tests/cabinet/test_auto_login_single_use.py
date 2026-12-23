"""Auto-login from a landing purchase works once, for minutes, and the page shows it once.

Before the fix the stored 72-hour token was returned by the public purchase
status endpoint on every poll and /login/auto accepted it any number of times.
"""

from __future__ import annotations

import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.cabinet.auth import auto_login
from app.cabinet.auth.jwt_handler import create_auto_login_token, get_token_payload
from app.cabinet.routes import auth as auth_routes
from app.cabinet.schemas.auth import AutoLoginRequest
from app.database.models import GuestPurchase
from tests.fixtures.sqlite_memory import memory_session


class _FakeRedis:
    def __init__(self):
        self.keys: dict[str, str] = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True


@pytest.fixture
def redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(auto_login.cache, 'redis_client', fake)
    monkeypatch.setattr(auto_login.cache, '_connected', True)
    monkeypatch.setattr(auto_login.settings, 'CABINET_JWT_SECRET', 'a' * 48)
    return fake


async def test_handed_out_token_is_accepted_once(redis):
    payload = get_token_payload(auto_login.create_single_use_auto_login_token(7), expected_type='auto_login')
    assert await auto_login.consume_auto_login_token(payload) is True
    assert await auto_login.consume_auto_login_token(payload) is False


async def test_handed_out_token_lives_minutes(redis):
    payload = get_token_payload(auto_login.create_single_use_auto_login_token(7), expected_type='auto_login')
    assert payload['exp'] - payload['iat'] <= 15 * 60


async def test_stored_long_lived_token_is_never_accepted_directly(redis):
    stored = create_auto_login_token(7)  # what a purchase keeps, 72h
    payload = get_token_payload(stored, expected_type='auto_login')
    assert await auto_login.consume_auto_login_token(payload) is False


async def test_token_without_jti_is_refused(redis):
    payload = get_token_payload(auto_login.create_single_use_auto_login_token(7), expected_type='auto_login')
    payload.pop('jti')
    assert await auto_login.consume_auto_login_token(payload) is False


async def test_refused_without_redis(monkeypatch):
    monkeypatch.setattr(auto_login.cache, '_connected', False)
    monkeypatch.setattr(auto_login.settings, 'CABINET_JWT_SECRET', 'a' * 48)
    payload = get_token_payload(auto_login.create_single_use_auto_login_token(7), expected_type='auto_login')
    assert await auto_login.consume_auto_login_token(payload) is False


async def test_login_auto_endpoint_refuses_second_use(redis, monkeypatch):
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    user = SimpleNamespace(id=7, telegram_id=None, status='active')
    monkeypatch.setattr(auth_routes, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(auth_routes, 'is_user_admin_by_env', lambda _u: SimpleNamespace(is_admin=False))
    monkeypatch.setattr(auth_routes.UserRoleCRUD, 'get_user_roles', AsyncMock(return_value=[]))
    monkeypatch.setattr(
        auth_routes, '_create_auth_response', AsyncMock(return_value=SimpleNamespace(refresh_token='r'))
    )
    monkeypatch.setattr(auth_routes, '_store_refresh_token', AsyncMock())
    raw = SimpleNamespace(headers={}, client=SimpleNamespace(host='203.0.113.5'))
    monkeypatch.setattr(auth_routes, 'get_client_ip', lambda _r: '203.0.113.5')
    db = SimpleNamespace(commit=AsyncMock())
    token = auto_login.create_single_use_auto_login_token(7)

    await auth_routes.auto_login(AutoLoginRequest(token=token), raw, db=db)
    with pytest.raises(HTTPException) as second:
        await auth_routes.auto_login(AutoLoginRequest(token=token), raw, db=db)
    assert second.value.status_code == 401


async def test_purchase_page_shows_the_token_once(monkeypatch, redis):
    async with memory_session(monkeypatch, [GuestPurchase.__table__]) as db:
        purchase = GuestPurchase(
            token=secrets.token_hex(16),
            contact_type='email',
            contact_value='buyer@example.com',
            period_days=30,
            amount_kopeks=10000,
            status='delivered',
            auto_login_token=create_auto_login_token(7, ttl_hours=72),
        )
        db.add(purchase)
        await db.commit()

        first = await auto_login.hand_out_auto_login_token(db, purchase)
        second = await auto_login.hand_out_auto_login_token(db, purchase)

        assert first and second is None
        payload = get_token_payload(first, expected_type='auto_login')
        assert payload['sub'] == '7' and payload['jti']
        stored = (await db.execute(select(GuestPurchase.auto_login_token))).scalar_one()
        assert stored is None


async def test_handout_carries_the_auth_version_claim(monkeypatch, redis):
    import jwt as pyjwt

    stored = pyjwt.encode(
        {'sub': '7', 'type': 'auto_login', 'cv': 3, 'exp': 4102444800, 'iat': 1700000000},
        'a' * 48,
        algorithm='HS256',
    )
    purchase = SimpleNamespace(id=1, auto_login_token=stored)
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(rowcount=1)), commit=AsyncMock())
    token = await auto_login.hand_out_auto_login_token(db, purchase)
    assert get_token_payload(token, expected_type='auto_login')['cv'] == 3


def test_landing_routes_hand_out_instead_of_returning_the_stored_token():
    import inspect

    from app.cabinet.routes import landing

    source = inspect.getsource(landing)
    assert 'auto_login_token=purchase.auto_login_token' not in source
    assert '_hand_out_auto_login_once(db, purchase, response)' in inspect.getsource(landing.get_purchase_status)
    assert '_hand_out_auto_login_once(db, purchase, response)' in inspect.getsource(landing.activate_purchase)
