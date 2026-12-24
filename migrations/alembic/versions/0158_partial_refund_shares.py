"""Partial refunds reverse rewards proportionally.

* ``transactions.refunded_kopeks``: how much of the payment the provider has
  refunded so far (as reported by the provider, capped at the payment). The
  referral commission share, the raffle tickets kept and later commission
  credits are computed from it.
* ``guest_purchases.refunded_kopeks``: the refunded part of a landing purchase or
  gift. A purchase refunded before activation gets its transaction with that share,
  and gift tickets are counted on the remainder.
* ``raffle_payment_awards.thresholds_snapshot``: the raffle thresholds as they
  were when the award was issued. A partial refund recomputes the tickets with
  them even if the raffle thresholds changed later. NULL for older awards (the
  current thresholds are used).

Before this revision YooKassa, Heleket and CloudPayments refunds only debited
the balance: they reversed no commission and annulled no tickets. Cashera and
Apple IAP refunds reversed everything (they refund the whole payment only).

Backfill of ``refunded_kopeks`` (nothing is reversed retroactively), only where
the earlier refund can be tied to its payment and its amount is certain:

* Cashera: a payment with ``metadata_json.reversal`` (refund or chargeback of
  the whole payment);
* Heleket: a REFUND transaction ``heleket_refund:<uuid>`` (Heleket refunds the
  whole invoice);
* Apple IAP: ``apple_transactions.status = 'refunded'`` (whole purchase).

The source payment gets ``refunded_kopeks`` = the whole payment. Not backfilled:
YooKassa and CloudPayments. Their refunds may be partial and the stored REFUND
amount is what was debited from the balance (less when the balance was short),
not the refunded amount, and YooKassa REFUND rows link to the payment only by
description. For those payments ``refunded_kopeks`` stays 0: a later refund of
the same payment reverses only its own share, and the earlier refund's share of
commission and tickets is not reversed.

Not backfilled either: HOT Pay (PayHot). Before this revision a HOT Pay refund only
marked the payment for review; the refunded amount (``refunded_amount_minor``) was
not stored. Such payments keep ``refunded_kopeks = 0``: if HOT Pay delivers the
refund again or the payment is re-checked after the upgrade, the reported total is
applied then (balance debit for a top-up, never below zero, and the commission and
ticket share).

Idempotent: a column is added only when missing; the backfill touches only rows
still at 0.

Revision ID: 0158
Revises: 0157
"""

import json

import sqlalchemy as sa
from alembic import op


revision = '0158'
down_revision = '0157'
branch_labels = None
depends_on = None

_HELEKET_REFUND_PREFIX = 'heleket_refund:'
_BATCH = 500


def _columns(table: str) -> set[str] | None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(table):
        return None
    return {column['name'] for column in inspector.get_columns(table)}


def _has(table: str, *names: str) -> bool:
    columns = _columns(table)
    return columns is not None and set(names) <= columns


def _refunded_sources(bind) -> set[int]:
    sources: set[int] = set()
    if _has('cashera_payments', 'transaction_id', 'metadata_json'):
        rows = bind.execute(
            sa.text('SELECT transaction_id, metadata_json FROM cashera_payments WHERE transaction_id IS NOT NULL')
        )
        for transaction_id, metadata in rows:
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except ValueError:
                    metadata = None
            if isinstance(metadata, dict) and metadata.get('reversal'):
                sources.add(int(transaction_id))
    if _has('heleket_payments', 'uuid', 'transaction_id') and _has('transactions', 'external_id', 'payment_method'):
        rows = bind.execute(
            sa.text(
                """
                SELECT hp.transaction_id
                FROM transactions t
                JOIN heleket_payments hp ON t.external_id = :prefix || hp.uuid
                WHERE t.type = 'refund'
                  AND t.payment_method = 'heleket'
                  AND hp.transaction_id IS NOT NULL
                """
            ),
            {'prefix': _HELEKET_REFUND_PREFIX},
        )
        sources.update(int(row[0]) for row in rows)
    if _has('apple_transactions', 'status', 'transaction_id_fk'):
        rows = bind.execute(
            sa.text(
                "SELECT transaction_id_fk FROM apple_transactions "
                "WHERE status = 'refunded' AND transaction_id_fk IS NOT NULL"
            )
        )
        sources.update(int(row[0]) for row in rows)
    return sources


def _backfill(bind) -> None:
    if not _has('transactions', 'refunded_kopeks', 'amount_kopeks'):
        return
    sources = sorted(_refunded_sources(bind))
    for start in range(0, len(sources), _BATCH):
        bind.execute(
            sa.text(
                'UPDATE transactions SET refunded_kopeks = ABS(amount_kopeks) '
                'WHERE id IN :ids AND refunded_kopeks = 0'
            ).bindparams(sa.bindparam('ids', expanding=True)),
            {'ids': sources[start : start + _BATCH]},
        )


def upgrade() -> None:
    columns = _columns('transactions')
    if columns is not None and 'refunded_kopeks' not in columns:
        op.add_column(
            'transactions',
            sa.Column('refunded_kopeks', sa.Integer(), nullable=False, server_default='0'),
        )
    columns = _columns('raffle_payment_awards')
    if columns is not None and 'thresholds_snapshot' not in columns:
        op.add_column('raffle_payment_awards', sa.Column('thresholds_snapshot', sa.JSON(), nullable=True))
    columns = _columns('guest_purchases')
    if columns is not None and 'refunded_kopeks' not in columns:
        op.add_column(
            'guest_purchases',
            sa.Column('refunded_kopeks', sa.Integer(), nullable=False, server_default='0'),
        )
    _backfill(op.get_bind())


def downgrade() -> None:
    columns = _columns('guest_purchases')
    if columns is not None and 'refunded_kopeks' in columns:
        op.drop_column('guest_purchases', 'refunded_kopeks')
    columns = _columns('raffle_payment_awards')
    if columns is not None and 'thresholds_snapshot' in columns:
        op.drop_column('raffle_payment_awards', 'thresholds_snapshot')
    columns = _columns('transactions')
    if columns is not None and 'refunded_kopeks' in columns:
        op.drop_column('transactions', 'refunded_kopeks')
