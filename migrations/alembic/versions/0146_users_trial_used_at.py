"""Record trial consumption on the user, independently of subscription rows.

Revision ID: 0146
Revises: 0145
"""

import sqlalchemy as sa
from alembic import op


revision = '0146'
down_revision = '0145'
branch_labels = None
depends_on = None


# Backfill: everyone who still holds a started (non-PENDING) trial subscription
# has used the trial. The latest trial start is taken, so a trial taken after an
# admin reset (users.trial_reset_at) still counts as used. Former payers need no
# mark: has_had_paid_subscription already closes the trial for them.
BACKFILL_SQL = """
UPDATE users
SET trial_used_at = (
    SELECT MAX(COALESCE(s.start_date, s.created_at, CURRENT_TIMESTAMP))
    FROM subscriptions s
    WHERE s.user_id = users.id AND s.is_trial = TRUE AND s.status <> 'pending'
)
WHERE trial_used_at IS NULL
  AND EXISTS (
    SELECT 1
    FROM subscriptions s
    WHERE s.user_id = users.id AND s.is_trial = TRUE AND s.status <> 'pending'
  )
"""


def _user_columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns('users')}


def upgrade() -> None:
    if 'trial_used_at' not in _user_columns():
        op.add_column('users', sa.Column('trial_used_at', sa.DateTime(timezone=True), nullable=True))
    op.execute(sa.text(BACKFILL_SQL))


def downgrade() -> None:
    if 'trial_used_at' in _user_columns():
        op.drop_column('users', 'trial_used_at')
