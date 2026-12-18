"""Remember the last purchased period separately from the autopay choice.

``autopay_period_days`` stays the explicit user/admin choice. Purchases and manual
extensions write ``last_purchased_period_days``; autopay reads it only when
AUTOPAY_USE_LAST_PURCHASED_PERIOD is on. No backfill: the period of earlier
purchases is unknown.

Revision ID: 0147
Revises: 0143
"""

import sqlalchemy as sa
from alembic import op


revision = '0147'
down_revision = '0143'
branch_labels = None
depends_on = None


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns('subscriptions')}


def upgrade() -> None:
    if 'last_purchased_period_days' not in _columns():
        op.add_column('subscriptions', sa.Column('last_purchased_period_days', sa.Integer(), nullable=True))


def downgrade() -> None:
    if 'last_purchased_period_days' in _columns():
        op.drop_column('subscriptions', 'last_purchased_period_days')
