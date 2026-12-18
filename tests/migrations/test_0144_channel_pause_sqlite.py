import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


def _columns(connection) -> set[str]:
    return {column['name'] for column in inspect(connection).get_columns('subscriptions')}


def test_channel_pause_and_panel_disable_sqlite_upgrade_downgrade():
    engine = create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE subscriptions (id INTEGER PRIMARY KEY, status VARCHAR(20))'))
        connection.execute(text("INSERT INTO subscriptions (id, status) VALUES (1, 'disabled'), (2, 'active')"))
        channel_pause = importlib.import_module('migrations.alembic.versions.0144_subscription_channel_pause')
        panel_disable = importlib.import_module('migrations.alembic.versions.0145_subscription_panel_disable')
        with Operations.context(MigrationContext.configure(connection)):
            channel_pause.upgrade()
            panel_disable.upgrade()
            assert {'channel_paused_at', 'panel_disabled_at'} <= _columns(connection)
            rows = dict(connection.execute(text('SELECT id, channel_paused_at FROM subscriptions')).all())
            assert rows[1] is not None
            assert rows[2] is None

            # Idempotent re-run.
            channel_pause.upgrade()
            panel_disable.upgrade()

            panel_disable.downgrade()
            channel_pause.downgrade()
            assert not ({'channel_paused_at', 'panel_disabled_at'} & _columns(connection))

            channel_pause.upgrade()
            panel_disable.upgrade()
        assert connection.scalar(text('SELECT COUNT(*) FROM subscriptions')) == 2
    engine.dispose()
