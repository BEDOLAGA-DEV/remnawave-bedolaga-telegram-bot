"""Статусы, коды и ограничения модуля розыгрышей (без зависимостей от БД)."""

from __future__ import annotations

from typing import Final


# --- Розыгрыш -----------------------------------------------------------------
RAFFLE_DRAFT: Final = 'draft'
RAFFLE_ACTIVE: Final = 'active'
RAFFLE_FROZEN: Final = 'frozen'
RAFFLE_COMPLETED: Final = 'completed'
RAFFLE_CANCELLED: Final = 'cancelled'
RAFFLE_STATUSES: Final = (RAFFLE_DRAFT, RAFFLE_ACTIVE, RAFFLE_FROZEN, RAFFLE_COMPLETED, RAFFLE_CANCELLED)
# Розыгрыши, в которых пользователь видит раздел и «Мои билеты».
USER_VISIBLE_STATUSES: Final = (RAFFLE_ACTIVE, RAFFLE_FROZEN, RAFFLE_COMPLETED)

PROFILE_MODE_NONE: Final = 'none'
PROFILE_MODE_BEFORE_DRAW: Final = 'before_draw'
PROFILE_MODE_AT_HANDOVER: Final = 'at_handover'
PROFILE_MODES: Final = (PROFILE_MODE_NONE, PROFILE_MODE_BEFORE_DRAW, PROFILE_MODE_AT_HANDOVER)

CARRY_BURN: Final = 'burn'
CARRY_CARRY: Final = 'carry'
CARRY_MODES: Final = (CARRY_BURN, CARRY_CARRY)

# --- Начисление ---------------------------------------------------------------
AWARD_ACTIVE: Final = 'active'
AWARD_ANNULLED: Final = 'annulled'
# Платёж оплачен в периоде, но дошёл после заморозки: его билеты выпускаются сразу
# сгоревшими (``burned``) и не переносятся (решение владельца №7, утро 24.12).
AWARD_LATE: Final = 'late'

SOURCE_TRANSACTION: Final = 'transaction'
SOURCE_GUEST_GIFT: Final = 'guest_gift'

ANNUL_PAYMENT_REFUND: Final = 'payment_refund'
ANNUL_PAYMENT_DISPUTED: Final = 'payment_disputed'
ANNUL_ADMIN: Final = 'admin'
ANNUL_REASONS: Final = (ANNUL_PAYMENT_REFUND, ANNUL_PAYMENT_DISPUTED, ANNUL_ADMIN)

DEFAULT_EXCLUDED_PAYMENT_METHODS: Final = ('apple_iap',)

# --- Билет --------------------------------------------------------------------
TICKET_ACTIVE: Final = 'active'
TICKET_PENDING_PROFILE: Final = 'pending_profile'
TICKET_WON: Final = 'won'
TICKET_BURNED: Final = 'burned'
TICKET_ANNULLED: Final = 'annulled'
TICKET_CARRIED: Final = 'carried'
TICKET_STATUSES: Final = (
    TICKET_ACTIVE,
    TICKET_PENDING_PROFILE,
    TICKET_WON,
    TICKET_BURNED,
    TICKET_ANNULLED,
    TICKET_CARRIED,
)
# Билеты, которые «живы» для участника (счётчик в разделе и напоминаниях).
LIVE_TICKET_STATUSES: Final = (TICKET_ACTIVE, TICKET_PENDING_PROFILE)
# Билеты, которые идут в лимит «максимум билетов на человека» (решение владельца №18).
CAPPED_TICKET_STATUSES: Final = (TICKET_ACTIVE, TICKET_PENDING_PROFILE, TICKET_WON)

# --- Эфир ---------------------------------------------------------------------
WINNER_CONFIRMED: Final = 'confirmed'
WINNER_REVOKED: Final = 'revoked'

REVOKE_PAYMENT_REFUND: Final = 'payment_refund'
REVOKE_PAYMENT_DISPUTED: Final = 'payment_disputed'
REVOKE_ADMIN_MISTAKE: Final = 'admin_mistake'
REVOKE_PROFILE_DELETED: Final = 'profile_deleted'
REVOKE_ACCOUNT_DELETED: Final = 'account_deleted'

HANDOVER_PENDING: Final = 'pending'
HANDOVER_CONTACTED: Final = 'contacted'
HANDOVER_HANDED_OVER: Final = 'handed_over'
HANDOVER_REFUSED: Final = 'refused'
HANDOVER_STATUSES: Final = (HANDOVER_PENDING, HANDOVER_CONTACTED, HANDOVER_HANDED_OVER, HANDOVER_REFUSED)

