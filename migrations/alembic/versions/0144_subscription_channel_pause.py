"""Mark subscriptions paused by the required-channel policy.

Re-subscribing to the required channel must lift only the pause the channel
policy set itself, not a DISABLED that came from an administrator, the panel
(webhook ``user.disabled``) or another policy.

Revision ID: 0144
Revises: 0143
"""

import sqlalchemy as sa
from alembic import op


revision = '0144'
down_revision = '0143'
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if 'channel_paused_at' in {column['name'] for column in inspector.get_columns('subscriptions')}:
        return
    op.add_column('subscriptions', sa.Column('channel_paused_at', sa.DateTime(timezone=True), nullable=True))
    # Who disabled an existing subscription is unknown. Until now re-subscribing
    # lifted every DISABLED one, so they keep that behaviour once: a channel pause
    # in progress must still end when the user comes back. Only disables made
    # after the upgrade are told apart.
    op.execute(sa.text("UPDATE subscriptions SET channel_paused_at = CURRENT_TIMESTAMP WHERE status = 'disabled'"))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if 'channel_paused_at' in {column['name'] for column in inspector.get_columns('subscriptions')}:
        op.drop_column('subscriptions', 'channel_paused_at')
