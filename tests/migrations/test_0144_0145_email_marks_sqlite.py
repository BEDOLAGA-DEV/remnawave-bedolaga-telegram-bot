"""0144 и 0145 на SQLite: счётчик входов и снятие отметки с адресов, отмеченных без письма."""

import importlib
from datetime import UTC, datetime, timedelta

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


T0 = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat(sep=' ') if moment else None


def _migration(name: str):
    return importlib.import_module(f'migrations.alembic.versions.{name}')


def test_auth_version_column_is_added_once_with_zero_for_existing_rows():
    engine = create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))
        connection.execute(text('INSERT INTO users (id) VALUES (1)'))
        migration = _migration('0144_users_cabinet_auth_version')
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()
            assert connection.scalar(text('SELECT cabinet_auth_version FROM users WHERE id = 1')) == 0
            migration.downgrade()
            assert 'cabinet_auth_version' not in {c['name'] for c in inspect(connection).get_columns('users')}
            migration.upgrade()
        assert connection.scalar(text('SELECT cabinet_auth_version FROM users')) == 0
    engine.dispose()


USERS = [
    # id, auth_type, source, created_at, email_verified_at, expected source after 0145
    (1, 'email', 'cabinet', T0 + timedelta(minutes=1), T0 + timedelta(minutes=1), None),
    (2, 'email', 'cabinet', T0 - timedelta(days=90), T0 - timedelta(days=89), 'cabinet'),
    (3, 'email', 'cabinet', T0 - timedelta(days=90), T0 + timedelta(minutes=3), None),
    (4, 'telegram', 'cabinet', T0 - timedelta(days=90), T0 - timedelta(days=80), None),
    (5, 'telegram', 'oauth_google', T0 - timedelta(days=90), T0 - timedelta(days=80), 'oauth_google'),
    (6, 'email', 'cabinet', T0 - timedelta(days=90), T0 - timedelta(days=90), 'cabinet'),
    (7, 'email', 'cabinet', T0 + timedelta(minutes=1), T0 + timedelta(days=30), 'cabinet'),
    (8, 'email', 'oauth_vk', T0 + timedelta(minutes=1), T0 + timedelta(minutes=1), 'oauth_vk'),
    (9, 'telegram', None, T0, None, None),
]
PURCHASES = [
    # user_id, created_at, paid_at, delivered_at
    (1, T0, T0 + timedelta(seconds=30), T0 + timedelta(minutes=1)),
    (2, T0, T0 + timedelta(seconds=30), T0 + timedelta(minutes=1)),
    (3, T0, T0 + timedelta(seconds=30), T0 + timedelta(minutes=1)),
    (7, T0, T0 + timedelta(seconds=30), T0 + timedelta(minutes=1)),
    (8, T0, T0 + timedelta(seconds=30), T0 + timedelta(minutes=1)),
]


def _seed(connection) -> None:
    connection.execute(
        text(
            'CREATE TABLE users (id INTEGER PRIMARY KEY, auth_type VARCHAR(20), email VARCHAR(255), '
            'email_verified BOOLEAN, email_verification_source VARCHAR(32), created_at DATETIME, '
            'email_verified_at DATETIME)'
        )
    )
    connection.execute(
        text(
            'CREATE TABLE guest_purchases (id INTEGER PRIMARY KEY, user_id INTEGER, created_at DATETIME, '
            'paid_at DATETIME, delivered_at DATETIME)'
        )
    )
    for user_id, auth_type, source, created_at, verified_at, _expected in USERS:
        connection.execute(
            text(
                'INSERT INTO users (id, auth_type, email, email_verified, email_verification_source, created_at, '
                'email_verified_at) VALUES (:id, :auth_type, :email, 1, :source, :created_at, :verified_at)'
            ),
            {
                'id': user_id,
                'auth_type': auth_type,
                'email': f'user{user_id}@example.com',
                'source': source,
                'created_at': _iso(created_at),
                'verified_at': _iso(verified_at),
            },
        )
    for user_id, created_at, paid_at, delivered_at in PURCHASES:
        connection.execute(
            text(
                'INSERT INTO guest_purchases (user_id, created_at, paid_at, delivered_at) '
                'VALUES (:user_id, :created_at, :paid_at, :delivered_at)'
            ),
            {
                'user_id': user_id,
                'created_at': _iso(created_at),
                'paid_at': _iso(paid_at),
                'delivered_at': _iso(delivered_at),
            },
        )


def test_marks_set_without_a_letter_are_cleared_and_others_kept():
    engine = create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        _seed(connection)
        migration = _migration('0145_unproven_legacy_email_marks')
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()
            migration.downgrade()
        sources = dict(connection.execute(text('SELECT id, email_verification_source FROM users')).fetchall())
        verified = {row[0] for row in connection.execute(text('SELECT id FROM users WHERE email_verified = 1'))}
    engine.dispose()

    assert sources == {user_id: expected for user_id, *_rest, expected in USERS}
    assert verified == {row[0] for row in USERS}, 'вход по адресу остаётся: снимается только источник отметки'


def test_runs_without_purchases_table():
    engine = create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        connection.execute(
            text(
                'CREATE TABLE users (id INTEGER PRIMARY KEY, auth_type VARCHAR(20), email_verification_source VARCHAR(32))'
            )
        )
        connection.execute(text("INSERT INTO users VALUES (1, 'telegram', 'cabinet'), (2, 'email', 'cabinet')"))
        migration = _migration('0145_unproven_legacy_email_marks')
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        sources = dict(connection.execute(text('SELECT id, email_verification_source FROM users')).fetchall())
    engine.dispose()

    assert sources == {1: None, 2: 'cabinet'}
