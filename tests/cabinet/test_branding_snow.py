"""Настройка «снег в кабинете»: GET/PATCH /cabinet/branding/snow через настоящий роутер."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
from app.cabinet.routes import branding
from app.database.models import SystemSetting
from app.services.permission_service import PermissionService
from tests.fixtures.sqlite_memory import memory_session


URL = '/cabinet/branding/snow'
TABLES = (SystemSetting.__table__,)


def _client(db: AsyncSession, *, signed_in: bool = False) -> AsyncClient:
    app = FastAPI()
    app.include_router(branding.router, prefix='/cabinet')

    async def _db() -> AsyncIterator[AsyncSession]:
        yield db

    app.dependency_overrides[get_cabinet_db] = _db
    if signed_in:
        app.dependency_overrides[get_current_cabinet_user] = lambda: SimpleNamespace(id=1, telegram_id=100)
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://cabinet')


def _permissions(monkeypatch, *, allowed: bool) -> list[str]:
    """Подменяет проверку прав и возвращает список запрошенных прав."""
    asked: list[str] = []

    async def check(_db, _user, permission, **_kwargs):
        asked.append(permission)
        return allowed, '' if allowed else 'denied'

    async def log(*_args, **_kwargs):
        return None

    monkeypatch.setattr(PermissionService, 'check_permission', check)
    monkeypatch.setattr(PermissionService, 'log_action', log)
    return asked


async def _stored(db: AsyncSession) -> str | None:
    query = select(SystemSetting.value).where(SystemSetting.key == branding.SNOW_ENABLED_KEY)
    return (await db.execute(query)).scalar_one_or_none()


async def test_snow_is_off_by_default_and_readable_without_login(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db, _client(db) as client:
        response = await client.get(URL)

        assert response.status_code == 200
        assert response.json() == {'enabled': False}
        assert await _stored(db) is None


async def test_admin_switches_snow_on_and_off(monkeypatch) -> None:
    asked = _permissions(monkeypatch, allowed=True)

    async with memory_session(monkeypatch, TABLES) as db, _client(db, signed_in=True) as client:
        for enabled in (True, False):
            response = await client.patch(URL, json={'enabled': enabled})

            assert response.status_code == 200, response.text
            assert response.json() == {'enabled': enabled}
            assert await _stored(db) == str(enabled).lower()
            assert (await client.get(URL)).json() == {'enabled': enabled}

    assert set(asked) == {'settings:edit'}


async def test_snow_change_needs_settings_edit(monkeypatch) -> None:
    asked = _permissions(monkeypatch, allowed=False)

    async with memory_session(monkeypatch, TABLES) as db, _client(db, signed_in=True) as client:
        response = await client.patch(URL, json={'enabled': True})

        assert response.status_code == 403
        assert await _stored(db) is None

    assert asked == ['settings:edit']


async def test_snow_change_needs_login(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db, _client(db) as client:
        response = await client.patch(URL, json={'enabled': True})

        assert response.status_code in {401, 403}
        assert await _stored(db) is None


@pytest.mark.parametrize('body', [{}, {'enabled': None}])
async def test_snow_change_rejects_missing_value(monkeypatch, body) -> None:
    _permissions(monkeypatch, allowed=True)

    async with memory_session(monkeypatch, TABLES) as db, _client(db, signed_in=True) as client:
        assert (await client.patch(URL, json=body)).status_code == 422
        assert await _stored(db) is None
