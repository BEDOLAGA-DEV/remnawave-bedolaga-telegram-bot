"""Пустой WEB_API_ALLOWED_ORIGINS — «дополнительных доменов нет», а не «все».

Раньше пустое значение превращалось в ``*``, и вместе с доменами кабинета весь
сервер отвечал на CORS с любого сайта. Явная ``*`` по-прежнему означает «все».
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.webapi.app import create_web_api_app


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('', []),
        ('  ,  ', []),
        ('*', ['*']),
        ('https://a.example, https://b.example', ['https://a.example', 'https://b.example']),
    ],
)
def test_allowed_origins_parsing(monkeypatch: pytest.MonkeyPatch, raw: str, expected: list[str]) -> None:
    monkeypatch.setattr(settings, 'WEB_API_ALLOWED_ORIGINS', raw, raising=False)
    assert settings.get_web_api_allowed_origins() == expected


async def _preflight(origin: str) -> dict[str, str]:
    app = create_web_api_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://api') as client:
        response = await client.options(
            '/health',
            headers={'Origin': origin, 'Access-Control-Request-Method': 'GET'},
        )
    return dict(response.headers)


async def test_empty_setting_keeps_only_cabinet_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'WEB_API_ALLOWED_ORIGINS', '', raising=False)
    monkeypatch.setattr(settings, 'CABINET_ALLOWED_ORIGINS', 'https://cabinet.example', raising=False)

    foreign = await _preflight('https://evil.example')
    own = await _preflight('https://cabinet.example')

    assert 'access-control-allow-origin' not in foreign
    assert own.get('access-control-allow-origin') == 'https://cabinet.example'


async def test_explicit_wildcard_still_allows_any_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'WEB_API_ALLOWED_ORIGINS', '*', raising=False)
    monkeypatch.setattr(settings, 'CABINET_ALLOWED_ORIGINS', '', raising=False)

    headers = await _preflight('https://any.example')

    assert headers.get('access-control-allow-origin') == '*'
