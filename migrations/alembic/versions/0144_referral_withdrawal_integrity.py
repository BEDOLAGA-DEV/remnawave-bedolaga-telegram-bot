"""Hold withdrawal amounts, link referral earnings to their source top-up, mark disputed top-ups.

Revision ID: 0144
Revises: 0143

- ``withdrawal_requests.held_amount_kopeks`` (NOT NULL, default 0) and
  ``hold_transaction_id`` / ``release_transaction_id`` — the amount is held at
  request creation and released on rejection or cancellation. The held amount is
  stored on the request itself; the transaction links are plain references;
- partial unique index ``uq_withdrawal_requests_user_pending``: at most one pending
  request per user. If an installation already has several pending requests for
  one user, the earliest one stays pending and the newer ones are rejected with the
  comment «Дубль заявки (автоматически при обновлении)»; a held amount of such a
  request (none exist before this revision, the hold column is added here) is
  returned to the balance the same way a rejection returns it. Then the index is
  created;
- ``referral_earnings.source_transaction_id`` (+ index), ``reversed_at``,
  ``reversal_reason`` — commission reversal on a refunded or disputed top-up;
- ``transactions.disputed_at`` / ``dispute_reason`` — a top-up disputed by an admin.

Downgrade first returns the held amount of every pending request to the balance
(«Возврат удержания по заявке #N»): the request stays pending, and code without
holds debits it on approval, as before this revision.

Foreign keys are named like PostgreSQL names the ones ``create_all`` makes on a
fresh install, so both installations end with the same constraint names. SQLite
cannot ``ALTER TABLE ADD CONSTRAINT``; there the columns go without a foreign key.
"""

from datetime import UTC, datetime

import sqlalchemy as sa
import structlog
from alembic import op


revision = '0144'
down_revision = '0143'
branch_labels = None
depends_on = None


logger = structlog.get_logger(__name__)

_PENDING_INDEX = 'uq_withdrawal_requests_user_pending'
_PENDING_WHERE = "status = 'pending'"
_SOURCE_INDEX = 'ix_referral_earnings_source_transaction_id'
_DUPLICATE_COMMENT = 'Дубль заявки (автоматически при обновлении)'

_requests = sa.table(
    'withdrawal_requests',
    sa.column('id', sa.Integer()),
    sa.column('user_id', sa.Integer()),
    sa.column('amount_kopeks', sa.Integer()),
    sa.column('status', sa.String()),
    sa.column('created_at', sa.DateTime(timezone=True)),
    sa.column('processed_at', sa.DateTime(timezone=True)),
    sa.column('admin_comment', sa.Text()),
    sa.column('held_amount_kopeks', sa.Integer()),
    sa.column('hold_transaction_id', sa.Integer()),
    sa.column('release_transaction_id', sa.Integer()),
)
_transactions = sa.table(
    'transactions',
    sa.column('id', sa.Integer()),
    sa.column('user_id', sa.Integer()),
    sa.column('type', sa.String()),
    sa.column('amount_kopeks', sa.Integer()),
    sa.column('description', sa.Text()),
    sa.column('is_completed', sa.Boolean()),
    sa.column('created_at', sa.DateTime(timezone=True)),
    sa.column('completed_at', sa.DateTime(timezone=True)),
)
_users = sa.table('users', sa.column('id', sa.Integer()), sa.column('balance_kopeks', sa.Integer()))

# (table, column, column definition, foreign key to transactions.id)
_COLUMNS = (
    (
        'withdrawal_requests',
        'held_amount_kopeks',
        lambda: sa.Column('held_amount_kopeks', sa.Integer(), nullable=False, server_default='0'),
        False,
    ),
    ('withdrawal_requests', 'hold_transaction_id', lambda: sa.Column('hold_transaction_id', sa.Integer()), True),
    (
        'withdrawal_requests',
        'release_transaction_id',
        lambda: sa.Column('release_transaction_id', sa.Integer()),
        True,
    ),
    ('referral_earnings', 'source_transaction_id', lambda: sa.Column('source_transaction_id', sa.Integer()), True),
    (
        'referral_earnings',
        'reversed_at',
        lambda: sa.Column('reversed_at', sa.DateTime(timezone=True), nullable=True),
        False,
    ),
    ('referral_earnings', 'reversal_reason', lambda: sa.Column('reversal_reason', sa.String(50)), False),
    ('transactions', 'disputed_at', lambda: sa.Column('disputed_at', sa.DateTime(timezone=True)), False),
    ('transactions', 'dispute_reason', lambda: sa.Column('dispute_reason', sa.Text()), False),
)


def _columns(inspector, table: str) -> set[str]:
    return {column['name'] for column in inspector.get_columns(table)}


def _indexes(inspector, table: str) -> set[str]:
    return {index['name'] for index in inspector.get_indexes(table)}


