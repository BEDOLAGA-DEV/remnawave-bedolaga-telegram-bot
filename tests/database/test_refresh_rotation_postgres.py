"""Two refreshes with the same token at once: exactly one rotates, nothing is revoked."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.cabinet.auth import session_lifecycle
from app.cabinet.auth.jwt_handler import create_refresh_token
from app.database.models import CabinetRefreshToken, User
from tests.fixtures.postgres_db import lock_waiter_appeared, postgres_sessions


pytestmark = pytest.mark.postgres
TABLES = [User.__table__, CabinetRefreshToken.__table__]


async def test_concurrent_refresh_rotates_once(postgres_database, monkeypatch):
    monkeypatch.setattr(session_lifecycle.logger, 'info', lambda *a, **k: None)
    async with postgres_sessions(postgres_database, TABLES, count=3) as (setup, first, second):
        user = User(telegram_id=7001, status='active', auth_type='telegram')
        setup.add(user)
        await setup.flush()
        expires_at = datetime.now(UTC) + timedelta(days=7)
        token = create_refresh_token(user.id, expires_at=expires_at)
        setup.add(
            CabinetRefreshToken(
                user_id=user.id, token_hash=hashlib.sha256(token.encode()).hexdigest(), expires_at=expires_at
            )
        )
        await setup.commit()

        user_a = await first.get(User, user.id)
        user_b = await second.get(User, user.id)
        rotated = await session_lifecycle.rotate_refresh_token(first, token, user_a)  # holds the row lock

        racing = asyncio.create_task(session_lifecycle.rotate_refresh_token(second, token, user_b))
        assert await lock_waiter_appeared(setup)
        await first.commit()

        with pytest.raises(session_lifecycle.RefreshTokenRejected) as rejected:
            await racing
        assert 'already rotated' in rejected.value.detail
        await second.rollback()

        row = (await setup.execute(select(CabinetRefreshToken).execution_options(populate_existing=True))).scalar_one()
        assert row.revoked_at is None
        assert row.token_hash == hashlib.sha256(rotated.token.encode()).hexdigest()
        assert row.rotated_at is not None and row.rotated_at.tzinfo is not None


async def test_migration_0147_matches_the_models_on_postgres(postgres_database):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect

    from app.database.models import WebApiTokenTombstone
    from tests.fixtures.postgres_db import postgres_engine

    migration = importlib.import_module('migrations.alembic.versions.0147_session_token_lifecycle')

    def _run(connection):
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            migration.upgrade()
            migration.upgrade()
        inspector = inspect(connection)
        columns = {c['name']: c for c in inspector.get_columns('cabinet_refresh_tokens')}
        assert columns['rotated_at']['type'].timezone is True
        assert columns['previous_token_hash']['type'].length == 255
        assert 'ix_cabinet_refresh_tokens_previous_token_hash' in {
            i['name'] for i in inspector.get_indexes('cabinet_refresh_tokens')
        }
        tombstone = {c['name']: c for c in inspector.get_columns('web_api_token_tombstones')}
        assert tombstone['token_hash']['type'].length == 128
        assert tombstone['created_at']['type'].timezone is True
        assert inspector.get_unique_constraints('web_api_token_tombstones')

    tables = [User.__table__, CabinetRefreshToken.__table__, WebApiTokenTombstone.__table__]
    async with postgres_engine(postgres_database, tables) as engine, engine.begin() as connection:
        await connection.run_sync(_run)
