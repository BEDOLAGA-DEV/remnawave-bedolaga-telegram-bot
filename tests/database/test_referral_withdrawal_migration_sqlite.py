"""Миграция 0148 на SQLite: обновлённая установка приходит к схеме свежей.

Свежая база создаётся по модели (``create_all``), обновлённая — миграцией поверх
рукописного DDL «до 0148». Сверяются только колонки и индексы, которые заводит
сама ревизия: прежние колонки описаны фикстурой и о миграции не говорят.
Внешние ключи на SQLite миграция не создаёт (нет ALTER TABLE ADD CONSTRAINT) —
их сверка идёт на PostgreSQL (test_referral_withdrawal_postgres.py).

Несколько заявок одного пользователя в ожидании: ранняя остаётся, поздние
отклоняются с комментарием, удержанная сумма (бывает только при повторном
прогоне) возвращается на баланс, индекс создаётся.

Откат возвращает удержание заявок в ожидании на баланс: код без удержания
списывает сумму при одобрении, и без возврата она списалась бы дважды.
"""

from __future__ import annotations

import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.database.models import Base
from tests.database.test_retired_gateway_migration_postgres import _load


ADDED = {
    'withdrawal_requests': ('held_amount_kopeks', 'hold_transaction_id', 'release_transaction_id'),
    'referral_earnings': ('source_transaction_id', 'reversed_at', 'reversal_reason'),
    'transactions': ('disputed_at', 'dispute_reason'),
}
ADDED_INDEXES = {
    'withdrawal_requests': 'uq_withdrawal_requests_user_pending',
    'referral_earnings': 'ix_referral_earnings_source_transaction_id',
}

DUPLICATE_COMMENT = 'Дубль заявки (автоматически при обновлении)'

_BEFORE_DDL = (
    'CREATE TABLE users (id INTEGER PRIMARY KEY, balance_kopeks INTEGER NOT NULL DEFAULT 0)',
    (
        'CREATE TABLE transactions (id INTEGER PRIMARY KEY, user_id INTEGER, type VARCHAR(50),'
        ' amount_kopeks INTEGER, description TEXT, is_completed BOOLEAN, created_at TIMESTAMP,'
        ' completed_at TIMESTAMP)'
    ),
    (
        'CREATE TABLE referral_earnings (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,'
        ' referral_id INTEGER NOT NULL, amount_kopeks INTEGER NOT NULL, reason VARCHAR(100) NOT NULL,'
        ' referral_transaction_id INTEGER, created_at TIMESTAMP)'
    ),
    (
        'CREATE TABLE withdrawal_requests (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,'
        " amount_kopeks INTEGER NOT NULL, status VARCHAR(50) NOT NULL DEFAULT 'pending', created_at TIMESTAMP,"
        ' processed_at TIMESTAMP, admin_comment TEXT)'
    ),
)


def _run(engine, step: str) -> None:
    migration = _load('0148_referral_withdrawal_integrity.py')
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        getattr(migration, step)()


def _shape(inspector, table: str) -> dict[str, tuple[str, bool]]:
    return {c['name']: (str(c['type']).upper(), bool(c['nullable'])) for c in inspector.get_columns(table)}


def _indexes(inspector, table: str) -> dict[str, bool]:
    return {i['name']: bool(i['unique']) for i in inspector.get_indexes(table)}


@pytest.fixture
def fresh(tmp_path: pathlib.Path):
    engine = sa.create_engine(f'sqlite:///{tmp_path / "fresh.db"}')
    Base.metadata.create_all(engine, tables=[Base.metadata.tables[name] for name in ('users', *ADDED)])
    yield engine
    engine.dispose()


@pytest.fixture
def before(tmp_path: pathlib.Path):
    engine = sa.create_engine(f'sqlite:///{tmp_path / "upgraded.db"}')
    with engine.begin() as conn:
        for ddl in _BEFORE_DDL:
            conn.execute(sa.text(ddl))
    yield engine
    engine.dispose()


