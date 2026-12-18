"""user.deleted снимает метку «отключено из панели».

Аккаунта в панели больше нет, поэтому user.enabled по нему не придёт никогда.
Если метка ``Subscription.panel_disabled_at`` переживёт удаление, валидатор
модели превратит EXPIRED в DISABLED, и следующая покупка прибавит срок, но
доступ не вернёт, пока метку не снимет админ.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.services.remnawave_webhook_service as rw
from app.database.models import Subscription, SubscriptionStatus, User


def _service():
    rw.RemnaWaveWebhookService._recent_recreations.clear()
    rw.RemnaWaveWebhookService._intentional_panel_deletions_by_id.clear()
    rw.RemnaWaveWebhookService._intentional_panel_deletions_by_telegram_id.clear()
    svc = rw.RemnaWaveWebhookService(MagicMock())
    svc._notify_user = AsyncMock()
    svc._get_renew_keyboard = MagicMock(return_value=None)
    return svc


@pytest.mark.asyncio
@pytest.mark.parametrize('multi_tariff', [False, True])
async def test_user_deleted_clears_panel_disable_and_expires(multi_tariff):
    now = datetime.now(UTC)
    user = User(id=1, telegram_id=1001, first_name='U', language='ru', status='active', remnawave_id=101)
    subscription = Subscription(
        id=10,
        user_id=1,
        status=SubscriptionStatus.DISABLED.value,
        panel_disabled_at=now - timedelta(hours=1),
        is_trial=False,
        end_date=now + timedelta(days=10),
        remnawave_id=101,
        remnawave_short_uuid='short',
        connected_squads=['sq1'],
    )
    user.subscriptions = [subscription]

    panel_service = MagicMock()
    panel_service.is_configured = False
    with (
        patch.object(type(rw.settings), 'is_multi_tariff_enabled', MagicMock(return_value=multi_tariff)),
        patch('app.services.subscription_service.SubscriptionService', return_value=panel_service),
        patch.object(rw, 'decrement_subscription_server_counts', AsyncMock()),
    ):
        await _service()._handle_user_deleted(AsyncMock(), user, subscription, {'id': 101})

    assert subscription.panel_disabled_at is None
    assert subscription.status == SubscriptionStatus.EXPIRED.value
    assert subscription.remnawave_id is None

    # После удаления метки обычное включение (например, покупка) снова работает.
    subscription.status = SubscriptionStatus.ACTIVE.value
    assert subscription.status == SubscriptionStatus.ACTIVE.value


@pytest.mark.asyncio
async def test_user_deleted_without_resolved_subscription_clears_matched_panel_disable():
    """Мультитариф: событие сопоставилось с подпиской только по панельному id."""
    now = datetime.now(UTC)
    user = User(id=1, telegram_id=1001, first_name='U', language='ru', status='active', remnawave_id=None)
    matched = Subscription(
        id=10,
        user_id=1,
        status=SubscriptionStatus.DISABLED.value,
        panel_disabled_at=now - timedelta(hours=1),
        is_trial=False,
        end_date=now + timedelta(days=10),
        remnawave_id=101,
        remnawave_short_uuid='short',
        connected_squads=['sq1'],
    )
    user.subscriptions = [matched]

    panel_service = MagicMock()
    panel_service.is_configured = False
    with (
        patch.object(type(rw.settings), 'is_multi_tariff_enabled', MagicMock(return_value=True)),
        patch('app.services.subscription_service.SubscriptionService', return_value=panel_service),
        patch.object(rw, 'decrement_subscription_server_counts', AsyncMock()),
    ):
        await _service()._handle_user_deleted(AsyncMock(), user, None, {'id': 101})

    assert matched.remnawave_id is None
    assert matched.panel_disabled_at is None
