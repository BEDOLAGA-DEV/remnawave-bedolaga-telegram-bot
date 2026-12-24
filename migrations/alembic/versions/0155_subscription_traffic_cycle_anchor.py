"""Anchor the MONTH_PAID_PERIOD traffic cycle to the paid period.

``traffic_cycle_anchor_at`` is the start of the current paid period (purchase,
tariff change or return after expiry). ``traffic_cycle_next_anchor_at`` is the
start of a next period already paid by an early renewal. No backfill: older rows
fall back to ``start_date``. ``last_paid_reset_boundary_at`` is the last cycle
boundary the classic (legacy) reset scan has handled; NULL means the mode was just
enabled, so the first boundary is only recorded.

Revision ID: 0155
Revises: 0154
"""

import sqlalchemy as sa
from alembic import op


revision = '0155'
down_revision = '0154'
branch_labels = None
depends_on = None

_COLUMNS = ('traffic_cycle_anchor_at', 'traffic_cycle_next_anchor_at', 'last_paid_reset_boundary_at')


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns('subscriptions')}


def upgrade() -> None:
    existing = _columns()
    for name in _COLUMNS:
        if name not in existing:
            op.add_column('subscriptions', sa.Column(name, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    existing = _columns()
    for name in reversed(_COLUMNS):
        if name in existing:
            op.drop_column('subscriptions', name)
