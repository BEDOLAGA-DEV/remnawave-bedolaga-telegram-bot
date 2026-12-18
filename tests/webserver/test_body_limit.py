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
    assert resolve_body_limit('/upload') > 50 * MIB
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


@pytest.fixture
def full_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FastAPI:
    """Unified app with the Web API and the cabinet mounted."""
    monkeypatch.setattr(settings, 'WEB_API_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'CABINET_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'TELEGRAM_API_URL', None, raising=False)
    monkeypatch.setattr(settings, 'MINIAPP_STATIC_PATH', str(tmp_path / 'missing-miniapp'), raising=False)
    monkeypatch.setattr(settings, 'MEDIA_UPLOAD_DIR', str(tmp_path / 'uploads'), raising=False)
    monkeypatch.setattr(settings, 'BACKUP_LOCATION', str(tmp_path / 'backups'), raising=False)
    return create_unified_app(
        AsyncMock(),
        SimpleNamespace(feed_update=AsyncMock()),  # type: ignore[arg-type]
        AsyncMock(spec=PaymentService),
        enable_telegram_webhook=False,
    )


def _file_upload_paths(app: FastAPI) -> set[str]:
    """Paths whose request body is a multipart form (every UploadFile route)."""
    schema = app.openapi()
    return {
        path
        for path, operations in schema['paths'].items()
        for operation in operations.values()
        if 'multipart/form-data' in operation.get('requestBody', {}).get('content', {})
    }


def test_every_file_upload_route_has_an_upload_budget(full_app: FastAPI) -> None:
    upload_paths = _file_upload_paths(full_app)

    assert {'/upload', '/backups/upload', '/cabinet/media/upload', '/cabinet/admin/news/media/upload'} <= upload_paths
    for path in upload_paths:
        assert resolve_body_limit(path) > DEFAULT_BODY_LIMIT, path


def _multipart(size: int, media_type: str = 'unsupported') -> tuple[bytes, str]:
    boundary = 'testboundary7MA4YWxkTrZu0gW'
    body = (
        (
            f'--{boundary}\r\n'
            'Content-Disposition: form-data; name="media_type"\r\n\r\n'
            f'{media_type}\r\n'
            f'--{boundary}\r\n'
            'Content-Disposition: form-data; name="file"; filename="clip.bin"\r\n'
            'Content-Type: application/octet-stream\r\n\r\n'
        ).encode()
        + b'x' * size
        + f'\r\n--{boundary}--\r\n'.encode()
    )
    return body, f'multipart/form-data; boundary={boundary}'


def _allow_api_key(monkeypatch: pytest.MonkeyPatch, allowed: bool) -> AsyncMock:
    from app.webapi import dependencies

    check = AsyncMock(return_value=allowed)
    monkeypatch.setattr(dependencies, 'has_valid_api_token', check)
    return check


@pytest.mark.anyio
async def test_webapi_media_upload_with_key_accepts_five_mib(
    monkeypatch: pytest.MonkeyPatch, full_app: FastAPI
) -> None:
    from app.webapi.dependencies import require_api_token

    _allow_api_key(monkeypatch, True)
    full_app.dependency_overrides[require_api_token] = lambda: None
    body, content_type = _multipart(5 * MIB)
    stream = _Stream(0, chunk=MIB, data=body)

    status, payload = await _call(
        full_app,
        _scope('/upload', {'content-type': content_type, 'content-length': str(len(body)), 'x-api-key': 'k'}),
        stream,
    )

    # The handler ran and rejected the form field: the body got past the limit.
    assert status == 400, payload
    assert json.loads(payload) == {'detail': 'Unsupported media type'}
    assert stream.consumed == len(body)


@pytest.mark.anyio
@pytest.mark.parametrize('path', ['/upload', '/backups/upload'])
async def test_webapi_upload_without_valid_key_keeps_default_budget(
    monkeypatch: pytest.MonkeyPatch, full_app: FastAPI, path: str
) -> None:
    check = _allow_api_key(monkeypatch, False)
    declared = _Stream(5 * MIB)

    status, _ = await _call(
        full_app,
        _scope(path, {'content-type': 'multipart/form-data; boundary=b', 'content-length': str(5 * MIB)}),
        declared,
    )
    assert status == 413
    assert declared.consumed == 0
    check.assert_awaited_once()

    body, content_type = _multipart(20 * MIB)
    chunked = _Stream(0, data=body)
    status, _ = await _call(full_app, _scope(path, {'content-type': content_type}), chunked)
    assert status == 413
    assert chunked.consumed <= DEFAULT_BODY_LIMIT + CHUNK


@pytest.mark.anyio
async def test_small_webapi_upload_skips_key_check_in_middleware(monkeypatch: pytest.MonkeyPatch) -> None:
    check = _allow_api_key(monkeypatch, False)
    reached: list[str] = []

    async def inner(scope, receive, send) -> None:
        reached.append(scope['path'])
        await send({'type': 'http.response.start', 'status': 204, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})

    status, _ = await _call(
        RequestBodyLimitMiddleware(inner), _scope('/upload', {'content-length': str(512 * 1024)}), _Stream(512 * 1024)
    )

    assert status == 204
    assert reached == ['/upload']
    check.assert_not_awaited()


def _recording_app() -> tuple[Any, list[int]]:
    received: list[int] = []

    async def inner(scope, receive, send) -> None:
        total = 0
        while True:
            message = await receive()
            total += len(message.get('body', b''))
            if not message.get('more_body'):
                break
        received.append(total)
        await send({'type': 'http.response.start', 'status': 201, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})

    return inner, received


@pytest.mark.anyio
@pytest.mark.parametrize('path', ['/cabinet/admin/news/media/upload', '/cabinet/branding/bot-start-video'])
async def test_cabinet_video_budget_needs_a_cabinet_access_token(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    from app.cabinet.auth.jwt_handler import create_access_token, create_refresh_token

    monkeypatch.setattr(settings, 'MEDIA_MAX_VIDEO_SIZE_MB', 50, raising=False)
    monkeypatch.setattr(settings, 'CABINET_JWT_SECRET', 'body-limit-test-secret-0123456789abcdef', raising=False)
    inner, received = _recording_app()
    app = RequestBodyLimitMiddleware(inner)
    size = 20 * MIB

    for headers in ({}, {'authorization': 'Bearer not-a-jwt'}, {'authorization': f'Bearer {create_refresh_token(7)}'}):
        stream = _Stream(size)
        status, _ = await _call(app, _scope(path, {'content-length': str(size), **headers}), stream)
        assert status == 413, headers
        assert stream.consumed == 0

    stream = _Stream(size, chunk=MIB)
    status, _ = await _call(
        app,
        _scope(path, {'content-length': str(size), 'authorization': f'Bearer {create_access_token(7)}'}),
        stream,
    )
    assert status == 201
    assert received == [size]


@pytest.mark.parametrize('path', ['/cabinet/admin/news', '/cabinet/admin/news/42'])
def test_news_article_at_schema_limit_fits_its_budget(path: str) -> None:
    from app.cabinet.schemas.news import NewsCreateRequest

    max_length = NewsCreateRequest.model_fields['content'].metadata[0].max_length
    # 4-byte characters and escaped quotes: the heaviest plain-text article the schema accepts.
    content = ('\U0001f600' * (max_length - 2)) + '"' * 2
    body = json.dumps({'title': 't' * 255, 'content': content}, ensure_ascii=False).encode()

    assert resolve_body_limit(path) >= len(body)
    assert resolve_body_limit('/cabinet/admin/news/tags') == DEFAULT_BODY_LIMIT