@pytest.fixture
def upgraded(before):
    _run(before, 'upgrade')
    _run(before, 'upgrade')  # повторный прогон ничего не ломает
    return before


def _requests(engine) -> dict[int, tuple]:
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                'SELECT id, status, admin_comment, processed_at IS NOT NULL, release_transaction_id'
                ' FROM withdrawal_requests ORDER BY id'
            )
        )
        return {row[0]: tuple(row[1:]) for row in rows}


def test_added_columns_and_indexes_match_fresh_install(fresh, upgraded) -> None:
    fresh_inspector, upgraded_inspector = sa.inspect(fresh), sa.inspect(upgraded)
    for table, columns in ADDED.items():
        fresh_shape, upgraded_shape = _shape(fresh_inspector, table), _shape(upgraded_inspector, table)
        assert {name: fresh_shape[name] for name in columns} == {name: upgraded_shape[name] for name in columns}
    for table, index in ADDED_INDEXES.items():
        assert _indexes(fresh_inspector, table)[index] == _indexes(upgraded_inspector, table)[index]


def test_upgrade_is_noop_on_fresh_install(fresh) -> None:
    before = {table: (_shape(sa.inspect(fresh), table), _indexes(sa.inspect(fresh), table)) for table in ADDED}
    _run(fresh, 'upgrade')
    after = {table: (_shape(sa.inspect(fresh), table), _indexes(sa.inspect(fresh), table)) for table in ADDED}
    assert before == after


def test_pending_index_is_partial_on_sqlite(upgraded) -> None:
    with upgraded.begin() as conn:
        conn.execute(sa.text("INSERT INTO withdrawal_requests (user_id, amount_kopeks, status) VALUES (1, 1, 'done')"))
        conn.execute(sa.text("INSERT INTO withdrawal_requests (user_id, amount_kopeks, status) VALUES (1, 1, 'done')"))
        conn.execute(sa.text('INSERT INTO withdrawal_requests (user_id, amount_kopeks) VALUES (1, 1)'))
    with pytest.raises(sa.exc.IntegrityError), upgraded.begin() as conn:
        conn.execute(sa.text('INSERT INTO withdrawal_requests (user_id, amount_kopeks) VALUES (1, 1)'))


def test_downgrade_removes_everything_it_added(upgraded) -> None:
    _run(upgraded, 'downgrade')
    inspector = sa.inspect(upgraded)
    for table, columns in ADDED.items():
        assert not set(columns) & set(_shape(inspector, table))
    for table, index in ADDED_INDEXES.items():
        assert index not in _indexes(inspector, table)
    _run(upgraded, 'upgrade')  # после отката снова поднимается


def test_newer_duplicate_pending_requests_are_rejected_and_index_created(before) -> None:
    with before.begin() as conn:
        conn.execute(sa.text('INSERT INTO users (id, balance_kopeks) VALUES (1, 0), (2, 0)'))
        conn.execute(
            sa.text(
                'INSERT INTO withdrawal_requests (id, user_id, amount_kopeks, status, created_at) VALUES'
                " (1, 1, 200000, 'pending', '2026-12-10 10:00:00'),"
                " (2, 1, 100000, 'pending', '2026-12-01 10:00:00'),"
                " (3, 1, 50000, 'pending', NULL),"
                " (4, 2, 100000, 'pending', '2026-12-12 10:00:00'),"
                " (5, 1, 100000, 'approved', '2026-11-01 10:00:00')"
            )
        )

    _run(before, 'upgrade')

    rejected = ('rejected', DUPLICATE_COMMENT, 1, None)
    assert _requests(before) == {
        1: rejected,
        2: ('pending', None, 0, None),  # самая ранняя остаётся
        3: rejected,
        4: ('pending', None, 0, None),
        5: ('approved', None, 0, None),
    }
    with before.connect() as conn:
        # У заявок до 0148 удержания нет: деньги не двигаются.
        assert conn.scalar(sa.text('SELECT count(*) FROM transactions')) == 0
        assert conn.scalar(sa.text('SELECT sum(balance_kopeks) FROM users')) == 0
    assert _indexes(sa.inspect(before), 'withdrawal_requests')['uq_withdrawal_requests_user_pending'] is True

    _run(before, 'upgrade')
    assert _requests(before)[2] == ('pending', None, 0, None)


