"""Wrong Web API keys from one address are throttled and logged."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.webapi import dependencies
from tests.fixtures.memory_redis import memory_redis


def _request(ip: str) -> Request:
    return Request({'type': 'http', 'method': 'GET', 'path': '/users', 'headers': [], 'client': (ip, 40000)})


@pytest.mark.asyncio
async def test_repeated_wrong_keys_lock_the_address(monkeypatch):
    authenticate = AsyncMock(return_value=None)
    monkeypatch.setattr(dependencies.web_api_token_service, 'authenticate', authenticate)
    warnings: list[dict] = []
    monkeypatch.setattr(dependencies.logger, 'warning', lambda event, **kw: warnings.append({'event': event, **kw}))
    misses = dependencies.API_KEY_FAILURE_LOCKOUT.max_failures

    with memory_redis(monkeypatch):
        for _ in range(misses):
            with pytest.raises(HTTPException) as rejected:
                await dependencies.require_api_token(_request('93.184.216.34'), 'wrong-key', AsyncMock())
            assert rejected.value.status_code == 401

        with pytest.raises(HTTPException) as locked:
            await dependencies.require_api_token(_request('93.184.216.34'), 'maybe-right', AsyncMock())

        other = AsyncMock()
        authenticate.return_value = object()
        assert await dependencies.require_api_token(_request('93.184.216.35'), 'right-key', other) is not None

    assert locked.value.status_code == 429
    assert int(locked.value.headers['Retry-After']) > 0
    assert authenticate.await_count == misses + 1, 'a locked address is refused before the key lookup'
    assert len(warnings) == misses
    assert warnings[-1]['remote_ip'] == '93.184.216.34'
    assert warnings[-1]['lock_seconds'] > 0
    assert 'wrong-key' not in str(warnings), 'the presented key is never logged'


@pytest.mark.asyncio
async def test_oauth_authorize_is_rate_limited_per_ip(monkeypatch):
    from app.cabinet.routes import oauth

    monkeypatch.setattr(oauth.settings, 'CABINET_TRUSTED_PROXIES', '')
    monkeypatch.setattr(oauth, 'get_provider', lambda *_a, **_k: None)

    with memory_redis(monkeypatch):
        for _ in range(oauth.OAUTH_AUTHORIZE_LIMIT_PER_MINUTE):
            with pytest.raises(HTTPException) as unavailable:
                await oauth.get_oauth_authorize_url('google', _request('93.184.216.34'))
            assert unavailable.value.status_code == 400

        with pytest.raises(HTTPException) as limited:
            await oauth.get_oauth_authorize_url('google', _request('93.184.216.34'))

    assert limited.value.status_code == 429
