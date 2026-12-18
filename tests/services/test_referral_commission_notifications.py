"""Уведомления рефереру называют ту ставку, по которой реально начисляется комиссия.

``REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT`` действует только на первый платёж, а
строки «с каждого последующего пополнения» обязаны показывать регулярную ставку
(базовую или ступенчатую), а не базовую ставку партнёра.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.localization.texts import get_texts
from app.services import referral_service
from tests.services import test_referral_rewards_baseline as baseline


LANGUAGES = ['ru', 'en', 'ua', 'zh', 'fa']


@pytest.fixture
def wired(monkeypatch):
    data = baseline.wired.__wrapped__(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_referral_levels_scheme', lambda _self: False)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT', 50, raising=False)
    return data


def _inviter_text(wired) -> str:
    calls = referral_service.send_referral_notification.await_args_list
    return next(call for call in calls if call.kwargs['user'] is wired.referrer).args[2]


@pytest.mark.parametrize('language', LANGUAGES)
async def test_registration_notice_uses_first_and_recurring_rates(monkeypatch, wired, language):
    from app.services.referral_contest_service import referral_contest_service

    monkeypatch.setattr(referral_contest_service, 'on_referral_registration', AsyncMock())
    wired.referrer.language = language
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: None)

    assert await referral_service.process_referral_registration(db, 2, 1, bot=object()) is True

    text = _inviter_text(wired)
    texts = get_texts(language)
    assert texts.t('REFERRAL_GIFT_UI_012').format(value1=settings.format_price(7000), value2=50) in text
    assert texts.t('REFERRAL_GIFT_UI_013').format(value1=25) in text
    assert texts.t('REFERRAL_GIFT_UI_013').format(value1=50) not in text


@pytest.mark.parametrize('language', LANGUAGES)
async def test_registration_notice_uses_recurring_tier_rate(monkeypatch, wired, language):
    from app.services.referral_contest_service import referral_contest_service

    monkeypatch.setattr(referral_contest_service, 'on_referral_registration', AsyncMock())
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT', None, raising=False)
    monkeypatch.setattr(settings, 'REFERRAL_RECURRING_COMMISSION_TIERS', '3:30', raising=False)
    monkeypatch.setattr(referral_service, 'get_paid_referrals_count', AsyncMock(return_value=5))
    wired.referrer.language = language
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: None)

    assert await referral_service.process_referral_registration(db, 2, 1, bot=object()) is True

    text = _inviter_text(wired)
    texts = get_texts(language)
    assert texts.t('REFERRAL_GIFT_UI_012').format(value1=settings.format_price(7000), value2=25) in text
    assert texts.t('REFERRAL_GIFT_UI_013').format(value1=30) in text


@pytest.mark.parametrize('language', LANGUAGES)
async def test_first_topup_notice_promises_recurring_rate(wired, language):
    wired.referrer.language = language

    assert await referral_service.process_referral_topup(AsyncMock(), 2, 20000, bot=object()) is True

    # Начисление не меняется: первый платёж идёт по ставке первого платежа.
    by_user = {credit['user_id']: credit['amount'] for credit in wired.balance_credits}
    assert by_user[wired.referrer.id] == 7000 + 10000

    text = _inviter_text(wired)
    texts = get_texts(language)
    assert texts.t('REFERRAL_GIFT_UI_029').format(value1=50, value2=settings.format_price(10000)) in text
    assert texts.t('REFERRAL_GIFT_UI_027').format(value1=25) in text
    assert texts.t('REFERRAL_GIFT_UI_027').format(value1=50) not in text
