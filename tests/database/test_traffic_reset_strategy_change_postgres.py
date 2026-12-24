"""Default reset strategy change on PostgreSQL: an idempotent reconcile for subscriptions inheriting it."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import (
    Base,
    Subscription,
    SystemSetting,
    Tariff,
    TrafficAccountingState,
    TrafficBaseGrantIntent,
    User,
)
from app.services import traffic_reset_strategy_change as change
from app.services.traffic_accounting import Allowance, TrafficAccount
from app.services.traffic_accounting_store import initialize_account, load_account
from tests.fixtures.postgres_db import postgres_engine


pytestmark = pytest.mark.postgres
NOW = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)
PAID = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
OLD_MARKER = datetime(2026, 6, 5, 9, 0, tzinfo=UTC)
FIRST_OF_MONTH = datetime(2027, 2, 1, 0, 20, tzinfo=UTC)
GB = 1024**3


class Panel:
    """Fake panel_sync push: outcome per subscription id, everything else delivered."""

    def __init__(self, outcomes=None):
        self.outcomes = dict(outcomes or {})
        self.pushed = []

    async def __call__(self, _factory, subscription_id):
        self.pushed.append(subscription_id)
        return self.outcomes.get(subscription_id, 'done')


@asynccontextmanager
async def strategy_db(postgres_database, monkeypatch, *, default='MONTH', applied='MONTH', count=3):
    """1: no tariff, 2: tariff without own mode, 3: tariff with own mode, 4+: no tariff."""
    from app.config import settings

    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', default)
    async with postgres_engine(postgres_database, list(Base.metadata.sorted_tables)) as engine:
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with factory() as db:
            db.add(Tariff(id=1, name='Inherits', traffic_reset_mode=None, traffic_limit_gb=100))
            db.add(Tariff(id=2, name='Own', traffic_reset_mode='MONTH', traffic_limit_gb=100))
            for index in range(1, count + 1):
                db.add(User(id=index, telegram_id=index, status='active', remnawave_id=500 + index))
            await db.flush()
            for index in range(1, count + 1):
                db.add(
                    Subscription(
                        id=index,
                        user_id=index,
                        tariff_id={2: 1, 3: 2}.get(index),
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
            if applied:
                record = {'strategy': applied, 'panel': applied, 'resync_cursor': None}
                db.add(SystemSetting(key=change.STATE_KEY, value=json.dumps(record)))
            await db.commit()
        yield factory


async def _state(factory, subscription_id, *, strategy, next_refresh_at, phase='ready', allowances=None):
    async with factory() as db:
        state = await initialize_account(
            db,
            subscription_id,
            TrafficAccount(
                f'p{subscription_id}',
                0,
                0,
                allowances or (Allowance('base:migration', GB, next_refresh_at or datetime.max.replace(tzinfo=UTC)),),
            ),
            strategy=strategy,
            timezone='UTC',
            anchor=datetime(2026, 1, 1, tzinfo=UTC),
            next_refresh_at=next_refresh_at,
        )
        state.phase = phase
        await db.commit()


async def _markers(factory):
    async with factory() as db:
        return dict((await db.execute(sa.select(Subscription.id, Subscription.last_paid_reset_boundary_at))).all())


async def _states(factory):
    async with factory() as db:
        rows = await db.execute(
            sa.select(
                TrafficAccountingState.subscription_id,
                TrafficAccountingState.business_strategy,
                TrafficAccountingState.next_refresh_at,
            )
        )
        return {row[0]: (row[1], row[2]) for row in rows}


async def _record(factory):
    async with factory() as db:
        return json.loads(await db.scalar(sa.select(SystemSetting.value).where(SystemSetting.key == change.STATE_KEY)))


async def test_enabling_paid_period_clears_inherited_markers_then_opens_the_gate(postgres_database, monkeypatch):
    async with strategy_db(postgres_database, monkeypatch, default='MONTH_PAID_PERIOD') as factory:
        assert not change.inherited_paid_period_ready()
        result = await change.reconcile_default_reset_strategy(factory, now=NOW, batch=1, push=Panel())
        assert result['settled'] is True
        assert change.inherited_paid_period_ready()
        assert await _markers(factory) == {1: None, 2: None, 3: OLD_MARKER}
        record = await _record(factory)
        assert record['strategy'] == 'MONTH_PAID_PERIOD'
        # MONTH → NO_RESET in the panel: a resync of legacy accounts is scheduled.
        assert record['panel'] == 'NO_RESET'


async def test_env_change_across_restart_is_migrated_and_a_rerun_changes_nothing(postgres_database, monkeypatch):
    """No set_value call at all: the stored record still says MONTH, the process starts with PAID."""
    async with strategy_db(postgres_database, monkeypatch, default='MONTH_PAID_PERIOD') as factory:
        await _state(factory, 1, strategy='MONTH', next_refresh_at=FIRST_OF_MONTH)
        first = await change.reconcile_default_reset_strategy(factory, now=NOW, push=Panel())
        assert first['managed_calendars'] == 1
        async with factory() as db:
            await db.execute(
                sa.update(Subscription).where(Subscription.id == 1).values(last_paid_reset_boundary_at=PAID)
            )
            await db.commit()
        again = await change.reconcile_default_reset_strategy(factory, now=NOW, push=Panel())
        assert again['managed_calendars'] == 0
        # The scan's own marker, written after the gate opened, is not cleared again.
        assert (await _markers(factory))[1] == PAID


async def test_first_run_without_a_record_assumes_the_current_value(postgres_database, monkeypatch):
    async with strategy_db(postgres_database, monkeypatch, default='MONTH_PAID_PERIOD', applied=None) as factory:
        result = await change.reconcile_default_reset_strategy(factory, now=NOW, push=Panel())
        assert result['settled'] is True
        assert (await _markers(factory))[1] == OLD_MARKER
        assert (await _record(factory))['strategy'] == 'MONTH_PAID_PERIOD'


async def test_a_locked_row_keeps_the_gate_closed_until_the_next_pass(postgres_database, monkeypatch):
    async with strategy_db(postgres_database, monkeypatch, default='MONTH_PAID_PERIOD') as factory:
        async with factory() as blocker:
            # A purchase holds user 2 and subscription 2: the reconcile never waits for them.
            await blocker.execute(sa.select(User.id).where(User.id == 2).with_for_update())
            await blocker.execute(sa.select(Subscription.id).where(Subscription.id == 2).with_for_update())
            result = await change.reconcile_default_reset_strategy(factory, now=NOW, push=Panel())
            assert result['settled'] is False
            assert not change.inherited_paid_period_ready()
            await blocker.rollback()
        assert (await _markers(factory))[1] is None
        result = await change.reconcile_default_reset_strategy(factory, now=NOW, push=Panel())
        assert result['settled'] is True
        assert await _markers(factory) == {1: None, 2: None, 3: OLD_MARKER}


async def test_managed_calendars_follow_the_new_default_and_only_move_earlier(postgres_database, monkeypatch):
    async with strategy_db(postgres_database, monkeypatch, default='MONTH_PAID_PERIOD') as factory:
        await _state(factory, 1, strategy='MONTH', next_refresh_at=FIRST_OF_MONTH)
        await _state(factory, 2, strategy='MONTH', next_refresh_at=FIRST_OF_MONTH, phase='prepared')
        await _state(factory, 3, strategy='MONTH', next_refresh_at=FIRST_OF_MONTH)
        result = await change.reconcile_default_reset_strategy(factory, now=NOW, batch=1, push=Panel())
        assert result['managed_calendars'] == 2
        states = await _states(factory)
        # Paid on 5 Jan: the 5 Feb boundary is later than 1 Feb, where the current base expires.
        assert states[1] == ('MONTH_PAID_PERIOD', FIRST_OF_MONTH)
        assert states[2] == ('MONTH_PAID_PERIOD', FIRST_OF_MONTH)
        assert states[3] == ('MONTH', FIRST_OF_MONTH)


async def test_managed_calendar_from_no_reset_gets_the_next_boundary(postgres_database, monkeypatch):
    async with strategy_db(postgres_database, monkeypatch, default='MONTH_PAID_PERIOD', applied='NO_RESET') as factory:
        await _state(factory, 1, strategy='NO_RESET', next_refresh_at=None)
        await change.reconcile_default_reset_strategy(factory, now=NOW, push=Panel())
        assert (await _states(factory))[1] == ('MONTH_PAID_PERIOD', datetime(2027, 2, 5, 9, 0, tzinfo=UTC))


async def test_switch_to_no_reset_ends_with_one_non_expiring_base(postgres_database, monkeypatch):
    """The boundary's own calendar base (key base:calendar:{B}, expiring at B) must not collide."""
    from app.services.traffic_accounting_service import (
        lock_accounting_subscription,
        read_counters,
        reconcile_account_locked,
    )
    from tests.services.test_traffic_accounting_service import snapshot

    panel = snapshot(used=0, lifetime=0, strategy='NO_RESET')
    async with strategy_db(postgres_database, monkeypatch, default='NO_RESET') as factory:
        async with factory() as db:
            await db.execute(
                sa.update(Subscription).where(Subscription.id == 1).values(traffic_accounting_mode='managed')
            )
            await db.commit()
        calendar_key = f'base:calendar:{FIRST_OF_MONTH.isoformat()}'
        async with factory() as db:
            state = await initialize_account(
                db,
                1,
                TrafficAccount(read_counters(panel).identity, 0, 0, (Allowance(calendar_key, 0, FIRST_OF_MONTH, GB),)),
                strategy='MONTH',
                timezone='UTC',
                anchor=datetime(2026, 1, 1, tzinfo=UTC),
                next_refresh_at=FIRST_OF_MONTH,
            )
            state.phase = 'ready'
            await db.commit()
        await change.reconcile_default_reset_strategy(factory, now=NOW, push=Panel())
        assert (await _states(factory))[1] == ('NO_RESET', FIRST_OF_MONTH)

        for attempt in range(2):  # a retry after the first commit is a no-op, not a conflict
            async with factory() as db, db.begin():
                sub, _ = await lock_accounting_subscription(db, 1)
                account = await reconcile_account_locked(
                    db, sub, panel, now=FIRST_OF_MONTH + timedelta(minutes=attempt)
                )
        async with factory() as db:
            account, state = await load_account(db, 1)
        assert state.next_refresh_at is None
        assert state.counter_reset_after == FIRST_OF_MONTH
        keys = {item.key for item in account.allowances}
        assert f'base:calendar-final:{FIRST_OF_MONTH.isoformat()}' in keys and calendar_key in keys
        assert account.remaining_bytes(FIRST_OF_MONTH + timedelta(days=400)) == 100 * GB


