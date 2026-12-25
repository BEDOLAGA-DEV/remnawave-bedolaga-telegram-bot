from aiogram.types import CallbackQuery, Message, TelegramObject

from app.states import RegistrationStates


REGISTRATION_STATES = frozenset(
    {
        RegistrationStates.waiting_for_language.state,
        RegistrationStates.waiting_for_rules_accept.state,
        RegistrationStates.waiting_for_privacy_policy_accept.state,
        RegistrationStates.waiting_for_referral_code.state,
    }
)

REGISTRATION_CALLBACKS = frozenset(
    {
        'rules_accept',
        'rules_decline',
        'privacy_policy_accept',
        'privacy_policy_decline',
        'referral_skip',
    }
)

LANGUAGE_SELECT_PREFIX = 'language_select:'

# States in which start.py registers a plain-message handler (referral or promo
# code typed during registration).
REGISTRATION_TEXT_STATES = frozenset(
    {
        RegistrationStates.waiting_for_rules_accept.state,
        RegistrationStates.waiting_for_referral_code.state,
    }
)


def _is_registration_callback(event: TelegramObject) -> bool:
    return (
        isinstance(event, CallbackQuery)
        and bool(event.data)
        and (event.data in REGISTRATION_CALLBACKS or event.data.startswith(LANGUAGE_SELECT_PREFIX))
    )


def is_registration_process(event: TelegramObject, current_state: str | None) -> bool:
    """User is somewhere in the registration flow (used for not-yet-registered users)."""
    if current_state in REGISTRATION_STATES:
        return True

    return _is_registration_callback(event)


def is_registration_handler_event(event: TelegramObject, current_state: str | None) -> bool:
    """The update is addressed to a registration handler itself.

    Narrower than ``is_registration_process``: being in a registration state
    is not enough. Only the registration buttons, and plain text typed in the
    states where registration expects a referral or promo code, qualify. Any
    other button or command pressed mid-registration goes through the regular
    checks (required channel subscription).
    """
    if _is_registration_callback(event):
        return True

    if isinstance(event, Message) and current_state in REGISTRATION_TEXT_STATES:
        text = event.text or ''
        return bool(text) and not text.startswith('/')

    return False
