"""Миграция 0153: свежая установка (create_all) и обновлённая приходят к одной схеме.

Модели розыгрышей с тех пор дополнила 0156, поэтому «обновлённая» база — это
0153 + 0156 (отдельные проверки 0156 — в ``test_0156_raffle_owner_decisions``).

Плюс идемпотентность (повторный upgrade) и обратимость. Частичные уникальные
индексы побед проверяются по условию WHERE в SQLite.
"""

import importlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.database.models import Base


TABLES = [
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


def _migration():
    return importlib.import_module('migrations.alembic.versions.0153_raffles')


def _followup():
    return importlib.import_module('migrations.alembic.versions.0156_raffle_owner_decisions')


def _partial_refunds():
    return importlib.import_module('migrations.alembic.versions.0158_partial_refund_shares')


def _referenced(conn) -> None:
    for name in ('users', 'transactions', 'guest_purchases'):
        conn.execute(sa.text(f'CREATE TABLE {name} (id INTEGER PRIMARY KEY)'))


def _fresh(path):
    engine = sa.create_engine(f'sqlite:///{path}')
    with engine.begin() as conn:
        _referenced(conn)
    Base.metadata.create_all(engine, tables=[Base.metadata.tables[name] for name in TABLES])
    return engine


def _upgraded(path, times=1):
    engine = sa.create_engine(f'sqlite:///{path}')
    with engine.begin() as conn:
        _referenced(conn)
        with Operations.context(MigrationContext.configure(conn)):
            for _ in range(times):
                _migration().upgrade()
                _followup().upgrade()
                _partial_refunds().upgrade()
    return engine


def _describe(inspector, table):
    columns = {c['name']: (type(c['type']).__name__, bool(c['nullable'])) for c in inspector.get_columns(table)}
    indexes = {
        i['name']: (
            tuple(i['column_names']),
            bool(i['unique']),
            str((i.get('dialect_options') or {}).get('sqlite_where')),
        )
        for i in inspector.get_indexes(table)
    }
    uniques = {tuple(sorted(u['column_names'])) for u in inspector.get_unique_constraints(table)}
    fks = {
        (tuple(fk['constrained_columns']), fk['referred_table'], (fk.get('options') or {}).get('ondelete'))
        for fk in inspector.get_foreign_keys(table)
    }
    pk = tuple(inspector.get_pk_constraint(table)['constrained_columns'])
    checks = {c['name'] for c in inspector.get_check_constraints(table)}
    return columns, indexes, uniques, fks, pk, checks


@pytest.fixture
def both(tmp_path):
    fresh = sa.inspect(_fresh(tmp_path / 'fresh.db'))
    upgraded = sa.inspect(_upgraded(tmp_path / 'upgraded.db', times=2))
    return fresh, upgraded


@pytest.mark.parametrize('table', TABLES)
def test_schema_matches_models(both, table):
    fresh, upgraded = both
    assert _describe(fresh, table) == _describe(upgraded, table)


def test_partial_winner_indexes_have_where_clause(both):
    _, upgraded = both
    indexes = {i['name']: i for i in upgraded.get_indexes('raffle_winners')}
    for name in (
        'uq_raffle_winners_confirmed_ticket',
        'uq_raffle_winners_confirmed_slot',
        'uq_raffle_winners_confirmed_user',
    ):
        assert indexes[name]['unique']
        assert 'confirmed' in str(indexes[name]['dialect_options']['sqlite_where'])


def test_downgrade_and_reupgrade(tmp_path):
    engine = _upgraded(tmp_path / 'db.db')
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        _partial_refunds().downgrade()
        _followup().downgrade()
        _migration().downgrade()
        assert not set(TABLES) & set(sa.inspect(conn).get_table_names())
        _migration().upgrade()
        assert set(TABLES) <= set(sa.inspect(conn).get_table_names())


def test_revision_chain():
    migration = _migration()
    assert (migration.revision, migration.down_revision) == ('0153', '0152')
