"""The registration bypass of the required-channel gate covers registration handlers only (BOT-11).

It used to key on the FSM state alone: while a user sat in a registration
state, ANY button or command skipped the channel subscription check.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, Message

import app.middlewares.channel_checker as mw
from app.config import settings
from app.states import RegistrationStates
from app.utils.check_reg_process import is_registration_handler_event


REFERRAL_STATE = RegistrationStates.waiting_for_referral_code.state
LANGUAGE_STATE = RegistrationStates.waiting_for_language.state


def _callback(data: str) -> MagicMock:
    event = MagicMock(spec=CallbackQuery)
    event.data = data
    event.from_user = SimpleNamespace(id=777, language_code='ru')
    return event


def _message(text: str) -> MagicMock:
    event = MagicMock(spec=Message)
    event.text = text
    event.from_user = SimpleNamespace(id=777, language_code='ru')
    return event


@pytest.mark.parametrize(
    ('event', 'state', 'expected'),
    [
        (_callback('referral_skip'), REFERRAL_STATE, True),
        (_callback('rules_accept'), None, True),
        (_callback('language_select:en'), LANGUAGE_STATE, True),
        (_message('PROMO2026'), REFERRAL_STATE, True),
        (_callback('menu_subscription'), REFERRAL_STATE, False),
        (_callback('subscription_extend'), LANGUAGE_STATE, False),
        (_message('/menu'), REFERRAL_STATE, False),
        (_message('hello'), LANGUAGE_STATE, False),
        (_message('hello'), None, False),
    ],
)
def test_bypass_is_limited_to_registration_handlers(event, state, expected):
    assert is_registration_handler_event(event, state) is expected


async def test_menu_button_in_registration_state_is_gated(monkeypatch):
    monkeypatch.setattr(settings, 'CHANNEL_IS_REQUIRED_SUB', True)
    monkeypatch.setattr(settings, 'ADMIN_IDS', '')
    monkeypatch.setattr('app.services.support_settings_service.SupportSettingsService.is_moderator', lambda _id: False)
    channels = AsyncMock(
        return_value=[{'channel_id': '-1001', 'is_subscribed': False, 'disable_trial_on_leave': False}]
    )
    monkeypatch.setattr(mw.channel_subscription_service, 'get_channels_with_status', channels)
    monkeypatch.setattr(mw.channel_subscription_service, 'bot', object())
    deny = AsyncMock(return_value=None)
    monkeypatch.setattr(mw.ChannelCheckerMiddleware, '_deny_message', deny)
    monkeypatch.setattr(mw.ChannelCheckerMiddleware, '_capture_start_payload', AsyncMock())

    state = SimpleNamespace(get_state=AsyncMock(return_value=REFERRAL_STATE))
    handler = AsyncMock(return_value='handled')

    result = await mw.ChannelCheckerMiddleware()(
        handler, _callback('menu_subscription'), {'state': state, 'bot': object()}
    )

    assert result is None
    handler.assert_not_awaited()
    channels.assert_awaited_once_with(777)
    deny.assert_awaited_once()

    # The registration button itself still goes straight to its handler.
    channels.reset_mock()
    result = await mw.ChannelCheckerMiddleware()(handler, _callback('referral_skip'), {'state': state, 'bot': object()})
    assert result == 'handled'
    channels.assert_not_awaited()
