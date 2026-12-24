"""Promo code activation is limited per user and per IP, with a lockout after repeated misses.

The service's daily cap counts only successful activations, so guessing codes
was unlimited. Misses are counted in Redis; after a run of them the user (or
the address) is refused for a while, whatever code comes next.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.cabinet.routes import promocode as promocode_route
from app.database.models import User
from app.services import promocode_attempt_guard as guard
from tests.fixtures.memory_redis import memory_redis


def _http_request(ip: str = '93.184.216.34') -> Request:
    return Request({'type': 'http', 'method': 'POST', 'headers': [], 'client': (ip, 40000)})


def _service(monkeypatch, module, results: list[dict]) -> AsyncMock:
    activate = AsyncMock(side_effect=results)
    monkeypatch.setattr(module, 'PromoCodeService', lambda: SimpleNamespace(activate_promocode=activate))
    return activate


async def _cabinet_activate(code: str, user_id: int = 1, ip: str = '93.184.216.34'):
    return await promocode_route.activate_promocode(
        request=promocode_route.PromocodeActivateRequest(code=code),
        http_request=_http_request(ip),
        user=User(id=user_id, telegram_id=1000 + user_id),
        db=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_cabinet_locks_a_user_after_repeated_misses(monkeypatch):
    misses = guard.USER_LOCKOUT.max_failures
    activate = _service(monkeypatch, promocode_route, [{'success': False, 'error': 'not_found'}] * misses)

    with memory_redis(monkeypatch):
        for attempt in range(misses):
            with pytest.raises(HTTPException) as miss:
                await _cabinet_activate(f'GUESS{attempt}')
            assert miss.value.status_code == 400

        with pytest.raises(HTTPException) as locked:
            await _cabinet_activate('REALCODE')

    assert locked.value.status_code == 429
    assert locked.value.detail['code'] == 'too_many_attempts'
    assert int(locked.value.headers['Retry-After']) > 0
    assert activate.await_count == misses, 'a locked user does not reach the service'


@pytest.mark.asyncio
async def test_cabinet_locks_an_address_used_by_many_accounts(monkeypatch):
    misses = guard.IP_LOCKOUT.max_failures
    _service(monkeypatch, promocode_route, [{'success': False, 'error': 'expired'}] * misses)

    with memory_redis(monkeypatch):
        for attempt in range(misses):
            # A fresh account per guess keeps each user under its own limit.
            with pytest.raises(HTTPException):
                await _cabinet_activate(f'GUESS{attempt}', user_id=100 + attempt)

        with pytest.raises(HTTPException) as locked:
            await _cabinet_activate('REALCODE', user_id=999)

    assert locked.value.status_code == 429


@pytest.mark.asyncio
async def test_cabinet_request_rate_is_capped_per_user(monkeypatch):
    limit = guard.USER_REQUESTS_PER_MINUTE
    _service(monkeypatch, promocode_route, [{'success': False, 'error': 'already_used_by_user'}] * limit)

    with memory_redis(monkeypatch):
        for _ in range(limit):
            with pytest.raises(HTTPException) as reply:
                await _cabinet_activate('MINE')
            assert reply.value.status_code == 400

        with pytest.raises(HTTPException) as limited:
            await _cabinet_activate('MINE')

    assert limited.value.status_code == 429


@pytest.mark.asyncio
async def test_miniapp_locks_a_user_after_repeated_misses(monkeypatch):
    from app.webapi.routes import miniapp
    from app.webapi.schemas.miniapp import MiniAppPromoCodeActivationRequest

    misses = guard.USER_LOCKOUT.max_failures
    activate = AsyncMock(side_effect=[{'success': False, 'error': 'not_found'}] * misses)
    monkeypatch.setattr(miniapp.promo_code_service, 'activate_promocode', activate)
    monkeypatch.setattr(miniapp, 'parse_webapp_init_data', lambda *_a, **_k: {'user': {'id': 777}})
    monkeypatch.setattr(miniapp, 'get_user_by_telegram_id', AsyncMock(return_value=User(id=7, telegram_id=777)))

    async def call(code: str):
        payload = MiniAppPromoCodeActivationRequest(initData='signed', code=code)
        return await miniapp.activate_promo_code(payload=payload, http_request=_http_request(), db=AsyncMock())

    with memory_redis(monkeypatch):
        for attempt in range(misses):
            with pytest.raises(HTTPException) as miss:
                await call(f'GUESS{attempt}')
            assert miss.value.detail['code'] == 'not_found'

        with pytest.raises(HTTPException) as locked:
            await call('REALCODE')

    assert locked.value.status_code == 429
    assert activate.await_count == misses


@pytest.mark.asyncio
async def test_miniapp_lookup_errors_share_one_code(monkeypatch):
    from app.webapi.routes import miniapp
    from app.webapi.schemas.miniapp import MiniAppPromoCodeActivationRequest

    monkeypatch.setattr(
        miniapp.promo_code_service, 'activate_promocode', AsyncMock(return_value={'success': False, 'error': 'used'})
    )
    monkeypatch.setattr(miniapp, 'parse_webapp_init_data', lambda *_a, **_k: {'user': {'id': 777}})
    monkeypatch.setattr(miniapp, 'get_user_by_telegram_id', AsyncMock(return_value=User(id=7, telegram_id=777)))

    with memory_redis(monkeypatch):
        with pytest.raises(HTTPException) as reply:
            await miniapp.activate_promo_code(
                payload=MiniAppPromoCodeActivationRequest(initData='signed', code='USEDUP'),
                http_request=_http_request(),
                db=AsyncMock(),
            )

    assert reply.value.detail['code'] == 'not_found'


@pytest.mark.asyncio
async def test_bot_subscription_choice_respects_the_promo_limiter(monkeypatch):
    from app.handlers import promocode as promo_handler
    from app.utils import promo_rate_limiter

    limiter = promo_rate_limiter.PromoRateLimiter()
    monkeypatch.setattr(promo_rate_limiter, 'promo_limiter', limiter)
    for _ in range(promo_rate_limiter.MAX_FAILED_ATTEMPTS):
        limiter.record_failed_attempt(555)

    activate = AsyncMock(return_value={'success': True, 'description': 'ok'})
    monkeypatch.setattr(promo_handler, 'activate_promocode_for_registration', activate)
    callback = SimpleNamespace(
        data='promo_sub:12:SOMECODE',
        from_user=SimpleNamespace(id=555),
        answer=AsyncMock(),
        message=None,
        bot=None,
    )

    await promo_handler.handle_promo_subscription_select(
        callback, SimpleNamespace(id=1, language='ru'), AsyncMock(), AsyncMock()
    )

    activate.assert_not_awaited()
    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.kwargs.get('show_alert') is True


@pytest.mark.asyncio
async def test_bot_subscription_choice_counts_misses(monkeypatch):
    from app.handlers import promocode as promo_handler
    from app.utils import promo_rate_limiter

    limiter = promo_rate_limiter.PromoRateLimiter()
    monkeypatch.setattr(promo_rate_limiter, 'promo_limiter', limiter)
    monkeypatch.setattr(
        promo_handler,
        'activate_promocode_for_registration',
        AsyncMock(return_value={'success': False, 'error': 'not_found'}),
    )
    callback = SimpleNamespace(
        data='promo_sub:12:SOMECODE',
        from_user=SimpleNamespace(id=556),
        answer=AsyncMock(),
        message=None,
        bot=None,
    )

    for _ in range(promo_rate_limiter.MAX_FAILED_ATTEMPTS):
        await promo_handler.handle_promo_subscription_select(
            callback, SimpleNamespace(id=1, language='ru'), AsyncMock(), AsyncMock()
        )

    assert limiter.is_blocked(556)
