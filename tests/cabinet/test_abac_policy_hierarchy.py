"""Политики доступа: иерархия при управлении и смысл условий.

* Разрешающая политика с условием означает «только когда»: вне сети или
  времени из условия действие запрещено, а не разрешено ролью как раньше.
* Неизвестные ключи условий не принимаются при сохранении и не ослабляют
  проверку при чтении.
* Политику роли может создать, изменить или удалить только тот, чей уровень
  выше уровня этой роли; глобальные политики — только админы из окружения.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.cabinet.routes import admin_policies
from app.cabinet.routes.admin_policies import (
    PolicyCreateRequest,
    PolicyUpdateRequest,
    create_policy,
    delete_policy,
    update_policy,
)
from app.config import settings
from app.services import permission_service
from app.services.permission_service import PermissionService


ENV_ADMIN_TG = 777000333
ADMIN = SimpleNamespace(id=5, telegram_id=555000333, email=None, email_verified=False)
ENV_ADMIN = SimpleNamespace(id=1, telegram_id=ENV_ADMIN_TG, email=None, email_verified=False)

ROLES = {
    1: SimpleNamespace(id=1, name='Superadmin', level=999),
    2: SimpleNamespace(id=2, name='Admin', level=100),
    3: SimpleNamespace(id=3, name='Support', level=20),
}


def _policy(**overrides):
    data = {
        'id': 10,
        'name': 'p',
        'description': None,
        'role_id': 2,
        'priority': 0,
        'effect': 'deny',
        'conditions': {},
        'resource': 'settings',
        'actions': ['edit'],
        'is_active': True,
        'created_by': 1,
        'created_at': None,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.fixture(autouse=True)
def rbac(monkeypatch):
    monkeypatch.setattr(settings, 'ADMIN_IDS', str(ENV_ADMIN_TG), raising=False)
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)

    async def user_permissions(_db, user_id):
        if user_id == ADMIN.id:
            return ['settings:*', 'roles:create', 'roles:edit', 'roles:read'], ['Admin'], 100
        return [], [], 0

    monkeypatch.setattr(permission_service.UserRoleCRUD, 'get_user_permissions', user_permissions)
    monkeypatch.setattr(
        admin_policies.AdminRoleCRUD, 'get_by_id', AsyncMock(side_effect=lambda _db, rid: ROLES.get(rid))
    )
    created = AsyncMock(side_effect=lambda _db, **kw: _policy(id=11, **kw))
    monkeypatch.setattr(admin_policies.AccessPolicyCRUD, 'create', created)
    monkeypatch.setattr(
        admin_policies.AccessPolicyCRUD, 'update', AsyncMock(side_effect=lambda _db, pid, **kw: _policy(id=pid, **kw))
    )
    monkeypatch.setattr(admin_policies.AccessPolicyCRUD, 'delete', AsyncMock(return_value=True))
    return created


def _db():
    return SimpleNamespace(commit=AsyncMock())


# ---- hierarchy -------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_cannot_disable_policy_on_own_role(monkeypatch):
    monkeypatch.setattr(admin_policies.AccessPolicyCRUD, 'get_by_id', AsyncMock(return_value=_policy(role_id=2)))
    with pytest.raises(HTTPException) as exc:
        await update_policy(policy_id=10, payload=PolicyUpdateRequest(is_active=False), admin=ADMIN, db=_db())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_cannot_delete_policy_on_own_role(monkeypatch):
    monkeypatch.setattr(admin_policies.AccessPolicyCRUD, 'get_by_id', AsyncMock(return_value=_policy(role_id=2)))
    with pytest.raises(HTTPException) as exc:
        await delete_policy(policy_id=10, admin=ADMIN, db=_db())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_cannot_create_global_policy():
    payload = PolicyCreateRequest(name='lock', effect='deny', resource='*', actions=['*'], role_id=None)
    with pytest.raises(HTTPException) as exc:
        await create_policy(payload=payload, admin=ADMIN, db=_db())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_cannot_target_superadmin_role():
    payload = PolicyCreateRequest(name='lock', effect='deny', resource='*', actions=['*'], role_id=1)
    with pytest.raises(HTTPException) as exc:
        await create_policy(payload=payload, admin=ADMIN, db=_db())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_cannot_move_lower_policy_onto_own_role(monkeypatch):
    monkeypatch.setattr(admin_policies.AccessPolicyCRUD, 'get_by_id', AsyncMock(return_value=_policy(role_id=3)))
    with pytest.raises(HTTPException) as exc:
        await update_policy(policy_id=10, payload=PolicyUpdateRequest(role_id=2), admin=ADMIN, db=_db())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_manages_lower_role_policies(monkeypatch, rbac):
    payload = PolicyCreateRequest(name='support hours', effect='deny', resource='tickets', actions=['*'], role_id=3)
    await create_policy(payload=payload, admin=ADMIN, db=_db())
    rbac.assert_awaited_once()


@pytest.mark.asyncio
async def test_env_admin_manages_global_policies(rbac):
    payload = PolicyCreateRequest(name='global', effect='deny', resource='*', actions=['*'], role_id=None)
    await create_policy(payload=payload, admin=ENV_ADMIN, db=_db())
    rbac.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_condition_keys_are_rejected():
    payload = PolicyCreateRequest(
        name='rate', effect='allow', resource='tickets', actions=['*'], role_id=3, conditions={'rate_limit': 10}
    )
    with pytest.raises(HTTPException) as exc:
        await create_policy(payload=payload, admin=ENV_ADMIN, db=_db())
    assert exc.value.status_code == 400


# ---- evaluation ------------------------------------------------------------


async def _check(monkeypatch, policies, ip='203.0.113.7'):
    async def user_permissions(_db, _user_id):
        return ['settings:*'], ['Admin'], 100

    monkeypatch.setattr(permission_service.UserRoleCRUD, 'get_user_permissions', user_permissions)
    monkeypatch.setattr(
        permission_service.UserRoleCRUD, 'get_user_roles', AsyncMock(return_value=[SimpleNamespace(role_id=2)])
    )
    monkeypatch.setattr(permission_service.AccessPolicyCRUD, 'get_policies_for_user', AsyncMock(return_value=policies))
    return await PermissionService.check_permission(_db(), ADMIN, 'settings:edit', ip_address=ip)


@pytest.mark.asyncio
async def test_allow_policy_with_ip_condition_restricts_access(monkeypatch):
    office_only = _policy(effect='allow', conditions={'ip_whitelist': ['10.0.0.0/8']})
    allowed, _reason = await _check(monkeypatch, [office_only], ip='203.0.113.7')
    assert allowed is False
    allowed, _reason = await _check(monkeypatch, [office_only], ip='10.1.2.3')
    assert allowed is True


@pytest.mark.asyncio
async def test_stored_unknown_condition_does_not_widen_access(monkeypatch):
    allow_unknown = _policy(effect='allow', conditions={'rate_limit': 100})
    allowed, _reason = await _check(monkeypatch, [allow_unknown])
    assert allowed is False
    deny_unknown = _policy(effect='deny', conditions={'rate_limit': 100})
    allowed, _reason = await _check(monkeypatch, [deny_unknown])
    assert allowed is False


@pytest.mark.asyncio
async def test_weekday_condition_is_evaluated(monkeypatch):
    from datetime import UTC, datetime

    today_js = (datetime.now(UTC).weekday() + 1) % 7
    other_days = [day for day in range(7) if day != today_js]
    allowed, _ = await _check(monkeypatch, [_policy(effect='allow', conditions={'weekdays': other_days})])
    assert allowed is False
    allowed, _ = await _check(monkeypatch, [_policy(effect='allow', conditions={'weekdays': [today_js]})])
    assert allowed is True


@pytest.mark.asyncio
async def test_no_matching_policy_keeps_rbac_grant(monkeypatch):
    unrelated = _policy(effect='allow', resource='tickets', conditions={'ip_whitelist': ['10.0.0.0/8']})
    allowed, _ = await _check(monkeypatch, [unrelated])
    assert allowed is True
