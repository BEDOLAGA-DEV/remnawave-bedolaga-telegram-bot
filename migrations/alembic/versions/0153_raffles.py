"""Raffle module: raffles, thresholds, prizes, payment awards, tickets, live draw.

Tickets are issued for real payments (transactions / paid guest gifts) by an
idempotent engine keyed on (raffle_id, source_key). Live numbers 1..N are
assigned by the freeze step into the immutable raffle_draw_entries table.
Winners carry partial unique indexes (status='confirmed') so one ticket, one
prize slot and — with one_prize_per_user — one user win at most once.

Idempotent: every table and index is created only when missing. Models in
app/database/models.py match this revision (fresh installs use create_all +
stamp head).

Revision ID: 0153
Revises: 0152
"""

import sqlalchemy as sa
from alembic import op


revision = '0153'
down_revision = '0152'
branch_labels = None
depends_on = None


_CONFIRMED = "status = 'confirmed'"


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def _indexes(bind, table: str) -> set[str]:
    return {index['name'] for index in sa.inspect(bind).get_indexes(table)}


def _now():
    return sa.func.now()


def _ensure_index(bind, name: str, table: str, columns: list[str], *, unique: bool = False, where: str | None = None):
    if name in _indexes(bind, table):
        return
    kwargs = {}
    if where is not None:
        kwargs = {'postgresql_where': sa.text(where), 'sqlite_where': sa.text(where)}
    op.create_index(name, table, columns, unique=unique, **kwargs)


