"""Строка про первое пополнение на экране реферальной программы (классическая схема).

Строка с наградой за первое пополнение не должна обещать «0 ₽ + 25%» или
«100 ₽ + 0%»: нулевые части не выводятся. Комбинированная строка использует
отдельный ключ, чтобы установки с копией локалей в ``LOCALES_PATH``, где
``REFERRAL_REWARD_INVITER`` остался со старым текстом, не получили «0 ₽».
"""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.handlers.referral as ref
from app.localization.texts import get_texts


LANGUAGES = ['ru', 'en', 'ua', 'zh', 'fa']
LOCALES_DIR = Path(ref.__file__).resolve().parents[1] / 'localization' / 'locales'


def _summary() -> dict:
    return {
        'invited_count': 0,
        'paid_referrals_count': 0,
        'active_referrals_count': 0,
        'conversion_rate': 0,
        'total_earned_kopeks': 12345,
        'month_earned_kopeks': 12345,
        'recent_earnings': [],
        'earnings_by_type': {},
    }


@pytest.fixture
def screen(monkeypatch):
    captured: dict[str, str] = {}

    async def fake_edit(_callback, text, _keyboard):
        captured['text'] = text

    settings_type = type(ref.settings)
    monkeypatch.setattr(settings_type, 'is_referral_program_enabled', lambda _self: True)
    monkeypatch.setattr(settings_type, 'is_referral_levels_scheme', lambda _self: False)
    monkeypatch.setattr(settings_type, 'get_bot_referral_link', lambda _self, code, bot: 'https://t.me/bot?start=X')
    monkeypatch.setattr(settings_type, 'get_cabinet_referral_link', lambda _self, code: None)
    monkeypatch.setattr(ref, 'edit_or_answer_photo', fake_edit)
    monkeypatch.setattr(ref, 'get_user_referral_summary', AsyncMock(return_value=_summary()))
    monkeypatch.setattr(ref.settings, 'REFERRAL_FIRST_TOPUP_BONUS_KOPEKS', 0, raising=False)
    monkeypatch.setattr(ref.settings, 'REFERRAL_MINIMUM_TOPUP_KOPEKS', 10000, raising=False)
    monkeypatch.setattr(ref.settings, 'REFERRAL_MAX_COMMISSION_PAYMENTS', 0, raising=False)
    monkeypatch.setattr(ref.settings, 'REFERRAL_RECURRING_COMMISSION_TIERS', '', raising=False)
    monkeypatch.setattr(ref.settings, 'REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT', None, raising=False)

    async def render(*, language: str, bonus: int, base: int, first: int | None = None) -> str:
        monkeypatch.setattr(ref.settings, 'REFERRAL_INVITER_BONUS_KOPEKS', bonus, raising=False)
        monkeypatch.setattr(ref.settings, 'REFERRAL_COMMISSION_PERCENT', base, raising=False)
        monkeypatch.setattr(ref.settings, 'REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT', first, raising=False)
        db_user = SimpleNamespace(id=1, telegram_id=1001, referral_code='X', language=language)
        db_user.referral_commission_percent = None
        callback = MagicMock()
        callback.bot.get_me = AsyncMock(return_value=SimpleNamespace(username='bot'))
        callback.answer = AsyncMock()
        await ref.show_referral_info(callback, db_user, AsyncMock())
        return captured['text']

    return render


@pytest.mark.parametrize('language', LANGUAGES)
async def test_bonus_and_commission_use_combined_key(screen, language):
    text = await screen(language=language, bonus=7000, base=25, first=50)
    texts = get_texts(language)

    assert texts.t('REFERRAL_REWARD_INVITER_WITH_COMMISSION').format(bonus=texts.format_price(7000), percent=50) in text
    # Регулярная комиссия — своей ставкой, а не ставкой первого платежа.
    assert texts.t('REFERRAL_REWARD_COMMISSION').format(percent=25) in text


@pytest.mark.parametrize('language', LANGUAGES)
async def test_zero_bonus_does_not_show_zero_amount(screen, language):
    text = await screen(language=language, bonus=0, base=25)
    texts = get_texts(language)

    assert '<b>' + texts.format_price(0) not in text
    inviter_prefix = texts.t('REFERRAL_REWARD_INVITER').split('{bonus}')[0]
    assert inviter_prefix not in text
    # Первый платёж идёт по той же ставке — её покрывает строка комиссии.
    first_prefix = texts.t('REFERRAL_REWARD_FIRST_COMMISSION').split('{percent}')[0]
    assert first_prefix not in text
    assert texts.t('REFERRAL_REWARD_COMMISSION').format(percent=25) in text


@pytest.mark.parametrize('language', LANGUAGES)
async def test_zero_commission_does_not_show_zero_percent(screen, language):
    text = await screen(language=language, bonus=7000, base=0)
    texts = get_texts(language)

    assert texts.t('REFERRAL_REWARD_INVITER').format(bonus=texts.format_price(7000)) in text
    assert '+ 0%' not in text


@pytest.mark.parametrize('language', LANGUAGES)
async def test_no_bonus_and_no_commission_shows_no_first_topup_line(screen, language):
    text = await screen(language=language, bonus=0, base=0)
    texts = get_texts(language)

    assert '<b>' + texts.format_price(0) not in text
    assert texts.t('REFERRAL_REWARD_INVITER').split('{bonus}')[0] not in text
    assert texts.t('REFERRAL_REWARD_FIRST_COMMISSION').split('{percent}')[0] not in text


@pytest.mark.parametrize('language', LANGUAGES)
@pytest.mark.parametrize('first', [50, 0])
async def test_distinct_first_payment_rate_without_bonus(screen, language, first):
    text = await screen(language=language, bonus=0, base=25, first=first)
    texts = get_texts(language)

    assert texts.t('REFERRAL_REWARD_FIRST_COMMISSION').format(percent=first) in text
    assert texts.t('REFERRAL_REWARD_COMMISSION').format(percent=25) in text
    assert '<b>' + texts.format_price(0) not in text


def _placeholders(value: str) -> set[str]:
    return set(re.findall(r'{(\w+)}', value))


@pytest.mark.parametrize('language', LANGUAGES)
def test_locale_placeholders(language):
    """``REFERRAL_REWARD_INVITER`` остаётся с одним ``{bonus}``: старые копии локалей не ломаются."""
    data = json.loads((LOCALES_DIR / f'{language}.json').read_text(encoding='utf-8'))

    assert _placeholders(data['REFERRAL_REWARD_INVITER']) == {'bonus'}
    assert _placeholders(data['REFERRAL_REWARD_INVITER_WITH_COMMISSION']) == {'bonus', 'percent'}
    assert _placeholders(data['REFERRAL_REWARD_FIRST_COMMISSION']) == {'percent'}
