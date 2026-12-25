"""/refresh rotates the refresh token; a replaced token presented again ends every session.

Before the fix /refresh echoed the presented refresh token back, so a copied
token kept working next to the owner's for the whole refresh TTL.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.cabinet.auth import session_lifecycle
from app.cabinet.auth.jwt_handler import create_refresh_token, get_token_payload
from app.cabinet.routes import auth as auth_routes
from app.cabinet.schemas.auth import RefreshTokenRequest
from app.database.models import CabinetRefreshToken, GuestPurchase, User
from tests.fixtures.sqlite_memory import memory_session


# Завершение всех сессий гасит и вход со страницы покупки: guest_purchases тоже нужна.
TABLES = [User.__table__, CabinetRefreshToken.__table__, GuestPurchase.__table__]


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _routes(monkeypatch):
    monkeypatch.setattr(auth_routes.settings, 'CABINET_JWT_SECRET', 'r' * 48)
    monkeypatch.setattr(
        auth_routes.UserRoleCRUD, 'get_user_permissions', AsyncMock(return_value=([], [], 0)), raising=False
    )


async def _user(db) -> User:
    user = User(telegram_id=1001, status='active', auth_type='telegram')
    db.add(user)
    await db.flush()
    return user


async def _session(db, user: User, *, expires_in_days: int = 7) -> str:
    expires_at = datetime.now(UTC) + timedelta(days=expires_in_days)
    token = create_refresh_token(user.id, expires_at=expires_at)
    db.add(CabinetRefreshToken(user_id=user.id, token_hash=_hash(token), expires_at=expires_at))
    await db.commit()
    return token


def _patch_user_lookup(monkeypatch, db):
    async def _get_user_by_id(_db, user_id):
        return await db.get(User, user_id)

    monkeypatch.setattr(auth_routes, 'get_user_by_id', _get_user_by_id)


async def _refresh(db, token: str, *, rotate: bool = True):
    return await auth_routes.refresh_token(RefreshTokenRequest(refresh_token=token, rotate=rotate), db=db)


async def test_refresh_returns_a_new_refresh_token_and_retires_the_old(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        _patch_user_lookup(monkeypatch, db)
        user = await _user(db)
        first = await _session(db, user)

        response = await _refresh(db, first)

        assert response.refresh_token != first
        assert get_token_payload(response.refresh_token, expected_type='refresh')['sub'] == str(user.id)
        rows = (await db.execute(select(CabinetRefreshToken))).scalars().all()
        assert len(rows) == 1  # same session row, token swapped in place
        assert rows[0].token_hash == _hash(response.refresh_token)
        assert rows[0].previous_token_hash == _hash(first)

        # The new token keeps working.
        again = await _refresh(db, response.refresh_token)
        assert again.refresh_token not in {first, response.refresh_token}


async def test_rotation_keeps_the_absolute_session_expiry(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        _patch_user_lookup(monkeypatch, db)
        user = await _user(db)
        first = await _session(db, user, expires_in_days=2)
        before = (await db.execute(select(CabinetRefreshToken.expires_at))).scalar_one()

        response = await _refresh(db, first)

        after = (await db.execute(select(CabinetRefreshToken.expires_at))).scalar_one()
        assert after == before
        exp = get_token_payload(response.refresh_token, expected_type='refresh')['exp']
        assert abs(exp - before.replace(tzinfo=UTC).timestamp()) < 2


async def test_reused_old_token_ends_every_session(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        _patch_user_lookup(monkeypatch, db)
        user = await _user(db)
        stolen = await _session(db, user)
        other_device = await _session(db, user)

        rotated = await _refresh(db, stolen)
        # Past the grace window the replaced token is a stolen copy.
        row = (
            await db.execute(
                select(CabinetRefreshToken).where(CabinetRefreshToken.token_hash == _hash(rotated.refresh_token))
            )
        ).scalar_one()
        row.rotated_at = datetime.now(UTC) - timedelta(minutes=5)
        await db.commit()

        with pytest.raises(HTTPException) as reuse:
            await _refresh(db, stolen)
        assert reuse.value.status_code == 401
        assert 'reuse' in reuse.value.detail

        rows = (await db.execute(select(CabinetRefreshToken))).scalars().all()
        assert all(r.revoked_at is not None for r in rows)
        for token in (rotated.refresh_token, other_device):
            with pytest.raises(HTTPException) as dead:
                await _refresh(db, token)
            assert dead.value.status_code == 401


async def test_concurrent_refresh_within_grace_revokes_nothing(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        _patch_user_lookup(monkeypatch, db)
        user = await _user(db)
        first = await _session(db, user)

        rotated = await _refresh(db, first)
        with pytest.raises(HTTPException) as race:
            await _refresh(db, first)
        assert race.value.status_code == 401

        # The tab that won the race keeps its session.
        assert (await _refresh(db, rotated.refresh_token)).refresh_token


async def test_page_opened_before_an_update_keeps_its_token(monkeypatch):
    """Старая вкладка новый токен не сохраняет: ей он не выдаётся, и повтор старого не выход."""
    async with memory_session(monkeypatch, TABLES) as db:
        _patch_user_lookup(monkeypatch, db)
        user = await _user(db)
        token = await _session(db, user)

        for _ in range(2):
            assert (await _refresh(db, token, rotate=False)).refresh_token == token
        row = (await db.execute(select(CabinetRefreshToken))).scalar_one()
        assert row.rotated_at is None
        assert row.revoked_at is None

        # После перезагрузки страницы новая версия меняет токен как обычно.
        assert (await _refresh(db, token)).refresh_token != token


async def test_replaced_token_is_refused_without_the_rotate_flag_too(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        _patch_user_lookup(monkeypatch, db)
        user = await _user(db)
        old = await _session(db, user)
        await _refresh(db, old)
        row = (await db.execute(select(CabinetRefreshToken))).scalar_one()
        row.rotated_at = datetime.now(UTC) - timedelta(minutes=5)
        await db.commit()

        with pytest.raises(HTTPException) as reuse:
            await _refresh(db, old, rotate=False)
        assert 'reuse' in reuse.value.detail


async def test_logged_out_token_is_refused_without_revoking_others(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        _patch_user_lookup(monkeypatch, db)
        user = await _user(db)
        logged_out = await _session(db, user)
        other = await _session(db, user)
        await auth_routes.logout(RefreshTokenRequest(refresh_token=logged_out), db=db)

        with pytest.raises(HTTPException):
            await _refresh(db, logged_out)
        assert (await _refresh(db, other)).refresh_token


async def test_logout_all_signs_out_every_session(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        _patch_user_lookup(monkeypatch, db)
        user = await _user(db)
        tokens = [await _session(db, user) for _ in range(3)]

        result = await auth_routes.logout_all_sessions(user=user, db=db)

        assert result['revoked_sessions'] == 3
        for token in tokens:
            with pytest.raises(HTTPException):
                await _refresh(db, token)


async def test_revoke_all_leaves_other_users_alone(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        _patch_user_lookup(monkeypatch, db)
        victim = await _user(db)
        bystander = User(telegram_id=1002, status='active', auth_type='telegram')
        db.add(bystander)
        await db.flush()
        await _session(db, victim)
        bystander_token = await _session(db, bystander)

        await session_lifecycle.revoke_all_cabinet_sessions(db, victim, reason='test')
        await db.commit()

        assert (await _refresh(db, bystander_token)).refresh_token


async def test_two_rotations_in_one_second_do_not_collide():
    expires_at = datetime.now(UTC) + timedelta(days=1)
    assert create_refresh_token(1, expires_at=expires_at) != create_refresh_token(1, expires_at=expires_at)


async def test_email_change_and_unlink_reissue_after_revoking(monkeypatch):
    """Email change and provider unlink end every session and hand the client a new one."""
    revoke = AsyncMock(return_value=2)
    monkeypatch.setattr(auth_routes, 'revoke_all_cabinet_sessions', revoke)
    response = SimpleNamespace(access_token='a', refresh_token='r', token_type='bearer', expires_in=900)
    issue = AsyncMock(return_value=response)
    monkeypatch.setattr(auth_routes, '_create_auth_response', issue)
    store = AsyncMock()
    monkeypatch.setattr(auth_routes, '_store_refresh_token', store)
    db = SimpleNamespace(commit=AsyncMock())
    user = SimpleNamespace(id=5)

    session = await auth_routes._reissue_session_after_revocation(
        db, user, reason='email_change', auth_method='telegram'
    )

    revoke.assert_awaited_once_with(db, user, reason='email_change')
    db.commit.assert_awaited()
    # Новая сессия сохраняет способ входа той, что попросила изменение.
    issue.assert_awaited_once_with(user, db, auth_method='telegram')
    store.assert_awaited_once_with(db, 5, 'r')
    assert session.refresh_token == 'r'


def test_revocation_call_sites():
    """Email change, provider unlink and admin block all end the user's sessions."""
    import inspect

    from app.cabinet.routes import account_linking, admin_users
    from app.services import user_service

    assert '_reissue_session_after_revocation' in inspect.getsource(auth_routes.verify_email_change)
    assert '_reissue_session_after_revocation' in inspect.getsource(account_linking.unlink_provider)
    assert 'revoke_all_cabinet_sessions' in inspect.getsource(admin_users.disable_user)
    assert 'revoke_all_cabinet_sessions' in inspect.getsource(user_service.UserService.block_user)
