"""Возвращение в канал снимает только паузу за выход из канала.

Отключение из панели (лимитер устройств, админ в панели) приходит в бот
webhook'ом ``user.disabled`` и даёт подписке тот же DISABLED, что и пауза за
выход из обязательного канала. Раньше пути реподписки — проверка при нажатии
в боте, событие вступления в канал, фоновая сверка мониторинга и кнопка «Я
подписался» (её проверяет ``test_subscription_panel_disable.py``) — считали
своей паузой любой DISABLED и включали подписку обратно, в том числе в панели:
отключённую лимитером подписку бот включал при первом же нажатии пользователя,
пока тот состоит в канале.

Здесь настоящая цепочка на PostgreSQL: webhook, middleware, обработчик
вступления в канал и мониторинг работают с живыми строками; подменены только
Telegram и панель.
"""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.middlewares.channel_checker as mw
import app.services.monitoring_service as monitoring
from app.config import settings
from app.database.models import Base, Subscription, SubscriptionStatus, User
from app.handlers import channel_member
from app.services.channel_subscription_service import channel_subscription_service
from app.services.notification_settings_service import NotificationSettingsService
from app.services.remnawave_webhook_service import RemnaWaveWebhookService
from tests.fixtures.postgres_db import postgres_session


pytestmark = pytest.mark.postgres

TELEGRAM_ID = 1
PANEL_ID = 9001
CHANNEL = {
    'channel_id': '-100123',
    'channel_link': '@vpn_news',
    'title': 'VPN News',
    'disable_trial_on_leave': True,
    'disable_paid_on_leave': True,
}
RETURN_PATHS = ['middleware', 'channel-join', 'monitoring']


class Panel:
    """Панель глазами бота: журнал включений и отключений."""

    def __init__(self) -> None:
        self.enabled: list[int] = []
        self.disabled: list[int] = []

    async def enable_remnawave_user(self, panel_user_id):
        self.enabled.append(panel_user_id)

    async def disable_remnawave_user(self, panel_user_id):
        self.disabled.append(panel_user_id)

    async def create_remnawave_user(self, *_args, **_kwargs):
        raise AssertionError('аккаунт в панели уже есть — создавать нечего')


@pytest.fixture
def panel(monkeypatch):
    panel = Panel()
    monkeypatch.setattr(settings, 'CHANNEL_IS_REQUIRED_SUB', True)
    monkeypatch.setattr(settings, 'CHANNEL_REQUIRED_FOR_ALL', True)
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(type(settings), 'is_admin', lambda self, uid: False)
    monkeypatch.setattr(type(settings), 'is_notifications_enabled', lambda self: False)
    monkeypatch.setattr(
        NotificationSettingsService, 'are_notifications_globally_enabled', classmethod(lambda cls: False)
    )
    monkeypatch.setattr(mw, 'SubscriptionService', lambda: panel)
    monkeypatch.setattr(channel_member, 'SubscriptionService', lambda: panel)
    monkeypatch.setattr(channel_subscription_service, 'get_required_channels', AsyncMock(return_value=[CHANNEL]))
    monkeypatch.setattr(channel_subscription_service, 'get_required_channel_ids', AsyncMock(return_value=['-100123']))
    monkeypatch.setattr(channel_subscription_service, 'on_user_joined', AsyncMock())
    monkeypatch.setattr(channel_subscription_service, 'is_user_subscribed_to_all', AsyncMock(return_value=True))
    monkeypatch.setattr(channel_subscription_service, '_rate_limited_check', AsyncMock(return_value=True))
    monkeypatch.setattr('app.database.crud.required_channel.upsert_user_channel_sub', AsyncMock())
    monkeypatch.setattr('app.utils.cache.ChannelSubCache.set_sub_status', AsyncMock())
    return panel


@asynccontextmanager
async def _database(postgres_database, monkeypatch):
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        sessions = async_sessionmaker(db.bind, expire_on_commit=False)
        for module in (mw, channel_member, monitoring):
            monkeypatch.setattr(module, 'AsyncSessionLocal', sessions)
        user = User(telegram_id=TELEGRAM_ID, first_name='Клиент', language='ru', status='active')
        user.remnawave_id = PANEL_ID
        db.add(user)
        await db.flush()
        db.add(
            Subscription(
                user_id=user.id,
                status=SubscriptionStatus.ACTIVE.value,
                is_trial=False,
                end_date=datetime.now(UTC) + timedelta(days=30),
                remnawave_id=PANEL_ID,
                remnawave_short_id='abc',
            )
        )
        await db.commit()
        yield db


async def _subscription(db) -> Subscription:
    db.expire_all()
    return await db.scalar(select(Subscription))


