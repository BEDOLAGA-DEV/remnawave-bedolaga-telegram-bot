"""Request bodies are capped per path before the route (and its auth) runs.

FastAPI reads JSON and form bodies before it resolves dependencies, so without a
cap an anonymous client could make the single process buffer gigabytes. A
declared Content-Length over the budget gets 413 without reading anything; a
chunked body is counted and cut off with 413 once it crosses the budget. Upload
routes keep budgets that fit their real file limits.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI, HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request

from app.config import settings
from app.services.payment_service import PaymentService
from app.webserver import body_limit
from app.webserver.body_limit import (
    DEFAULT_BODY_LIMIT,
    MIB,
    RequestBodyLimitMiddleware,
    read_body_limited,
    resolve_body_limit,
)


# ensure backup directory exists before importing the unified app to avoid side effects during module import
Path('data/backups').mkdir(parents=True, exist_ok=True)

from app.webserver.unified_app import create_unified_app


CHUNK = 64 * 1024


class _Stream:
    """ASGI receive() that serves a body in chunks and counts what was consumed."""

    def __init__(self, total: int, chunk: int = CHUNK, data: bytes | None = None) -> None:
        self.total = total if data is None else len(data)
        self.chunk = chunk
        self.data = data
        self.consumed = 0

    async def __call__(self) -> dict[str, Any]:
        start = self.consumed
        size = min(self.chunk, self.total - start)
        self.consumed += size
        body = self.data[start : start + size] if self.data is not None else b'x' * size
        return {'type': 'http.request', 'body': body, 'more_body': self.consumed < self.total}


def _scope(path: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': 'POST',
        'scheme': 'http',
        'path': path,
        'raw_path': path.encode(),
        'root_path': '',
        'query_string': b'',
        'headers': [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in (headers or {}).items()],
        'client': ('203.0.113.10', 40000),
        'server': ('testserver', 80),
    }


async def _call(app, scope: dict[str, Any], receive) -> tuple[int, bytes]:
    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await app(scope, receive, send)
    start = next(m for m in messages if m['type'] == 'http.response.start')
    body = b''.join(m.get('body', b'') for m in messages if m['type'] == 'http.response.body')
    return start['status'], body


def _guarded_app() -> tuple[FastAPI, list[str]]:
    """JSON route behind an auth dependency that always refuses."""
    auth_calls: list[str] = []

    async def deny() -> None:
        auth_calls.append('auth')
        raise HTTPException(status_code=401, detail='unauthorized')

    app = FastAPI(middleware=[Middleware(RequestBodyLimitMiddleware)])

    @app.post('/cabinet/auth/telegram')
    async def login(payload: dict, _: None = Depends(deny)) -> dict:
        return payload

    return app, auth_calls


@pytest.mark.anyio
async def test_declared_oversized_body_gets_413_before_auth_and_unread() -> None:
    app, auth_calls = _guarded_app()
    stream = _Stream(50 * MIB)

    status, body = await _call(
        app,
        _scope('/cabinet/auth/telegram', {'content-type': 'application/json', 'content-length': str(50 * MIB)}),
        stream,
    )

    assert status == 413
    assert json.loads(body) == {'detail': 'Request body too large'}
    assert stream.consumed == 0
    assert auth_calls == []


@pytest.mark.anyio
async def test_chunked_oversized_body_is_cut_off_with_413_before_auth() -> None:
    app, auth_calls = _guarded_app()
    stream = _Stream(50 * MIB)

    status, _ = await _call(app, _scope('/cabinet/auth/telegram', {'content-type': 'application/json'}), stream)

    assert status == 413
    assert stream.consumed <= DEFAULT_BODY_LIMIT + CHUNK
    assert auth_calls == []


@pytest.mark.anyio
async def test_small_body_reaches_the_route() -> None:
    app, auth_calls = _guarded_app()
    payload = json.dumps({'init_data': 'x'}).encode()

    async def receive() -> dict[str, Any]:
        return {'type': 'http.request', 'body': payload, 'more_body': False}

    status, _ = await _call(
        app,
        _scope('/cabinet/auth/telegram', {'content-type': 'application/json', 'content-length': str(len(payload))}),
        receive,
    )

    assert status == 401
    assert auth_calls == ['auth']


@pytest.mark.anyio
async def test_unified_app_caps_bodies_on_every_route(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, 'WEB_API_ENABLED', False, raising=False)
    monkeypatch.setattr(settings, 'MINIAPP_STATIC_PATH', str(tmp_path / 'missing-miniapp'), raising=False)
    monkeypatch.setattr(settings, 'MEDIA_UPLOAD_DIR', str(tmp_path / 'uploads'), raising=False)
    app = create_unified_app(
        AsyncMock(),
        SimpleNamespace(feed_update=AsyncMock()),  # type: ignore[arg-type]
        AsyncMock(spec=PaymentService),
        enable_telegram_webhook=False,
    )

    declared = _Stream(9 * MIB)
    status, _ = await _call(
        app,
        _scope('/dpichecker/webhook', {'content-length': str(9 * MIB), 'content-type': 'application/json'}),
        declared,
    )
    assert status == 413
    assert declared.consumed == 0

    chunked = _Stream(20 * MIB)
    status, _ = await _call(app, _scope('/dpichecker/webhook', {'content-type': 'application/json'}), chunked)
    assert status == 413
    assert chunked.consumed <= 8 * MIB + CHUNK


def test_upload_routes_keep_room_for_their_file_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.cabinet.routes import branding, media
    from app.services import overpay_certificate_service
    from app.webserver.dpichecker_webhook import MAX_BODY_BYTES

    assert resolve_body_limit('/cabinet/media/upload') > media.MAX_FILE_SIZE
    assert resolve_body_limit('/cabinet/branding/logo') > branding.MAX_FILE_SIZE
    assert resolve_body_limit('/cabinet/admin/overpay/certificate') > overpay_certificate_service.MAX_P12_SIZE
    assert resolve_body_limit('/dpichecker/webhook') == MAX_BODY_BYTES

    monkeypatch.setattr(settings, 'MEDIA_MAX_VIDEO_SIZE_MB', 80, raising=False)
    assert resolve_body_limit('/cabinet/admin/news/media/upload') > 80 * MIB
    assert resolve_body_limit('/cabinet/branding/bot-start-video') > 80 * MIB

    monkeypatch.setattr(settings, 'TELEGRAM_API_URL', None, raising=False)
    assert resolve_body_limit('/media/upload') > 50 * MIB
    assert resolve_body_limit('/backups/upload') > body_limit.MAX_BACKUP_UPLOAD_BYTES

    assert resolve_body_limit('/cabinet/auth/telegram') == DEFAULT_BODY_LIMIT
    assert resolve_body_limit('/cabinet/media/upload/') == resolve_body_limit('/cabinet/media/upload')


def _request(body: bytes, headers: dict[str, str] | None = None) -> tuple[Request, _Stream]:
    stream = _Stream(0, data=body)
    return Request(_scope('/hook', headers), stream), stream


@pytest.mark.anyio
async def test_read_body_limited_refuses_declared_length_without_reading() -> None:
    request, stream = _request(b'x' * (2 * MIB), {'content-length': str(2 * MIB)})

    assert await read_body_limited(request, 64 * 1024) is None
    assert stream.consumed == 0


@pytest.mark.anyio
async def test_read_body_limited_stops_streamed_body_at_limit() -> None:
    request, stream = _request(b'x' * (2 * MIB))

    assert await read_body_limited(request, 64 * 1024) is None
    assert stream.consumed <= 64 * 1024 + CHUNK


@pytest.mark.anyio
async def test_read_body_limited_returns_body_within_limit() -> None:
    request, _ = _request(b'{"a": 1}', {'content-length': '8'})

    assert await read_body_limited(request, 64 * 1024) == b'{"a": 1}'
