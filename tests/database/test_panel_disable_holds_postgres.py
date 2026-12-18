"""Отключение в панели держится, пока его не снимут панель или админ.

Лимитер устройств (или админ в панели) отключает аккаунт, бот узнаёт об этом
webhook'ом ``user.disabled``. Раньше бот включал такую подписку обратно любым
своим действием — продлением (на бесплатном тарифе за 0 ₽), покупкой,
промокодом, докупкой, — а отключение, пришедшее в первую минуту после любого
события панели, и вовсе пропускал как эхо. Отличить отключение в панели от эха
собственного отключения бота можно только по тому, просил ли бот его сам и что
панель показывает сейчас.

Здесь настоящая цепочка на PostgreSQL; подменены только Telegram и чтение
текущего состояния панели.
"""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.config import settings
from app.database.crud.subscription import extend_subscription
from app.database.models import Base, Subscription, SubscriptionStatus, Tariff, User
from app.external import remnawave_status_requests
from app.services.remnawave_webhook_service import RemnaWaveWebhookService
from tests.fixtures.postgres_db import postgres_session


pytestmark = pytest.mark.postgres

TELEGRAM_ID = 1
PANEL_ID = 9001


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    remnawave_status_requests.clear()
    yield
    remnawave_status_requests.clear()


@asynccontextmanager
async def _database(postgres_database, *, end_date=None, daily=False):
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        user = User(telegram_id=TELEGRAM_ID, first_name='Клиент', language='ru', status='active')
        user.remnawave_id = PANEL_ID
        db.add(user)
        tariff = None
        if daily:
            tariff = Tariff(name='Сутки', is_daily=True, daily_price_kopeks=100, period_prices={})
            db.add(tariff)
        await db.flush()
        db.add(
            Subscription(
                user_id=user.id,
                status=SubscriptionStatus.ACTIVE.value,
                is_trial=False,
                end_date=end_date or datetime.now(UTC) + timedelta(days=30),
                remnawave_id=PANEL_ID,
                remnawave_short_id='abc',
                tariff_id=tariff.id if tariff else None,
            )
        )
        await db.commit()
        yield db


async def _subscription(db) -> Subscription:
    db.expire_all()
    return await db.scalar(select(Subscription))


async def _panel_event(db, monkeypatch, event: str, *, panel_now: str | None) -> AsyncMock:
    """Событие панели; ``panel_now`` — что панель показывает, когда бот её спрашивает."""
    service = RemnaWaveWebhookService(AsyncMock())
    monkeypatch.setattr(service, '_notify_user', AsyncMock())
    panel_status_now = AsyncMock(return_value=panel_now)
    monkeypatch.setattr(service, '_panel_status_now', panel_status_now)
    handler = {'user.disabled': service._handle_user_disabled, 'user.enabled': service._handle_user_enabled}[event]
    status = 'DISABLED' if event == 'user.disabled' else 'ACTIVE'
    handled = await service._process_user_event(
        db, event, {'id': PANEL_ID, 'telegramId': TELEGRAM_ID, 'status': status}, handler
    )
    assert handled
    return panel_status_now


async def _limiter_disables(db, monkeypatch) -> None:
    await _panel_event(db, monkeypatch, 'user.disabled', panel_now='DISABLED')
    subscription = await _subscription(db)
    assert subscription.status == SubscriptionStatus.DISABLED.value
    assert subscription.panel_disabled_at is not None


async def test_renewal_does_not_lift_a_limiter_disable(postgres_database, monkeypatch):
    """Случай с прода: бесплатный тариф продлевается за 0 ₽ и раньше тем самым включал подписку."""
    async with _database(postgres_database) as db:
        await _limiter_disables(db, monkeypatch)
        end_date = (await _subscription(db)).end_date

        await extend_subscription(db, await _subscription(db), 30)

        subscription = await _subscription(db)
        assert subscription.end_date == end_date + timedelta(days=30)
        assert subscription.status == SubscriptionStatus.DISABLED.value
        assert subscription.panel_disabled_at is not None


async def test_limiter_disable_right_after_an_event_is_not_taken_for_an_echo(postgres_database, monkeypatch):
    """Случай с прода: отключение через 3 с после продления бот пропускал как эхо."""
    async with _database(postgres_database) as db:
        subscription = await _subscription(db)
        subscription.last_webhook_update_at = datetime.now(UTC)  # эхо продления только что пришло
        await db.commit()

        await _limiter_disables(db, monkeypatch)


