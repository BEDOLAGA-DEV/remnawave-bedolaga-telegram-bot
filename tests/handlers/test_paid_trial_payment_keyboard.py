"""Paid-trial payment choices: direct checkouts stay, plus one entry into the full top-up menu."""

import pytest
from aiogram import Dispatcher
from aiogram.types import CallbackQuery, User

from app.config import settings
from app.handlers.subscription import purchase
from app.handlers.subscription.purchase import _get_trial_payment_keyboard
from app.localization.texts import get_texts


def _buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


def _callbacks(markup):
    return [button.callback_data for button in _buttons(markup)]


@pytest.fixture
def no_direct_checkouts(monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_STARS_ENABLED', False)
    for name in (
        'is_yookassa_enabled',
        'is_cryptobot_enabled',
        'is_heleket_enabled',
        'is_mulenpay_enabled',
        'is_pal24_enabled',
        'is_anore_enabled',
        'is_payhot_enabled',
        'is_wata_enabled',
        'is_platega_enabled',
    ):
        monkeypatch.setattr(type(settings), name, lambda self: False)
    return monkeypatch


def test_top_up_entry_opens_balance_menu_before_back(no_direct_checkouts):
    callbacks = _callbacks(_get_trial_payment_keyboard('ru'))

    assert callbacks == ['balance_topup', 'menu_trial']


@pytest.mark.parametrize('lang', ['ru', 'en', 'ua', 'zh', 'fa'])
def test_top_up_entry_label_is_localized(no_direct_checkouts, lang):
    button = next(b for b in _buttons(_get_trial_payment_keyboard(lang)) if b.callback_data == 'balance_topup')

    assert button.text == get_texts(lang).t('SUBSCRIPTION_UI_TRIAL_TOPUP_BALANCE', '')
    assert button.text


def test_direct_checkouts_and_balance_payment_are_kept(no_direct_checkouts):
    no_direct_checkouts.setattr(settings, 'TELEGRAM_STARS_ENABLED', True)
    no_direct_checkouts.setattr(type(settings), 'is_cryptobot_enabled', lambda self: True)

    callbacks = _callbacks(_get_trial_payment_keyboard('ru', can_pay_from_balance=True))

    assert callbacks == [
        'trial_pay_with_balance',
        'trial_payment_stars',
        'trial_payment_cryptobot',
        'balance_topup',
        'menu_trial',
    ]


@pytest.mark.parametrize('provider', ['cryptobot', 'heleket', 'mulenpay', 'pal24', 'wata', 'platega'])
async def test_check_payment_button_opens_the_trial_screen(provider):
    dp = Dispatcher()
    purchase.register_handlers(dp)
    callback = CallbackQuery(
        id='1',
        from_user=User(id=1, is_bot=False, first_name='A'),
        chat_instance='1',
        data=f'check_trial_{provider}_77',
    )

    for handler in dp.callback_query.handlers:
        matched, _ = await handler.check(callback, state=None, raw_state=None)
        if matched:
            assert handler.callback is purchase.activate_trial
            return
    pytest.fail('nothing answers the button')
