"""Cabinet refresh-token rotation and Web API token tombstones.

cabinet_refresh_tokens.previous_token_hash / rotated_at: /refresh swaps the
token of a session and keeps the replaced hash, so a replaced token presented
again is detected as reuse.

web_api_token_tombstones: hashes of deleted Web API tokens. The bootstrap
token from WEB_API_DEFAULT_TOKEN is never re-created once its row is deleted.

Revision ID: 0152
Revises: 0151
"""

import sqlalchemy as sa
from alembic import op


revision = '0152'
down_revision = '0151'
branch_labels = None
depends_on = None


_REFRESH = 'cabinet_refresh_tokens'
_PREVIOUS_HASH_INDEX = 'ix_cabinet_refresh_tokens_previous_token_hash'
_TOMBSTONES = 'web_api_token_tombstones'


def _columns(bind, table: str) -> set[str]:
    return {column['name'] for column in sa.inspect(bind).get_columns(table)}


def _indexes(bind, table: str) -> set[str]:
    return {index['name'] for index in sa.inspect(bind).get_indexes(table)}


def upgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table(_REFRESH):
        columns = _columns(bind, _REFRESH)
        if 'previous_token_hash' not in columns:
            op.add_column(_REFRESH, sa.Column('previous_token_hash', sa.String(255), nullable=True))
        if 'rotated_at' not in columns:
            op.add_column(_REFRESH, sa.Column('rotated_at', sa.DateTime(timezone=True), nullable=True))
        if _PREVIOUS_HASH_INDEX not in _indexes(bind, _REFRESH):
            op.create_index(_PREVIOUS_HASH_INDEX, _REFRESH, ['previous_token_hash'])

    if not sa.inspect(bind).has_table(_TOMBSTONES):
        op.create_table(
            _TOMBSTONES,
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('token_hash', sa.String(128), nullable=False, unique=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )


def downgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table(_TOMBSTONES):
        op.drop_table(_TOMBSTONES)

    if sa.inspect(bind).has_table(_REFRESH):
        if _PREVIOUS_HASH_INDEX in _indexes(bind, _REFRESH):
            op.drop_index(_PREVIOUS_HASH_INDEX, table_name=_REFRESH)
        columns = _columns(bind, _REFRESH)
        with op.batch_alter_table(_REFRESH) as batch:
            if 'rotated_at' in columns:
                batch.drop_column('rotated_at')
            if 'previous_token_hash' in columns:
                batch.drop_column('previous_token_hash')
