"""users.cabinet_auth_version: version of cabinet sign-ins.

Every cabinet token (access, refresh, auto-login, social-login linking state)
carries the version it was issued with and stays valid only while it equals
this column. A password reset and handing the account to the confirmed mailbox
owner increase it, so every token issued earlier stops working at once.

Revision ID: 0144
Revises: 0143
"""

import sqlalchemy as sa
from alembic import op


revision = '0144'
down_revision = '0143'
branch_labels = None
depends_on = None


_TABLE = 'users'
_COLUMN = 'cabinet_auth_version'


def _column_exists(bind) -> bool:
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        return False
    return any(column['name'] == _COLUMN for column in inspector.get_columns(_TABLE))


def upgrade():
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE) or _column_exists(bind):
        return
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.Integer(), nullable=False, server_default='0'),
    )


def downgrade():
    bind = op.get_bind()
    if _column_exists(bind):
        op.drop_column(_TABLE, _COLUMN)
