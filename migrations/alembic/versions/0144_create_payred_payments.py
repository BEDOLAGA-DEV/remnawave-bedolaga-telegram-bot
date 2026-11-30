"""Add Payred invoice records.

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
    if sa.inspect(op.get_bind()).has_table('payred_payments'):
        return
    op.create_table(
        'payred_payments',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('order_id', sa.String(64), nullable=False, unique=True),
        sa.Column('payred_invoice_id', sa.BigInteger(), unique=True),
        sa.Column('payred_project_id', sa.BigInteger()),
        sa.Column('amount_kopeks', sa.Integer(), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('description', sa.Text()),
        sa.Column('payment_url', sa.Text()),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('is_paid', sa.Boolean(), nullable=False),
        sa.Column('metadata_json', sa.JSON()),
        sa.Column('expires_at', sa.DateTime(timezone=True)),
        sa.Column('paid_at', sa.DateTime(timezone=True)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('transaction_id', sa.Integer(), sa.ForeignKey('transactions.id', ondelete='SET NULL'), unique=True),
        sa.CheckConstraint("amount_kopeks > 0 AND currency = 'RUB'", name='ck_payred_rub_principal'),
    )
    for column in ('user_id', 'created_at'):
        op.create_index(f'ix_payred_payments_{column}', 'payred_payments', [column])


def downgrade() -> None:
    if op.get_bind().execute(sa.text('SELECT 1 FROM payred_payments LIMIT 1')).first():
        raise RuntimeError('Archive Payred financial records before downgrading 0144')
    op.drop_table('payred_payments')
