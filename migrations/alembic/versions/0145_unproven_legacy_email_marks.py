"""Take the confirmation mark off addresses that were marked without a check.

Migration 0079 gave the source 'cabinet' (a confirmed mailbox) to every row that
had email_verified = TRUE at that moment. Before it several flows set that flag
without asking the mailbox owner, and those addresses would now count as
confirmed. This migration clears the source (NULL = not confirmed) for:

* accounts created by a landing purchase or a web gift claim: the address was
  typed by the buyer. Such an account appears after its purchase row and its
  email mark is set at the same moment the account is created. An account whose
  address was changed later (the mark moved with the change) keeps its source;
* email accounts whose mark was set by a purchase delivered to them: earlier
  delivery code marked an existing unconfirmed address as verified when the
  purchase was paid or activated, so the mark time equals one of those moments;
* Telegram accounts with the source 'cabinet'. The address could be attached
  with verification switched off, and the schema cannot tell those rows from
  the ones confirmed by a letter, so all of them are cleared.

Email-first cabinet accounts are not touched. A cleared address keeps working
for sign-in; the owner confirms it again from the cabinet.

Revision ID: 0145
Revises: 0144
"""

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from alembic import op


revision = '0145'
down_revision = '0144'
branch_labels = None
depends_on = None


#: How far apart the account creation and its email mark may be for the mark to
#: count as set by the purchase that created the account.
_SAME_MOMENT = timedelta(days=1)
#: How close the email mark of an existing account must be to the payment or the
#: delivery of a purchase for the mark to count as set by that delivery.
_DELIVERY_MOMENT = timedelta(minutes=10)
_BATCH = 500


def _as_datetime(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip().replace(' ', 'T', 1)
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def _near(moment, other, window) -> bool:
    return moment is not None and other is not None and abs(moment - other) <= window


def _purchase_marked_account_ids(bind, purchase_columns: set[str]) -> list[int]:
    paid_at = 'gp.paid_at' if 'paid_at' in purchase_columns else 'NULL'
    delivered_at = 'gp.delivered_at' if 'delivered_at' in purchase_columns else 'NULL'
    rows = bind.execute(
        sa.text(
            f"""
            SELECT u.id, u.created_at, u.email_verified_at, gp.created_at, {paid_at}, {delivered_at}
            FROM users u
            JOIN guest_purchases gp ON gp.user_id = u.id
            WHERE u.auth_type = 'email'
              AND u.email_verification_source = 'cabinet'
            """
        )
    ).fetchall()
    found: set[int] = set()
    for user_id, user_created_at, email_verified_at, purchase_created_at, paid, delivered in rows:
        created = _as_datetime(user_created_at)
        purchase_created = _as_datetime(purchase_created_at)
        marked = _as_datetime(email_verified_at)
        created_by_purchase = (
            created is not None
            and purchase_created is not None
            and created >= purchase_created
            and (marked is None or _near(marked, created, _SAME_MOMENT))
        )
        marked_by_delivery = _near(marked, _as_datetime(paid), _DELIVERY_MOMENT) or _near(
            marked, _as_datetime(delivered), _DELIVERY_MOMENT
        )
        if created_by_purchase or marked_by_delivery:
            found.add(int(user_id))
    return sorted(found)


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('users'):
        return
    columns = {column['name'] for column in inspector.get_columns('users')}
    if 'email_verification_source' not in columns:
        return

    if inspector.has_table('guest_purchases'):
        purchase_columns = {column['name'] for column in inspector.get_columns('guest_purchases')}
        account_ids = _purchase_marked_account_ids(bind, purchase_columns)
        for start in range(0, len(account_ids), _BATCH):
            bind.execute(
                sa.text('UPDATE users SET email_verification_source = NULL WHERE id IN :ids').bindparams(
                    sa.bindparam('ids', expanding=True)
                ),
                {'ids': account_ids[start : start + _BATCH]},
            )

    bind.execute(
        sa.text(
            """
            UPDATE users
            SET email_verification_source = NULL
            WHERE auth_type = 'telegram'
              AND email_verification_source = 'cabinet'
            """
        )
    )


def downgrade():
    # Which rows carried the copied mark is not stored anywhere: nothing to restore.
    pass
