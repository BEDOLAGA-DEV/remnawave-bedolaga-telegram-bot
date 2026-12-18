"""A revoked or deleted WEB_API_DEFAULT_TOKEN stays dead (port of poc_bootstrap_token.py).

Before the fix a DELETE was undone by the attacker's next request (the row was
re-created from env) and a revoke was undone by the next restart.
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import database as dbmod
from app.database.crud.web_api_token import delete_token
from app.database.models import Base, WebApiToken, WebApiTokenTombstone
from app.services import web_api_token_service as svc
from app.webapi.routes import websocket as ws_routes
from tests.fixtures.sqlite_memory import ensure_real_aiosqlite


LEAKED = 'leaked-bootstrap-token-value'


@contextlib.asynccontextmanager
async def _maker(monkeypatch):
    ensure_real_aiosqlite(monkeypatch)
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    tables = [WebApiToken.__table__, WebApiTokenTombstone.__table__]
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(dbmod, 'AsyncSessionLocal', maker)
    monkeypatch.setattr(svc.settings, 'WEB_API_DEFAULT_TOKEN', LEAKED)
    monkeypatch.setattr(svc.settings, 'WEB_API_TOKEN_HMAC_SECRET', None)
    try:
        yield maker
    finally:
        await engine.dispose()


async def _authenticate(maker) -> bool:
    async with maker() as session:
        token = await svc.WebApiTokenService().authenticate(session, LEAKED)
        await session.commit()
        return token is not None


async def test_deleted_bootstrap_token_is_not_recreated(monkeypatch):
    async with _maker(monkeypatch) as maker:
        assert await svc.ensure_default_web_api_token()
        assert await _authenticate(maker)

        async with maker() as session:
            row = (await session.execute(select(WebApiToken))).scalar_one()
            await delete_token(session, row)
            await session.commit()

        assert not await _authenticate(maker)  # the next request does not bring it back
        assert await svc.ensure_default_web_api_token()  # restart / settings sync
        assert not await _authenticate(maker)
        async with maker() as session:
            assert (await session.execute(select(WebApiToken))).scalars().all() == []


async def test_revoked_bootstrap_token_stays_revoked_after_restart(monkeypatch):
    async with _maker(monkeypatch) as maker:
        assert await svc.ensure_default_web_api_token()
        async with maker() as session:
            row = (await session.execute(select(WebApiToken))).scalar_one()
            await svc.WebApiTokenService().revoke_token(session, row)
            await session.commit()

        assert await svc.ensure_default_web_api_token()
        assert not await _authenticate(maker)


async def test_bootstrap_token_is_seeded_once(monkeypatch):
    async with _maker(monkeypatch) as maker:
        assert await svc.ensure_default_web_api_token()
        assert await svc.ensure_default_web_api_token()
        assert await _authenticate(maker)
        async with maker() as session:
            assert len((await session.execute(select(WebApiToken))).scalars().all()) == 1


# --- WebSocket: key from a header or the subprotocol, never the query string ---


def _ws(headers=None, query=None):
    return SimpleNamespace(headers=headers or {}, query_params=query or {})


@pytest.mark.parametrize(
    'headers,expected',
    [
        ({'x-api-key': 'k1'}, ('k1', None)),
        ({'authorization': 'Bearer k2'}, ('k2', None)),
        ({'sec-websocket-protocol': 'bedolaga.api-key, k3'}, ('k3', 'bedolaga.api-key')),
        ({'sec-websocket-protocol': 'k3'}, (None, None)),
        ({}, (None, None)),
    ],
)
def test_websocket_key_sources(headers, expected):
    assert ws_routes.extract_websocket_api_key(_ws(headers)) == expected


def test_websocket_query_string_key_is_ignored():
    assert ws_routes.extract_websocket_api_key(_ws(query={'token': 'k', 'api_key': 'k'})) == (None, None)


async def test_verify_never_reads_the_query_string():
    assert await ws_routes.verify_websocket_token(_ws(query={'token': 'k'})) is False