async def test_grant_staged_before_the_switch_follows_the_new_strategy(postgres_database, monkeypatch):
    from app.config import settings
    from app.services import traffic_accounting_service as accounting, traffic_base_grant_service as grants

    async with strategy_db(postgres_database, monkeypatch, default='MONTH') as factory:
        async with factory() as db:
            await db.execute(
                sa.update(Subscription).where(Subscription.id == 1).values(traffic_accounting_mode='managed')
            )
            await db.commit()
        await _state(factory, 1, strategy='MONTH', next_refresh_at=FIRST_OF_MONTH)
        async with factory() as db:
            sub = await db.get(Subscription, 1)
            intent = await grants.stage_paid_base_grant(db, sub, operation_key='pay:1', reset_base=True)
            assert intent.business_strategy == 'MONTH'
            await db.commit()
        monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'NO_RESET')
        async with factory() as db:
            sub = await db.get(Subscription, 1)
            account, _ = await load_account(db, 1)
            monkeypatch.setattr(accounting, 'reconcile_account_locked', AsyncMock(return_value=account))
            await grants.apply_pending_base_grants_locked(db, sub, SimpleNamespace())
            await db.commit()
        async with factory() as db:
            _, state = await load_account(db, 1)
            stored = await db.scalar(sa.select(TrafficBaseGrantIntent))
        assert state.business_strategy == 'NO_RESET'
        assert state.next_refresh_at is None
        assert stored.state == 'applied'
        assert stored.business_strategy == 'NO_RESET'


