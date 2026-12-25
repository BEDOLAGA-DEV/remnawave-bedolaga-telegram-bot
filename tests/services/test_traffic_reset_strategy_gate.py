"""set_value closes the paid-period scan gate before the new default reaches memory, then kicks the reconcile."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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


async def _one_loop(monkeypatch, reconcile):
    from app.services.traffic_accounting_worker import TrafficAccountingWorker

    order = []

    async def scan(self, *, now=None):
        order.append(('scan', change.inherited_paid_period_ready()))
        return 0

    async def stop(_timeout):
        raise asyncio.CancelledError

    monkeypatch.setattr(change, 'reconcile_default_reset_strategy', reconcile(order))
    monkeypatch.setattr(change, 'wait_for_kick', stop)
    monkeypatch.setattr(TrafficAccountingWorker, 'run_paid_period_resets', scan)
    worker = TrafficAccountingWorker(session_factory=object(), service_factory=lambda: SimpleNamespace())
    try:
        await worker._run_paid_period_resets()
    except asyncio.CancelledError:
        pass
    return order


async def test_worker_reconciles_before_the_first_scan(monkeypatch):
    def reconcile(order):
        async def run(_factory):
            order.append('reconcile')
            change._settled = True

        return run

    assert await _one_loop(monkeypatch, reconcile) == ['reconcile', ('scan', True)]


async def test_failed_reconcile_leaves_the_gate_closed_for_the_scan(monkeypatch):
    def reconcile(order):
        async def run(_factory):
            order.append('reconcile')
            raise RuntimeError('database is down')

        return run

    assert await _one_loop(monkeypatch, reconcile) == ['reconcile', ('scan', False)]


def test_default_strategies_resolve_without_the_logging_resolver(monkeypatch):
    from app.config import settings
    from app.services.panel_sync import traffic_strategy

    def loud(*_args, **_kwargs):
        raise AssertionError('the per-call info log resolver must not run every poll')

    monkeypatch.setattr(traffic_strategy, 'get_traffic_reset_strategy', loud)
    for mode, expected in (
        ('MONTH_PAID_PERIOD', ('MONTH_PAID_PERIOD', 'NO_RESET')),
        ('month_rolling', ('MONTH_ROLLING', 'MONTH_ROLLING')),
        ('NEVER', ('NO_RESET', 'NO_RESET')),
    ):
        monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', mode)
        assert change._effective() == expected


async def test_settings_history_hides_the_reconcile_state_row():
    from unittest.mock import MagicMock

    from app.handlers.admin.bot_configuration import show_settings_history

    statements = []

    async def execute(statement):
        statements.append(statement)
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        return result

    callback = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())
    raw = show_settings_history.__wrapped__.__wrapped__
    await raw(callback, SimpleNamespace(language='en'), SimpleNamespace(execute=execute), state=None)
    compiled = statements[0].compile(compile_kwargs={'literal_binds': True})
    assert f"system_settings.key != '{change.STATE_KEY}'" in str(compiled)


async def test_managed_pass_is_repeated_after_busy_rows_or_an_error(monkeypatch):
    now = datetime.now(UTC)
    recompute = AsyncMock(return_value=0)
    mismatches = AsyncMock(return_value=1)  # every matching row was locked by someone else
    monkeypatch.setattr(change, '_recompute_managed_calendars', recompute)
    monkeypatch.setattr(change, '_managed_mismatches', mismatches)
    monkeypatch.setattr(change, '_managed_pending', True)
    assert await change._managed_pass(None, 'MONTH', now, 200, force=False) == 0
    assert change._managed_pending is True

    recompute.side_effect = RuntimeError('connection lost')
    with pytest.raises(RuntimeError):
        await change._managed_pass(None, 'MONTH', now, 200, force=False)
    assert change._managed_pending is True

    recompute.side_effect = None
    recompute.return_value = 1
    mismatches.return_value = 0
    assert await change._managed_pass(None, 'MONTH', now, 200, force=False) == 1
    assert change._managed_pending is False
