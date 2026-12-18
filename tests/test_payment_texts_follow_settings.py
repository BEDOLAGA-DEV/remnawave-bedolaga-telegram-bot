"""Payment texts show the configured names and limits, not a fixed locale text.

The locales held static texts for these keys while the code meant to show the
configured display names, the enabled PayPalych methods and a Platega prompt
without an upper bound: the static text always won.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.handlers.balance import pal24, platega
from app.keyboards.inline import get_payment_methods_keyboard
from app.localization.texts import get_texts
from app.services import payment_method_config_service as config_service


LANGUAGES = ['ru', 'en', 'ua', 'zh', 'fa']


@pytest.fixture(autouse=True)
def no_saved_name_overrides(monkeypatch):
    monkeypatch.setattr(config_service, '_display_name_overrides', {})
    monkeypatch.setattr(config_service, '_display_sort_orders', {}, raising=False)


@pytest.mark.parametrize('language', LANGUAGES)
def test_payment_buttons_show_configured_display_names(monkeypatch, language):
    monkeypatch.setattr(type(settings), 'is_freekassa_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_freekassa_sbp_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_freekassa_card_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_riopay_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_platega_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'get_platega_active_methods', lambda self: [2])
    monkeypatch.setattr(settings, 'PLATEGA_INLINE_METHODS', False)
    monkeypatch.setattr(settings, 'FREEKASSA_DISPLAY_NAME', 'Synthetic Kassa')
    monkeypatch.setattr(settings, 'RIOPAY_DISPLAY_NAME', 'Synthetic Rio')
    monkeypatch.setattr(settings, 'PLATEGA_DISPLAY_NAME', 'Synthetic Platega')

    markup = get_payment_methods_keyboard(0, language)

    by_callback = {button.callback_data: button.text for row in markup.inline_keyboard for button in row}
    assert 'Synthetic Kassa' in by_callback['topup_freekassa']
    assert 'Synthetic Rio' in by_callback['topup_riopay']
    assert 'Synthetic Platega' in by_callback['topup_platega']


@pytest.mark.asyncio
@pytest.mark.parametrize('language', LANGUAGES)
@pytest.mark.parametrize('max_kopeks', [0, 5_000_000])
async def test_platega_prompt_matches_the_configured_limits(monkeypatch, language, max_kopeks):
    monkeypatch.setattr(settings, 'PLATEGA_MIN_AMOUNT_KOPEKS', 10_000)
    monkeypatch.setattr(settings, 'PLATEGA_MAX_AMOUNT_KOPEKS', max_kopeks)
    monkeypatch.setattr(platega, 'get_topup_amount_keyboard', AsyncMock(return_value=None))
    message = SimpleNamespace(edit_text=AsyncMock(), message_id=1, chat=SimpleNamespace(id=1))
    state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock(), get_data=AsyncMock(return_value={}))

    await platega._prompt_amount(message, SimpleNamespace(language=language), state, 2)

    text = message.edit_text.await_args.args[0]
    texts = get_texts(language)
    min_label = settings.format_price(10_000)
    if max_kopeks:
        expected = texts.t('PAYMENT_UI_AMOUNT_RANGE').format(
            min_amount=min_label, max_amount=settings.format_price(max_kopeks)
        )
    else:
        expected = texts.t('PAYMENT_UI_AMOUNT_MINIMUM').format(min_amount=min_label)
    assert expected in text
    assert '{' not in text


@pytest.mark.asyncio
@pytest.mark.parametrize('language', LANGUAGES)
@pytest.mark.parametrize(
    ('sbp', 'card', 'methods_key'),
    [
        (True, True, 'PAYMENT_UI_SBP_AND_CARD'),
        (True, False, 'PAYMENT_UI_SBP_LABEL'),
        (False, True, 'PAYMENT_UI_BANK_CARD'),
    ],
)
async def test_pal24_prompt_names_the_enabled_methods(monkeypatch, language, sbp, card, methods_key):
    monkeypatch.setattr(type(settings), 'is_pal24_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_pal24_sbp_button_visible', lambda self: sbp)
    monkeypatch.setattr(type(settings), 'is_pal24_card_button_visible', lambda self: card)
    monkeypatch.setattr(pal24, 'get_topup_amount_keyboard', AsyncMock(return_value=None))
    callback = SimpleNamespace(
        message=SimpleNamespace(edit_text=AsyncMock()),
        answer=AsyncMock(),
        from_user=SimpleNamespace(id=1),
    )
    state = SimpleNamespace(set_state=AsyncMock(), update_data=AsyncMock(), get_data=AsyncMock(return_value={}))

    await pal24.start_pal24_payment(callback, SimpleNamespace(language=language, restriction_topup=False), state)

    text = callback.message.edit_text.await_args.args[0]
    assert get_texts(language).t(methods_key) in text
    assert '{' not in text


@pytest.mark.asyncio
async def test_platega_prompt_keeps_operator_text_with_old_placeholders(monkeypatch):
    """Свой PLATEGA_TOPUP_PROMPT оператора со старыми {min_amount}/{max_amount} по-прежнему открывается."""
    monkeypatch.setattr(settings, 'PLATEGA_MIN_AMOUNT_KOPEKS', 10_000)
    monkeypatch.setattr(settings, 'PLATEGA_MAX_AMOUNT_KOPEKS', 5_000_000)
    monkeypatch.setattr(platega, 'get_topup_amount_keyboard', AsyncMock(return_value=None))
    operator_texts = get_texts('ru')
    operator_texts._values['PLATEGA_TOPUP_PROMPT'] = 'Synthetic {method_name}: {min_amount} - {max_amount}'
    monkeypatch.setattr(platega, 'get_texts', lambda language: operator_texts)
    message = SimpleNamespace(edit_text=AsyncMock(), message_id=1, chat=SimpleNamespace(id=1))
    state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock(), get_data=AsyncMock(return_value={}))

    await platega._prompt_amount(message, SimpleNamespace(language='ru'), state, 2)

    text = message.edit_text.await_args.args[0]
    assert f'{settings.format_price(10_000)} - {settings.format_price(5_000_000)}' in text
