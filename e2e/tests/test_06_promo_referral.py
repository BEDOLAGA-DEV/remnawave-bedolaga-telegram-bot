"""Сценарий 6: промокоды (баланс, дни подписки) и реферальные начисления."""

from __future__ import annotations

import json
import secrets
import time
from datetime import timedelta
from typing import Any

import pytest

from e2e.tests.support import BotChat, Stand, expect, pay, wait_until
from e2e.tests.test_01_registration_trial import assert_panel_matches
from e2e.tests.test_03_purchase import assert_ledger_matches_balance


COMMISSION_PERCENT = 25  # REFERRAL_COMMISSION_PERCENT стенда
FIRST_TOPUP_BONUS = 10_000  # REFERRAL_FIRST_TOPUP_BONUS_KOPEKS — приглашённому
INVITER_BONUS = 10_000  # REFERRAL_INVITER_BONUS_KOPEKS — пригласившему


def _promo(stand: Stand, **fields: Any) -> str:
    code = f'E2E{secrets.token_hex(4).upper()}'
    body = {
        'code': code,
        'type': 'balance',
        'balance_bonus_kopeks': 0,
        'subscription_days': 0,
        'traffic_gb': 0,
        'max_uses': 10,
        'valid_from': None,
        'valid_until': None,
        'is_active': True,
        'first_purchase_only': False,
        'promo_group_id': None,
        'tariff_id': None,
        **fields,
    }
    expect(stand.admin().post('/admin/promocodes', body), 200, 201)
    return code


def test_balance_promocode_is_single_use(stand: Stand, catalog: dict[str, Any]) -> None:
    code = _promo(stand, type='balance', balance_bonus_kopeks=5_000, max_uses=1)
    first, second = stand.cabinet(), stand.cabinet()
    first.register_email()
    second.register_email()

    data = expect(first.post('/promocode/activate', {'code': code}))
    assert data['success'] is True
    assert stand.db.balance(first.user.id) == 5_000
    assert_ledger_matches_balance(stand, first.user.id)

    again = first.post('/promocode/activate', {'code': code})
    assert again.status_code == 400, again.text
    exhausted = second.post('/promocode/activate', {'code': code})
    assert exhausted.status_code == 400, exhausted.text
    assert stand.db.balance(first.user.id) == 5_000
    assert stand.db.balance(second.user.id) == 0


def test_days_promocode_extends_subscription_in_panel(stand: Stand, catalog: dict[str, Any]) -> None:
    cabinet = stand.cabinet()
    cabinet.register_email()
    expect(cabinet.post('/subscription/trial', {}))
    (before,) = stand.db.subscriptions(cabinet.user.id)

    code = _promo(stand, type='subscription_days', subscription_days=7)
    expect(cabinet.post('/promocode/activate', {'code': code}))
    after = wait_until(
        lambda: (s := stand.db.subscriptions(cabinet.user.id)[0])['end_date'] > before['end_date'] and s,
        what='срок подписки продлён промокодом',
    )
    assert abs((after['end_date'] - before['end_date'] - timedelta(days=7)).total_seconds()) < 120
    wait_until(lambda: assert_panel_matches(stand, stand.db.subscriptions(cabinet.user.id)[0]), what='панель')


def test_referral_commission_for_cabinet_topups(stand: Stand, catalog: dict[str, Any]) -> None:
    referrer = stand.cabinet()
    referrer.register_email()
    referee = stand.cabinet()
    referee.register_email(referral_code=referrer.user.referral_code)
    assert stand.db.user(referee.user.id)['referred_by_id'] == referrer.user.id

    pay(stand, referee, 'platega', 15_000)
    commission = 15_000 * COMMISSION_PERCENT // 100
    wait_until(
        lambda: stand.db.balance(referrer.user.id) == commission + INVITER_BONUS,
        what=f'пригласившему начислено {commission + INVITER_BONUS} (комиссия + бонус за первое пополнение)',
    )
    assert stand.db.balance(referee.user.id) == 15_000 + FIRST_TOPUP_BONUS
    rewards = stand.db.transactions(referrer.user.id, 'referral_reward')
    assert sum(t['amount_kopeks'] for t in rewards) == commission + INVITER_BONUS
    earnings = stand.db.fetch('SELECT * FROM referral_earnings WHERE user_id = $1', referrer.user.id)
    assert {e['referral_id'] for e in earnings} == {referee.user.id}
    assert sum(e['amount_kopeks'] for e in earnings) == commission + INVITER_BONUS

    # Второе пополнение — только комиссия, без повторных бонусов.
    pay(stand, referee, 'heleket', 20_000)
    wait_until(
        lambda: stand.db.balance(referrer.user.id) == commission + INVITER_BONUS + 20_000 * COMMISSION_PERCENT // 100,
        what='комиссия со второго пополнения',
    )
    assert stand.db.balance(referee.user.id) == 15_000 + FIRST_TOPUP_BONUS + 20_000
    assert_ledger_matches_balance(stand, referrer.user.id)
    assert_ledger_matches_balance(stand, referee.user.id)