async def _panel_disables(db, monkeypatch) -> None:
    """Webhook user.disabled — так в бот приходит отключение лимитером или админом в панели."""
    service = RemnaWaveWebhookService(AsyncMock())
    monkeypatch.setattr(service, '_notify_user', AsyncMock())
    # Панель подтверждает отключение (эхо собственной паузы бота до неё не доходит).
    monkeypatch.setattr(service, '_panel_status_now', AsyncMock(return_value='DISABLED'))
    handled = await service._process_user_event(
        db,
        'user.disabled',
        {'id': PANEL_ID, 'telegramId': TELEGRAM_ID, 'status': 'DISABLED'},
        service._handle_user_disabled,
    )
    assert handled


async def _user_leaves_channel() -> None:
    await mw.ChannelCheckerMiddleware()._deactivate_subscription_on_unsubscribe(
        TELEGRAM_ID, MagicMock(), [dict(CHANNEL, is_subscribed=False)]
    )


async def _user_is_back_in_channel(db, panel: Panel, path: str, *, row_touched_later: bool = False) -> None:
    if path == 'middleware':
        # Любое нажатие в боте: пользователь в канале, флаг отключения у канала есть.
        await mw.ChannelCheckerMiddleware()._reactivate_subscription_on_subscribe(TELEGRAM_ID, MagicMock())
    elif path == 'channel-join':
        event = SimpleNamespace(
            new_chat_member=SimpleNamespace(user=SimpleNamespace(id=TELEGRAM_ID)),
            chat=SimpleNamespace(id=-100123),
        )
        await channel_member.on_user_joined_channel(event, MagicMock())
    else:
        # Мониторинг не трогает подписки, которых webhook касался меньше минуты
        # назад, — сверка идёт позже. Последний webhook был час назад; строку с
        # тех пор либо не трогали, либо обновили по другому поводу.
        webhook_at = datetime.now(UTC) - timedelta(hours=1)
        touched_at = webhook_at + timedelta(minutes=30) if row_touched_later else webhook_at
        await db.execute(update(Subscription).values(last_webhook_update_at=webhook_at, updated_at=touched_at))
        await db.commit()
        service = monitoring.MonitoringService(bot=MagicMock())
        service.subscription_service = panel
        await service._check_trial_channel_subscriptions(db)


@pytest.mark.parametrize('row_touched_later', [False, True], ids=['row-untouched', 'row-touched-later'])
@pytest.mark.parametrize('path', RETURN_PATHS)
async def test_panel_disable_survives_channel_return(postgres_database, monkeypatch, panel, path, row_touched_later):
    """Отключение лимитером или админом в панели не снимается тем, что пользователь в канале."""
    async with _database(postgres_database, monkeypatch) as db:
        await _panel_disables(db, monkeypatch)
        assert (await _subscription(db)).status == SubscriptionStatus.DISABLED.value

        await _user_is_back_in_channel(db, panel, path, row_touched_later=row_touched_later)

        assert (await _subscription(db)).status == SubscriptionStatus.DISABLED.value
        assert panel.enabled == []


@pytest.mark.parametrize('row_touched_later', [False, True], ids=['row-untouched', 'row-touched-later'])
@pytest.mark.parametrize('path', RETURN_PATHS)
async def test_channel_pause_ends_when_user_returns(postgres_database, monkeypatch, panel, path, row_touched_later):
    """Своя пауза снимается по-прежнему — и после эха user.disabled от панели."""
    async with _database(postgres_database, monkeypatch) as db:
        await _user_leaves_channel()
        assert panel.disabled == [PANEL_ID]
        await _panel_disables(db, monkeypatch)  # эхо нашего же отключения
        paused = await _subscription(db)
        assert paused.status == SubscriptionStatus.DISABLED.value
        assert paused.channel_paused_at is not None

        await _user_is_back_in_channel(db, panel, path, row_touched_later=row_touched_later)

        subscription = await _subscription(db)
        assert subscription.status == SubscriptionStatus.ACTIVE.value
        assert subscription.channel_paused_at is None
        assert panel.enabled == [PANEL_ID]


async def test_old_pause_does_not_cover_a_later_panel_disable(postgres_database, monkeypatch, panel):
    """Пауза → подписку включили напрямую (покупка, продление) → её отключил лимитер."""
    async with _database(postgres_database, monkeypatch) as db:
        await _user_leaves_channel()
        subscription = await _subscription(db)
        subscription.status = SubscriptionStatus.ACTIVE.value
        await db.commit()
        await _panel_disables(db, monkeypatch)

        await _user_is_back_in_channel(db, panel, 'middleware')

        assert (await _subscription(db)).status == SubscriptionStatus.DISABLED.value
        assert panel.enabled == []
