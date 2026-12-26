"""A read-only upload folder is reported as such, not as a broken image or a database outage."""

import errno
import os
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image
from structlog.testing import capture_logs

from app.cabinet.routes import admin_news_media, admin_raffles
from app.services import news_media_service
from app.webapi.middleware import RequestLoggingMiddleware


CASES = [
    (admin_raffles, {'code': 'media_storage_unavailable'}),
    (
        admin_news_media,
        'Upload folder is not writable. Check its permissions and free space on the server.',
    ),
]


def _png() -> bytes:
    stream = BytesIO()
    Image.new('RGB', (24, 16), '#227799').save(stream, format='PNG')
    return stream.getvalue()


def _upload_path(module) -> tuple[FastAPI, str]:
    app = FastAPI()
    app.include_router(module.router)
    path = ''
    for route in module.router.routes:
        if route.endpoint.__name__ in {'upload_banner', 'upload_media'}:
            path = route.path
        for dep in route.dependant.dependencies:
            if dep.name == 'admin':
                app.dependency_overrides[dep.call] = lambda: SimpleNamespace(id=1)
    assert path
    return app, path


async def _post(app: FastAPI, path: str, data: bytes) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://backend.example') as client:
        return await client.post(path, files={'file': ('image.png', data, 'image/png')})


@pytest.mark.parametrize(('module', 'detail'), CASES)
@pytest.mark.parametrize('locked', ['.', 'images'])
async def test_unwritable_folder_is_named(module, detail, locked, tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip('root ignores folder permissions')
    monkeypatch.setattr(type(module.settings), 'get_media_upload_path', lambda self: tmp_path)
    if locked == 'images':
        news_media_service.ensure_upload_dirs(tmp_path)
    folder = tmp_path / locked
    folder.chmod(0o500)
    app, path = _upload_path(module)
    try:
        with capture_logs() as logs:
            response = await _post(app, path, _png())
    finally:
        folder.chmod(0o700)
    assert response.status_code == 500
    assert response.json()['detail'] == detail
    assert [entry for entry in logs if entry.get('upload_path') == str(tmp_path)]


@pytest.mark.parametrize('module', [m for m, _d in CASES])
async def test_broken_image_is_still_a_bad_file(module, tmp_path, monkeypatch):
    monkeypatch.setattr(type(module.settings), 'get_media_upload_path', lambda self: tmp_path)
    app, path = _upload_path(module)
    response = await _post(app, path, _png()[:40])
    assert response.status_code == 422


@pytest.mark.parametrize(
    ('error', 'message'),
    [
        (PermissionError(errno.EACCES, 'Permission denied', 'uploads/images'), 'File system error'),
        (ConnectionRefusedError(errno.ECONNREFUSED, 'Connection refused'), 'Database connection error'),
        (TimeoutError(), 'Database connection error'),
    ],
)
async def test_request_log_names_the_failed_side(error, message):
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    @app.get('/boom')
    async def boom():
        raise error

    with capture_logs() as logs:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://backend.example') as c:
            response = await c.get('/boom')
    assert response.status_code == 503
    entry = next(item for item in logs if item['log_level'] == 'error')
    assert entry['event'].startswith(message)
    assert entry['error_type'] == type(error).__name__
