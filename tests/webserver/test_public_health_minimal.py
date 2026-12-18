"""Public health endpoints answer anonymous callers with the status only.

Bot version, run mode, webhook paths, secret state and the list of payment
providers stay reachable with a valid Web API key; without one every health
route returns exactly ``{"status": "ok"}`` with HTTP 200, so Docker and load
balancer liveness probes keep working.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.config import settings
from app.services.payment_service import PaymentService
from app.webapi import dependencies
from app.webapi.routes import health as webapi_health
from app.webserver import apple_iap as apple_iap_module, payments as payments_module, telegram as telegram_module


# ensure backup directory exists before importing the unified app to avoid side effects during module import
Path('data/backups').mkdir(parents=True, exist_ok=True)

from app.webserver import unified_app as unified_app_module


def _request(headers: dict[str, str] | None = None) -> Request:
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'method': 'GET',
        'path': '/health',
        'query_string': b'',
        'headers': [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in (headers or {}).items()],
        'client': ('203.0.113.10', 40000),
    }
    return Request(scope)


def _allow_api_key(monkeypatch: pytest.MonkeyPatch, allowed: bool) -> None:
    check = AsyncMock(return_value=allowed)
    for module in (webapi_health, unified_app_module, telegram_module, payments_module, apple_iap_module):
        monkeypatch.setattr(module, 'has_valid_api_token', check)


def _payload(response) -> dict:
    return json.loads(response.body.decode('utf-8'))


@pytest.fixture
def unified_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(settings, 'WEB_API_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'TRIBUTE_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'TRIBUTE_API_KEY', 'k', raising=False)
    monkeypatch.setattr(settings, 'WEBHOOK_URL', 'https://hooks.example.com', raising=False)
    monkeypatch.setattr(settings, 'WEBHOOK_PATH', '/telegram-webhook', raising=False)
    monkeypatch.setattr(settings, 'WEBHOOK_SECRET_TOKEN', None, raising=False)
    monkeypatch.setattr(settings, 'BOT_RUN_MODE', 'webhook', raising=False)
    monkeypatch.setattr(settings, 'MINIAPP_STATIC_PATH', str(tmp_path / 'miniapp'), raising=False)
    monkeypatch.setattr(settings, 'MEDIA_UPLOAD_DIR', str(tmp_path / 'uploads'), raising=False)
    return unified_app_module.create_unified_app(
        AsyncMock(),
        SimpleNamespace(feed_update=AsyncMock()),  # type: ignore[arg-type]
        AsyncMock(spec=PaymentService),
        enable_telegram_webhook=True,
    )


def _route_endpoint(routes, path: str, name: str | None = None):
    for route in routes:
        if getattr(route, 'path', None) != path or 'GET' not in getattr(route, 'methods', set()):
            continue
        if name is None or getattr(route.endpoint, '__name__', '') == name:
            return route.endpoint
    raise AssertionError(f'GET {path} not mounted')


@pytest.mark.anyio
async def test_webapi_health_without_key_returns_status_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_api_key(monkeypatch, False)

    response = await webapi_health.health_check(_request())

    assert response.model_dump() == {'status': 'ok'}


@pytest.mark.anyio
async def test_webapi_health_with_key_returns_details(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_api_key(monkeypatch, True)

    response = await webapi_health.health_check(_request({'X-API-Key': 'k'}))

    assert response.status == 'ok'
    assert response.api_version == settings.WEB_API_VERSION
    assert 'bot_version' in response.model_dump()


@pytest.mark.anyio
async def test_unified_health_without_key_returns_status_only(monkeypatch: pytest.MonkeyPatch, unified_app) -> None:
    _allow_api_key(monkeypatch, False)
    endpoint = _route_endpoint(unified_app.routes, '/health/unified', 'unified_health')

    response = await endpoint(_request())

    assert response.status_code == 200
    assert _payload(response) == {'status': 'ok'}


@pytest.mark.anyio
async def test_unified_health_with_key_reports_derived_webhook_secret(
    monkeypatch: pytest.MonkeyPatch, unified_app
) -> None:
    _allow_api_key(monkeypatch, True)
    endpoint = _route_endpoint(unified_app.routes, '/health/unified', 'unified_health')

    payload = _payload(await endpoint(_request({'X-API-Key': 'k'})))

    # WEBHOOK_SECRET_TOKEN is unset, but a secret derived from BOT_TOKEN is enforced.
    assert payload['telegram_webhook']['secret_configured'] is True
    assert payload['telegram_webhook']['path'] == '/telegram-webhook'
    assert settings.TRIBUTE_WEBHOOK_PATH in payload['payment_webhooks']['mounted_paths']


@pytest.mark.anyio
async def test_telegram_webhook_health_without_key_returns_status_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_api_key(monkeypatch, False)
    router = telegram_module.create_telegram_router(AsyncMock(), AsyncMock())
    endpoint = _route_endpoint(router.routes, '/health/telegram-webhook')

    response = await endpoint(_request())

    assert response.status_code == 200
    assert _payload(response) == {'status': 'ok'}


@pytest.mark.anyio
async def test_payment_webhooks_health_without_key_returns_status_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_api_key(monkeypatch, False)
    monkeypatch.setattr(settings, 'TRIBUTE_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'TRIBUTE_API_KEY', 'k', raising=False)
    router = payments_module.create_payment_router(AsyncMock(), AsyncMock(spec=PaymentService))
    endpoint = _route_endpoint(router.routes, '/health/payment-webhooks')

    response = await endpoint(_request())

    assert response.status_code == 200
    assert _payload(response) == {'status': 'ok'}

    _allow_api_key(monkeypatch, True)
    assert _payload(await endpoint(_request({'X-API-Key': 'k'})))['tribute_enabled'] is True


@pytest.mark.anyio
async def test_api_key_check_without_key_skips_database(monkeypatch: pytest.MonkeyPatch) -> None:
    session_factory = AsyncMock(side_effect=AssertionError('database touched'))
    monkeypatch.setattr(dependencies, 'AsyncSessionLocal', session_factory)

    assert await dependencies.has_valid_api_token(_request()) is False
    session_factory.assert_not_called()


@pytest.mark.anyio
async def test_api_key_check_treats_database_error_as_anonymous(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_session():
        raise OSError('database down')

    monkeypatch.setattr(dependencies, 'AsyncSessionLocal', broken_session)

    assert await dependencies.has_valid_api_token(_request({'X-API-Key': 'k'})) is False


@pytest.mark.anyio
async def test_api_key_check_accepts_bearer_token(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        commit = AsyncMock()
        rollback = AsyncMock()

    authenticate = AsyncMock(return_value=SimpleNamespace(id=1))
    monkeypatch.setattr(dependencies, 'AsyncSessionLocal', _Session)
    monkeypatch.setattr(dependencies.web_api_token_service, 'authenticate', authenticate)

    assert await dependencies.has_valid_api_token(_request({'Authorization': 'Bearer tok'})) is True
    assert authenticate.await_args.args[1] == 'tok'


@pytest.mark.parametrize('allowed', [False, True], ids=['anonymous', 'api-key'])
def test_webapi_health_serializes_through_route(monkeypatch: pytest.MonkeyPatch, allowed: bool) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    _allow_api_key(monkeypatch, allowed)
    app = FastAPI()
    app.include_router(webapi_health.router)

    response = TestClient(app).get('/health')

    assert response.status_code == 200
    if allowed:
        assert set(response.json()) == {'status', 'api_version', 'bot_version', 'features'}
    else:
        assert response.json() == {'status': 'ok'}


@pytest.mark.anyio
async def test_apple_iap_health_without_key_returns_status_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_api_key(monkeypatch, False)
    endpoint = _route_endpoint(apple_iap_module.create_apple_iap_router().routes, '/health/apple-iap')

    response = await endpoint(_request())

    assert response.status_code == 200
    assert _payload(response) == {'status': 'ok'}
