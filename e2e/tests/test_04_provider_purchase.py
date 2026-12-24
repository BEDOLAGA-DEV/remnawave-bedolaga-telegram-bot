"""Сценарий 4: покупка тарифа «оплатой через провайдера».

Кабинет отвечает 402 и сохраняет корзину, пользователь платит недостающее через
провайдера, после вебхука подписка покупается сама (AUTO_PURCHASE_AFTER_TOPUP_ENABLED).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from e2e.tests.support import Cabinet, Stand, expect, start_payment, wait_until
from e2e.tests.test_01_registration_trial import assert_panel_matches
from e2e.tests.test_03_purchase import assert_ledger_matches_balance


@pytest.mark.parametrize('provider', ['platega', 'yookassa'])
def test_tariff_paid_through_provider_webhook(
    stand: Stand, catalog: dict[str, Any], cabinet_user: Cabinet, provider: str
) -> None:
    tariff = catalog['tariff']
    user_id = cabinet_user.user.id
    price = next(p['price_kopeks'] for p in tariff['period_prices'] if p['days'] == 30)
    body = {'checkout_id': str(uuid.uuid4()), 'tariff_id': tariff['id'], 'period_days': 30, 'as_copy': False}
    refused = cabinet_user.post('/subscription/purchase-tariff', body)
    assert refused.status_code == 402, refused.text
    missing = refused.json()['detail'].get('missing_amount') or price
    assert missing == price

    payment = start_payment(stand, cabinet_user, provider, price)
    expect(payment.succeed(), 200)

    sub = wait_until(
        lambda: next(
            (s for s in stand.db.subscriptions(user_id) if s['status'] == 'active' and s['remnawave_id']), None
        ),
        timeout=60,
        what='подписка куплена из корзины после оплаты',
    )
    assert sub['tariff_id'] == tariff['id']
    assert sub['is_trial'] is False
    assert stand.db.balance(user_id) == 0
    deposits = stand.db.transactions(user_id, 'deposit')
    purchases = stand.db.transactions(user_id, 'subscription_payment')
    assert [d['amount_kopeks'] for d in deposits] == [price]
    assert [p['amount_kopeks'] for p in purchases] == [-price]
    assert_ledger_matches_balance(stand, user_id)
    assert_panel_matches(stand, sub)

    # Повторный вебхук не покупает второй раз и не зачисляет снова.
    assert payment.succeed().status_code == 200
    assert len(stand.db.transactions(user_id, 'subscription_payment')) == 1
    assert stand.db.balance(user_id) == 0