def test_referral_via_bot_start_link_and_tribute_payment(stand: Stand, catalog: dict[str, Any]) -> None:
    referrer = stand.cabinet()
    referrer.register_email()
    chat = BotChat(stand)
    chat.send_text(f'/start {referrer.user.referral_code}', button='menu_balance')
    referee = wait_until(lambda: stand.db.user_by_telegram(chat.user.id), what='приглашённый зарегистрирован')
    assert referee['referred_by_id'] == referrer.user.id

    payload = {
        'name': 'new_donation',
        'created_at': f'2026-12-24T00:00:{time.time_ns() % 60:02d}.{time.time_ns() % 10**6:06d}Z',
        'sent_at': '2026-12-24T00:00:00Z',
        'payload': {
            'donation_request_id': 4242,
            'donation_name': 'E2E',
            'amount': 30_000,
            'currency': 'RUB',
            'telegram_user_id': chat.user.id,
        },
    }
    expect(stand.providers.tribute_webhook(payload), 200)
    wait_until(lambda: stand.db.balance(referee['id']) >= 30_000, what='Tribute зачислил пополнение')
    commission = 30_000 * COMMISSION_PERCENT // 100
    wait_until(
        lambda: stand.db.balance(referrer.user.id) == commission + INVITER_BONUS,
        what='комиссия пригласившему с Tribute',
    )
    # Повтор того же события Tribute — без второго зачисления.
    expect(stand.providers.tribute_webhook(payload), 200)
    time.sleep(2)
    deposits = [t for t in stand.db.transactions(referee['id'], 'deposit') if t['payment_method'] == 'tribute']
    assert len(deposits) == 1, json.dumps(deposits, default=str)
    # Пользователь получил уведомление о пополнении в Telegram.
    assert stand.tg.calls(chat_id=chat.user.id, method='sendMessage')


@pytest.mark.parametrize('provider', ['cashera', 'yookassa'])
def test_provider_refund_reverses_referral_commission(stand: Stand, catalog: dict[str, Any], provider: str) -> None:
    referrer = stand.cabinet()
    referrer.register_email()
    referee = stand.cabinet()
    referee.register_email(referral_code=referrer.user.referral_code)
    payment = pay(stand, referee, provider, 20_000)
    commission = 20_000 * COMMISSION_PERCENT // 100
    wait_until(lambda: stand.db.balance(referrer.user.id) == commission + INVITER_BONUS, what='комиссия начислена')

    expect(payment.reverse(), 200)
    wait_until(
        lambda: stand.db.balance(referrer.user.id) <= INVITER_BONUS,
        timeout=30,
        what=f'{provider}: комиссия пригласившего сторнирована после возврата',
    )


def test_partial_refunds_reverse_the_commission_by_share(stand: Stand, catalog: dict[str, Any]) -> None:
    referrer = stand.cabinet()
    referrer.register_email()
    referee = stand.cabinet()
    referee.register_email(referral_code=referrer.user.referral_code)
    payment = pay(stand, referee, 'yookassa', 20_000)
    earned = 20_000 * COMMISSION_PERCENT // 100 + INVITER_BONUS
    wait_until(lambda: stand.db.balance(referrer.user.id) == earned, what='комиссия начислена')
    before = stand.db.balance(referee.user.id)

    def refund_half() -> None:
        refund_id = stand.providers.yookassa_refund(payment.row['yookassa_payment_id'], '100.00')
        for _ in range(2):  # повтор уведомления о том же возврате
            expect(stand.providers.yookassa_webhook('refund.succeeded', refund_id), 200)

    refund_half()
    wait_until(lambda: stand.db.balance(referee.user.id) == before - 10_000, what='списана половина')
    wait_until(lambda: stand.db.balance(referrer.user.id) == earned // 2, what='снята половина комиссии')

    refund_half()
    wait_until(lambda: stand.db.balance(referrer.user.id) == 0, what='после двух половин комиссия снята целиком')
    assert_ledger_matches_balance(stand, referee.user.id)