async def test_echo_of_the_bots_own_disable_is_not_marked(postgres_database, monkeypatch):
    """Бот отправил отключение в панель раньше, чем записал его у себя: эхо застаёт живую подписку."""
    async with _database(postgres_database) as db:
        remnawave_status_requests.note_disable_requested(PANEL_ID)

        panel_status_now = await _panel_event(db, monkeypatch, 'user.disabled', panel_now='DISABLED')

        subscription = await _subscription(db)
        assert subscription.status == SubscriptionStatus.DISABLED.value
        assert subscription.panel_disabled_at is None
        panel_status_now.assert_not_awaited()


async def test_stale_echo_after_the_bot_enabled_again_is_skipped(postgres_database, monkeypatch):
    """Пауза за канал и сразу возвращение: запоздавшее эхо отключения подписку не выключает."""
    async with _database(postgres_database) as db:
        subscription = await _subscription(db)
        subscription.last_webhook_update_at = datetime.now(UTC)
        await db.commit()

        await _panel_event(db, monkeypatch, 'user.disabled', panel_now='ACTIVE')

        subscription = await _subscription(db)
        assert subscription.status == SubscriptionStatus.ACTIVE.value
        assert subscription.panel_disabled_at is None


async def test_disable_of_a_subscription_the_bot_considers_over_is_not_marked(postgres_database, monkeypatch):
    """Срок вышел: бот сам отправляет в панель отключение, даже если его просьба забыта."""
    async with _database(postgres_database, end_date=datetime.now(UTC) - timedelta(hours=1)) as db:
        panel_status_now = await _panel_event(db, monkeypatch, 'user.disabled', panel_now='DISABLED')

        subscription = await _subscription(db)
        assert subscription.panel_disabled_at is None
        panel_status_now.assert_not_awaited()


async def test_enable_in_the_panel_lifts_the_disable(postgres_database, monkeypatch):
    """Кнопка «Включить подписку» лимитера включает аккаунт в панели — так отключение и снимается."""
    async with _database(postgres_database) as db:
        await _limiter_disables(db, monkeypatch)

        await _panel_event(db, monkeypatch, 'user.enabled', panel_now='ACTIVE')

        subscription = await _subscription(db)
        assert subscription.status == SubscriptionStatus.ACTIVE.value
        assert subscription.panel_disabled_at is None


async def test_late_enable_event_does_not_lift_a_newer_disable(postgres_database, monkeypatch):
    async with _database(postgres_database) as db:
        await _limiter_disables(db, monkeypatch)

        await _panel_event(db, monkeypatch, 'user.enabled', panel_now='DISABLED')

        subscription = await _subscription(db)
        assert subscription.status == SubscriptionStatus.DISABLED.value
        assert subscription.panel_disabled_at is not None


async def test_enable_in_the_panel_forgets_the_bots_old_request(postgres_database, monkeypatch):
    """Бот отключал, панель потом включила — следующее отключение уже не эхо бота."""
    async with _database(postgres_database) as db:
        remnawave_status_requests.note_disable_requested(PANEL_ID)

        await _panel_event(db, monkeypatch, 'user.enabled', panel_now='ACTIVE')

        assert not remnawave_status_requests.disable_was_requested(PANEL_ID)


@pytest.mark.parametrize('bot_requested', [False, True], ids=['limiter', 'own-echo'])
async def test_daily_subscription(postgres_database, monkeypatch, bot_requested):
    """Суточную подписку событие отключения не трогает — кроме отключения в самой панели."""
    async with _database(postgres_database, daily=True) as db:
        subscription = await _subscription(db)
        await db.refresh(subscription, ['tariff'])
        if bot_requested:
            remnawave_status_requests.note_disable_requested(PANEL_ID)

        await _panel_event(db, monkeypatch, 'user.disabled', panel_now='DISABLED')

        subscription = await _subscription(db)
        if bot_requested:
            assert subscription.status == SubscriptionStatus.ACTIVE.value
            assert subscription.panel_disabled_at is None
        else:
            assert subscription.status == SubscriptionStatus.DISABLED.value
            assert subscription.panel_disabled_at is not None
