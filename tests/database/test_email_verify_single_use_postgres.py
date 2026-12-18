"""Ссылка подтверждения почты срабатывает один раз и при одновременных запросах.

Два запроса с одной ссылкой: первый снимает токен одним ``UPDATE``, второй ждёт
его блокировку строки, а когда первый фиксирует, условие ``WHERE token = ...``
у второго уже не выполняется — он отвечает «недействительная ссылка» и ничего
не выдаёт. Раньше оба читали пользователя без блокировки и оба шли дальше:
подписка из панели, бонус кампании и реферальная регистрация выдавались дважды.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

from app.cabinet.routes import auth as auth_routes
from app.cabinet.schemas.auth import EmailVerifyRequest
from app.database.models import ReferralEarning, User
from tests.fixtures.postgres_db import postgres_sessions, wait_for_lock_waiter


pytestmark = pytest.mark.postgres

TABLES = [User.__table__, ReferralEarning.__table__]


@asynccontextmanager
async def _no_bot():
    yield None


@pytest.mark.asyncio
async def test_second_request_with_the_same_link_waits_and_gets_nothing(postgres_database, monkeypatch) -> None:
    from app import bot_factory
    from app.services import referral_service
    from app.services.campaign_service import AdvertisingCampaignService

    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.31'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(
        auth_routes,
        '_create_auth_response',
        AsyncMock(side_effect=lambda *_a, **_k: SimpleNamespace(refresh_token='r', campaign_bonus=None, user=None)),
    )
    monkeypatch.setattr(auth_routes, '_store_refresh_token', AsyncMock())
    monkeypatch.setattr(auth_routes, '_user_to_response', MagicMock())
    panel_sync = AsyncMock()
    monkeypatch.setattr(auth_routes, '_sync_subscription_from_panel_by_email', panel_sync)
    campaign = AsyncMock(return_value=None)
    monkeypatch.setattr(AdvertisingCampaignService, 'attribute_campaign', campaign)
    monkeypatch.setattr(bot_factory, 'create_bot', lambda *a, **k: _no_bot())
    monkeypatch.setattr(referral_service, 'process_referral_registration', AsyncMock(return_value=True))

    async with postgres_sessions(postgres_database, TABLES, count=3) as (first, second, observer):
        first.add(
            User(
                id=501,
                auth_type='email',
                email='mailbox@example.com',
                email_verified=False,
                email_verification_token='link-1',
                email_verification_expires=datetime.now(UTC) + timedelta(hours=1),
                pending_campaign_slug='spring',
                language='ru',
                status='active',
            )
        )
        await first.commit()

        # Первый запрос снял токен и ещё не зафиксировал транзакцию.
        held = await first.execute(
            update(User)
            .where(User.email_verification_token == 'link-1')
            .values(email_verification_token=None)
            .returning(User.id)
        )
        assert held.scalar_one() == 501

        second_request = asyncio.create_task(
            auth_routes.verify_email(
                request=EmailVerifyRequest(token='link-1'),
                raw_request=SimpleNamespace(client=SimpleNamespace(host='203.0.113.31'), headers={}),  # type: ignore[arg-type]
                db=second,
            )
        )
        await wait_for_lock_waiter(observer)
        await first.commit()

        with pytest.raises(HTTPException) as refused:
            await second_request

        assert refused.value.status_code == 400
        assert refused.value.detail == 'Invalid verification token'
        panel_sync.assert_not_awaited()
        campaign.assert_not_awaited()
        user = (await observer.execute(select(User).where(User.id == 501))).scalar_one()
        assert user.email_verified is False, 'второй запрос ничего не подтвердил'
