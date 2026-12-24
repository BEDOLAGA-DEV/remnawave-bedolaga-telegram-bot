"""Default reset strategy change on PostgreSQL: FOR UPDATE OF states only, inherited subscriptions only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import Base, Subscription, Tariff, TrafficAccountingState, User
from app.services.traffic_accounting import Allowance, TrafficAccount
from app.services.traffic_accounting_store import initialize_account
from app.services.traffic_reset_strategy_change import apply_default_reset_strategy_change
from tests.fixtures.postgres_db import postgres_engine


pytestmark = pytest.mark.postgres
NOW = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)
PAID = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
OLD_MARKER = datetime(2026, 6, 5, 9, 0, tzinfo=UTC)
FIRST_OF_MONTH = datetime(2027, 2, 1, 0, 20, tzinfo=UTC)


async def test_strategy_change_moves_inherited_subscriptions_in_batches(postgres_database, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH')
    async with postgres_engine(postgres_database, list(Base.metadata.sorted_tables)) as engine:
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with factory() as db:
            db.add(Tariff(id=1, name='Inherits', traffic_reset_mode=None, traffic_limit_gb=100))
            db.add(Tariff(id=2, name='Own', traffic_reset_mode='MONTH', traffic_limit_gb=100))
            for index in (1, 2, 3):
                db.add(User(id=index, telegram_id=index, status='active'))
            await db.flush()
            for index, tariff_id in ((1, None), (2, 1), (3, 2)):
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
            await db.flush()
            for index in (1, 2, 3):
                state = await initialize_account(
                    db,
                    index,
                    TrafficAccount(f'p{index}', 0, 0, (Allowance('base:x', 1, FIRST_OF_MONTH, 1),)),
                    strategy='MONTH',
                    timezone='UTC',
                    anchor=datetime(2026, 1, 1, tzinfo=UTC),
                    next_refresh_at=FIRST_OF_MONTH,
                )
                state.phase = 'ready'
            await db.commit()

        monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'MONTH_PAID_PERIOD')
        async with factory() as blocker:
            # A purchase holds user 1's row: the change never locks users (the state
            # batch is FOR UPDATE OF accounting states), so it must not wait for it.
            await blocker.execute(sa.select(User.id).where(User.id == 1).with_for_update())
            result = await apply_default_reset_strategy_change(
                'MONTH', 'MONTH_PAID_PERIOD', session_factory=factory, now=NOW, batch=1
            )
            await blocker.rollback()
        assert result == {'legacy_markers': 2, 'managed_calendars': 2}

        async with factory() as db:
            markers = dict(
                (await db.execute(sa.select(Subscription.id, Subscription.last_paid_reset_boundary_at))).all()
            )
            strategies = dict(
                (
                    await db.execute(
                        sa.select(TrafficAccountingState.subscription_id, TrafficAccountingState.business_strategy)
                    )
                ).all()
            )
        assert markers == {1: None, 2: None, 3: OLD_MARKER}
        assert strategies == {1: 'MONTH_PAID_PERIOD', 2: 'MONTH_PAID_PERIOD', 3: 'MONTH'}
