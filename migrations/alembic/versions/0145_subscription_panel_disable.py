"""Mark subscriptions disabled in the panel itself.

A subscription disabled in the panel (device limiter, panel administrator) must
stay disabled until the panel or an administrator enables it: renewals,
purchases, promo codes and the required-channel return must not lift it.

Revision ID: 0145
Revises: 0144
"""

import sqlalchemy as sa
from alembic import op


revision = '0145'
down_revision = '0144'
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if 'panel_disabled_at' in {column['name'] for column in inspector.get_columns('subscriptions')}:
        return
    # No backfill: who disabled an existing subscription is unknown, and until now
    # the bot lifted every DISABLED one on renewal. Only panel disables reported
    # after the upgrade are told apart.
    op.add_column('subscriptions', sa.Column('panel_disabled_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if 'panel_disabled_at' in {column['name'] for column in inspector.get_columns('subscriptions')}:
        op.drop_column('subscriptions', 'panel_disabled_at')
