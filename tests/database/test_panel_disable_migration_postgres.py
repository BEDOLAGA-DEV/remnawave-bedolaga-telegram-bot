"""0145: the panel-disable mark starts empty and the upgrade is repeatable.

Who disabled an existing subscription is unknown, so nothing is marked: only
panel disables reported after the upgrade are told apart.
"""

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.database.models import Base, Subscription, User
from tests.database.test_retired_gateway_migration_postgres import _load
from tests.fixtures.postgres_db import postgres_engine


pytestmark = pytest.mark.postgres


def _columns(sync) -> set[str]:
    return {column['name'] for column in sa.inspect(sync).get_columns('subscriptions')}


async def test_panel_disable_migration_adds_an_empty_mark(postgres_database):
    migration = _load('0145_subscription_panel_disable.py')
    async with postgres_engine(postgres_database, list(Base.metadata.sorted_tables)) as engine:
        async with engine.begin() as conn:

            def exercise(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    expiry = datetime.now(UTC) + timedelta(days=30)
                    sync.execute(User.__table__.insert().values(id=1, balance_kopeks=0))
                    for sub_id, status in [(1, 'disabled'), (2, 'active')]:
                        sync.execute(
                            Subscription.__table__.insert().values(
                                id=sub_id, user_id=1, status=status, end_date=expiry, remnawave_short_id=f's{sub_id}'
                            )
                        )
                    # Fresh databases get the column from metadata (create_all + stamp head).
                    migration.upgrade()
                    assert 'panel_disabled_at' in _columns(sync)

                    migration.downgrade()
                    assert 'panel_disabled_at' not in _columns(sync)
                    migration.upgrade()
                    marks = sa.select(Subscription.panel_disabled_at).order_by(Subscription.id)
                    assert list(sync.execute(marks).scalars()) == [None, None]

                    migration.upgrade()
                    assert list(sync.execute(marks).scalars()) == [None, None]

            await conn.run_sync(exercise)
