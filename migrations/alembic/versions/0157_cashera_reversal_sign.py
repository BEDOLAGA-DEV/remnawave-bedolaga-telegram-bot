"""Give earlier Cashera refund and chargeback debits the shape of other provider refunds.

Since 4.16.0 a Cashera refund or chargeback debited the balance but stored the
debit as a WITHDRAWAL with a positive amount (external_id '<order>:reversal').
Other provider refunds store a REFUND with a negative amount. The old rows break
code that reads signed amounts or types:

* the referral withdrawal check sums SUBSCRIPTION_PAYMENT and WITHDRAWAL amounts
  with their signs, so a positive row lowers the user's spending and raises the
  "deposited a lot, spent little" risk flag;
* the transaction statistics count it as a service expense (a WITHDRAWAL not paid
  from the balance), and the refund statistics, which look at REFUND, miss it;
* the sum of a user's operations no longer matches the balance.

The rows are rewritten to REFUND with the amount negated. Only positive rows with
that external_id are touched, so a second run changes nothing.

Revision ID: 0157
Revises: 0156
"""

import sqlalchemy as sa
from alembic import op


revision = '0157'
down_revision = '0156'
branch_labels = None
depends_on = None

#: external_id of a Cashera debit is '<order_id>:reversal'. Passed as a parameter:
#: inside sa.text() ':reversal' would be read as a bind parameter.
_REVERSAL_PATTERN = '%:reversal'


def _has_transactions() -> bool:
    return sa.inspect(op.get_bind()).has_table('transactions')


def upgrade() -> None:
    if not _has_transactions():
        return
    op.get_bind().execute(
        sa.text(
            """
            UPDATE transactions
            SET type = 'refund', amount_kopeks = -amount_kopeks
            WHERE payment_method = 'cashera'
              AND type = 'withdrawal'
              AND amount_kopeks > 0
              AND external_id LIKE :pattern
            """
        ),
        {'pattern': _REVERSAL_PATTERN},
    )


def downgrade() -> None:
    # The previous code wrote these rows as positive WITHDRAWAL: restore that shape.
    if not _has_transactions():
        return
    op.get_bind().execute(
        sa.text(
            """
            UPDATE transactions
            SET type = 'withdrawal', amount_kopeks = -amount_kopeks
            WHERE payment_method = 'cashera'
              AND type = 'refund'
              AND amount_kopeks < 0
              AND external_id LIKE :pattern
            """
        ),
        {'pattern': _REVERSAL_PATTERN},
    )