async def _exclude_non_candidates(factory):
    async with factory() as db:
        # Expired and managed subscriptions are not pushed.
        await db.execute(sa.update(Subscription).where(Subscription.id == 4).values(end_date=NOW - timedelta(days=1)))
        await db.execute(sa.update(Subscription).where(Subscription.id == 5).values(traffic_accounting_mode='managed'))
        await db.commit()


async def test_grant_staged_before_a_switch_to_paid_period_gets_a_fresh_base(postgres_database, monkeypatch):
    """MONTH at payment, MONTH_PAID_PERIOD at delivery: the restarted paid cycle needs a fresh base."""
    from app.config import settings
    from app.services import traffic_base_grant_service as grants

    real_now = datetime.now(UTC)
    async with strategy_db(postgres_database, monkeypatch, default='MONTH') as factory:
        async with factory() as db:
            await db.execute(
                sa.update(Subscription)
                .where(Subscription.id == 1)
                .values(traffic_accounting_mode='managed', traffic_cycle_anchor_at=real_now - timedelta(days=2))
            )
            await db.commit()
        await _state(factory, 1, strategy='MONTH', next_refresh_at=real_now + timedelta(days=10))
        async with factory() as db:
            await db.execute(
                sa.update(TrafficAccountingState).values(last_base_operation_at=real_now - timedelta(days=20))
            )
            await db.commit()
        async with factory() as db:
            sub = await db.get(Subscription, 1)
            intent = await grants.stage_paid_base_grant(db, sub, operation_key='pay:2', reset_base=False)
            assert intent.reset_base is False  # MONTH: the running calendar month continues
            await db.commit()
        monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
        async with factory() as db:
            sub = await db.get(Subscription, 1)
            _, state = await load_account(db, 1)
            stored = await db.scalar(sa.select(TrafficBaseGrantIntent))
            await grants._follow_current_calendar(db, sub, state, stored)
            assert stored.business_strategy == 'MONTH_PAID_PERIOD'
            assert stored.reset_base is True


