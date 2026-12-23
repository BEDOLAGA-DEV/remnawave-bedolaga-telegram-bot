"""The admin card shows the bot's managed accounting usage, not the raw panel counter."""

from datetime import UTC, datetime, timedelta

import pytest

from app.database.models import Subscription
from tests.services.test_traffic_accounting_counter_reset import GB, seed
from tests.services.test_traffic_accounting_store import database


async def test_admin_card_reports_accounting_usage_for_managed(monkeypatch):
    from app.cabinet.routes.admin_users import _build_subscription_info_async
    from app.config import settings

    monkeypatch.setattr(settings, 'PLATEGA_RECURRENT_ENABLED', False)
    async with database(monkeypatch) as db:
        refresh = datetime.now(UTC) + timedelta(days=20)
        await seed(db, used=68 * GB, lifetime=68 * GB, next_refresh_at=refresh)
        from sqlalchemy import update

        from app.database.models import TrafficAllowance

        await db.execute(update(TrafficAllowance).values(remaining_bytes=int(41.1 * GB)))
        await db.commit()
        sub = await db.get(Subscription, 1)
        info = await _build_subscription_info_async(db, sub)
        assert info.traffic_accounting_mode == 'managed'
        assert info.traffic_used_gb == pytest.approx(18.9, abs=0.01)
        assert info.traffic_remaining_gb == pytest.approx(41.1, abs=0.01)
        assert info.traffic_limit_gb == 60
        assert info.next_traffic_refresh_at.replace(tzinfo=UTC) == refresh
