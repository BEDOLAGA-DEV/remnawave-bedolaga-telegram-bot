import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


def _migration():
    return importlib.import_module('migrations.alembic.versions.0152_session_token_lifecycle')


def test_0152_sqlite_upgrade_is_idempotent_and_reversible():
    engine = create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        connection.execute(
            text(
                'CREATE TABLE cabinet_refresh_tokens (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, '
                'token_hash VARCHAR(255) NOT NULL, expires_at TIMESTAMP NOT NULL, revoked_at TIMESTAMP)'
            )
        )
        connection.execute(
            text(
                "INSERT INTO cabinet_refresh_tokens (id, user_id, token_hash, expires_at) VALUES (1, 1, 'h', '2030-01-01')"
            )
        )
        migration = _migration()
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()
            inspector = inspect(connection)
            columns = {c['name'] for c in inspector.get_columns('cabinet_refresh_tokens')}
            assert {'previous_token_hash', 'rotated_at'} <= columns
            assert 'ix_cabinet_refresh_tokens_previous_token_hash' in {
                i['name'] for i in inspector.get_indexes('cabinet_refresh_tokens')
            }
            assert 'web_api_token_tombstones' in inspector.get_table_names()

            migration.downgrade()
            inspector = inspect(connection)
            assert 'web_api_token_tombstones' not in inspector.get_table_names()
            assert 'previous_token_hash' not in {c['name'] for c in inspector.get_columns('cabinet_refresh_tokens')}
            migration.upgrade()
        assert connection.scalar(text('SELECT token_hash FROM cabinet_refresh_tokens')) == 'h'
    engine.dispose()


def test_0152_chains_after_0151():
    migration = _migration()
    assert (migration.revision, migration.down_revision) == ('0152', '0151')
