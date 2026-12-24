"""Partial refunds reverse rewards proportionally.

* ``transactions.refunded_kopeks``: how much of the payment the provider has
  refunded so far (as reported by the provider, capped at the payment). The
  referral commission share and the raffle tickets kept are computed from it.
  Existing rows start at 0: refunds recorded before this revision were handled
  as full refunds and stay that way.
* ``raffle_payment_awards.thresholds_snapshot``: the raffle thresholds as they
  were when the award was issued. A partial refund recomputes the tickets with
  them even if the raffle thresholds changed later. NULL for older awards (the
  current thresholds are used).

Idempotent: a column is added only when missing.

Revision ID: 0158
Revises: 0157
"""

import sqlalchemy as sa
from alembic import op


revision = '0158'
down_revision = '0157'
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str] | None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(table):
        return None
    return {column['name'] for column in inspector.get_columns(table)}


def upgrade() -> None:
    columns = _columns('transactions')
    if columns is not None and 'refunded_kopeks' not in columns:
        op.add_column(
            'transactions',
            sa.Column('refunded_kopeks', sa.Integer(), nullable=False, server_default='0'),
        )
    columns = _columns('raffle_payment_awards')
    if columns is not None and 'thresholds_snapshot' not in columns:
        op.add_column('raffle_payment_awards', sa.Column('thresholds_snapshot', sa.JSON(), nullable=True))


def downgrade() -> None:
    columns = _columns('raffle_payment_awards')
    if columns is not None and 'thresholds_snapshot' in columns:
        op.drop_column('raffle_payment_awards', 'thresholds_snapshot')
    columns = _columns('transactions')
    if columns is not None and 'refunded_kopeks' in columns:
        op.drop_column('transactions', 'refunded_kopeks')
