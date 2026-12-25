"""A limit or strategy changed by hand in the panel is re-applied, and admins hear about it once a day."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.services.traffic_accounting import Allowance, TrafficAccount
from tests.services.test_traffic_accounting_service import NOW


GB = 1024**3
IDENTITY = '123@2025-11-16T00:00:00+00:00'
BOUNDARY = NOW + timedelta(days=1)


def _state(**fields):
    base = dict(phase='ready', grace_excluded=False, projected_revision=4, revision=4)
    base.update(fields)
    return SimpleNamespace(**base)


def _panel(limit, strategy='NO_RESET'):
    return SimpleNamespace(traffic_limit_bytes=limit, traffic_limit_strategy=strategy)


def test_drift_detects_manual_limit_and_strategy():
    from app.services.traffic_accounting_sync import managed_quota_drift

    account = TrafficAccount(IDENTITY, 70 * GB, 68 * GB, (Allowance('base:x', 42 * GB, BOUNDARY, 60 * GB),))
    assert managed_quota_drift(account, _state(), _panel(110 * GB)) == ()
    assert managed_quota_drift(account, _state(), _panel(200 * GB)) == ('traffic_limit_bytes',)
    assert managed_quota_drift(account, _state(), _panel(110 * GB, 'MONTH')) == ('traffic_limit_strategy',)


def test_drift_ignored_while_the_bot_has_undelivered_changes():
    from app.services.traffic_accounting_sync import managed_quota_drift

    account = TrafficAccount(IDENTITY, 0, 0, (Allowance('base:x', 10 * GB, BOUNDARY, 10 * GB),))
    assert managed_quota_drift(account, _state(revision=5), _panel(1)) == ()
    assert managed_quota_drift(account, _state(grace_excluded=True), _panel(1)) == ()


async def test_manual_quota_change_warns_and_notifies_admins_once(monkeypatch):
    from app.services import remnawave_webhook_service as module
    from app.services.remnawave_webhook_service import RemnaWaveWebhookService

    service = RemnaWaveWebhookService.__new__(RemnaWaveWebhookService)
    service._admin_service = SimpleNamespace(send_managed_quota_override_notification=AsyncMock(return_value=True))
    RemnaWaveWebhookService._quota_override_notices.clear()
    from app.utils.cache import cache

    monkeypatch.setattr(cache, '_connected', False, raising=False)
    warnings = []
    monkeypatch.setattr(module.logger, 'warning', lambda message, **kw: warnings.append((message, kw)))
    subscription = SimpleNamespace(id=77, user=SimpleNamespace(id=1))
    panel = SimpleNamespace(id=123, traffic_limit_bytes=5, traffic_limit_strategy='MONTH')
    for _ in range(3):
        await service._report_managed_quota_override(subscription, panel, ('traffic_limit_strategy',))
    assert len(warnings) == 3
    assert warnings[0][1]['subscription_id'] == 77
    service._admin_service.send_managed_quota_override_notification.assert_awaited_once()


async def test_admin_notification_text_names_where_to_change(monkeypatch):
    from app.services.admin_notification_service import AdminNotificationService

    service = AdminNotificationService.__new__(AdminNotificationService)
    sent = []
    monkeypatch.setattr(service, '_is_enabled', lambda: True)

    async def texts(db=None):
        from app.localization.texts import get_texts

        return get_texts('en')

    async def send(message, **kwargs):
        sent.append((message, kwargs))
        return True

    monkeypatch.setattr(service, '_notification_texts', texts)
    monkeypatch.setattr(service, '_send_message', send)
    user = SimpleNamespace(id=1, telegram_id=42, username=None, full_name='Test', email=None)
    sub = SimpleNamespace(id=77, tariff=SimpleNamespace(name='Pro'))
    assert await service.send_managed_quota_override_notification(
        user=user, subscription=sub, fields=('traffic_limit_bytes',)
    )
    message = sent[0][0]
    assert '#77' in message
    assert 'traffic limit' in message
    assert 'managed by the bot' in message
