"""Telegram and browsers call Ukrainian 'uk'; the bot's locale file is 'ua'."""

import pytest

from app.database.crud.user import _normalize_language_code
from app.localization.loader import load_locale
from app.localization.texts import get_default_rules, get_texts


@pytest.mark.parametrize('code', ['uk', 'uk-UA', 'UK', 'ua'])
def test_a_new_user_gets_the_ukrainian_locale(code):
    assert _normalize_language_code(code) == 'ua'


def test_a_user_saved_with_the_iso_code_reads_ukrainian():
    assert load_locale('uk') == load_locale('ua') != load_locale('ru')
    assert get_texts('uk').t('BACK') == get_texts('ua').t('BACK')
    assert get_default_rules('uk') == get_default_rules('ua')
