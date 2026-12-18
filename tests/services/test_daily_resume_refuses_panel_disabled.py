"""Ручное возобновление не списывает деньги за подписку, отключённую из панели.

Пока стоит ``Subscription.panel_disabled_at``, модель держит статус DISABLED,
что бы бот ни присвоил. Кнопка «возобновить» в боте, кабинете и Mini App раньше
сначала списывала суточную цену и писала транзакцию, а потом ставила ACTIVE,
который модель возвращала в DISABLED: деньги ушли, доступа нет, и каждое
нажатие списывало снова. Теперь все три пути отказывают до списания.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.database.models import Base, Subscription, SubscriptionStatus, Tariff, Transaction, User
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)

PANEL_USER_ID = 9001
BALANCE_KOPEKS = 100_000


class _FakePanelSync:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def update_remnawave_user(self, db, subscription, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(id=PANEL_USER_ID, used_traffic_bytes=0)

    async def create_remnawave_user(self, db, subscription, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(id=PANEL_USER_ID, used_traffic_bytes=0)

    async def enable_remnawave_user(self, panel_user_id, db=None):
        return True


def _rows(*, paused: bool) -> list:
    now = datetime.now(UTC)
    return [
        User(
            id=1,
            telegram_id=1001,
            first_name='U',
            language='ru',
            status='active',
            balance_kopeks=BALANCE_KOPEKS,
            remnawave_id=PANEL_USER_ID,
        ),
        Tariff(
            id=1,
            name='Суточный',
            description='',
            is_active=True,
            is_daily=True,
            daily_price_kopeks=1000,
            traffic_limit_gb=100,
            device_limit=1,
            allowed_squads=['squad-1'],
            display_order=1,
        ),
        Subscription(
            id=10,
            remnawave_short_id='day1',
            remnawave_id=PANEL_USER_ID,
            user_id=1,
            status=SubscriptionStatus.DISABLED.value,
            panel_disabled_at=now - timedelta(hours=2),
            is_trial=False,
            is_daily_paused=paused,
            start_date=now - timedelta(days=5),
            end_date=now + timedelta(hours=10),
            last_daily_charge_at=now - timedelta(hours=14),
            traffic_limit_gb=100,
            traffic_used_gb=1.0,
            device_limit=1,
            tariff_id=1,
            connected_squads=['squad-1'],
        ),
    ]


async def _seed(db, *, paused: bool) -> datetime:
    db.add_all(_rows(paused=paused))
    await db.commit()
    return (await db.get(Subscription, 10)).end_date


async def _assert_untouched(db, end_date: datetime) -> None:
    db.expire_all()
    user = await db.get(User, 1)
    subscription = await db.get(Subscription, 10)
    assert user.balance_kopeks == BALANCE_KOPEKS
    assert await db.scalar(select(func.count()).select_from(Transaction)) == 0
    assert subscription.status == SubscriptionStatus.DISABLED.value
    assert subscription.panel_disabled_at is not None
    assert subscription.end_date == end_date


@pytest.mark.asyncio
@pytest.mark.parametrize('paused', [False, True])
async def test_bot_resume_refuses_panel_disabled(monkeypatch, paused):
    import app.handlers.subscription.purchase as purchase_module
    import app.services.subscription_service as subscription_service_module

    panel = _FakePanelSync()
    monkeypatch.setattr(subscription_service_module, 'SubscriptionService', lambda: panel)
    monkeypatch.setattr(purchase_module, 'show_subscription_info', AsyncMock(return_value=None))

    async with memory_session(monkeypatch, TABLES) as db:
        end_date = await _seed(db, paused=paused)
        loaded = await db.execute(
            select(User)
            .options(selectinload(User.subscriptions).selectinload(Subscription.tariff))
            .where(User.id == 1),
        )
        user = loaded.scalar_one()
        callback = SimpleNamespace(
            answer=AsyncMock(),
            bot=None,
            message=SimpleNamespace(edit_text=AsyncMock()),
            from_user=SimpleNamespace(id=1001),
        )

        await purchase_module.handle_toggle_daily_subscription_pause(callback, user, db)
        await db.commit()  # AuthMiddleware коммитит после хендлера

        callback.answer.assert_awaited_once()
        assert callback.answer.await_args.kwargs.get('show_alert') is True
        assert panel.calls == []
        await _assert_untouched(db, end_date)


@pytest.mark.asyncio
@pytest.mark.parametrize('paused', [False, True])
async def test_cabinet_resume_refuses_panel_disabled(monkeypatch, paused):
    import app.cabinet.routes.subscription_modules.daily as cabinet_daily

    panel = _FakePanelSync()
    monkeypatch.setattr(cabinet_daily, 'SubscriptionService', lambda: panel)

    async with memory_session(monkeypatch, TABLES) as db:
        end_date = await _seed(db, paused=paused)
        user = await db.get(User, 1)

        with pytest.raises(HTTPException) as caught:
            await cabinet_daily.toggle_subscription_pause(user=user, db=db, subscription_id=10, paused=False)
        await db.rollback()

        assert caught.value.status_code == 409
        assert panel.calls == []
        await _assert_untouched(db, end_date)


@pytest.mark.asyncio
@pytest.mark.parametrize('paused', [False, True])
async def test_miniapp_resume_refuses_panel_disabled(monkeypatch, paused):
    import app.services.subscription_service as subscription_service_module
    from app.webapi.routes import miniapp
    from app.webapi.schemas.miniapp import MiniAppDailySubscriptionToggleRequest

    panel = _FakePanelSync()
    monkeypatch.setattr(subscription_service_module, 'SubscriptionService', lambda: panel)

    async with memory_session(monkeypatch, TABLES) as db:
        end_date = await _seed(db, paused=paused)
        loaded = await db.execute(select(User).options(selectinload(User.subscriptions)).where(User.id == 1))
        user = loaded.scalar_one()

        async def _fake_authorize(init_data, session):
            return user

        monkeypatch.setattr(miniapp, '_authorize_miniapp_user', _fake_authorize)

        payload = MiniAppDailySubscriptionToggleRequest(init_data='stub', subscriptionId=10)
        with pytest.raises(HTTPException) as caught:
            await miniapp.toggle_daily_subscription_pause_endpoint(payload=payload, db=db)
        await db.rollback()

        assert caught.value.status_code == 409
        assert caught.value.detail['code'] == 'subscription_disabled_in_panel'
        assert panel.calls == []
        await _assert_untouched(db, end_date)
