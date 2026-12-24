"""Raffle owner decisions (24.12 morning): recurrent toggle, ticket cap, pause gaps,
encrypted questionnaire, PD-consent legal page.

* ``raffles``: ``count_recurrent_payments`` (provider auto-charges give tickets,
  default true — previous behaviour), ``max_tickets_per_user`` (NULL = no cap),
  ``unpublished_at`` and ``accrual_gaps`` (re-publishing without catching up
  records the paused window, payments inside it never accrue).
* ``raffle_participant_profiles``: PII columns widened to VARCHAR(512) for the
  ``enc1:`` Fernet ciphertext, plus ``pii_key_id`` (key fingerprint; NULL = old
  plaintext row) and HMAC search hashes. Existing rows are NOT rewritten here —
  the key lives in the server settings, not in migrations. The raffle service
  re-encrypts plaintext rows idempotently (``pii.reencrypt_profiles``); until
  then they are read as plaintext.
* ``raffle_pd_consent_pages``: the PD consent text as a legal page per language.
  Seeded once from the newest raffle that had a per-raffle consent text.
* ``admin_test_payments``: marks of admin test payments (never give tickets).
* ``raffle_pii_keys``: bot-generated questionnaire keys. Row id=1 encrypts and
  holds the search key when RAFFLE_PII_ENCRYPTION_KEY is not set; other rows
  (keys merged from restored backups) only decrypt.

Idempotent: every column, index and table is created only when missing. SQLite
does not enforce VARCHAR length, so the type change runs on PostgreSQL only.

Revision ID: 0156
Revises: 0155
"""

import json

import sqlalchemy as sa
from alembic import op


revision = '0156'
down_revision = '0155'
branch_labels = None
depends_on = None


_RAFFLE_COLUMNS = (
    ('count_recurrent_payments', lambda: sa.Column(
        'count_recurrent_payments', sa.Boolean(), nullable=False, server_default=sa.text('true')
    )),
    ('max_tickets_per_user', lambda: sa.Column('max_tickets_per_user', sa.Integer(), nullable=True)),
    ('unpublished_at', lambda: sa.Column('unpublished_at', sa.DateTime(timezone=True), nullable=True)),
    ('accrual_gaps', lambda: sa.Column('accrual_gaps', sa.JSON(), nullable=True)),
)
_PROFILE_COLUMNS = (
    ('pii_key_id', 16),
    ('search_key_id', 16),
    ('phone_search_hash', 64),
    ('whatsapp_search_hash', 64),
    ('last_name_search_hash', 64),
)
_PROFILE_INDEXES = (
    ('ix_raffle_profiles_phone_hash', 'phone_search_hash'),
    ('ix_raffle_profiles_whatsapp_hash', 'whatsapp_search_hash'),
    ('ix_raffle_profiles_last_name_hash', 'last_name_search_hash'),
)
_PII_COLUMNS = (
    ('last_name', 64),
    ('first_name', 64),
    ('middle_name', 64),
    ('phone', 16),
    ('telegram_username', 32),
    ('whatsapp', 16),
)
_PII_LENGTH = 512


def _inspector():
    return sa.inspect(op.get_bind())


def _columns(table: str) -> dict[str, dict]:
    return {column['name']: column for column in _inspector().get_columns(table)}


def _indexes(table: str) -> set[str]:
    return {index['name'] for index in _inspector().get_indexes(table)}


def _seed_consent_page(bind) -> None:
    """Первый текст страницы — из самого нового розыгрыша, где он был задан."""
    if bind.execute(sa.text('SELECT COUNT(*) FROM raffle_pd_consent_pages')).scalar_one():
        return
    if 'pd_consent_text_i18n' not in _columns('raffles'):
        return
    rows = bind.execute(
        sa.text('SELECT pd_consent_text_i18n FROM raffles WHERE pd_consent_text_i18n IS NOT NULL ORDER BY id DESC')
    ).all()
    for (raw,) in rows:
        value = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(value, dict):
            continue
        texts = {str(lang)[:10]: str(text) for lang, text in value.items() if isinstance(text, str) and text.strip()}
        if not texts:
            continue
        table = sa.table(
            'raffle_pd_consent_pages',
            sa.column('language', sa.String),
            sa.column('content', sa.Text),
            sa.column('is_enabled', sa.Boolean),
        )
        op.bulk_insert(table, [{'language': lang, 'content': text, 'is_enabled': True} for lang, text in texts.items()])
        return