def _has_fk(inspector, table: str, column: str) -> bool:
    return any(column in (fk.get('constrained_columns') or []) for fk in inspector.get_foreign_keys(table))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    for table, column, make_column, with_fk in _COLUMNS:
        if table not in tables:
            continue
        if column not in _columns(inspector, table):
            op.add_column(table, make_column())
        inspector = sa.inspect(bind)
        if with_fk and bind.dialect.name != 'sqlite' and not _has_fk(inspector, table, column):
            op.create_foreign_key(
                f'{table}_{column}_fkey', table, 'transactions', [column], ['id'], ondelete='SET NULL'
            )
            inspector = sa.inspect(bind)

    if 'referral_earnings' in tables and _SOURCE_INDEX not in _indexes(inspector, 'referral_earnings'):
        op.create_index(_SOURCE_INDEX, 'referral_earnings', ['source_transaction_id'])

    if 'withdrawal_requests' in tables and _PENDING_INDEX not in _indexes(inspector, 'withdrawal_requests'):
        _reject_duplicate_pending(bind)
        op.create_index(
            _PENDING_INDEX,
            'withdrawal_requests',
            ['user_id'],
            unique=True,
            postgresql_where=sa.text(_PENDING_WHERE),
            sqlite_where=sa.text(_PENDING_WHERE),
        )


def _reject_duplicate_pending(bind) -> None:
    """Оставляет в ожидании самую раннюю заявку пользователя, более поздние отклоняет.

    Удержанная сумма отклонённой заявки возвращается на баланс так же, как при
    отказе админа: транзакция «Возврат удержания по заявке #N» и ссылка на неё
    в ``release_transaction_id``. До этой ревизии удержаний нет, поэтому на деле
    деньги не двигаются; ветка нужна для повторного запуска на частично
    обновлённой базе.
    """
    pending = bind.execute(
        sa.select(
            _requests.c.id,
            _requests.c.user_id,
            _requests.c.amount_kopeks,
            _requests.c.held_amount_kopeks,
            _requests.c.hold_transaction_id,
            _requests.c.release_transaction_id,
        )
        .where(_requests.c.status == 'pending')
        .order_by(
            _requests.c.user_id,
            sa.case((_requests.c.created_at.is_(None), 1), else_=0),
            _requests.c.created_at,
            _requests.c.id,
        )
    ).fetchall()

    kept: set[int] = set()
    duplicates = []
    for row in pending:
        if row.user_id in kept:
            duplicates.append(row)
        else:
            kept.add(row.user_id)
    if not duplicates:
        return

    now = datetime.now(UTC)
    released: list[int] = []
    for row in duplicates:
        release_id = _release_hold(bind, row, now)
        if release_id is not None:
            released.append(row.id)
        else:
            release_id = row.release_transaction_id
        bind.execute(
            _requests.update()
            .where(_requests.c.id == row.id, _requests.c.status == 'pending')
            .values(
                status='rejected',
                admin_comment=_DUPLICATE_COMMENT,
                processed_at=now,
                release_transaction_id=release_id,
            )
        )

    logger.warning(
        'withdrawal_requests: newer duplicate pending requests rejected',
        index=_PENDING_INDEX,
        user_ids=sorted({row.user_id for row in duplicates}),
        rejected_request_ids=[row.id for row in duplicates],
        released_request_ids=released,
    )


def _release_hold(bind, row, now: datetime) -> int | None:
    """Возвращает удержание заявки на баланс; id транзакции возврата или ``None``, если нечего."""
    held = int(row.held_amount_kopeks or 0)
    if held <= 0 or row.release_transaction_id is not None:
        return None
    release_id = bind.execute(
        _transactions.insert()
        .values(
            user_id=row.user_id,
            type='refund',
            amount_kopeks=held,
            description=f'Возврат удержания по заявке #{row.id}',
            is_completed=True,
            created_at=now,
            completed_at=now,
        )
        .returning(_transactions.c.id)
    ).scalar_one()
    bind.execute(
        _users.update().where(_users.c.id == row.user_id).values(balance_kopeks=_users.c.balance_kopeks + held)
    )
    return release_id


def _release_pending_holds(bind) -> None:
    """Перед откатом: удержание заявок в ожидании возвращается на баланс, заявка остаётся в ожидании."""
    pending = bind.execute(
        sa.select(
            _requests.c.id,
            _requests.c.user_id,
            _requests.c.held_amount_kopeks,
            _requests.c.release_transaction_id,
        )
        .where(_requests.c.status == 'pending', _requests.c.held_amount_kopeks > 0)
        .order_by(_requests.c.id)
    ).fetchall()
    now = datetime.now(UTC)
    released: list[int] = []
    for row in pending:
        release_id = _release_hold(bind, row, now)
        if release_id is None:
            continue
        bind.execute(
            _requests.update()
            .where(_requests.c.id == row.id)
            .values(held_amount_kopeks=0, release_transaction_id=release_id)
        )
        released.append(row.id)
    if released:
        logger.warning('withdrawal_requests: held amounts of pending requests released', request_ids=released)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if 'withdrawal_requests' in tables and 'held_amount_kopeks' in _columns(inspector, 'withdrawal_requests'):
        _release_pending_holds(bind)

    if 'withdrawal_requests' in tables and _PENDING_INDEX in _indexes(inspector, 'withdrawal_requests'):
        op.drop_index(_PENDING_INDEX, table_name='withdrawal_requests')
    if 'referral_earnings' in tables and _SOURCE_INDEX in _indexes(inspector, 'referral_earnings'):
        op.drop_index(_SOURCE_INDEX, table_name='referral_earnings')

    for table, column, _make_column, with_fk in reversed(_COLUMNS):
        if table not in tables:
            continue
        inspector = sa.inspect(bind)
        if column not in _columns(inspector, table):
            continue
        if with_fk and bind.dialect.name != 'sqlite':
            for fk in inspector.get_foreign_keys(table):
                if column in (fk.get('constrained_columns') or []) and fk.get('name'):
                    op.drop_constraint(fk['name'], table, type_='foreignkey')
        op.drop_column(table, column)
