"""Email login: failures are counted per account, not only per IP.

A per-IP limit does not protect one account from guesses spread over many
addresses. After a run of wrong passwords the address is locked whatever IP the
next attempt comes from, unknown and password-less accounts answer exactly like
a wrong password, and they cost a bcrypt check too.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.auth import email_auth_gate as gate, login_throttle, password_utils
from app.cabinet.auth.password_utils import hash_password
from app.cabinet.dependencies import get_cabinet_db
from app.cabinet.routes.auth import router as auth_router
from app.database.models import SystemSetting, User
from tests.fixtures.memory_redis import memory_redis
from tests.fixtures.sqlite_memory import memory_session


TABLES = (SystemSetting.__table__, User.__table__)
EMAIL = 'owner@example.org'
PASSWORD = 'Str0ng-Passw0rd!'


def _app(db: AsyncSession) -> FastAPI:
    app = FastAPI()
    app.include_router(auth_router, prefix='/cabinet')

    async def _db() -> AsyncIterator[AsyncSession]:
        yield db

    app.dependency_overrides[get_cabinet_db] = _db
    return app


async def _login(db: AsyncSession, email: str, password: str, ip: str):
    transport = ASGITransport(app=_app(db), client=(ip, 40000))
    async with AsyncClient(transport=transport, base_url='http://cabinet') as client:
        return await client.post('/cabinet/auth/email/login', json={'email': email, 'password': password})


@pytest.fixture
def email_auth_on(monkeypatch):
    monkeypatch.setattr(gate.settings, 'CABINET_EMAIL_AUTH_ENABLED', True)
    monkeypatch.setattr(gate.settings, 'CABINET_TRUSTED_PROXIES', '')


@pytest.mark.asyncio
async def test_wrong_passwords_from_many_ips_lock_the_account(monkeypatch, email_auth_on):
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(User(email=EMAIL, password_hash=hash_password(PASSWORD), email_verified=True))
        await db.commit()

        with memory_redis(monkeypatch):
            for attempt in range(login_throttle.EMAIL_LOGIN_LOCKOUT.max_failures):
                response = await _login(db, EMAIL, f'wrong-{attempt}', ip=f'93.184.216.{attempt + 10}')
                assert response.status_code == 401, response.text

            locked = await _login(db, EMAIL, PASSWORD, ip='93.184.216.99')

    assert locked.status_code == 429, locked.text
    assert int(locked.headers['Retry-After']) > 0


@pytest.mark.asyncio
async def test_lock_expires_and_grows_on_further_failures(monkeypatch):
    lockout = login_throttle.EMAIL_LOGIN_LOCKOUT
    subject = 'digest'

    with memory_redis(monkeypatch) as redis:
        for _ in range(lockout.max_failures):
            first_lock = await lockout.record_failure(subject)
        assert first_lock == lockout.base_lock_seconds
        assert await lockout.retry_after(subject) == lockout.base_lock_seconds

        redis.advance(lockout.base_lock_seconds + 1)
        assert await lockout.retry_after(subject) == 0

        assert await lockout.record_failure(subject) == lockout.base_lock_seconds * 2

        await lockout.reset(subject)
        assert await lockout.retry_after(subject) == 0
        assert await lockout.record_failure(subject) == 0


@pytest.mark.asyncio
async def test_failure_counter_always_expires(monkeypatch):
    lockout = login_throttle.EMAIL_LOGIN_LOCKOUT
    subject = 'digest'

    with memory_redis(monkeypatch) as redis:
        # A counter left without a TTL (e.g. its window expired between two commands).
        fail_key = lockout._fail_key(subject)
        await redis.set(fail_key, 3)
        assert await redis.ttl(fail_key) == -1

        await lockout.record_failure(subject)

        assert 0 < await redis.ttl(fail_key) <= lockout.max_lock_seconds


def test_email_lock_is_capped_at_fifteen_minutes():
    lockout = login_throttle.EMAIL_LOGIN_LOCKOUT

    assert lockout.lock_seconds_for(lockout.max_failures + 50) <= 15 * 60


@pytest.mark.asyncio
async def test_unknown_and_passwordless_accounts_answer_like_a_wrong_password(monkeypatch, email_auth_on):
    checks: list[str] = []
    real_verify = password_utils.verify_password

    def counting_verify(password: str, password_hash: str) -> bool:
        checks.append(password_hash)
        return real_verify(password, password_hash)

    monkeypatch.setattr(password_utils, 'verify_password', counting_verify)

    async with memory_session(monkeypatch, TABLES) as db:
        db.add(User(email=EMAIL, password_hash=hash_password(PASSWORD), email_verified=True))
        db.add(User(email='oauth-only@example.org', password_hash=None, email_verified=True))
        await db.commit()

        with memory_redis(monkeypatch):
            wrong = await _login(db, EMAIL, 'wrong-password', ip='93.184.216.10')
            unknown = await _login(db, 'nobody@example.org', 'wrong-password', ip='93.184.216.11')
            passwordless = await _login(db, 'oauth-only@example.org', 'wrong-password', ip='93.184.216.12')

    assert wrong.status_code == unknown.status_code == passwordless.status_code == 401
    assert wrong.json() == unknown.json() == passwordless.json() == {'detail': 'Invalid email or password'}
    assert len(checks) == 3, 'every failed login runs one bcrypt check'


def test_successful_login_clears_the_failure_counter():
    source = (Path(__file__).resolve().parents[2] / 'app' / 'cabinet' / 'routes' / 'auth.py').read_text('utf-8')
    start = source.index("@router.post('/email/login'")
    body = source[start : source.index('@router.', start + 1)]

    assert 'await ensure_email_login_not_locked(email_lower)' in body
    assert 'await clear_email_login_failures(email_lower)' in body
    assert body.index('await clear_email_login_failures') > body.index('user.status != UserStatus.ACTIVE.value')
