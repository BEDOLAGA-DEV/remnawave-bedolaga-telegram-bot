"""Общая HTTP-сессия RemnaWaveAPI: переиспользование, жизненный цикл и смена event loop.

Сессия одна на конфигурацию панели и привязана к своему event loop: на другом loop
(тесты, ``asyncio.run`` в скриптах) она пересоздаётся, а не падает с
``Event loop is closed``. Таймауты берутся из настроек на каждый запрос, а
``close_shared_sessions()`` вызывается из завершения процесса в ``main.py``.
"""

from __future__ import annotations

import ast
import asyncio
import warnings
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from app.config import settings
from app.external.remnawave_api import RemnaWaveAPI
from tests.external.test_remnawave_3_0_0 import _api_with_session, _FakeResponse


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _api(base_url: str = 'http://panel.local', api_key: str = 'key') -> RemnaWaveAPI:
    return RemnaWaveAPI(base_url, api_key)


def _run_in_fresh_loop(coro_factory):
    """Как ``pytest_pyfunc_call`` в conftest: новый loop на каждый прогон, затем закрыть."""
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro_factory())
    finally:
        asyncio.set_event_loop(None)
        loop.close()


async def test_consecutive_contexts_share_one_open_session():
    async with _api() as first:
        session = first.session
    async with _api() as second:
        assert second.session is session

    assert session is not None and not session.closed
    await RemnaWaveAPI.close_shared_sessions()


async def test_closed_session_is_rebuilt_on_next_enter():
    async with _api() as first:
        session = first.session
    await session.close()

    async with _api() as second:
        assert second.session is not session
        assert not second.session.closed

    await RemnaWaveAPI.close_shared_sessions()


async def test_close_shared_sessions_closes_and_clears_everything():
    async with _api('http://panel-a.local') as a:
        session = a.session

    await RemnaWaveAPI.close_shared_sessions()

    assert session.closed
    assert RemnaWaveAPI._shared_sessions == {}


async def test_changed_credentials_get_their_own_session_and_keep_the_one_in_use():
    async with _api(api_key='old-key') as old:
        async with _api(api_key='new-key') as new:
            assert new.session is not old.session
        # Запрос со старым ключом ещё не закончен: закрывать его сессию нельзя.
        assert not old.session.closed
        old_session, new_session = old.session, new.session

    await RemnaWaveAPI.close_shared_sessions()
    assert old_session.closed
    assert new_session.closed


@pytest.mark.parametrize('blank', ['', '   '])
async def test_blank_and_missing_settings_are_the_same_connection(blank):
    """Пустая настройка читается как пустая строка, а часть сервисов передаёт None."""
    optional = ('secret_key', 'username', 'password', 'caddy_token')
    from_env = RemnaWaveAPI('http://panel.local', 'key', **dict.fromkeys(optional, blank))
    async with from_env, _api() as cleaned:
        assert cleaned.session is from_env.session

    await RemnaWaveAPI.close_shared_sessions()


async def test_services_share_one_session_when_env_values_are_blank(monkeypatch):
    from app.services.account_merge_service import _get_remnawave_api
    from app.services.remnawave_service import RemnaWaveService
    from app.services.subscription_service import SubscriptionService

    monkeypatch.setattr(settings, 'REMNAWAVE_API_URL', 'http://panel.local')
    monkeypatch.setattr(settings, 'REMNAWAVE_API_KEY', 'key')
    for name in ('SECRET_KEY', 'USERNAME', 'PASSWORD', 'CADDY_TOKEN'):
        monkeypatch.setattr(settings, f'REMNAWAVE_{name}', '')

    async with (
        RemnaWaveService().get_api_client() as panel,
        SubscriptionService().get_api_client() as subscriptions,
        _get_remnawave_api() as merge,
    ):
        assert panel.session is subscriptions.session is merge.session
        assert not panel.session.closed

    await RemnaWaveAPI.close_shared_sessions()


async def test_concurrent_enters_build_a_single_session():
    async def enter_and_grab() -> aiohttp.ClientSession:
        async with _api() as api:
            await asyncio.sleep(0)
            return api.session

    sessions = await asyncio.gather(*(enter_and_grab() for _ in range(25)))

    assert len({id(session) for session in sessions}) == 1
    await RemnaWaveAPI.close_shared_sessions()


