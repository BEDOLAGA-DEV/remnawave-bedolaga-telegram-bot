"""Права из ADMIN_EMAILS даёт только подтверждённый ящик.

Один предикат ``has_proven_email`` на проверку при входе, выдачу роли Superadmin
при старте и её снятие. Пустой источник отметки — адрес, отмеченный без письма
(выключенная верификация, старые покупки с лендинга), — прав не даёт, пока
владелец не подтвердит адрес из кабинета.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.services import rbac_bootstrap_service as rbac


def _user(source: str | None, **overrides) -> SimpleNamespace:
    fields = dict(
        id=7,
        telegram_id=None,
        email='owner@example.com',
        email_verified=True,
        email_verification_source=source,
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _db(rows) -> SimpleNamespace:
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(rows)
    return SimpleNamespace(execute=AsyncMock(return_value=result), flush=AsyncMock())


@pytest.fixture(autouse=True)
def admin_email(monkeypatch):
    monkeypatch.setattr(type(settings), 'get_admin_ids', lambda self: [])
    monkeypatch.setattr(type(settings), 'get_admin_emails', lambda self: ['Owner@Example.com'])


@pytest.mark.parametrize(
    ('source', 'admin'),
    [
        ('cabinet', True),
        ('oauth_google', True),
        ('admin_override', True),
        (None, False),
        ('guest_purchase', False),
        ('oauth_vk', False),
    ],
)
def test_login_check_trusts_only_a_confirmed_mailbox(source, admin) -> None:
    assert rbac.is_user_admin_by_env(_user(source)).is_email_admin is admin


@pytest.mark.asyncio
@pytest.mark.parametrize(('source', 'granted'), [('cabinet', True), (None, False), ('guest_purchase', False)])
async def test_startup_grants_the_role_only_to_a_confirmed_mailbox(monkeypatch, source, granted) -> None:
    assign = AsyncMock(return_value=True)
    monkeypatch.setattr(rbac, '_assign_if_missing', assign)

    result = await rbac._ensure_role_by_email(_db([_user(source)]), email='owner@example.com', role_id=1)

    assert result is granted
    assert assign.await_count == (1 if granted else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(('source', 'kept'), [('cabinet', True), (None, False), ('oauth_yandex', False)])
async def test_startup_removes_the_role_held_by_an_unconfirmed_mailbox(source, kept) -> None:
    assignment = SimpleNamespace(id=1, user=_user(source), is_active=True, revocation_source=None)

    revoked = await rbac._revoke_stale_superadmins(
        _db([assignment]), role_id=1, admin_ids=[], admin_emails=['owner@example.com']
    )

    assert assignment.is_active is kept
    assert revoked == (0 if kept else 1)
