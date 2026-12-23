"""Пауза и возобновление суточной подписки у пользователя с промогруппой (#3400).

Блокировка подписки перечитывает и пользователя (``populate_existing``), после
чего его промогруппы оказывались не загружены: расчёт суточной цены уходил в
ленивую загрузку и падал с ``MissingGreenlet``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.database.models import PromoGroup, Subscription, User, UserPromoGroup
from tests.fixtures.sqlite_memory import memory_session
from tests.services.test_daily_resume_traffic_reset import TABLES, _FakePanelSync, _rows


async def _seed(db, *, membership: str, status: str) -> None:
    rows = _rows('NO_RESET', status=status)
    db.add(PromoGroup(id=1, name='VIP', period_discounts={'1': 10}))
    if membership == 'legacy':
        rows[0].promo_group_id = 1
    else:
        db.add(UserPromoGroup(user_id=1, promo_group_id=1))
    if status == 'active':
        rows[2].end_date = datetime.now(UTC) + timedelta(hours=12)
    db.add_all(rows)
    await db.commit()
    # Как в проде: запрос начинается с чистой сессии.
    db.expunge_all()


@pytest.mark.asyncio
@pytest.mark.parametrize('membership', ['legacy', 'm2m'])
@pytest.mark.parametrize(('status', 'paused', 'balance'), [('active', True, 100_000), ('disabled', False, 99_100)])
async def test_cabinet_toggle_with_promo_group(monkeypatch, membership, status, paused, balance):
    from app.cabinet.routes.subscription_modules import daily

    monkeypatch.setattr(daily, 'SubscriptionService', lambda: _FakePanelSync())

    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, membership=membership, status=status)
        user = await db.get(User, 1)

        result = await daily.toggle_subscription_pause(user=user, db=db, subscription_id=10)

        assert result['is_paused'] is paused
        assert (await db.get(User, 1)).balance_kopeks == balance


@pytest.mark.asyncio
@pytest.mark.parametrize('membership', ['legacy', 'm2m'])
async def test_miniapp_resume_with_promo_group(monkeypatch, membership):
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    import app.services.subscription_service as subscription_service_module
    from app.webapi.routes import miniapp
    from app.webapi.schemas.miniapp import MiniAppDailySubscriptionToggleRequest

    monkeypatch.setattr(subscription_service_module, 'SubscriptionService', lambda: _FakePanelSync())

    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, membership=membership, status='disabled')
        user = await db.scalar(select(User).options(selectinload(User.subscriptions)).where(User.id == 1))

        async def _fake_authorize(init_data, session):
            return user

        monkeypatch.setattr(miniapp, '_authorize_miniapp_user', _fake_authorize)

        payload = MiniAppDailySubscriptionToggleRequest(init_data='stub', subscriptionId=10)
        await miniapp.toggle_daily_subscription_pause_endpoint(payload=payload, db=db)

        assert (await db.get(User, 1)).balance_kopeks == 99_100
        assert (await db.get(Subscription, 10)).status == 'active'
