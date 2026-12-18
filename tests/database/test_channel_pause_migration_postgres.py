"""0144: existing DISABLED subscriptions keep being lifted by a channel return, once.

Who disabled an existing subscription is unknown, and until 0144 re-subscribing
lifted every DISABLED one. A channel pause in progress at upgrade time must still
end when the user comes back, so existing DISABLED rows get the mark; nothing else
does, and a repeated upgrade does not re-mark anything.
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


async def test_channel_pause_migration_marks_only_existing_disabled(postgres_database):
    migration = _load('0144_subscription_channel_pause.py')
    async with postgres_engine(postgres_database, list(Base.metadata.sorted_tables)) as engine:
        async with engine.begin() as conn:

            def exercise(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    expiry = datetime.now(UTC) + timedelta(days=30)
                    sync.execute(User.__table__.insert().values(id=1, balance_kopeks=0))
                    for sub_id, status in [(1, 'disabled'), (2, 'active'), (3, 'expired')]:
                        sync.execute(
                            Subscription.__table__.insert().values(
                                id=sub_id, user_id=1, status=status, end_date=expiry, remnawave_short_id=f's{sub_id}'
                            )
                        )
                    # Fresh databases get the column from metadata (create_all + stamp head).
                    migration.upgrade()
                    marks = sa.select(Subscription.id, Subscription.channel_paused_at).order_by(Subscription.id)
                    assert [mark for _, mark in sync.execute(marks)] == [None, None, None]

                    migration.downgrade()
                    assert 'channel_paused_at' not in {c['name'] for c in sa.inspect(sync).get_columns('subscriptions')}
                    migration.upgrade()
                    marked = {sub_id: mark is not None for sub_id, mark in sync.execute(marks)}
                    assert marked == {1: True, 2: False, 3: False}

                    # A repeated upgrade must not re-mark a subscription disabled later.
                    sync.execute(sa.update(Subscription).values(channel_paused_at=None))
                    migration.upgrade()
                    assert [mark for _, mark in sync.execute(marks)] == [None, None, None]

            await conn.run_sync(exercise)