def upgrade():
    bind = op.get_bind()

    if not _has_table(bind, 'raffles'):
        op.create_table(
            'raffles',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('status', sa.String(16), nullable=False, server_default='draft'),
            sa.Column('is_published', sa.Boolean(), nullable=False, server_default=sa.text('false')),
            sa.Column('title_i18n', sa.JSON(), nullable=False),
            sa.Column('description_i18n', sa.JSON(), nullable=True),
            sa.Column('rules_i18n', sa.JSON(), nullable=True),
            sa.Column('pd_consent_text_i18n', sa.JSON(), nullable=True),
            sa.Column('banner_media_path', sa.String(500), nullable=True),
            sa.Column('accrual_starts_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('accrual_ends_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('draw_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('stream_url', sa.String(500), nullable=True),
            sa.Column('timezone', sa.String(64), nullable=False, server_default='UTC'),
            sa.Column('profile_mode', sa.String(16), nullable=False, server_default='none'),
            sa.Column('profile_fields', sa.JSON(), nullable=False),
            sa.Column('one_prize_per_user', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('carry_over_mode', sa.String(8), nullable=False, server_default='burn'),
            sa.Column('winner_carry_over_mode', sa.String(8), nullable=False, server_default='burn'),
            sa.Column(
                'carry_over_target_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='SET NULL'), nullable=True
            ),
            sa.Column('excluded_payment_methods', sa.JSON(), nullable=False),
            sa.Column('exclude_admins', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('auto_freeze_minutes_before_draw', sa.Integer(), nullable=True),
            sa.Column('publish_numbers_after_draw', sa.Boolean(), nullable=False, server_default=sa.text('false')),
            sa.Column('frozen_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('frozen_by_user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
            sa.Column('snapshot_hash', sa.String(64), nullable=True),
            sa.Column('frozen_entries_count', sa.Integer(), nullable=True),
            sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                'created_by_user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True
            ),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=_now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=_now()),
            sa.Column('version', sa.Integer(), nullable=False, server_default='1'),
            sa.CheckConstraint('accrual_ends_at > accrual_starts_at', name='ck_raffles_accrual_window'),
            sa.CheckConstraint('draw_at >= accrual_ends_at', name='ck_raffles_draw_after_accrual'),
            sa.CheckConstraint(
                "status IN ('draft', 'active', 'frozen', 'completed', 'cancelled')", name='ck_raffles_status'
            ),
            sa.CheckConstraint(
                "profile_mode IN ('none', 'before_draw', 'at_handover')", name='ck_raffles_profile_mode'
            ),
        )
    _ensure_index(bind, 'ix_raffles_status_published', 'raffles', ['status', 'is_published'])
    _ensure_index(bind, 'ix_raffles_accrual_window', 'raffles', ['accrual_starts_at', 'accrual_ends_at'])

    if not _has_table(bind, 'raffle_thresholds'):
        op.create_table(
            'raffle_thresholds',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('raffle_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False),
            sa.Column('min_amount_kopeks', sa.Integer(), nullable=False),
            sa.Column('tickets_count', sa.Integer(), nullable=False),
            sa.UniqueConstraint('raffle_id', 'min_amount_kopeks', name='uq_raffle_thresholds_amount'),
            sa.CheckConstraint('min_amount_kopeks > 0', name='ck_raffle_thresholds_amount_positive'),
            sa.CheckConstraint('tickets_count > 0', name='ck_raffle_thresholds_tickets_positive'),
        )

    if not _has_table(bind, 'raffle_prizes'):
        op.create_table(
            'raffle_prizes',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('raffle_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False),
            sa.Column('position', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('title_i18n', sa.JSON(), nullable=False),
            sa.Column('description_i18n', sa.JSON(), nullable=True),
            sa.Column('quantity', sa.Integer(), nullable=False, server_default='1'),
            sa.CheckConstraint('quantity >= 1', name='ck_raffle_prizes_quantity'),
        )
    _ensure_index(bind, 'ix_raffle_prizes_raffle_position', 'raffle_prizes', ['raffle_id', 'position'])

    if not _has_table(bind, 'raffle_payment_awards'):
        op.create_table(
            'raffle_payment_awards',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('raffle_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('source_kind', sa.String(16), nullable=False),
            sa.Column('source_key', sa.String(300), nullable=False),
            sa.Column(
                'transaction_id', sa.Integer(), sa.ForeignKey('transactions.id', ondelete='SET NULL'), nullable=True
            ),
            sa.Column(
                'guest_purchase_id',
                sa.Integer(),
                sa.ForeignKey('guest_purchases.id', ondelete='SET NULL'),
                nullable=True,
            ),
            sa.Column('payment_method', sa.String(50), nullable=True),
            sa.Column('amount_kopeks', sa.Integer(), nullable=False),
            sa.Column('paid_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('threshold_min_kopeks', sa.Integer(), nullable=True),
            sa.Column('tickets_count', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('status', sa.String(16), nullable=False, server_default='active'),
            sa.Column('annulled_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('annul_reason', sa.String(32), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=_now()),
            sa.UniqueConstraint('raffle_id', 'source_key', name='uq_raffle_payment_awards_source'),
            sa.CheckConstraint("status IN ('active', 'annulled', 'late')", name='ck_raffle_payment_awards_status'),
            sa.CheckConstraint("source_kind IN ('transaction', 'guest_gift')", name='ck_raffle_payment_awards_kind'),
        )
    _ensure_index(bind, 'ix_raffle_payment_awards_transaction', 'raffle_payment_awards', ['transaction_id'])
    _ensure_index(bind, 'ix_raffle_payment_awards_guest_purchase', 'raffle_payment_awards', ['guest_purchase_id'])
    _ensure_index(bind, 'ix_raffle_payment_awards_raffle_user', 'raffle_payment_awards', ['raffle_id', 'user_id'])
    _ensure_index(bind, 'ix_raffle_payment_awards_raffle_created', 'raffle_payment_awards', ['raffle_id', 'created_at'])

    if not _has_table(bind, 'raffle_tickets'):
        op.create_table(
            'raffle_tickets',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('public_code', sa.String(12), nullable=False, unique=True),
            sa.Column('raffle_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False),
            sa.Column(
                'origin_raffle_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='SET NULL'), nullable=True
            ),
            sa.Column(
                'award_id',
                sa.Integer(),
                sa.ForeignKey('raffle_payment_awards.id', ondelete='SET NULL'),
                nullable=True,
            ),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('status', sa.String(16), nullable=False, server_default='active'),
            sa.Column('issued_at', sa.DateTime(timezone=True), nullable=False, server_default=_now()),
            sa.Column('status_changed_at', sa.DateTime(timezone=True), nullable=True),
            sa.CheckConstraint(
                "status IN ('active', 'pending_profile', 'won', 'burned', 'annulled', 'carried')",
                name='ck_raffle_tickets_status',
            ),
        )
    _ensure_index(bind, 'ix_raffle_tickets_raffle_status', 'raffle_tickets', ['raffle_id', 'status'])
    _ensure_index(bind, 'ix_raffle_tickets_user_raffle', 'raffle_tickets', ['user_id', 'raffle_id'])
    _ensure_index(bind, 'ix_raffle_tickets_award', 'raffle_tickets', ['award_id'])

    if not _has_table(bind, 'raffle_draw_entries'):
        op.create_table(
            'raffle_draw_entries',
            sa.Column(
                'raffle_id',
                sa.Integer(),
                sa.ForeignKey('raffles.id', ondelete='CASCADE'),
                primary_key=True,
            ),
            sa.Column('live_number', sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column(
                'ticket_id', sa.Integer(), sa.ForeignKey('raffle_tickets.id', ondelete='SET NULL'), nullable=True
            ),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
            sa.Column('public_code', sa.String(12), nullable=False),
            sa.Column('excluded_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('excluded_reason', sa.String(32), nullable=True),
            sa.UniqueConstraint('raffle_id', 'ticket_id', name='uq_raffle_draw_entries_ticket'),
        )

    if not _has_table(bind, 'raffle_draw_events'):
        op.create_table(
            'raffle_draw_events',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('raffle_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False),
            sa.Column('actor_user_id', sa.Integer(), nullable=True),
            sa.Column('action', sa.String(32), nullable=False),
            sa.Column('input_raw', sa.String(64), nullable=True),
            sa.Column('live_number', sa.Integer(), nullable=True),
            sa.Column('result', sa.String(32), nullable=True),
            sa.Column('ticket_id', sa.Integer(), nullable=True),
            sa.Column('winner_id', sa.Integer(), nullable=True),
            sa.Column('prize_id', sa.Integer(), nullable=True),
            sa.Column('details', sa.JSON(), nullable=True),
            sa.Column('ip', sa.String(64), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('prev_hash', sa.String(64), nullable=True),
            sa.Column('hash', sa.String(64), nullable=False),
        )
    _ensure_index(bind, 'ix_raffle_draw_events_raffle_id', 'raffle_draw_events', ['raffle_id', 'id'])
    _ensure_index(
        bind, 'ix_raffle_draw_events_actor_action', 'raffle_draw_events', ['raffle_id', 'actor_user_id', 'action']
    )

    if not _has_table(bind, 'raffle_winners'):
        op.create_table(
            'raffle_winners',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('raffle_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False),
            sa.Column('prize_id', sa.Integer(), sa.ForeignKey('raffle_prizes.id', ondelete='CASCADE'), nullable=False),
            sa.Column('slot_no', sa.Integer(), nullable=False),
            sa.Column('live_number', sa.Integer(), nullable=False),
            sa.Column(
                'ticket_id', sa.Integer(), sa.ForeignKey('raffle_tickets.id', ondelete='SET NULL'), nullable=True
            ),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
            sa.Column('unique_user_key', sa.Integer(), nullable=True),
            sa.Column('status', sa.String(16), nullable=False, server_default='confirmed'),
            sa.Column('revoked_reason', sa.String(32), nullable=True),
            sa.Column('needs_redraw', sa.Boolean(), nullable=False, server_default=sa.text('false')),
            sa.Column(
                'lookup_id',
                sa.Integer(),
                sa.ForeignKey('raffle_draw_events.id', ondelete='SET NULL'),
                nullable=True,
            ),
            sa.Column('fixed_by_user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
            sa.Column('fixed_at', sa.DateTime(timezone=True), nullable=False, server_default=_now()),
            sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('handover_status', sa.String(16), nullable=False, server_default='pending'),
            sa.Column('handover_note', sa.String(500), nullable=True),
            sa.Column('handed_over_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                'handover_by_user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True
            ),
            sa.CheckConstraint("status IN ('confirmed', 'revoked')", name='ck_raffle_winners_status'),
            sa.CheckConstraint(
                "handover_status IN ('pending', 'contacted', 'handed_over', 'refused')",
                name='ck_raffle_winners_handover_status',
            ),
        )
    _ensure_index(
        bind,
        'uq_raffle_winners_confirmed_ticket',
        'raffle_winners',
        ['raffle_id', 'ticket_id'],
        unique=True,
        where=_CONFIRMED,
    )
    _ensure_index(
        bind,
        'uq_raffle_winners_confirmed_slot',
        'raffle_winners',
        ['prize_id', 'slot_no'],
        unique=True,
        where=_CONFIRMED,
    )
    _ensure_index(
        bind,
        'uq_raffle_winners_confirmed_user',
        'raffle_winners',
        ['raffle_id', 'unique_user_key'],
        unique=True,
        where=_CONFIRMED,
    )
    _ensure_index(bind, 'ix_raffle_winners_raffle_status', 'raffle_winners', ['raffle_id', 'status'])

    if not _has_table(bind, 'raffle_participant_profiles'):
        op.create_table(
            'raffle_participant_profiles',
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
            sa.Column('last_name', sa.String(64), nullable=True),
            sa.Column('first_name', sa.String(64), nullable=True),
            sa.Column('middle_name', sa.String(64), nullable=True),
            sa.Column('phone', sa.String(16), nullable=True),
            sa.Column('telegram_username', sa.String(32), nullable=True),
            sa.Column('whatsapp', sa.String(16), nullable=True),
            sa.Column('preferred_contact', sa.String(16), nullable=True),
            sa.Column('pd_consent_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('pd_consent_source', sa.String(32), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=_now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=_now()),
        )

    if not _has_table(bind, 'raffle_participations'):
        op.create_table(
            'raffle_participations',
            sa.Column('raffle_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='CASCADE'), primary_key=True),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
            sa.Column('rules_accepted_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=_now()),
        )

    if not _has_table(bind, 'raffle_notification_rules'):
        op.create_table(
            'raffle_notification_rules',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('raffle_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False),
            sa.Column('event_key', sa.String(32), nullable=False),
            sa.Column('offset_days', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('send_time', sa.Time(), nullable=True),
            sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('channel_telegram', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('channel_email', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('text_i18n', sa.JSON(), nullable=True),
            sa.UniqueConstraint('raffle_id', 'event_key', 'offset_days', name='uq_raffle_notification_rules_event'),
        )

    if not _has_table(bind, 'raffle_notification_log'):
        op.create_table(
            'raffle_notification_log',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('raffle_id', sa.Integer(), sa.ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False),
            sa.Column(
                'rule_id',
                sa.Integer(),
                sa.ForeignKey('raffle_notification_rules.id', ondelete='SET NULL'),
                nullable=True,
            ),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('event_key', sa.String(32), nullable=False),
            sa.Column('channel', sa.String(16), nullable=False),
            sa.Column('dedupe_key', sa.String(160), nullable=False, unique=True),
            sa.Column('status', sa.String(16), nullable=False, server_default='queued'),
            sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('error', sa.String(200), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=_now()),
            sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
            sa.CheckConstraint(
                "status IN ('queued', 'claimed', 'sent', 'failed', 'skipped')",
                name='ck_raffle_notification_log_status',
            ),
        )
    _ensure_index(
        bind, 'ix_raffle_notification_log_status_created', 'raffle_notification_log', ['status', 'created_at']
    )
    _ensure_index(bind, 'ix_raffle_notification_log_raffle_user', 'raffle_notification_log', ['raffle_id', 'user_id'])
    if 'claimed_at' not in {column['name'] for column in sa.inspect(bind).get_columns('raffle_notification_log')}:
        op.add_column('raffle_notification_log', sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True))

    if not _has_table(bind, 'raffle_annul_requests'):
        op.create_table(
            'raffle_annul_requests',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column(
                'transaction_id', sa.Integer(), sa.ForeignKey('transactions.id', ondelete='CASCADE'), nullable=False
            ),
            sa.Column('reason', sa.String(32), nullable=False),
            sa.Column('action', sa.String(16), nullable=False),
            sa.Column('version', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('last_error', sa.String(200), nullable=True),
            sa.Column('requested_at', sa.DateTime(timezone=True), nullable=False, server_default=_now()),
            sa.Column('processed_at', sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint('transaction_id', 'reason', name='uq_raffle_annul_requests_tx_reason'),
            sa.CheckConstraint("action IN ('annul', 'restore')", name='ck_raffle_annul_requests_action'),
        )
    _ensure_index(
        bind, 'ix_raffle_annul_requests_pending', 'raffle_annul_requests', ['id'], where='processed_at IS NULL'
    )


_DROP_ORDER = (
    'raffle_annul_requests',
    'raffle_notification_log',
    'raffle_notification_rules',
    'raffle_participations',
    'raffle_participant_profiles',
    'raffle_winners',
    'raffle_draw_events',
    'raffle_draw_entries',
    'raffle_tickets',
    'raffle_payment_awards',
    'raffle_prizes',
    'raffle_thresholds',
    'raffles',
)


def downgrade():
    bind = op.get_bind()
    for table in _DROP_ORDER:
        if _has_table(bind, table):
            op.drop_table(table)
