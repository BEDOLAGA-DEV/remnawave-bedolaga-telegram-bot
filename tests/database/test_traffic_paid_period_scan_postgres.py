"""MONTH_PAID_PERIOD classic reset on PostgreSQL: the panel read holds no row locks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import Base, Subscription, Tariff, User
from app.services.traffic_paid_period import PaidPeriodResetScan
from tests.fixtures.postgres_db import postgres_engine


pytestmark = pytest.mark.postgres
PAID = datetime(2026, 11, 9, 15, 30, tzinfo=UTC)
BOUNDARY = datetime(2026, 12, 9, 15, 30, tzinfo=UTC)


async def test_panel_read_holds_no_row_locks_and_marker_is_durable(postgres_database, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda _self: True)
    async with postgres_engine(postgres_database, list(Base.metadata.sorted_tables)) as engine:
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with factory() as db:
            db.add(Tariff(id=7, name='Paid', traffic_reset_mode='MONTH_PAID_PERIOD', traffic_limit_gb=200))
            db.add(User(id=1, telegram_id=1, status='active'))
            await db.flush()
            db.add(
                Subscription(
                    id=1,
                    user_id=1,
                    tariff_id=7,
                    status='active',
                    is_trial=False,
                    traffic_limit_gb=200,
                    traffic_used_gb=150.0,
                    remnawave_id=1001,
                    start_date=PAID,
                    end_date=PAID + timedelta(days=360),
                    traffic_cycle_anchor_at=PAID,
                    last_paid_reset_boundary_at=PAID,
                )
            )
            await db.commit()

        locked_during_read = []

        class Panel:
            resets = 0

            async def get_user_by_id(self, user_id):
                async with factory() as other:
                    # NOWAIT fails at once if the scan held either row.
                    await other.execute(sa.select(User.id).where(User.id == 1).with_for_update(nowait=True))
                    await other.execute(
                        sa.select(Subscription.id).where(Subscription.id == 1).with_for_update(nowait=True)
                    )
                    locked_during_read.append(True)
                    await other.rollback()
                return SimpleNamespace(
                    id=user_id,
                    last_traffic_reset_at=PAID + timedelta(hours=1),
                    last_traffic_reset_at_known=True,
                    created_at=PAID - timedelta(days=100),
                )

            async def reset_user_traffic(self, user_id, *, enrich=True):
                self.resets += 1
                return SimpleNamespace(used_traffic_bytes=0)

        panel = Panel()
        assert await PaidPeriodResetScan().run(factory, panel, now=BOUNDARY + timedelta(minutes=5)) == 1
        assert locked_during_read == [True]
        assert panel.resets == 1
        async with factory() as db:
            row = await db.get(Subscription, 1)
            assert row.last_paid_reset_boundary_at == BOUNDARY
            assert row.traffic_used_gb == 0
        # A restarted scan does not ask the panel again for the same boundary.
        assert await PaidPeriodResetScan().run(factory, panel, now=BOUNDARY + timedelta(minutes=10)) == 0
        assert locked_during_read == [True]
