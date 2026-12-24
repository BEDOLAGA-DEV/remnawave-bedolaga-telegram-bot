"""Журнал действий админов не хранит секреты из тел запросов.

Каждый POST/PUT/PATCH/DELETE под require_permission писал тело запроса в
admin_audit_log как есть. Настройки API маскирует при чтении, но журнал уже
содержал значение в открытом виде, и его видел любой с audit_log:read.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Depends, FastAPI

from app.cabinet import dependencies
from app.services.audit_log_redaction import REDACTED, redact_audit_details
from app.services.permission_service import PermissionService


def _app(monkeypatch) -> tuple[FastAPI, AsyncMock]:
    log_action = AsyncMock()
    monkeypatch.setattr(PermissionService, 'check_permission', AsyncMock(return_value=(True, 'ok')))
    monkeypatch.setattr(PermissionService, 'log_action', log_action)

    app = FastAPI()

    @app.put('/cabinet/admin/settings/{key}')
    async def update_setting(key: str, admin=Depends(dependencies.require_permission('settings:edit'))):
        return {'ok': True}

    @app.post('/cabinet/admin/payment-methods/{method}')
    async def update_method(method: str, admin=Depends(dependencies.require_permission('payment_methods:edit'))):
        return {'ok': True}

    db = SimpleNamespace(commit=AsyncMock())
    app.dependency_overrides[dependencies.get_current_cabinet_user] = lambda: SimpleNamespace(id=9)
    app.dependency_overrides[dependencies.get_cabinet_db] = lambda: db
    return app, log_action


@pytest.mark.asyncio
async def test_settings_write_stores_field_names_only(monkeypatch):
    app, log_action = _app(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.put('/cabinet/admin/settings/CRYPTOBOT_API_TOKEN', json={'value': 'tok-SECRET-123'})
    assert response.status_code == 200
    details = log_action.await_args.kwargs['details']
    assert 'tok-SECRET-123' not in repr(details)
    assert details['request_body'] == {'fields': ['value']}


@pytest.mark.asyncio
async def test_other_bodies_mask_secret_named_fields(monkeypatch):
    app, log_action = _app(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        await client.post(
            '/cabinet/admin/payment-methods/cryptobot?api_key=q-SECRET',
            json={'display_name': 'Crypto', 'config': {'api_token': 'tok-SECRET-456', 'shop_password': 'pw'}},
        )
    details = log_action.await_args.kwargs['details']
    assert 'SECRET' not in repr(details)
    assert 'pw' not in repr(details['request_body'])
    assert details['request_body']['display_name'] == 'Crypto'
    assert details['request_body']['config']['api_token'] == REDACTED
    assert details['query_params']['api_key'] == REDACTED


def test_existing_rows_can_be_redacted():
    stored = {
        'method': 'PUT',
        'path': '/cabinet/admin/settings/SMTP_PASSWORD',
        'request_body': {'value': 'smtp-SECRET'},
    }
    cleaned = redact_audit_details(stored, request_path=stored['path'])
    assert 'smtp-SECRET' not in repr(cleaned)
    assert cleaned['method'] == 'PUT'
    # Повторный проход ничего не меняет.
    assert redact_audit_details(cleaned, request_path=stored['path']) == cleaned


@pytest.mark.asyncio
async def test_cleanup_script_rewrites_stored_rows(monkeypatch):
    import contextlib

    from sqlalchemy import select

    from app.database.models import AdminAuditLog
    from scripts import redact_admin_audit_log
    from tests.fixtures.sqlite_memory import memory_session

    async with memory_session(monkeypatch, (AdminAuditLog.__table__,)) as db:
        db.add_all(
            [
                AdminAuditLog(
                    id=1,
                    user_id=1,
                    action='settings:edit',
                    status='success',
                    request_path='/cabinet/admin/settings/SMTP_PASSWORD',
                    details={'path': '/cabinet/admin/settings/SMTP_PASSWORD', 'request_body': {'value': 'smtp-SECRET'}},
                ),
                AdminAuditLog(
                    id=2,
                    user_id=1,
                    action='tariffs:edit',
                    status='success',
                    request_path='/cabinet/admin/tariffs/1',
                    details={'path': '/cabinet/admin/tariffs/1', 'request_body': {'name': 'Pro'}},
                ),
            ]
        )
        await db.commit()

        @contextlib.asynccontextmanager
        async def session_factory():
            yield db

        monkeypatch.setattr(redact_admin_audit_log, 'AsyncSessionLocal', session_factory)
        assert await redact_admin_audit_log.redact_existing_rows(apply=False) == (2, 1)
        assert await redact_admin_audit_log.redact_existing_rows(apply=True) == (2, 1)
        rows = (await db.execute(select(AdminAuditLog).order_by(AdminAuditLog.id))).scalars().all()
        assert 'smtp-SECRET' not in repr(rows[0].details)
        assert rows[1].details['request_body'] == {'name': 'Pro'}
        assert await redact_admin_audit_log.redact_existing_rows(apply=False) == (2, 0)
