"""Сценарий 3: покупка тарифа с баланса (кабинет и бот), продление, докупка трафика и устройств.

После каждого шага сверяем деньги (баланс и транзакции) и панель (срок, трафик, устройства).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from e2e.tests.support import GIB, BotChat, Cabinet, Stand, expect, wait_until
from e2e.tests.test_01_registration_trial import assert_panel_matches


def _tariff(catalog: dict[str, Any]) -> dict[str, Any]:
    return catalog['tariff']


def _price(tariff: dict[str, Any], days: int) -> int:
    for item in tariff['period_prices']:
        if item['days'] == days:
            return int(item['price_kopeks'])
    raise AssertionError(f'у тарифа нет периода {days}')


def _active_sub(stand: Stand, user_id: int) -> dict[str, Any]:
    subs = [s for s in stand.db.subscriptions(user_id) if s['status'] == 'active']
    assert len(subs) == 1, subs
    return subs[0]


def buy_tariff(stand: Stand, cabinet: Cabinet, tariff_id: int, days: int) -> dict[str, Any]:
    checkout_id = str(uuid.uuid4())
    body = {'checkout_id': checkout_id, 'tariff_id': tariff_id, 'period_days': days, 'as_copy': False}
    data = expect(cabinet.post('/subscription/purchase-tariff', body))
    assert data['success'] is True, data
    # Повтор того же checkout_id не списывает второй раз.
    repeat = cabinet.post('/subscription/purchase-tariff', body)
    assert repeat.status_code in {200, 409}, repeat.text
    return data


def test_cabinet_purchase_extend_traffic_devices(stand: Stand, catalog: dict[str, Any], cabinet_user: Cabinet) -> None:
    tariff = _tariff(catalog)
    user_id = cabinet_user.user.id
    price_30 = _price(tariff, 30)
    stand.fund(user_id, 100_000)

    options = expect(cabinet_user.get('/subscription/purchase-options'))
    assert options['sales_mode'] == 'tariffs'
    assert any(t['id'] == tariff['id'] for t in options['tariffs'])

    # --- покупка ---
    data = buy_tariff(stand, cabinet_user, tariff['id'], 30)
    assert data['charged_amount'] == price_30
    assert data['balance_kopeks'] == 100_000 - price_30
    assert stand.db.balance(user_id) == 100_000 - price_30
    (payment,) = stand.db.transactions(user_id, 'subscription_payment')
    assert payment['amount_kopeks'] == -price_30
    assert payment['is_completed'] is True
    sub = _active_sub(stand, user_id)
    assert sub['tariff_id'] == tariff['id']
    assert sub['is_trial'] is False
    assert sub['traffic_limit_gb'] == tariff['traffic_limit_gb']
    assert sub['device_limit'] == tariff['device_limit']
    assert catalog['squad_uuid'] in (sub['connected_squads'] or '')
    assert_panel_matches(stand, sub)
    end_after_purchase = sub['end_date']

    # --- продление на 30 дней ---
    current = cabinet_user.subscription()
    expected_end = current['subscription']['end_date'] if 'subscription' in current else current['end_date']
    renew = {
        'operation_id': str(uuid.uuid4()),
        'expected_end_date': expected_end,
        'period_days': 30,
    }
    renewed = expect(cabinet_user.post('/subscription/renew', renew))
    assert renewed['amount_paid_kopeks'] == price_30
    again = expect(cabinet_user.post('/subscription/renew', renew))  # тот же operation_id — без списания
    assert again['amount_paid_kopeks'] == price_30
    assert stand.db.balance(user_id) == 100_000 - 2 * price_30
    sub = _active_sub(stand, user_id)
    assert abs((sub['end_date'] - (end_after_purchase + timedelta(days=30))).total_seconds()) < 120
    assert_panel_matches(stand, sub)

    # --- докупка 10 ГБ трафика ---
    packages = expect(cabinet_user.get('/subscription/traffic-packages'))
    package = next(p for p in packages if p['gb'] == 10)
    balance_before = stand.db.balance(user_id)
    bought = expect(cabinet_user.post('/subscription/traffic', {'gb': 10}))
    assert bought['success'] is True
    assert stand.db.balance(user_id) == balance_before - package['price_kopeks']
    sub = _active_sub(stand, user_id)
    assert sub['traffic_accounting_mode'] == 'managed'

    def topped_up() -> dict[str, Any] | None:
        panel_user = stand.panel.user_of(sub)
        allowance = panel_user['trafficLimitBytes'] - stand.panel.used_bytes(panel_user)
        return panel_user if allowance >= (tariff['traffic_limit_gb'] + 10) * GIB else None

    panel_user = wait_until(topped_up, timeout=60, what='остаток трафика в панели вырос на 10 ГБ')
    # Управляемый учёт (#3416): панель не сбрасывает счётчик сама, лимит = использовано + остаток.
    assert panel_user['trafficLimitStrategy'] == 'NO_RESET'

    # --- докупка устройства ---
    quote = expect(cabinet_user.get('/subscription/devices/price', params={'devices': 1}))
    balance_before = stand.db.balance(user_id)
    devices = expect(cabinet_user.post('/subscription/devices/purchase', {'devices': 1}))
    assert devices['success'] is True
    assert devices['new_device_limit'] == tariff['device_limit'] + 1
    charged = balance_before - stand.db.balance(user_id)
    assert charged > 0, quote
    assert charged == devices['price_kopeks'], (charged, devices)
    sub = _active_sub(stand, user_id)
    assert sub['device_limit'] == tariff['device_limit'] + 1
    wait_until(
        lambda: stand.panel.user_of(sub)['hwidDeviceLimit'] == tariff['device_limit'] + 1,
        what='лимит устройств в панели',
    )

    assert_ledger_matches_balance(stand, user_id)


def assert_ledger_matches_balance(stand: Stand, user_id: int) -> None:
    """Баланс = сумма завершённых операций (зачисления «+», списания «−»)."""
    ledger = sum(t['amount_kopeks'] for t in stand.db.transactions(user_id) if t['is_completed'])
    assert ledger == stand.db.balance(user_id), (ledger, stand.db.transactions(user_id))


def test_cabinet_purchase_with_insufficient_funds_is_refused(
    stand: Stand, catalog: dict[str, Any], cabinet_user: Cabinet
) -> None:
    body = {'checkout_id': str(uuid.uuid4()), 'tariff_id': catalog['tariff']['id'], 'period_days': 30, 'as_copy': False}
    response = cabinet_user.post('/subscription/purchase-tariff', body)
    assert response.status_code == 402, response.text
    detail = response.json()['detail']
    assert detail['code'] == 'insufficient_funds'
    assert stand.db.subscriptions(cabinet_user.user.id) == []
    assert stand.db.transactions(cabinet_user.user.id, 'subscription_payment') == []


def test_bot_purchase_and_extend_from_balance(stand: Stand, catalog: dict[str, Any]) -> None:
    tariff = _tariff(catalog)
    chat = BotChat(stand)
    chat.send_text('/start', button='menu_buy')
    user = wait_until(lambda: stand.db.user_by_telegram(chat.user.id), what='пользователь бота')
    stand.fund(user['id'], 50_000)

    chat.press('menu_buy', button='tariff_')
    if any((b.get('callback_data') or '').startswith(f'tariff_select:{tariff["id"]}') for b in chat.buttons()):
        chat.press(f'tariff_select:{tariff["id"]}', button=f'tariff_period:{tariff["id"]}:30')
    chat.press(f'tariff_period:{tariff["id"]}:30', button=f'tariff_confirm:{tariff["id"]}:30:')
    chat.press(chat.button(f'tariff_confirm:{tariff["id"]}:30:'), button='menu_subscription', timeout=60)

    sub = wait_until(
        lambda: next(
            (s for s in stand.db.subscriptions(user['id']) if s['status'] == 'active' and s['remnawave_id']), None
        ),
        what='подписка из бота активна и в панели',
    )
    assert sub['tariff_id'] == tariff['id']
    assert stand.db.balance(user['id']) == 50_000 - _price(tariff, 30)
    panel_user = assert_panel_matches(stand, sub)
    assert panel_user['telegramId'] == chat.user.id

    # Продление из меню подписки.
    end_before = sub['end_date']
    chat.press('menu_subscription', button='subscription_extend')
    chat.press('subscription_extend', button='tariff_extend:')
    chat.press(chat.button('tariff_extend:').rsplit(':', 1)[0] + ':30', button='tariff_ext_confirm:')
    chat.press(chat.button('tariff_ext_confirm:'), timeout=60)
    sub = wait_until(
        lambda: (s := _active_sub(stand, user['id']))['end_date'] > end_before + timedelta(days=29) and s,
        what='подписка продлена',
    )
    assert stand.db.balance(user['id']) == 50_000 - 2 * _price(tariff, 30)
    assert_panel_matches(stand, sub)
    assert_ledger_matches_balance(stand, user['id'])