def test_rerun_returns_the_held_amount_of_a_rejected_duplicate(upgraded) -> None:
    with upgraded.begin() as conn:
        conn.execute(sa.text('DROP INDEX uq_withdrawal_requests_user_pending'))
        conn.execute(sa.text('INSERT INTO users (id, balance_kopeks) VALUES (1, 0)'))
        conn.execute(
            sa.text(
                'INSERT INTO transactions (id, user_id, type, amount_kopeks, is_completed) VALUES'
                " (10, 1, 'withdrawal', -100000, 1), (11, 1, 'withdrawal', -70000, 1)"
            )
        )
        conn.execute(
            sa.text(
                'INSERT INTO withdrawal_requests'
                ' (id, user_id, amount_kopeks, status, created_at, held_amount_kopeks, hold_transaction_id)'
                " VALUES (1, 1, 100000, 'pending', '2026-12-01 10:00:00', 100000, 10),"
                " (2, 1, 70000, 'pending', '2026-12-02 10:00:00', 70000, 11)"
            )
        )

    _run(upgraded, 'upgrade')

    requests = _requests(upgraded)
    assert requests[1] == ('pending', None, 0, None)
    status, comment, processed, release_id = requests[2]
    assert (status, comment, processed) == ('rejected', DUPLICATE_COMMENT, 1)
    with upgraded.connect() as conn:
        release = conn.execute(
            sa.text('SELECT user_id, type, amount_kopeks, description, is_completed FROM transactions WHERE id = :id'),
            {'id': release_id},
        ).one()
        assert tuple(release) == (1, 'refund', 70000, 'Возврат удержания по заявке #2', 1)
        assert conn.scalar(sa.text('SELECT balance_kopeks FROM users WHERE id = 1')) == 70000

    _run(upgraded, 'upgrade')  # повторный прогон не возвращает второй раз
    with upgraded.connect() as conn:
        assert conn.scalar(sa.text('SELECT balance_kopeks FROM users WHERE id = 1')) == 70000


def test_downgrade_returns_held_amounts_of_pending_requests(upgraded) -> None:
    with upgraded.begin() as conn:
        conn.execute(sa.text('INSERT INTO users (id, balance_kopeks) VALUES (1, 0), (2, 500)'))
        conn.execute(
            sa.text(
                'INSERT INTO transactions (id, user_id, type, amount_kopeks, is_completed) VALUES'
                " (10, 1, 'withdrawal', -100000, 1), (11, 2, 'withdrawal', -30000, 1)"
            )
        )
        conn.execute(
            sa.text(
                'INSERT INTO withdrawal_requests'
                ' (id, user_id, amount_kopeks, status, held_amount_kopeks, hold_transaction_id) VALUES'
                " (1, 1, 100000, 'pending', 100000, 10),"
                " (2, 2, 30000, 'approved', 30000, 11),"  # одобрена: удержание стало выплатой
                " (3, 2, 20000, 'pending', 0, NULL)"  # без удержания: сумма ещё на балансе
            )
        )

    _run(upgraded, 'downgrade')

    with upgraded.connect() as conn:
        balances = dict(conn.execute(sa.text('SELECT id, balance_kopeks FROM users ORDER BY id')).all())
        assert balances == {1: 100000, 2: 500}
        statuses = dict(conn.execute(sa.text('SELECT id, status FROM withdrawal_requests ORDER BY id')).all())
        assert statuses == {1: 'pending', 2: 'approved', 3: 'pending'}
        refunds = conn.execute(
            sa.text("SELECT user_id, amount_kopeks, description FROM transactions WHERE type = 'refund'")
        ).all()
        assert [tuple(row) for row in refunds] == [(1, 100000, 'Возврат удержания по заявке #1')]
