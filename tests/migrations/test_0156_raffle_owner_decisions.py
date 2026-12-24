"""Миграция 0156: решения владельца по розыгрышам.

Свежая установка (create_all) и цепочка 0153 → 0156 приходят к одной схеме,
повторный upgrade ничего не ломает, текст согласия переносится из розыгрыша
в юридическую страницу, откат отказывается терять зашифрованные анкеты.
"""

import importlib
import json

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.database.models import Base


TABLES = ['raffles', 'raffle_participant_profiles', 'raffle_pd_consent_pages', 'admin_test_payments', 'raffle_pii_keys']
BASE_TABLES = [
    'raffles',
    'raffle_thresholds',
    'raffle_prizes',
    'raffle_payment_awards',
    'raffle_tickets',
    'raffle_draw_entries',
    'raffle_draw_events',
    'raffle_winners',
    'raffle_participant_profiles',
    'raffle_participations',
    'raffle_notification_rules',
    'raffle_notification_log',
    'raffle_annul_requests',
]


def _base():
    return importlib.import_module('migrations.alembic.versions.0153_raffles')


def _migration():
    return importlib.import_module('migrations.alembic.versions.0156_raffle_owner_decisions')


def _referenced(conn) -> None:
    for name in ('users', 'transactions', 'guest_purchases'):
        conn.execute(sa.text(f'CREATE TABLE {name} (id INTEGER PRIMARY KEY)'))


def _run(conn, *steps):
    with Operations.context(MigrationContext.configure(conn)):
        for step in steps:
            step()


def _describe(inspector, table):
    columns = {c['name']: (type(c['type']).__name__, bool(c['nullable'])) for c in inspector.get_columns(table)}
    indexes = {i['name']: (tuple(i['column_names']), bool(i['unique'])) for i in inspector.get_indexes(table)}
    uniques = {tuple(sorted(u['column_names'])) for u in inspector.get_unique_constraints(table)}
    pk = tuple(inspector.get_pk_constraint(table)['constrained_columns'])
    return columns, indexes, uniques, pk


@pytest.fixture
def both(tmp_path):
    fresh = sa.create_engine(f'sqlite:///{tmp_path / "fresh.db"}')
    with fresh.begin() as conn:
        _referenced(conn)
    Base.metadata.create_all(fresh, tables=[Base.metadata.tables[name] for name in {*BASE_TABLES, *TABLES}])
    upgraded = sa.create_engine(f'sqlite:///{tmp_path / "upgraded.db"}')
    with upgraded.begin() as conn:
        _referenced(conn)
        _run(conn, _base().upgrade, _migration().upgrade, _migration().upgrade)
    return sa.inspect(fresh), sa.inspect(upgraded)


@pytest.mark.parametrize('table', TABLES)
def test_schema_matches_models(both, table):
    fresh, upgraded = both
    assert _describe(fresh, table) == _describe(upgraded, table)


def test_consent_text_is_seeded_from_newest_raffle(tmp_path):
    engine = sa.create_engine(f'sqlite:///{tmp_path / "db.db"}')
    with engine.begin() as conn:
        _referenced(conn)
        _run(conn, _base().upgrade)
        for raffle_id, text in ((1, {'ru': 'старый'}), (2, {'ru': '<p>Согласие</p>', 'en': ' '})):
            conn.execute(
                sa.text(
                    'INSERT INTO raffles (id, status, is_published, title_i18n, pd_consent_text_i18n, '
                    'accrual_starts_at, accrual_ends_at, draw_at, timezone, profile_mode, profile_fields, '
                    'one_prize_per_user, carry_over_mode, winner_carry_over_mode, excluded_payment_methods, '
                    "exclude_admins, publish_numbers_after_draw, created_at, updated_at, version) VALUES (:id, 'draft', "
                    "0, '{}', :text, '2030-01-01', '2030-01-02', '2030-01-03', 'UTC', 'none', '{}', 1, 'burn', "
                    "'burn', '[]', 1, 0, '2030-01-01', '2030-01-01', 1)"
                ),
                {'id': raffle_id, 'text': json.dumps(text)},
            )
        _run(conn, _migration().upgrade, _migration().upgrade)
        rows = conn.execute(sa.text('SELECT language, content FROM raffle_pd_consent_pages')).all()
        assert rows == [('ru', '<p>Согласие</p>')]
        row = conn.execute(sa.text('SELECT count_recurrent_payments, max_tickets_per_user FROM raffles')).first()
        assert tuple(row) == (1, None)


