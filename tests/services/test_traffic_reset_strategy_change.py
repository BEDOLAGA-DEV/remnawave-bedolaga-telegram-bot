"""Changing DEFAULT_TRAFFIC_RESET_STRATEGY moves only subscriptions that inherit it."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import Base, Subscription, Tariff, User
from app.services.traffic_accounting import Allowance, TrafficAccount
from app.services.traffic_accounting_store import initialize_account, load_account
from app.services.traffic_reset_strategy_change import apply_default_reset_strategy_change
from tests.fixtures.sqlite_memory import memory_session


NOW = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)
PAID = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
OLD_MARKER = datetime(2026, 6, 5, 9, 0, tzinfo=UTC)
GB = 1024**3


@asynccontextmanager
async def strategy_db(monkeypatch, default='MONTH'):
    from app.config import settings

    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', default)
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        db.add(Tariff(id=1, name='Inherits', traffic_reset_mode=None, traffic_limit_gb=100))
        db.add(Tariff(id=2, name='Own mode', traffic_reset_mode='MONTH', traffic_limit_gb=100))
        # 1: no tariff, 2: tariff without own mode, 3: tariff with own mode.
        for index, tariff_id in ((1, None), (2, 1), (3, 2)):
            db.add(User(id=index, telegram_id=index, status='active'))
            db.add(
                Subscription(
                    id=index,
                    user_id=index,
                    tariff_id=tariff_id,
                    status='active',
                    is_trial=False,
                    traffic_limit_gb=100,
                    start_date=PAID,
                    end_date=PAID + timedelta(days=360),
                    traffic_cycle_anchor_at=PAID,
                    remnawave_short_id=f's{index}',
                    last_paid_reset_boundary_at=OLD_MARKER,
                )
            )
        await db.commit()
        yield db, async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)


async def _state(db, subscription_id, *, strategy, next_refresh_at, identity=None):
    state = await initialize_account(
        db,
        subscription_id,
        TrafficAccount(
            identity or f'panel{subscription_id}', 0, 0, (Allowance('base:x', GB, next_refresh_at or NOW, GB),)
        ),
        strategy=strategy,
        timezone='UTC',
        anchor=datetime(2026, 1, 1, tzinfo=UTC),
        next_refresh_at=next_refresh_at,
    )
    state.phase = 'ready'
    await db.commit()


async def _reload(factory, subscription_id):
    async with factory() as db:
        subscription = await db.get(Subscription, subscription_id)
        loaded = await load_account(db, subscription_id)
        return subscription, (loaded[1] if loaded else None)


def _aware(value):
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


async def test_enabling_paid_period_clears_only_inherited_markers(monkeypatch):
    from app.config import settings

    async with strategy_db(monkeypatch) as (_db, factory):
        monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
        result = await apply_default_reset_strategy_change(
            'MONTH', 'MONTH_PAID_PERIOD', session_factory=factory, now=NOW
        )
        assert result['legacy_markers'] == 2
        assert (await _reload(factory, 1))[0].last_paid_reset_boundary_at is None
        assert (await _reload(factory, 2))[0].last_paid_reset_boundary_at is None
        assert _aware((await _reload(factory, 3))[0].last_paid_reset_boundary_at) == OLD_MARKER


async def test_switching_away_from_paid_period_keeps_markers(monkeypatch):
    from app.config import settings

    async with strategy_db(monkeypatch, default='MONTH_PAID_PERIOD') as (_db, factory):
        monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH')
        result = await apply_default_reset_strategy_change(
            'MONTH_PAID_PERIOD', 'MONTH', session_factory=factory, now=NOW
        )
        assert result['legacy_markers'] == 0
        assert _aware((await _reload(factory, 1))[0].last_paid_reset_boundary_at) == OLD_MARKER


async def test_same_value_is_a_no_op(monkeypatch):
    async with strategy_db(monkeypatch) as (db, factory):
        await _state(db, 1, strategy='MONTH', next_refresh_at=datetime(2027, 2, 1, tzinfo=UTC))
        result = await apply_default_reset_strategy_change('month', 'MONTH', session_factory=factory, now=NOW)
        assert result == {'legacy_markers': 0, 'managed_calendars': 0}
        assert _aware((await _reload(factory, 1))[0].last_paid_reset_boundary_at) == OLD_MARKER


async def test_managed_calendar_follows_the_new_default_and_only_moves_earlier(monkeypatch):
    from app.config import settings

    async with strategy_db(monkeypatch) as (db, factory):
        first_of_month = datetime(2027, 2, 1, 0, 20, tzinfo=UTC)
        await _state(db, 1, strategy='MONTH', next_refresh_at=first_of_month)
        await _state(db, 2, strategy='MONTH', next_refresh_at=first_of_month)
        await _state(db, 3, strategy='MONTH', next_refresh_at=first_of_month)
        monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
        result = await apply_default_reset_strategy_change(
            'MONTH', 'MONTH_PAID_PERIOD', session_factory=factory, now=NOW, batch=1
        )
        assert result['managed_calendars'] == 2
        for subscription_id in (1, 2):
            _, state = await _reload(factory, subscription_id)
            assert state.business_strategy == 'MONTH_PAID_PERIOD'
            # Paid on 5 Jan: the next paid-period boundary (5 Feb) is later than 1 Feb,
            # and the current base expires on 1 Feb, so the earlier refresh stays.
            assert _aware(state.next_refresh_at) == first_of_month
        _, own = await _reload(factory, 3)
        assert own.business_strategy == 'MONTH'
        # Idempotent: a second run finds nothing to move.
        again = await apply_default_reset_strategy_change(
            'MONTH', 'MONTH_PAID_PERIOD', session_factory=factory, now=NOW
        )
        assert again['managed_calendars'] == 0


async def test_managed_calendar_from_no_reset_gets_the_next_boundary(monkeypatch):
    from app.config import settings

    async with strategy_db(monkeypatch, default='NO_RESET') as (db, factory):
        await _state(db, 1, strategy='NO_RESET', next_refresh_at=None)
        monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
        await apply_default_reset_strategy_change('NO_RESET', 'MONTH_PAID_PERIOD', session_factory=factory, now=NOW)
        _, state = await _reload(factory, 1)
        assert state.business_strategy == 'MONTH_PAID_PERIOD'
        assert _aware(state.next_refresh_at) == datetime(2027, 2, 5, 9, 0, tzinfo=UTC)


async def test_switch_to_no_reset_ends_with_one_non_expiring_base(monkeypatch):
    from app.config import settings
    from app.services.traffic_accounting_service import (
        lock_accounting_subscription,
        read_counters,
        reconcile_account_locked,
    )
    from tests.services.test_traffic_accounting_service import snapshot

    async with strategy_db(monkeypatch) as (db, factory):
        boundary = datetime(2027, 2, 1, 0, 20, tzinfo=UTC)
        panel = snapshot(used=0, lifetime=0, strategy='NO_RESET')
        await _state(db, 1, strategy='MONTH', next_refresh_at=boundary, identity=read_counters(panel).identity)
        monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'NO_RESET')
        await apply_default_reset_strategy_change('MONTH', 'NO_RESET', session_factory=factory, now=NOW)
        _, state = await _reload(factory, 1)
        assert state.business_strategy == 'NO_RESET'
        assert _aware(state.next_refresh_at) == boundary  # the running cycle keeps its base

        sub = await db.get(Subscription, 1)
        sub.traffic_accounting_mode = 'managed'
        await db.commit()
        sub, _ = await lock_accounting_subscription(db, 1)
        account = await reconcile_account_locked(db, sub, panel, now=boundary)
        _, state = await load_account(db, 1)
        assert state.next_refresh_at is None
        assert _aware(state.counter_reset_after) == boundary
        assert account.remaining_bytes(boundary + timedelta(days=400)) == 100 * GB


async def test_setting_change_triggers_the_migration_once(monkeypatch):
    from app.config import settings
    from app.services import traffic_reset_strategy_change as change
    from app.services.system_settings_service import bot_configuration_service as service

    calls = AsyncMock()
    monkeypatch.setattr(change, 'apply_default_reset_strategy_change', calls)
    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH')
    monkeypatch.setattr(service, '_overrides_raw', dict(service._overrides_raw))
    monkeypatch.setattr(service, '_env_override_keys', set(service._env_override_keys) - {change.SETTING_KEY})

    await service._after_effective_change(change.SETTING_KEY, 'MONTH')
    calls.assert_not_awaited()

    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
    await service._after_effective_change(change.SETTING_KEY, 'MONTH')
    calls.assert_awaited_once_with('MONTH', 'MONTH_PAID_PERIOD')

    await service._after_effective_change('RESET_TRAFFIC_ON_PAYMENT', False)
    assert calls.await_count == 1


async def test_set_value_runs_the_hook_only_when_the_effective_value_changes(monkeypatch):
    from app.config import settings
    from app.services import system_settings_service as module
    from app.services.system_settings_service import bot_configuration_service as service

    hook = AsyncMock()
    monkeypatch.setattr(service, '_after_effective_change', hook)
    monkeypatch.setattr(module, 'upsert_system_setting', AsyncMock())
    monkeypatch.setattr(service, '_overrides_raw', dict(service._overrides_raw))
    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH')
    db = AsyncMock()

    monkeypatch.setattr(service, '_env_override_keys', {'DEFAULT_TRAFFIC_RESET_STRATEGY'})
    await service.set_value(db, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
    # Env-locked: stored, not applied — the effective value did not move.
    assert settings.DEFAULT_TRAFFIC_RESET_STRATEGY == 'MONTH'
    hook.assert_awaited_once_with('DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH')