async def test_legacy_panel_strategy_is_resynced_in_small_batches(postgres_database, monkeypatch):
    async with strategy_db(postgres_database, monkeypatch, default='DAY', count=6) as factory:
        await _exclude_non_candidates(factory)
        panel = Panel()
        for _ in range(4):
            await change.reconcile_default_reset_strategy(factory, now=NOW, resync_limit=1, push=panel)
        assert panel.pushed == [1, 2, 6]
        record = await _record(factory)
        assert record['resync_cursor'] is None and record['resync_retry'] == []
        await change.reconcile_default_reset_strategy(factory, now=NOW, resync_limit=1, push=panel)
        assert panel.pushed == [1, 2, 6]


async def test_panel_outage_does_not_move_the_cursor(postgres_database, monkeypatch):
    async with strategy_db(postgres_database, monkeypatch, default='DAY') as factory:
        down = Panel({1: 'failed', 2: 'failed'})
        for _ in range(3):
            await change.reconcile_default_reset_strategy(factory, now=NOW, resync_limit=2, push=down)
        assert (await _record(factory))['resync_cursor'] == 0
        up = Panel()
        await change.reconcile_default_reset_strategy(factory, now=NOW, resync_limit=2, push=up)
        await change.reconcile_default_reset_strategy(factory, now=NOW, resync_limit=2, push=up)
        assert up.pushed == [1, 2]
        assert (await _record(factory))['resync_cursor'] is None


async def test_a_failed_or_grace_item_is_retried_not_skipped(postgres_database, monkeypatch):
    async with strategy_db(postgres_database, monkeypatch, default='DAY') as factory:
        await change.reconcile_default_reset_strategy(
            factory, now=NOW, resync_limit=5, push=Panel({1: 'failed', 2: 'deferred'})
        )
        record = await _record(factory)
        assert record['resync_cursor'] is None
        assert sorted(record['resync_retry']) == [1, 2]
        later = Panel({2: 'deferred'})
        await change.reconcile_default_reset_strategy(factory, now=NOW, push=later)
        assert sorted(later.pushed) == [1, 2]
        assert (await _record(factory))['resync_retry'] == [2]
        # The grace subscription expires: it is no longer a candidate and drops out.
        async with factory() as db:
            await db.execute(
                sa.update(Subscription).where(Subscription.id == 2).values(end_date=NOW - timedelta(days=1))
            )
            await db.commit()
        await change.reconcile_default_reset_strategy(factory, now=NOW, push=later)
        assert (await _record(factory))['resync_retry'] == []


async def test_grace_subscription_is_deferred_by_the_real_push(postgres_database, monkeypatch):
    from app.services import subscription_service as module

    class Service:
        is_configured = True
        update_remnawave_user = None

    calls = []

    async def update(_self, db, subscription):
        calls.append(subscription.id)
        return object()

    Service.update_remnawave_user = update
    monkeypatch.setattr(module, 'SubscriptionService', Service)
    async with strategy_db(postgres_database, monkeypatch, default='DAY') as factory:
        async with factory() as db:
            await db.execute(sa.update(Subscription).where(Subscription.id == 1).values(grace_session_open=True))
            await db.commit()
        assert await change.push_through_panel_sync(factory, 1) == 'deferred'
        assert await change.push_through_panel_sync(factory, 2) == 'done'
        assert calls == [2]


async def test_managed_pass_runs_only_when_there_is_a_reason(postgres_database, monkeypatch):
    async with strategy_db(postgres_database, monkeypatch, default='MONTH') as factory:
        first = await change.reconcile_default_reset_strategy(factory, now=NOW, push=Panel())
        assert first['managed_calendars'] == 0  # startup pass: nothing to move
        await _state(factory, 1, strategy='DAY', next_refresh_at=FIRST_OF_MONTH)
        idle = await change.reconcile_default_reset_strategy(factory, now=NOW, push=Panel())
        assert idle['managed_calendars'] == 0  # no kick, no change: the scan is not repeated
        change.kick()
        kicked = await change.reconcile_default_reset_strategy(factory, now=NOW, push=Panel())
        assert kicked['managed_calendars'] == 1
