"""Сценарий 5: возвраты и споры от провайдеров.

Ожидаемое поведение (по коду платёжного модуля):
* YooKassa `refund.succeeded`, Heleket `refund_paid`, Cashera `refunded`/`chargeback` — списать
  возвращённое с баланса (не ниже нуля), записать REFUND, повтор события не списывает снова;
* Platega `CHARGEBACKED` — только статус платежа и алерт админам, баланс не трогается.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from e2e.tests.support import Cabinet, Stand, expect, pay, wait_until
from e2e.tests.test_03_purchase import assert_ledger_matches_balance


AMOUNT = 20_000


def _refunds(stand: Stand, user_id: int) -> list[dict[str, Any]]:
    """Операции, которыми провайдерский возврат снят с баланса."""
    return [t for t in stand.db.transactions(user_id) if t['type'] in {'refund', 'withdrawal'}]


@pytest.mark.parametrize(
    'provider',
    [
        'yookassa',
        'heleket',
        pytest.param(
            'cashera',
            marks=pytest.mark.xfail(
                strict=True,
                reason='BUG-1: возврат Cashera пишет WITHDRAWAL с положительной суммой вместо REFUND со знаком «−»',
            ),
        ),
    ],
)
def test_provider_refund_debits_balance_once(stand: Stand, cabinet_user: Cabinet, provider: str) -> None:
    user_id = cabinet_user.user.id
    payment = pay(stand, cabinet_user, provider, AMOUNT)
    assert stand.db.balance(user_id) == AMOUNT

    expect(payment.reverse(), 200)
    wait_until(lambda: stand.db.balance(user_id) == 0, what=f'{provider}: возврат списан с баланса')
    (refund,) = _refunds(stand, user_id)
    assert refund['amount_kopeks'] == -AMOUNT
    assert refund['is_completed'] is True
    assert_ledger_matches_balance(stand, user_id)

    # Повтор того же события возврата — без второго списания.
    expect(payment.reverse('repeat') if provider == 'yookassa' else payment.reverse(), 200)
    assert stand.db.balance(user_id) == 0
    assert len(_refunds(stand, user_id)) == 1


def test_refund_after_balance_was_spent_never_goes_negative(
    stand: Stand, catalog: dict[str, Any], cabinet_user: Cabinet
) -> None:
    user_id = cabinet_user.user.id
    tariff = catalog['tariff']
    payment = pay(stand, cabinet_user, 'heleket', AMOUNT)
    body = {'checkout_id': str(uuid.uuid4()), 'tariff_id': tariff['id'], 'period_days': 30, 'as_copy': False}
    expect(cabinet_user.post('/subscription/purchase-tariff', body))
    left = stand.db.balance(user_id)
    assert 0 < left < AMOUNT

    expect(payment.reverse(), 200)
    wait_until(lambda: _refunds(stand, user_id), what='возврат записан')
    assert stand.db.balance(user_id) == 0
    (refund,) = _refunds(stand, user_id)
    assert refund['amount_kopeks'] == -left, 'списано больше, чем было на балансе'
    assert_ledger_matches_balance(stand, user_id)


def test_platega_chargeback_keeps_balance_and_alerts_admins(stand: Stand, cabinet_user: Cabinet) -> None:
    user_id = cabinet_user.user.id
    payment = pay(stand, cabinet_user, 'platega', AMOUNT)
    expect(payment.reverse('chargeback'), 200)
    wait_until(lambda: payment.refresh()['status'] == 'CHARGEBACKED', what='статус чарджбэка сохранён')
    assert payment.row['is_paid'] is True
    assert stand.db.balance(user_id) == AMOUNT
    assert _refunds(stand, user_id) == []
    # Алерт пишется в журнал ошибок до доставки в админ-чат (доставка троттлится).
    wait_until(
        lambda: stand.db.fetchval(
            "SELECT count(*) FROM system_error_events WHERE logger_name = 'app.platega_alert' AND context::text LIKE $1",
            f'%{payment.row["platega_transaction_id"]}%',
        ),
        what='алерт о чарджбэке в журнале ошибок',
    )