async def test_exit_keeps_session_for_overlapping_use_of_one_instance():
    """SubscriptionService.get_api_client() входит в один и тот же self.api повторно."""
    api = _api()
    async with api:
        async with api:
            pass
        # Внутренний выход не должен отвязать сессию у ещё открытого внешнего блока.
        assert api.session is not None and not api.session.closed

    await RemnaWaveAPI.close_shared_sessions()


async def test_building_a_session_emits_no_deprecation_warning():
    with warnings.catch_warnings():
        warnings.simplefilter('error', DeprecationWarning)
        async with _api() as api:
            connector = api.session.connector
    # Пул не урезан относительно прежнего поведения (дефолт aiohttp на каждый вход).
    assert connector.limit == 100
    await RemnaWaveAPI.close_shared_sessions()


async def test_request_timeout_follows_runtime_settings(monkeypatch):
    monkeypatch.setattr(settings, 'REMNAWAVE_API_TOTAL_TIMEOUT', 5)
    monkeypatch.setattr(settings, 'REMNAWAVE_API_CONNECT_TIMEOUT', 2)
    api, session = _api_with_session(_FakeResponse(200, '{"response":{}}'))

    await api._make_request('GET', '/api/system/stats')
    first = session.last['timeout']
    monkeypatch.setattr(settings, 'REMNAWAVE_API_TOTAL_TIMEOUT', 9)
    await api._make_request('GET', '/api/system/stats')
    second = session.last['timeout']

    assert (first.total, first.connect) == (5, 2)
    assert second.total == 9


async def test_public_subscription_timeout_follows_runtime_settings(monkeypatch):
    monkeypatch.setattr(settings, 'REMNAWAVE_API_TOTAL_TIMEOUT', 7)
    captured: dict = {}

    class _Session:
        def get(self, url, **kwargs):
            captured.update(kwargs)
            return _FakeResponse(200, 'body')

    api = _api()
    api.session = _Session()

    await api.get_public_subscription('short')

    assert captured['timeout'].total == 7


# Сессия первого раунда остаётся открытой на закрытом loop — ровно сценарий теста. Её коннектор
# закрыть уже нельзя, и сборщик мусора предупреждает о нём; это ожидаемо.
@pytest.mark.filterwarnings('ignore:Unclosed connector:ResourceWarning')
def test_session_from_a_previous_event_loop_is_not_reused(monkeypatch):
    """Каждый async-тест получает свой loop; сессия прошлого loop'а должна пересоздаться."""

    async def handler(_request: web.Request) -> web.Response:
        return web.json_response({'response': {'ok': True}})

    async def one_round() -> tuple[int, dict]:
        app = web.Application()
        app.router.add_get('/api/system/stats', handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            api = RemnaWaveAPI(f'http://127.0.0.1:{port}', 'key')
            async with api:
                return id(api.session), await api._make_request('GET', '/api/system/stats')
        finally:
            await runner.cleanup()

    # Порт сервера в каждом раунде свой: фиксируем ключ, чтобы смена loop была единственной разницей.
    monkeypatch.setattr(RemnaWaveAPI, '_session_cache_key', lambda _self: ('fixed',))
    first_id, first = _run_in_fresh_loop(one_round)
    second_id, second = _run_in_fresh_loop(one_round)

    assert first == second == {'response': {'ok': True}}
    assert first_id != second_id


def _main_shutdown_calls() -> set[str]:
    tree = ast.parse((PROJECT_ROOT / 'main.py').read_text(encoding='utf-8'))
    main_fn = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'main')
    calls: set[str] = set()
    for node in ast.walk(main_fn):
        if isinstance(node, ast.Try):
            for stmt in node.finalbody:
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                        target = sub.func.value
                        if isinstance(target, ast.Name):
                            calls.add(f'{target.id}.{sub.func.attr}')
    return calls


def test_main_shutdown_closes_shared_sessions():
    """shutdown_bot() в app/bot.py никто не вызывает — закрытие должно жить в main()."""
    assert 'RemnaWaveAPI.close_shared_sessions' in _main_shutdown_calls()


@pytest.fixture(autouse=True)
def _restore_timeouts(monkeypatch):
    monkeypatch.setattr(settings, 'REMNAWAVE_API_TOTAL_TIMEOUT', settings.REMNAWAVE_API_TOTAL_TIMEOUT)
    monkeypatch.setattr(settings, 'REMNAWAVE_API_CONNECT_TIMEOUT', settings.REMNAWAVE_API_CONNECT_TIMEOUT)
