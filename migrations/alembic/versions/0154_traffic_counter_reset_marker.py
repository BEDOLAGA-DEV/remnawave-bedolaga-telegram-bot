"""Reset the panel counter once per managed calendar base refresh.

Managed accounting keeps the panel on NO_RESET and grants a new base allowance
at each calendar boundary. Without a reset the panel counter keeps growing, so
the panel and the admin card show usage the bot no longer charges. The marker
holds the boundary until delivery sees a panel reset at or after it.

Revision ID: 0154
Revises: 0153
"""

import sqlalchemy as sa
from alembic import op


revision = '0154'
down_revision = '0153'
branch_labels = None
depends_on = None


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns('traffic_accounting_states')}


def upgrade() -> None:
    # No backfill: accounts migrated earlier get their first reset at the next boundary.
    if 'counter_reset_after' not in _columns():
        op.add_column(
            'traffic_accounting_states',
            sa.Column('counter_reset_after', sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    if 'counter_reset_after' in _columns():
        op.drop_column('traffic_accounting_states', 'counter_reset_after')
