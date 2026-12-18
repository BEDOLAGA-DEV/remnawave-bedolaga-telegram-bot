"""Миграция 0146: `users.trial_used_at` и её заполнение по существующим триалам.

Свежая база ставится через ``create_all`` + ``stamp head``, обновлённая —
этой миграцией; колонка у обеих должна совпадать. Заполнение отмечает всех, у
кого есть начатая (не PENDING) триальная подписка, и берёт самую позднюю.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.database.models import Base, Subscription, User


MIGRATION = Path('migrations/alembic/versions/0146_users_trial_used_at.py')


def _migration():
    spec = importlib.util.spec_from_file_location('m0146', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed(connection) -> None:
    connection.execute(Subscription.__table__.delete())
    connection.execute(User.__table__.delete())
    for uid in (1, 2, 3, 4):
        connection.execute(
            User.__table__.insert().values(
                id=uid, telegram_id=100 + uid, balance_kopeks=0, has_had_paid_subscription=uid == 4
            )
        )
    subscriptions = [
        # user 1: два триала (истёкший и текущий) — берётся поздний.
        (1, 1, True, 'expired', datetime(2026, 1, 1, 10, tzinfo=UTC)),
        (2, 1, True, 'active', datetime(2026, 3, 1, 10, tzinfo=UTC)),
        # user 2: только неоплаченный черновик платного триала — триал не получен.
        (3, 2, True, 'pending', datetime(2026, 2, 1, 10, tzinfo=UTC)),
        # user 3: только платная подписка.
        (4, 3, False, 'active', datetime(2026, 2, 1, 10, tzinfo=UTC)),
        # user 4: платил, триала не было — отметка не нужна.
        (5, 4, False, 'expired', datetime(2026, 2, 1, 10, tzinfo=UTC)),
    ]
    for sid, uid, is_trial, status, start in subscriptions:
        connection.execute(
            Subscription.__table__.insert().values(
                id=sid,
                user_id=uid,
                is_trial=is_trial,
                status=status,
                start_date=start,
                end_date=start,
                remnawave_short_id=f's{sid}',
            )
        )


def _marks(connection) -> dict[int, object]:
    rows = connection.execute(sa.text('SELECT id, trial_used_at FROM users ORDER BY id')).all()
    return {row[0]: row[1] for row in rows}


def test_revision_chain() -> None:
    module = _migration()
    assert module.revision == '0146'
    assert module.down_revision == '0145'


def test_model_declares_the_column() -> None:
    column = User.__table__.c.trial_used_at
    assert column.nullable is True
    assert column.type.impl.timezone is True


def test_sqlite_upgrade_backfills_and_matches_fresh_schema(tmp_path) -> None:
    migration = _migration()
    fresh = sa.create_engine(f'sqlite:///{tmp_path / "fresh.db"}')
    Base.metadata.create_all(fresh, tables=[User.__table__, Subscription.__table__])
    fresh_columns = {c['name']: c for c in sa.inspect(fresh).get_columns('users')}
    fresh.dispose()

    engine = sa.create_engine(f'sqlite:///{tmp_path / "upgraded.db"}')
    Base.metadata.create_all(engine, tables=[User.__table__, Subscription.__table__])
    with engine.begin() as connection:
        connection.execute(sa.text('ALTER TABLE users DROP COLUMN trial_used_at'))
        with Operations.context(MigrationContext.configure(connection)):
            # Повторный прогон на уже обновлённой базе — без ошибок (inspector guard).
            migration.upgrade()
            _seed(connection)
            migration.upgrade()

            marks = _marks(connection)
            assert str(marks[1]).startswith('2026-03-01 10:00:00')
            assert marks[2] is None
            assert marks[3] is None
            assert marks[4] is None

            upgraded_columns = {c['name']: c for c in sa.inspect(connection).get_columns('users')}
            assert set(upgraded_columns) == set(fresh_columns)
            assert upgraded_columns['trial_used_at']['nullable'] == fresh_columns['trial_used_at']['nullable']
            assert str(upgraded_columns['trial_used_at']['type']) == str(fresh_columns['trial_used_at']['type'])

            migration.downgrade()
            migration.downgrade()
            assert 'trial_used_at' not in {c['name'] for c in sa.inspect(connection).get_columns('users')}
            migration.upgrade()
            assert str(_marks(connection)[1]).startswith('2026-03-01 10:00:00')
    engine.dispose()


def test_backfill_keeps_an_existing_mark(tmp_path) -> None:
    migration = _migration()
    engine = sa.create_engine(f'sqlite:///{tmp_path / "db.db"}')
    Base.metadata.create_all(engine, tables=[User.__table__, Subscription.__table__])
    with engine.begin() as connection:
        _seed(connection)
        connection.execute(sa.text("UPDATE users SET trial_used_at = '2026-05-05 05:05:05+00:00' WHERE id = 1"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        assert str(_marks(connection)[1]).startswith('2026-05-05 05:05:05')
    engine.dispose()
