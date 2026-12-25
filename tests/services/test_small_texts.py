"""Склонение дней в покупках и триале, скидка на услуги, имя сервера и формат цены."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.localization.texts import get_texts
from app.services import admin_notification_service as notifications
from app.utils.formatters import format_days_declension


DAY_KEYS = [
    'TARIFF_SWITCH_PERIOD_LINE',
    'TARIFF_SWITCH_WILL_SET_LINE',
    'PAID_TRIAL_PAYMENT_DESC',
    'SUBSCRIPTION_UI_PERIOD_DAYS',
    'SUBSCRIPTION_UI_INVOICE_TITLE',
    'ADMIN_NOTIFY_115',
]


@pytest.mark.parametrize('key', DAY_KEYS)
@pytest.mark.parametrize(
    ('language', 'days', 'expected'),
    [
        ('ru', 1, '1 день'),
        ('ru', 3, '3 дня'),
        ('ru', 11, '11 дней'),
        ('ru', 30, '30 дней'),
        ('ua', 3, '3 дні'),
        ('en', 1, '1 day'),
    ],
)
def test_day_count_is_declined(key, language, days, expected):
    text = get_texts(language).t(key).format(days=days, v0=days, days_text=format_days_declension(days, language))

    assert text.endswith(expected)


@pytest.mark.parametrize(('percent', 'flag', 'shown'), [(0, True, False), (15, True, True), (15, False, False)])
def test_addon_discount_is_announced_only_when_there_is_one(percent, flag, shown):
    group = SimpleNamespace(
        server_discount_percent=0,
        traffic_discount_percent=percent,
        device_discount_percent=0,
        period_discounts={'30': 10},
        apply_discounts_to_addons=flag,
    )
    texts = get_texts('ru')
    lines = notifications.AdminNotificationService._format_promo_group_discounts(SimpleNamespace(), group, texts)

    assert (texts.t('ADMIN_NOTIFY_047') in lines) is shown
    assert (texts.t('ADMIN_NOTIFY_048') in lines) is not shown


@pytest.mark.asyncio
async def test_trial_notification_names_the_server(monkeypatch):
    uuid = '11111111-2222-3333-4444-555555555555'
    monkeypatch.setattr(
        'app.handlers.subscription.devices.get_servers_display_names', AsyncMock(return_value='Нидерланды')
    )
    service = notifications.AdminNotificationService.__new__(notifications.AdminNotificationService)
    sent = AsyncMock(return_value=True)
    for name, value in {
        '_notification_texts': AsyncMock(return_value=get_texts('ru')),
        '_record_subscription_event': AsyncMock(return_value=True),
        '_is_enabled': lambda: True,
        '_get_user_promo_group': AsyncMock(return_value=None),
        '_get_tariff_name': AsyncMock(return_value='Триал'),
        '_get_referrer_info': AsyncMock(return_value='Нет'),
        '_send_message': sent,
    }.items():
        monkeypatch.setattr(service, name, value, raising=False)
    now = datetime.now(UTC)
    user = SimpleNamespace(
        id=1,
        telegram_id=5,
        username=None,
        email=None,
        full_name='Test',
        first_name='Test',
        last_name=None,
        has_had_paid_subscription=False,
        referred_by_id=None,
    )
    subscription = SimpleNamespace(
        id=2,
        tariff_id=1,
        start_date=now,
        end_date=now + timedelta(days=3),
        traffic_limit_gb=10,
        device_limit=1,
        connected_squads=[uuid],
    )

    await service.send_trial_activation_notification(AsyncMock(), user, subscription)

    text = sent.await_args.args[0]
    assert 'Нидерланды' in text and uuid not in text
    assert '3 дня' in text