def test_downgrade_refuses_encrypted_rows_and_reupgrades(tmp_path):
    engine = sa.create_engine(f'sqlite:///{tmp_path / "db.db"}')
    with engine.begin() as conn:
        _referenced(conn)
        _run(conn, _base().upgrade, _migration().upgrade)
        conn.execute(
            sa.text(
                'INSERT INTO raffle_participant_profiles (user_id, pii_key_id, created_at, updated_at) '
                "VALUES (1, 'abc', '2030-01-01', '2030-01-01')"
            )
        )
        with pytest.raises(RuntimeError, match='encrypted'):
            _run(conn, _migration().downgrade)
        assert 'raffle_pd_consent_pages' in sa.inspect(conn).get_table_names()  # отказ ничего не тронул
        conn.execute(sa.text('DELETE FROM raffle_participant_profiles'))
        _run(conn, _migration().downgrade)
        inspector = sa.inspect(conn)
        assert 'raffle_pd_consent_pages' not in inspector.get_table_names()
        assert 'max_tickets_per_user' not in {c['name'] for c in inspector.get_columns('raffles')}
        _run(conn, _migration().upgrade)
        assert 'raffle_pd_consent_pages' in sa.inspect(conn).get_table_names()


def test_revision_chain():
    migration = _migration()
    assert (migration.revision, migration.down_revision) == ('0156', '0155')


def _pg_state(connection) -> dict:
    inspector = sa.inspect(connection)
    profile = {
        c['name']: getattr(c['type'], 'length', None) for c in inspector.get_columns('raffle_participant_profiles')
    }
    return {
        'last_name': profile.get('last_name'),
        'phone': profile.get('phone'),
        'telegram_username': profile.get('telegram_username'),
        'pii_key_id': 'pii_key_id' in profile,
        'raffle_columns': {c['name'] for c in inspector.get_columns('raffles')},
        'consent_table': 'raffle_pd_consent_pages' in inspector.get_table_names(),
        'new_tables': {'admin_test_payments', 'raffle_pii_keys'} & set(inspector.get_table_names()),
    }


def _pg_step(connection, step: str) -> dict:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_migration(), step)()
    return _pg_state(connection)


@pytest.mark.postgres
async def test_postgres_downgrade_shrinks_and_upgrade_widens(postgres_database):
    from tests.fixtures.postgres_db import postgres_engine

    tables = [Base.metadata.tables[name] for name in ('users', 'transactions', 'guest_purchases', *BASE_TABLES)]
    tables += [Base.metadata.tables[name] for name in ('raffle_pd_consent_pages', 'admin_test_payments', 'raffle_pii_keys')]
    async with postgres_engine(postgres_database, tables) as engine:
        async with engine.begin() as connection:
            down = await connection.run_sync(_pg_step, 'downgrade')
            up = await connection.run_sync(_pg_step, 'upgrade')
            again = await connection.run_sync(_pg_step, 'upgrade')
    assert (down['last_name'], down['phone'], down['telegram_username']) == (64, 16, 32)
    assert not down['pii_key_id'] and not down['consent_table']
    assert 'max_tickets_per_user' not in down['raffle_columns']
    assert (up['last_name'], up['phone'], up['telegram_username']) == (512, 512, 512)
    assert up['pii_key_id'] and up['consent_table'] and not down['new_tables']
    assert up['new_tables'] == {'admin_test_payments', 'raffle_pii_keys'}
    assert {'count_recurrent_payments', 'max_tickets_per_user', 'unpublished_at', 'accrual_gaps'} <= up[
        'raffle_columns'
    ]
    assert again == up