def upgrade() -> None:
    bind = op.get_bind()
    inspector = _inspector()

    if inspector.has_table('raffles'):
        existing = _columns('raffles')
        for name, factory in _RAFFLE_COLUMNS:
            if name not in existing:
                op.add_column('raffles', factory())

    if inspector.has_table('raffle_participant_profiles'):
        existing = _columns('raffle_participant_profiles')
        for name, length in _PROFILE_COLUMNS:
            if name not in existing:
                op.add_column('raffle_participant_profiles', sa.Column(name, sa.String(length), nullable=True))
        indexes = _indexes('raffle_participant_profiles')
        for index_name, column in _PROFILE_INDEXES:
            if index_name not in indexes:
                op.create_index(index_name, 'raffle_participant_profiles', [column])
        if bind.dialect.name == 'postgresql':
            for name, old_length in _PII_COLUMNS:
                current = getattr(existing[name]['type'], 'length', None)
                if current is not None and current < _PII_LENGTH:
                    op.alter_column(
                        'raffle_participant_profiles',
                        name,
                        type_=sa.String(_PII_LENGTH),
                        existing_type=sa.String(old_length),
                        existing_nullable=True,
                    )

    if not inspector.has_table('raffle_pd_consent_pages'):
        op.create_table(
            'raffle_pd_consent_pages',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('language', sa.String(10), nullable=False),
            sa.Column('content', sa.Text(), nullable=False),
            sa.Column('is_enabled', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint('language', name='uq_raffle_pd_consent_pages_language'),
        )
    if inspector.has_table('raffles'):
        _seed_consent_page(bind)

    if not inspector.has_table('admin_test_payments'):
        op.create_table(
            'admin_test_payments',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('method', sa.String(32), nullable=False),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('local_payment_id', sa.Integer(), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        )
    if 'ix_admin_test_payments_user_method' not in _indexes('admin_test_payments'):
        op.create_index('ix_admin_test_payments_user_method', 'admin_test_payments', ['user_id', 'method'])

    if not inspector.has_table('raffle_pii_keys'):
        op.create_table(
            'raffle_pii_keys',
            sa.Column('id', sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column('encryption_key', sa.String(64), nullable=False),
            sa.Column('search_key', sa.String(64), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint('encryption_key', name='uq_raffle_pii_keys_encryption_key'),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = _inspector()

    has_profiles = inspector.has_table('raffle_participant_profiles')
    if has_profiles and 'pii_key_id' in _columns('raffle_participant_profiles'):
        encrypted = bind.execute(
            sa.text('SELECT COUNT(*) FROM raffle_participant_profiles WHERE pii_key_id IS NOT NULL')
        ).scalar_one()
        if encrypted:
            # Шифротекст не влезет в старые VARCHAR(16/32/64), а ключа здесь нет.
            # Проверка — до любых изменений, чтобы отказ ничего не сломал.
            raise RuntimeError(
                f'Cannot downgrade 0156: {encrypted} raffle questionnaire row(s) are encrypted. '
                'Delete them (or the questionnaires) before downgrading.'
            )

    if inspector.has_table('raffle_pii_keys'):
        # Ключ шифрования анкет удаляется только вместе с анкетами (проверка выше).
        op.drop_table('raffle_pii_keys')
    if inspector.has_table('admin_test_payments'):
        op.drop_table('admin_test_payments')
    if inspector.has_table('raffle_pd_consent_pages'):
        op.drop_table('raffle_pd_consent_pages')

    if has_profiles:
        indexes = _indexes('raffle_participant_profiles')
        for index_name, _column in _PROFILE_INDEXES:
            if index_name in indexes:
                op.drop_index(index_name, table_name='raffle_participant_profiles')
        existing = _columns('raffle_participant_profiles')
        if bind.dialect.name == 'postgresql':
            for name, old_length in _PII_COLUMNS:
                current = getattr(existing[name]['type'], 'length', None)
                if current is not None and current > old_length:
                    op.alter_column(
                        'raffle_participant_profiles',
                        name,
                        type_=sa.String(old_length),
                        existing_type=sa.String(current),
                        existing_nullable=True,
                    )
        for name, _length in reversed(_PROFILE_COLUMNS):
            if name in existing:
                op.drop_column('raffle_participant_profiles', name)

    if inspector.has_table('raffles'):
        existing = _columns('raffles')
        for name, _factory in reversed(_RAFFLE_COLUMNS):
            if name in existing:
                op.drop_column('raffles', name)
