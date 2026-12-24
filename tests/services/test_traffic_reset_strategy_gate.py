"""set_value closes the paid-period scan gate before the new default reaches memory, then kicks the reconcile."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.services import traffic_reset_strategy_change as change


def _service(monkeypatch, *, env_locked):
    from app.services import system_settings_service as module
    from app.services.system_settings_service import bot_configuration_service as service

    monkeypatch.setattr(module, 'upsert_system_setting', AsyncMock())
    monkeypatch.setattr(module, 'delete_system_setting', AsyncMock())
    monkeypatch.setattr(service, '_overrides_raw', dict(service._overrides_raw))
    keys = set(service._env_override_keys)
    keys = keys | {change.SETTING_KEY} if env_locked else keys - {change.SETTING_KEY}
    monkeypatch.setattr(service, '_env_override_keys', keys)
    return service


async def test_gate_closes_before_the_value_is_applied(monkeypatch):
    from app.config import settings

    service = _service(monkeypatch, env_locked=False)
    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH')
    monkeypatch.setattr(change, '_settled', True)
    seen = []
    original = service._apply_to_settings

    def spy(key, value):
        seen.append((key, change.inherited_paid_period_ready()))
        original(key, value)

    monkeypatch.setattr(service, '_apply_to_settings', spy)
    kicks = []
    monkeypatch.setattr(change, 'kick', lambda: kicks.append(True))
    db = SimpleNamespace(commit=AsyncMock())
    await service.set_value(db, change.SETTING_KEY, 'MONTH_PAID_PERIOD', commit=False)
    assert seen == [(change.SETTING_KEY, False)]
    assert kicks == [True]
    db.commit.assert_not_awaited()  # no inline work, nothing committed for the caller

    monkeypatch.setattr(change, '_settled', True)
    await service.reset_value(db, change.SETTING_KEY, commit=False)
    assert seen[-1] == (change.SETTING_KEY, False)
    assert kicks == [True, True]


async def test_env_locked_value_does_not_close_the_gate(monkeypatch):
    from app.config import settings

    service = _service(monkeypatch, env_locked=True)
    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH')
    monkeypatch.setattr(change, '_settled', True)
    await service.set_value(SimpleNamespace(commit=AsyncMock()), change.SETTING_KEY, 'MONTH_PAID_PERIOD')
    assert change.inherited_paid_period_ready()
    assert settings.DEFAULT_TRAFFIC_RESET_STRATEGY == 'MONTH'


async def test_scan_ignores_inherited_subscriptions_while_the_gate_is_closed(monkeypatch):
    from app.config import settings
    from app.services.traffic_paid_period import is_reset_candidate

    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
    now = datetime(2027, 1, 15, tzinfo=UTC)
    user = SimpleNamespace(status='active')
    sub = SimpleNamespace(
        traffic_accounting_mode='legacy',
        status='active',
        is_trial=False,
        traffic_limit_gb=100,
        end_date=now + timedelta(days=30),
        grace_session_open=False,
    )
    inherited = SimpleNamespace(traffic_reset_mode=None, is_daily=False, name='t')
    own = SimpleNamespace(traffic_reset_mode='MONTH_PAID_PERIOD', is_daily=False, name='t')
    monkeypatch.setattr(change, '_settled', False)
    assert not is_reset_candidate(sub, user, inherited, now)
    assert not is_reset_candidate(sub, user, None, now)
    assert is_reset_candidate(sub, user, own, now)
    monkeypatch.setattr(change, '_settled', True)
    assert is_reset_candidate(sub, user, inherited, now)
    assert is_reset_candidate(sub, user, None, now)


async def test_kick_wakes_the_reconcile_loop(monkeypatch):
    monkeypatch.setattr(change, '_kick', None)
    waiter = asyncio.create_task(change.wait_for_kick(30))
    await asyncio.sleep(0)
    change.kick()
    await asyncio.wait_for(waiter, 1)
