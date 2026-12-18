"""Проверка повтора одноразовых токенов входа не пропускает при сбое Redis.

Login Widget и OIDC id_token гасятся в Redis. Раньше при недоступном Redis или
ошибке команды токен считался новым — перехваченный payload можно было
предъявлять снова, пока Redis лежит или вытесняет ключи под нагрузкой.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.utils import cache as cache_module
from app.utils.cache import TokenReplayCache


async def test_unavailable_redis_counts_as_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache_module.cache, '_connected', False)

    assert await TokenReplayCache.is_token_replayed('hash') is True


async def test_redis_error_counts_as_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    client = AsyncMock()
    client.set.side_effect = ConnectionError('boom')
    monkeypatch.setattr(cache_module.cache, '_connected', True)
    monkeypatch.setattr(cache_module.cache, 'redis_client', client)

    assert await TokenReplayCache.is_token_replayed('hash') is True


async def test_first_use_passes_and_second_is_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    client = AsyncMock()
    client.set.side_effect = [True, None]
    monkeypatch.setattr(cache_module.cache, '_connected', True)
    monkeypatch.setattr(cache_module.cache, 'redis_client', client)

    assert await TokenReplayCache.is_token_replayed('hash', ttl=60) is False
    assert await TokenReplayCache.is_token_replayed('hash', ttl=60) is True
    assert client.set.await_args.kwargs == {'ex': 60, 'nx': True}
