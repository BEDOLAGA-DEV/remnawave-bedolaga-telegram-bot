"""Отметка о полученном триале на настоящем PostgreSQL.

SQLite не держит ``FOR UPDATE`` и иначе хранит время, поэтому здесь:
две одновременные активации триала одного человека выдают ровно один триал,
а миграция 0146 даёт ту же колонку, что и свежая установка (``create_all`` +
``stamp head``), и заполняет её по существующим триалам.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.cabinet.routes.subscription_modules import purchase
from app.config import settings
from app.database.crud.subscription import activate_pending_trial_subscription, create_pending_trial_subscription
from app.database.models import Base, Subscription, User
from tests.database.test_retired_gateway_migration_postgres import _load
from tests.fixtures.postgres_db import postgres_engine


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)

COLUMN_SQL = sa.text(
    'SELECT data_type, is_nullable FROM information_schema.columns '
    "WHERE table_name = 'users' AND column_name = 'trial_used_at'"
)


async def test_parallel_trial_activations_grant_one_trial(postgres_database, monkeypatch):
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 3)
    monkeypatch.setattr(settings, 'TRIAL_PAYMENT_ENABLED', False)
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'none')
    monkeypatch.setattr(settings, 'TRIAL_TARIFF_ID', 0)
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False)
    monkeypatch.setattr('app.database.crud.tariff.get_trial_tariff', AsyncMock(return_value=None))
    monkeypatch.setattr('app.database.crud.server_squad.get_random_trial_squad_uuid', AsyncMock(return_value=None))
    monkeypatch.setattr('app.database.crud.server_squad.get_effective_tariff_squad_uuids', AsyncMock(return_value=[]))
    monkeypatch.setattr('app.services.yandex_offline_conv_service.store_cid_and_fire_trial', AsyncMock())
    monkeypatch.setattr(purchase, 'SubscriptionService', lambda: SimpleNamespace(is_configured=False))

    # Обе активации проходят первичную проверку раньше, чем любая из них
    # что-то запишет: это и есть окно, в котором раньше выдавались два триала.
    both_checked = asyncio.Barrier(2)

    async def squads_check(_db):
        await both_checked.wait()

    monkeypatch.setattr('app.services.checkout_squad_validation.validate_trial_checkout_squads', squads_check)

    async with postgres_engine(postgres_database, TABLES) as engine:
        maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with maker() as db:
            db.add(User(id=1, telegram_id=101, first_name='T', status='active', language='ru', balance_kopeks=0))
            await db.commit()

        async def activate():
            async with maker() as db:
                user = await db.get(User, 1)
                try:
                    await purchase.activate_trial(None, user, db)
                except HTTPException as error:
                    return error.status_code, error.detail
                return 200, None

        outcomes = await asyncio.wait_for(asyncio.gather(activate(), activate()), timeout=30)

        assert sorted(outcomes, key=lambda item: item[0]) == [(200, None), (400, 'Trial already used')]
        async with maker() as db:
            subscriptions = (await db.scalars(select(Subscription))).all()
            assert len(subscriptions) == 1
            assert subscriptions[0].is_trial
            assert (await db.get(User, 1)).trial_used_at is not None


async def test_parallel_payment_activations_activate_paid_trial_once(postgres_database):
    async with postgres_engine(postgres_database, TABLES) as engine:
        maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with maker() as db:
            db.add(User(id=1, telegram_id=101, first_name='T', status='active', language='ru', balance_kopeks=0))
            await db.commit()
            pending = await create_pending_trial_subscription(db, 1, duration_days=3)
            pending_id = pending.id

        # Оба обработчика платежа успевают прочитать ещё не активированную
        # подписку, прежде чем любой из них её изменит.
        both_read = asyncio.Barrier(2)

        async def activate():
            async with maker() as db:
                original_execute = db.execute
                calls = 0

                async def execute(*args, **kwargs):
                    nonlocal calls
                    result = await original_execute(*args, **kwargs)
                    calls += 1
                    if calls == 1:
                        await both_read.wait()
                    return result

                db.execute = execute
                return await activate_pending_trial_subscription(db, pending_id, 1)

        results = await asyncio.wait_for(asyncio.gather(activate(), activate()), timeout=30)

        assert sorted(result is None for result in results) == [False, True]
        async with maker() as db:
            assert (await db.get(User, 1)).trial_used_at is not None


async def test_migration_matches_fresh_schema_and_backfills(postgres_database):
    migration = _load('0146_users_trial_used_at.py')
    async with postgres_engine(postgres_database, TABLES) as engine:
        async with engine.connect() as connection:

            def exercise(sync):
                fresh = sync.execute(COLUMN_SQL).one()
                assert tuple(fresh) == ('timestamp with time zone', 'YES')

                with Operations.context(MigrationContext.configure(sync)):
                    migration.downgrade()
                    assert sync.execute(COLUMN_SQL).first() is None

                    for uid in (1, 2, 3):
                        sync.execute(
                            User.__table__.insert().values(
                                id=uid, telegram_id=100 + uid, balance_kopeks=0, has_had_paid_subscription=uid == 3
                            )
                        )
                    rows = [
                        (1, 1, True, 'expired', datetime(2026, 1, 1, 10, tzinfo=UTC)),
                        (2, 1, True, 'expired', datetime(2026, 3, 1, 10, tzinfo=UTC)),
                        (3, 2, True, 'pending', datetime(2026, 2, 1, 10, tzinfo=UTC)),
                        (4, 3, False, 'active', datetime(2026, 2, 1, 10, tzinfo=UTC)),
                    ]
                    for sid, uid, is_trial, status, start in rows:
                        sync.execute(
                            Subscription.__table__.insert().values(
                                id=sid,
                                user_id=uid,
                                is_trial=is_trial,
                                status=status,
                                start_date=start,
                                end_date=start,
                                remnawave_short_id=f'm{sid}',
                            )
                        )

                    migration.upgrade()
                    migration.upgrade()

                assert tuple(sync.execute(COLUMN_SQL).one()) == tuple(fresh)
                marks = dict(sync.execute(sa.text('SELECT id, trial_used_at FROM users ORDER BY id')).all())
                assert marks == {1: datetime(2026, 3, 1, 10, tzinfo=UTC), 2: None, 3: None}

            await connection.run_sync(exercise)
            # Схема общая для всего прогона: DDL откатывается вместе с транзакцией.
            await connection.rollback()
