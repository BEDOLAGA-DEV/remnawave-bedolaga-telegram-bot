"""Метка паузы за выход из канала: ставит только сама пауза, снимает любая смена статуса.

Возвращение в обязательный канал снимает только паузу, которую поставила
политика канала. Метка ``channel_paused_at`` — единственное, по чему эту паузу
отличают от DISABLED админа, панели или другой политики, поэтому она должна
жить ровно до следующей смены статуса.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.database.crud.subscription import deactivate_subscription, reactivate_subscription, reset_subscription
from app.database.models import Subscription, SubscriptionStatus


def _subscription(status: str) -> Subscription:
    return Subscription(status=status, is_trial=False, end_date=datetime.now(UTC) + timedelta(days=10))


def _paused() -> Subscription:
    subscription = _subscription(SubscriptionStatus.DISABLED.value)
    subscription.channel_paused_at = datetime.now(UTC)
    return subscription


@pytest.mark.parametrize(
    'status',
    [
        SubscriptionStatus.ACTIVE.value,
        SubscriptionStatus.TRIAL.value,
        SubscriptionStatus.LIMITED.value,
        SubscriptionStatus.EXPIRED.value,
    ],
)
def test_any_status_change_drops_the_pause(status):
    """Прямое присваивание статуса (покупка, продление, синхронизация) — тоже смена."""
    subscription = _paused()

    subscription.status = status

    assert subscription.channel_paused_at is None


def test_rewriting_the_same_status_keeps_the_pause():
    """Синхронизация, записавшая тот же DISABLED, паузу не отменяет."""
    subscription = _paused()

    subscription.status = SubscriptionStatus.DISABLED.value

    assert subscription.channel_paused_at is not None


async def test_channel_pause_marks_the_subscription():
    subscription = _subscription(SubscriptionStatus.ACTIVE.value)

    await deactivate_subscription(AsyncMock(), subscription, commit=False, channel_pause=True)

    assert subscription.status == SubscriptionStatus.DISABLED.value
    assert subscription.channel_paused_at is not None


async def test_other_disable_takes_over_an_existing_pause():
    """Админ отключил уже приостановленную подписку — реподписка её больше не включит."""
    subscription = _paused()

    await deactivate_subscription(AsyncMock(), subscription, commit=False)

    assert subscription.status == SubscriptionStatus.DISABLED.value
    assert subscription.channel_paused_at is None


async def test_admin_reset_takes_over_an_existing_pause():
    subscription = _paused()

    await reset_subscription(AsyncMock(), subscription, commit=False)

    assert subscription.channel_paused_at is None


async def test_reactivation_drops_the_pause():
    subscription = _paused()

    await reactivate_subscription(AsyncMock(), subscription, commit=False)

    assert subscription.status == SubscriptionStatus.ACTIVE.value
    assert subscription.channel_paused_at is None
