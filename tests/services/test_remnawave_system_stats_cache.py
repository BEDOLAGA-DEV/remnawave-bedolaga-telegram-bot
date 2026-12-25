"""Кэш системной статистики RemnaWave (``system:stats``, TTL 60 с).

Попадание в кэш не должно ходить в панель, а в кэш попадают только реальные
данные панели: ни ответ с ``error``, ни нулевой снимок при недоступной панели
не кэшируются, иначе админ-экраны показывают нули ещё минуту после восстановления.
"""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.external.remnawave_errors import RemnaWaveAPIError
from app.services.remnawave_service import RemnaWaveService


class _FakeCache:
    """In-memory замена ``app.utils.cache.cache`` с той же сериализацией, что у Redis."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.set_calls: list[tuple[str, Any]] = []

    async def get(self, key: str) -> Any | None:
        value = self.store.get(key)
        return json.loads(value) if value is not None else None

    async def set(self, key: str, value: Any, expire: Any = None) -> bool:
        self.store[key] = json.dumps(value, default=str)
        self.set_calls.append((key, expire))
        return True


@pytest.fixture
def fake_cache(monkeypatch) -> _FakeCache:
    fake = _FakeCache()
    monkeypatch.setattr('app.utils.cache.cache', fake)
    return fake


def _patch_client(monkeypatch, api: Any = None, *, error: Exception | None = None) -> dict[str, int]:
    calls = {'opened': 0}

    @contextlib.asynccontextmanager
    async def _client(self):
        calls['opened'] += 1
        if error is not None:
            raise error
        yield api

    monkeypatch.setattr(RemnaWaveService, 'get_api_client', _client)
    return calls


def _healthy_api() -> SimpleNamespace:
    return SimpleNamespace(
        get_system_stats=AsyncMock(
            return_value={
                'onlineStats': {'onlineNow': 7, 'lastDay': 10, 'lastWeek': 20, 'neverOnline': 1},
                'users': {'totalUsers': 42, 'statusCounts': {'ACTIVE': 40}},
                'nodes': {'totalBytesLifetime': '1024'},
                'cpu': {'cores': 4},
                'memory': {'total': 100, 'used': 60, 'free': 40},
                'uptime': 3600,
            }
        ),
        get_bandwidth_stats=AsyncMock(return_value={}),
        get_nodes_realtime_usage=AsyncMock(return_value=[]),
        get_nodes_statistics=AsyncMock(return_value={}),
        get_all_nodes=AsyncMock(return_value=[SimpleNamespace(is_connected=True, is_disabled=False)]),
    )


def _panel_down_api() -> SimpleNamespace:
    down = AsyncMock(side_effect=RemnaWaveAPIError('panel unreachable'))
    return SimpleNamespace(
        get_system_stats=down,
        get_bandwidth_stats=down,
        get_nodes_realtime_usage=down,
        get_nodes_statistics=down,
        get_all_nodes=down,
    )


async def test_cache_hit_skips_the_api_client(monkeypatch, fake_cache):
    cached = {'system': {'users_online': 5}, 'last_updated': '2026-12-18 10:00:00+00:00'}
    fake_cache.store['system:stats'] = json.dumps(cached)
    calls = _patch_client(monkeypatch, _healthy_api())

    result = await RemnaWaveService().get_system_statistics()

    assert result == cached
    assert calls['opened'] == 0
    assert fake_cache.set_calls == []


async def test_successful_result_is_cached_for_60_seconds(monkeypatch, fake_cache):
    calls = _patch_client(monkeypatch, _healthy_api())

    result = await RemnaWaveService().get_system_statistics()

    assert calls['opened'] == 1
    assert result['system']['total_users'] == 42
    assert isinstance(result['last_updated'], datetime)
    assert fake_cache.set_calls == [('system:stats', 60)]

    again = await RemnaWaveService().get_system_statistics()

    assert calls['opened'] == 1
    assert again['system']['total_users'] == 42
    assert datetime.fromisoformat(again['last_updated']).tzinfo == UTC


async def test_error_result_is_not_cached(monkeypatch, fake_cache):
    _patch_client(monkeypatch, error=RemnaWaveAPIError('unauthorized', status_code=401))

    result = await RemnaWaveService().get_system_statistics()

    assert 'error' in result
    assert fake_cache.set_calls == []
    assert 'system:stats' not in fake_cache.store


async def test_panel_down_snapshot_is_not_cached(monkeypatch, fake_cache):
    calls = _patch_client(monkeypatch, _panel_down_api())

    result = await RemnaWaveService().get_system_statistics()

    # Каждый подзапрос глушит свою ошибку, поэтому снаружи это «нормальный» нулевой снимок.
    assert 'error' not in result
    assert result['system']['users_online'] == 0
    assert result['system']['total_users'] == 0
    assert fake_cache.set_calls == []

    await RemnaWaveService().get_system_statistics()

    assert calls['opened'] == 2
