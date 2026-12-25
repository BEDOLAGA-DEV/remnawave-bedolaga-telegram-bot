"""Документация API не тянет скрипты со сторонних CDN.

Документация живёт на том же домене, что и кабинет. Скрипт с jsDelivr, будь
CDN скомпрометирован, исполнялся бы в этом домене и читал токены кабинета из
localStorage. Поэтому Swagger UI и ReDoc отдаются из самого бота.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.services.payment_service import PaymentService
from app.webserver.unified_app import create_unified_app


EXTERNAL_HOSTS = ('cdn.jsdelivr.net', 'fastapi.tiangolo.com', 'fonts.googleapis.com', 'unpkg.com')


def _build(monkeypatch: pytest.MonkeyPatch, tmp_path, *, web_api: bool, docs: bool) -> FastAPI:
    monkeypatch.setattr(settings, 'WEB_API_ENABLED', web_api, raising=False)
    monkeypatch.setattr(settings, 'WEB_API_DOCS_ENABLED', docs, raising=False)
    monkeypatch.setattr(settings, 'MINIAPP_STATIC_PATH', str(tmp_path / 'missing'), raising=False)
    monkeypatch.setattr(settings, 'MEDIA_UPLOAD_DIR', str(tmp_path / 'uploads'), raising=False)
    return create_unified_app(
        AsyncMock(),
        SimpleNamespace(feed_update=AsyncMock()),  # type: ignore[arg-type]
        AsyncMock(spec=PaymentService),
        enable_telegram_webhook=False,
    )


async def _get(app: FastAPI, path: str):
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://bot') as client:
        return await client.get(path)


@pytest.mark.parametrize('web_api', [True, False])
async def test_docs_pages_use_local_assets(monkeypatch: pytest.MonkeyPatch, tmp_path, web_api: bool) -> None:
    app = _build(monkeypatch, tmp_path, web_api=web_api, docs=True)

    swagger = await _get(app, '/docs')
    redoc = await _get(app, '/redoc')

    assert swagger.status_code == 200
    assert redoc.status_code == 200
    assert '/docs-static/swagger-ui/swagger-ui-bundle.js' in swagger.text
    assert '/docs-static/swagger-ui/swagger-ui.css' in swagger.text
    assert '/docs-static/redoc/redoc.standalone.js' in redoc.text
    for page in (swagger.text, redoc.text):
        for host in EXTERNAL_HOSTS:
            assert host not in page


@pytest.mark.parametrize(
    'asset',
    [
        '/docs-static/swagger-ui/swagger-ui-bundle.js',
        '/docs-static/swagger-ui/swagger-ui.css',
        '/docs-static/redoc/redoc.standalone.js',
    ],
)
async def test_assets_are_served(monkeypatch: pytest.MonkeyPatch, tmp_path, asset: str) -> None:
    app = _build(monkeypatch, tmp_path, web_api=True, docs=True)

    response = await _get(app, asset)

    assert response.status_code == 200
    assert len(response.content) > 10_000


async def test_assets_are_not_served_when_docs_are_disabled(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    app = _build(monkeypatch, tmp_path, web_api=True, docs=False)

    assert (await _get(app, '/docs')).status_code == 404
    assert (await _get(app, '/docs-static/swagger-ui/swagger-ui-bundle.js')).status_code == 404
