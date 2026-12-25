"""Смена статуса, блокировка и удаление учитывают уровень цели.

Модератор (уровень 50) мог заблокировать или удалить Admin (100) и
Superadmin (999) из базы. Теперь действовать можно только над тем, чей
максимальный уровень ниже собственного; владельцы из ADMIN_IDS/ADMIN_EMAILS
и Superadmin как цели недоступны (Superadmin — кроме как владельцам).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.cabinet.routes import admin_users
from app.cabinet.schemas.users import (
    DeleteUserRequest,
    DisableUserRequest,
    FullDeleteUserRequest,
    UpdateUserStatusRequest,
    UserStatusEnum,
)
from app.config import settings
from app.services import permission_service


ENV_ADMIN_TG = 777000444
MODERATOR = SimpleNamespace(id=50, telegram_id=500050, email=None, email_verified=False)
ENV_OWNER = SimpleNamespace(id=1, telegram_id=ENV_ADMIN_TG, email=None, email_verified=False)

LEVELS = {50: 50, 100: 100, 999: 999}


def _target(user_id: int, telegram_id: int | None = None):
    return SimpleNamespace(
        id=user_id,
        telegram_id=telegram_id or 900000 + user_id,
        email=None,
        email_verified=False,
        status='active',
        updated_at=None,
        subscriptions=[],
    )


@pytest.fixture(autouse=True)
def rbac(monkeypatch):
    monkeypatch.setattr(settings, 'ADMIN_IDS', str(ENV_ADMIN_TG), raising=False)
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)

    async def user_permissions(_db, user_id):
        level = LEVELS.get(user_id)
        if level is None:
            return [], [], 0
        return ['users:*'], [f'role{level}'], level

    monkeypatch.setattr(permission_service.UserRoleCRUD, 'get_user_permissions', user_permissions)


def _db():
    return SimpleNamespace(commit=AsyncMock(), refresh=AsyncMock(), delete=AsyncMock())


def _use_target(monkeypatch, target):
    monkeypatch.setattr(admin_users, 'get_user_by_id', AsyncMock(return_value=target))


async def _calls(target_id: int):
    """Every staff-affecting action against the given target, as the moderator."""
    return [
        lambda: admin_users.update_user_status(
            user_id=target_id,
            request=UpdateUserStatusRequest(status=UserStatusEnum.BLOCKED),
            admin=MODERATOR,
            db=_db(),
        ),
        lambda: admin_users.block_user(user_id=target_id, reason=None, admin=MODERATOR, db=_db()),
        lambda: admin_users.unblock_user(user_id=target_id, admin=MODERATOR, db=_db()),
        lambda: admin_users.delete_user(user_id=target_id, request=DeleteUserRequest(), admin=MODERATOR, db=_db()),
        lambda: admin_users.full_delete_user(
            user_id=target_id, request=FullDeleteUserRequest(), admin=MODERATOR, db=_db()
        ),
        lambda: admin_users.disable_user(user_id=target_id, request=DisableUserRequest(), admin=MODERATOR, db=_db()),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('target_id', [100, 999, 50])
async def test_moderator_cannot_act_on_equal_or_higher_staff(monkeypatch, target_id):
    _use_target(monkeypatch, _target(target_id))
    for call in await _calls(target_id):
        with pytest.raises(HTTPException) as exc:
            await call()
        assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_env_owner_account_is_never_a_target(monkeypatch):
    owner_row = _target(2, telegram_id=ENV_ADMIN_TG)
    _use_target(monkeypatch, owner_row)
    with pytest.raises(HTTPException) as exc:
        await admin_users.update_user_status(
            user_id=2, request=UpdateUserStatusRequest(status=UserStatusEnum.BLOCKED), admin=ENV_OWNER, db=_db()
        )
    assert exc.value.status_code == 403
    assert owner_row.status == 'active'


@pytest.mark.asyncio
async def test_moderator_still_manages_regular_users(monkeypatch):
    customer = _target(7)
    _use_target(monkeypatch, customer)
    response = await admin_users.update_user_status(
        user_id=7, request=UpdateUserStatusRequest(status=UserStatusEnum.BLOCKED), admin=MODERATOR, db=_db()
    )
    assert response.success is True
    assert customer.status == 'blocked'


@pytest.mark.asyncio
async def test_env_owner_manages_db_superadmin(monkeypatch):
    superadmin = _target(999)
    _use_target(monkeypatch, superadmin)
    response = await admin_users.update_user_status(
        user_id=999, request=UpdateUserStatusRequest(status=UserStatusEnum.BLOCKED), admin=ENV_OWNER, db=_db()
    )
    assert response.success is True
