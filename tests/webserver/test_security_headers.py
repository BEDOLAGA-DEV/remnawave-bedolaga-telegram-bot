"""Ответы сервера несут базовые заголовки безопасности.

Без них любая HTML-страница бэкенда (отписка, документация API, мини-приложение)
встраивается во фрейм чужого сайта, а файлы из /uploads браузер может
«угадать» как HTML. Заголовки, выставленные самим маршрутом (строгий CSP медиа),
не перетираются.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Response
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.services.payment_service import PaymentService
from app.webserver.security_headers import SecurityHeadersMiddleware
from app.webserver.unified_app import create_unified_app


def _app() -> FastAPI:
    app = FastAPI()

    @app.get('/plain')
    async def plain() -> dict[str, str]:
        return {'ok': 'yes'}

    @app.get('/own-csp')
    async def own_csp() -> Response:
        return Response(
            'x',
            headers={'Content-Security-Policy': "default-src 'none'; sandbox", 'X-Frame-Options': 'SAMEORIGIN'},
        )

    @app.get('/miniapp/static/index.html')
    async def miniapp() -> Response:
        return Response('<html></html>', media_type='text/html')

    app.add_middleware(SecurityHeadersMiddleware)
    return app


async def _get(app: FastAPI, path: str):
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://bot.example') as client:
        return await client.get(path)


async def test_default_headers() -> None:
    response = await _get(_app(), '/plain')

    assert response.headers['x-content-type-options'] == 'nosniff'
    assert response.headers['x-frame-options'] == 'DENY'
    assert response.headers['content-security-policy'] == "frame-ancestors 'none'"
    assert response.headers['referrer-policy'] == 'no-referrer'
    assert response.headers['strict-transport-security'].startswith('max-age=')


async def test_route_headers_are_not_overridden() -> None:
    response = await _get(_app(), '/own-csp')

    assert response.headers['content-security-policy'] == "default-src 'none'; sandbox"
    assert response.headers['x-frame-options'] == 'SAMEORIGIN'
    assert response.headers['x-content-type-options'] == 'nosniff'


async def test_miniapp_can_be_framed_by_telegram_web() -> None:
    """Telegram Web открывает мини-приложение во фрейме web.telegram.org."""
    response = await _get(_app(), '/miniapp/static/index.html')

    assert 'x-frame-options' not in response.headers
    assert response.headers['content-security-policy'] == "frame-ancestors 'self' https://web.telegram.org"


async def test_unified_app_sends_security_headers(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(settings, 'WEB_API_ENABLED', False, raising=False)
    monkeypatch.setattr(settings, 'MINIAPP_STATIC_PATH', str(tmp_path / 'missing'), raising=False)
    monkeypatch.setattr(settings, 'MEDIA_UPLOAD_DIR', str(tmp_path / 'uploads'), raising=False)
    app = create_unified_app(
        AsyncMock(),
        SimpleNamespace(feed_update=AsyncMock()),  # type: ignore[arg-type]
        AsyncMock(spec=PaymentService),
        enable_telegram_webhook=False,
    )

    response = await _get(app, '/health')

    assert response.headers['x-content-type-options'] == 'nosniff'
    assert response.headers['content-security-policy'] == "frame-ancestors 'none'"
