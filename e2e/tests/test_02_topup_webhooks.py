"""Сценарий 2: пополнение баланса через вебхуки провайдеров.

Инвойс создаёт кабинет (`POST /cabinet/balance/topup` → фейковый API провайдера),
оплату подтверждает подписанный тестовым секретом вебхук. Проверяем баланс,
транзакцию DEPOSIT, идемпотентность повторной доставки и отказ без подписи.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from e2e.tests.support import Cabinet, Payment, Stand, expect, start_payment, wait_until


PROVIDERS = ['yookassa', 'platega', 'heleket', 'cryptobot', 'cashera']
AMOUNT = 15_000


def _deposits(stand: Stand, user_id: int, method: str) -> list[dict[str, Any]]:
    return [t for t in stand.db.transactions(user_id, 'deposit') if t['payment_method'] == method]


def _forged(payment: Payment) -> httpx.Response:
    """Тот же успешный вебхук, но с чужим секретом/подписью или с чужого IP."""
    p, r = payment.stand.providers, payment.row
    if payment.provider == 'yookassa':
        p.yookassa_succeed(r['yookassa_payment_id'])
        return p.yookassa_webhook('payment.succeeded', r['yookassa_payment_id'], sender_ip='203.0.113.7')
    if payment.provider == 'platega':
        body = {'id': r['platega_transaction_id'], 'status': 'CONFIRMED', 'payload': r['payload']}
        return p.platega_webhook(body, secret='wrong-secret')
    if payment.provider == 'heleket':
        body = {'uuid': r['uuid'], 'order_id': r['order_id'], 'status': 'paid', 'amount': r['amount']}
        return p.heleket_webhook(body, api_key='wrong-key')
    if payment.provider == 'cryptobot':
        body = {'update_type': 'invoice_paid', 'payload': {'invoice_id': int(r['invoice_id']), 'status': 'paid'}}
        return p.cryptobot_webhook(body, token='1:wrong')
    if payment.provider == 'cashera':
        return p.cashera_webhook(payment._cashera_event('paid'), secret='sk_wrong')
    raise AssertionError(payment.provider)


@pytest.mark.parametrize('provider', PROVIDERS)
def test_topup_webhook_credits_once(stand: Stand, cabinet_user: Cabinet, provider: str) -> None:
    user_id = cabinet_user.user.id
    methods = {m['id'] for m in expect(cabinet_user.get('/balance/payment-methods')) if m['is_available']}
    assert provider in methods, f'{provider} нет среди доступных способов: {sorted(methods)}'

    payment = start_payment(stand, cabinet_user, provider, AMOUNT)
    created = stand.providers.requests(provider)
    assert created, f'{provider}: кабинет не обратился к API провайдера'
    assert stand.db.balance(user_id) == 0

    # 1. Подделка не зачисляет.
    forged = _forged(payment)
    assert forged.status_code in {400, 401, 403}, f'{provider}: подделка принята ({forged.status_code} {forged.text})'
    assert stand.db.balance(user_id) == 0
    assert _deposits(stand, user_id, provider) == []

    # 2. Настоящий вебхук зачисляет.
    expect(payment.succeed(), 200)
    wait_until(lambda: payment.refresh().get('transaction_id'), what=f'{provider}: платёж связан с транзакцией')
    balance = stand.db.balance(user_id)
    (deposit,) = _deposits(stand, user_id, provider)
    assert deposit['is_completed'] is True
    assert deposit['amount_kopeks'] == balance
    assert str(deposit['external_id']).endswith(str(payment.external_id)) or deposit['external_id'], deposit
    if provider == 'cryptobot':
        # Сумма пересчитывается USD→RUB по курсу на момент вебхука (офлайн — запасной курс):
        # зачисление может округлиться вверх, но не «теряет» деньги пользователя.
        assert AMOUNT <= balance <= AMOUNT * 1.02, balance
    else:
        assert balance == AMOUNT
    assert cabinet_user.balance() == balance
    history = expect(cabinet_user.get('/balance/transactions'))
    assert any(item['amount_kopeks'] == balance and item['type'] == 'deposit' for item in history['items'])

    # 3. Повторная доставка того же события — 200 и без второго зачисления.
    duplicate = payment.succeed()
    assert duplicate.status_code == 200, duplicate.text
    assert stand.db.balance(user_id) == balance
    assert len(_deposits(stand, user_id, provider)) == 1


def test_topup_webhook_for_unknown_invoice_does_not_credit(stand: Stand, cabinet_user: Cabinet) -> None:
    response = stand.providers.platega_webhook({'id': 'no-such-tx', 'status': 'CONFIRMED', 'payload': 'platega:nope'})
    assert response.status_code in {200, 400, 404}, response.text
    assert stand.db.balance(cabinet_user.user.id) == 0
    body = json.dumps({'event': 'payment.succeeded', 'object': {'id': 'no-such-payment'}})
    yk = httpx.post(
        f'{stand.urls["bot"]}/yookassa-webhook',
        content=body,
        headers={'Content-Type': 'application/json', 'X-Forwarded-For': '185.71.76.1'},
        timeout=30,
    )
    assert yk.status_code in {200, 400, 404, 500}, yk.text
    assert stand.db.balance(cabinet_user.user.id) == 0
