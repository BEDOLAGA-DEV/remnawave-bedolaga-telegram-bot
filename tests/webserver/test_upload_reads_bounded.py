"""Upload and webhook handlers read at most one byte over their limit.

A handler that calls ``file.read()`` or ``request.body()`` and checks the size
afterwards has already pulled the whole payload into memory. Uploads read
``limit + 1`` bytes; webhooks refuse a declared Content-Length over the limit
before reading anything.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.config import settings


class _FakeUpload:
    def __init__(self, content_type: str = 'image/png', filename: str = 'f.png') -> None:
        self.content_type = content_type
        self.filename = filename
        self.read_sizes: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        # Pretend the upload is larger than any limit; return only what was asked for.
        return b'x' * (size if size >= 0 else 64 * 1024 * 1024)

    async def close(self) -> None:
        return None


def _request(path: str = '/upload', headers: dict[str, str] | None = None, receive=None) -> Request:
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'method': 'POST',
        'path': path,
        'root_path': '',
        'query_string': b'',
        'headers': [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in (headers or {}).items()],
        'client': ('203.0.113.10', 40000),
        'server': ('testserver', 80),
        'scheme': 'http',
    }

    async def _empty() -> dict[str, Any]:
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    return Request(scope, receive or _empty)


@pytest.mark.anyio
async def test_cabinet_media_upload_reads_at_most_limit_plus_one() -> None:
    from app.cabinet.routes import media

    upload = _FakeUpload()
    with pytest.raises(HTTPException) as error:
        await media.upload_media(_request(), user=SimpleNamespace(id=1), file=upload, media_type='photo')

    assert error.value.status_code == 400
    assert upload.read_sizes == [media.MAX_FILE_SIZE + 1]


@pytest.mark.anyio
async def test_branding_logo_upload_reads_at_most_limit_plus_one() -> None:
    from app.cabinet.routes import branding

    upload = _FakeUpload()
    with pytest.raises(HTTPException) as error:
        await branding.upload_logo(file=upload, admin=SimpleNamespace(id=1), db=AsyncMock())

    assert error.value.status_code == 400
    assert upload.read_sizes == [branding.MAX_FILE_SIZE + 1]


@pytest.mark.anyio
async def test_webapi_media_upload_reads_at_most_limit_plus_one(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.webapi.routes import media

    monkeypatch.setattr(settings, 'TELEGRAM_API_URL', None, raising=False)
    upload = _FakeUpload(content_type='application/octet-stream', filename='f.bin')
    with pytest.raises(HTTPException) as error:
        await media.upload_media(_request(), None, file=upload, media_type='document', caption=None)

    assert error.value.status_code == 413
    assert upload.read_sizes == [media.max_media_upload_bytes() + 1]


class _CountingReceive:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self) -> dict[str, Any]:
        self.calls += 1
        return {'type': 'http.request', 'body': b'x' * 65536, 'more_body': self.calls < 4}


@pytest.mark.anyio
async def test_dpichecker_webhook_refuses_declared_oversize_before_reading() -> None:
    from app.webserver.dpichecker_webhook import MAX_BODY_BYTES, WEBHOOK_PATH, create_dpichecker_webhook_router

    router = create_dpichecker_webhook_router(SimpleNamespace(webhook_secret=AsyncMock(return_value='s')))
    endpoint = next(r.endpoint for r in router.routes if getattr(r, 'path', '') == WEBHOOK_PATH)
    receive = _CountingReceive()

    response = await endpoint(
        _request(WEBHOOK_PATH, {'content-length': str(MAX_BODY_BYTES * 4)}, receive=receive),
    )

    assert response.status_code == 413
    assert receive.calls == 0


@pytest.mark.anyio
async def test_remnawave_webhook_refuses_declared_oversize_before_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.webserver import remnawave_webhook

    monkeypatch.setattr(settings, 'REMNAWAVE_WEBHOOK_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'REMNAWAVE_WEBHOOK_PATH', '/remnawave-webhook', raising=False)
    monkeypatch.setattr(settings, 'REMNAWAVE_WEBHOOK_SECRET', 'a' * 64, raising=False)
    router = remnawave_webhook.create_remnawave_webhook_router(AsyncMock(), webhook_service=AsyncMock())
    endpoint = next(
        r.endpoint
        for r in router.routes
        if getattr(r, 'path', '') == '/remnawave-webhook' and 'POST' in getattr(r, 'methods', set())
    )
    receive = _CountingReceive()

    response = await endpoint(
        _request('/remnawave-webhook', {'content-length': str(10 * 1024 * 1024)}, receive=receive),
    )

    assert response.status_code == 413
    assert receive.calls == 0