ENTRY_EXCLUDED_PAYMENT_REFUND: Final = 'payment_refund'
ENTRY_EXCLUDED_PAYMENT_DISPUTED: Final = 'payment_disputed'
ENTRY_EXCLUDED_ACCOUNT_DELETED: Final = 'account_deleted'
ENTRY_EXCLUDED_ADMIN: Final = 'admin'

LOOKUP_FOUND: Final = 'found'
LOOKUP_OUT_OF_RANGE: Final = 'out_of_range'
LOOKUP_NOT_A_NUMBER: Final = 'not_a_number'
LOOKUP_EXCLUDED: Final = 'excluded'
LOOKUP_TICKET_ALREADY_WON: Final = 'ticket_already_won'
LOOKUP_OWNER_ALREADY_WON: Final = 'owner_already_won'
LOOKUP_OWNER_DELETED: Final = 'owner_deleted'
LOOKUP_NOT_FROZEN: Final = 'not_frozen'

# Действия журнала эфира (raffle_draw_events.action).
EV_FREEZE: Final = 'freeze'
EV_UNFREEZE: Final = 'unfreeze'
EV_LOOKUP: Final = 'lookup'
EV_CONTACTS_SHOWN: Final = 'contacts_shown'
EV_PROFILE_OPENED: Final = 'profile_opened'
EV_WINNER_FIXED: Final = 'winner_fixed'
EV_WINNER_REVOKED: Final = 'winner_revoked'
EV_REDRAW_REQUIRED: Final = 'redraw_required'
EV_HANDOVER_CHANGED: Final = 'handover_changed'
EV_EXPORT: Final = 'export'
EV_COMPLETE: Final = 'complete'
EV_CANCEL: Final = 'cancel'
EV_REFUND_RESTORED: Final = 'refund_restored'
EV_PARTICIPANTS_CONTACTS: Final = 'participants_contacts'

# --- Анкета -------------------------------------------------------------------
PROFILE_FIELDS: Final = (
    'last_name',
    'first_name',
    'middle_name',
    'phone',
    'telegram_username',
    'whatsapp',
    'preferred_contact',
)
# Короткие коды полей для callback_data бота (rf:pe:{code}).
PROFILE_FIELD_CODES: Final = {
    'ln': 'last_name',
    'fn': 'first_name',
    'mn': 'middle_name',
    'ph': 'phone',
    'tg': 'telegram_username',
    'wa': 'whatsapp',
    'pc': 'preferred_contact',
}
PROFILE_CODE_BY_FIELD: Final = {field: code for code, field in PROFILE_FIELD_CODES.items()}
CONTACT_CHANNELS: Final = ('telegram', 'whatsapp', 'phone')
# Какое поле анкеты нужно включить, чтобы канал можно было выбрать.
CONTACT_CHANNEL_FIELD: Final = {'telegram': 'telegram_username', 'whatsapp': 'whatsapp', 'phone': 'phone'}

DEFAULT_PROFILE_FIELDS: Final = {
    'last_name': {'enabled': True, 'required': True},
    'first_name': {'enabled': True, 'required': True},
    'middle_name': {'enabled': True, 'required': False},
    'phone': {'enabled': True, 'required': True},
    'telegram_username': {'enabled': True, 'required': False},
    'whatsapp': {'enabled': True, 'required': False},
    'preferred_contact': {'enabled': True, 'required': False},
}

PD_CONSENT_DOCUMENT: Final = 'raffle_pd'
PD_WITHDRAWN_DOCUMENT: Final = 'raffle_pd_withdrawn'


def rules_consent_document(raffle_id: int) -> str:
    """Ключ согласия с правилами розыгрыша в legal_consents (String(32))."""
    return f'raffle_rules:{raffle_id}'


# --- Уведомления --------------------------------------------------------------
NOTIFY_TICKETS_ACCRUED: Final = 'tickets_accrued'
NOTIFY_REMINDER: Final = 'reminder'
NOTIFY_NUMBERS_ASSIGNED: Final = 'numbers_assigned'
NOTIFY_WINNER: Final = 'winner'
NOTIFY_TICKET_ANNULLED: Final = 'ticket_annulled'
NOTIFY_PROFILE_MISSING: Final = 'profile_missing'
NOTIFY_EVENTS: Final = (
    NOTIFY_TICKETS_ACCRUED,
    NOTIFY_REMINDER,
    NOTIFY_NUMBERS_ASSIGNED,
    NOTIFY_WINNER,
    NOTIFY_TICKET_ANNULLED,
    NOTIFY_PROFILE_MISSING,
)
REMINDER_OFFSETS: Final = (5, 3, 1, 0)
CHANNEL_TELEGRAM: Final = 'telegram'
CHANNEL_EMAIL: Final = 'email'
