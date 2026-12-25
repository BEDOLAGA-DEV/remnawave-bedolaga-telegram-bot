"""Фикстуры, общие для тестов с базой."""

import os
from unittest.mock import AsyncMock

import pytest_asyncio

from app.services.user_cart_service import UserCartService
from tests.fixtures.real_redis import ensure_real_redis


@pytest_asyncio.fixture
async def cart_service(monkeypatch):
    from tests.database.test_topup_classic_cart_postgres import CartStorage

    service = UserCartService()
    url = os.environ.get('TEST_CART_REDIS_URL')
    service._redis_client = ensure_real_redis(monkeypatch).create_redis(url) if url else CartStorage()
    service._initialized = True
    if not url:
        # Sequential storage boundary for the standalone PostgreSQL profile;
        # the combined Redis/PostgreSQL profile executes the real Lua script.
        async def cleanup(user_id, processed):
            await service.delete_subscription_cart(user_id, processed['subscription_id'])
            return await service.delete_user_cart(user_id)

        service.delete_processed_cart = AsyncMock(side_effect=cleanup)
    try:
        yield service
    finally:
        if url:
            await service._redis_client.delete(
                'user_cart:1',
                'user_cart:1:sub:10',
                'user_cart:1:sub:20',
                'cart_topup_intent:1',
                'cart_topup_intent:1:sub:10',
                'cart_topup_intent:1:sub:20',
            )
            await service._redis_client.aclose()
