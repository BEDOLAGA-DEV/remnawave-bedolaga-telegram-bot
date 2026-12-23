"""СБП-автопродление Platega держит строку Subscription под FOR UPDATE.

Продление — read-modify-write ``end_date``: без лока конкурентное продление
(ручное или другой коллбек) теряло бы одно из двух. SQLite ``FOR UPDATE``
игнорирует, поэтому проверка идёт на PostgreSQL.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.database.crud import platega_subscription as sub_crud
from app.database.models import Base, Subscription, User
from tests.fixtures.postgres_db import postgres_sessions


pytestmark = pytest.mark.postgres


async def test_sbp_renewal_holds_subscription_row_lock_before_extending(postgres_database, monkeypatch):
    from app.services import grace_access_echo
    from app.services.payment.platega import PlategaPaymentMixin
    from app.services.subscription_service import SubscriptionService

    monkeypatch.setattr('app.services.payhot_recurrent_guard.require_no_payhot', AsyncMock())
    monkeypatch.setattr(SubscriptionService, 'update_remnawave_user', AsyncMock(return_value=None))

    class Svc(PlategaPaymentMixin):
        """Без атрибута bot: уведомления в Telegram не отправляются."""

    async with postgres_sessions(postgres_database, list(Base.metadata.sorted_tables)) as (db, other):
        end0 = datetime.now(UTC) + timedelta(days=2)
        db.add(User(id=1, email='payer@example.com'))
        await db.flush()
        db.add(Subscription(id=1, user_id=1, end_date=end0, status='active'))
        await db.commit()
        await sub_crud.create_platega_subscription(
            db,
            user_id=1,
            subscription_id=1,
            tariff_id=None,
            interval=3,
            charge_days=30,
            amount_kopeks=19900,
            redirect_url=None,
            platega_subscription_id='ps-pg-lock',
            status='ACTIVE',
        )

        lock_observed: list[bool] = []
        real_undo = grace_access_echo.undo_grace_overlay_echo

        async def probe_then_undo(session, subscription):
            # Вызывается перед extend_subscription: строка уже должна быть под локом.
            try:
                await other.scalar(select(Subscription.id).where(Subscription.id == 1).with_for_update(nowait=True))
                lock_observed.append(False)
            except DBAPIError:
                lock_observed.append(True)
            await other.rollback()
            return await real_undo(session, subscription)

        monkeypatch.setattr(grace_access_echo, 'undo_grace_overlay_echo', probe_then_undo)

        await Svc().process_platega_subscription_callback(
            db, {'Status': 'CONFIRMED', 'Id': 'charge-pg-lock', 'SubscriptionId': 'ps-pg-lock'}
        )

        assert lock_observed == [True]
        stored = await other.get(Subscription, 1, populate_existing=True)
        assert stored.end_date >= end0 + timedelta(days=29)
