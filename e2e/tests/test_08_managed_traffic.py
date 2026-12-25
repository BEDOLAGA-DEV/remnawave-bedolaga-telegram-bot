"""Сценарий 8: управляемый учёт трафика (#3416).

Нод с клиентами на стенде нет, поэтому потребление имитируем записью в `user_traffic`
панели. Инвариант: лимит в панели = использовано + остаток, который считает бот,
а на границе месяца бот выдаёт новый базовый пакет и сбрасывает счётчик в панели.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from e2e.tests.support import GIB, Cabinet, Stand, expect, wait_until


def _remaining_bytes(stand: Stand, sub_id: int) -> int:
    return int(
        stand.db.fetchval(
            'SELECT COALESCE(SUM(remaining_bytes), 0) FROM traffic_allowances WHERE subscription_id = $1 AND expires_at > now()',
            sub_id,
        )
    )


def _consume(stand: Stand, panel_id: int, used_bytes: int) -> None:
    """Имитация потребления: панель так хранит счётчик, который пишут ноды."""
    stand.panel_db.execute(
        'UPDATE user_traffic SET used_traffic_bytes = $2, lifetime_used_traffic_bytes = GREATEST(lifetime_used_traffic_bytes, $2) WHERE id = $1',
        panel_id,
        used_bytes,
    )


def _buy(stand: Stand, catalog: dict[str, Any], cabinet: Cabinet) -> dict[str, Any]:
    stand.fund(cabinet.user.id, 100_000)
    body = {'checkout_id': str(uuid.uuid4()), 'tariff_id': catalog['tariff']['id'], 'period_days': 30, 'as_copy': False}
    expect(cabinet.post('/subscription/purchase-tariff', body))
    (sub,) = [s for s in stand.db.subscriptions(cabinet.user.id) if s['status'] == 'active']
    return sub


def _invariant(stand: Stand, sub: dict[str, Any]) -> dict[str, Any] | None:
    panel_user = stand.panel.user_of(sub)
    used = stand.panel.used_bytes(panel_user)
    remaining = _remaining_bytes(stand, sub['id'])
    if panel_user['trafficLimitBytes'] == max(1, used + remaining):
        return {'panel': panel_user, 'used': used, 'remaining': remaining}
    return None


def test_traffic_purchase_keeps_consumed_traffic_and_month_reset(
    stand: Stand, catalog: dict[str, Any], cabinet_user: Cabinet
) -> None:
    tariff = catalog['tariff']
    sub = _buy(stand, catalog, cabinet_user)
    panel_id = int(sub['remnawave_id'])
    assert sub['traffic_accounting_mode'] == 'legacy'

    # Пользователь уже потратил 30 из 50 ГБ, потом докупает 10 ГБ.
    _consume(stand, panel_id, 30 * GIB)
    assert stand.panel.used_bytes(stand.panel.user(panel_id)) == 30 * GIB
    expect(cabinet_user.post('/subscription/traffic', {'gb': 10}))
    (sub,) = [s for s in stand.db.subscriptions(cabinet_user.user.id) if s['status'] == 'active']
    assert sub['traffic_accounting_mode'] == 'managed'

    state = wait_until(lambda: _invariant(stand, sub), timeout=60, what='лимит панели = использовано + остаток')
    assert state['panel']['trafficLimitStrategy'] == 'NO_RESET'
    expected_left = (tariff['traffic_limit_gb'] - 30 + 10) * GIB
    assert state['remaining'] == expected_left, (
        f'после докупки остаток {state["remaining"] / GIB:.1f} ГБ, ожидали {expected_left / GIB:.1f} ГБ '
        '(использованный до покупки трафик не должен возвращаться)'
    )
    view = cabinet_user.subscription()
    view = view.get('subscription', view)
    assert abs(view['traffic_remaining_gb'] - expected_left / GIB) < 0.1, view

    # Ещё 5 ГБ потребления — бот видит их при опросе панели и уменьшает остаток.
    _consume(stand, panel_id, stand.panel.used_bytes(state['panel']) + 5 * GIB)
    wait_until(
        lambda: _remaining_bytes(stand, sub['id']) == expected_left - 5 * GIB,
        timeout=120,
        what='остаток уменьшился на 5 ГБ после опроса панели',
    )
    wait_until(lambda: _invariant(stand, sub), timeout=60, what='инвариант после потребления')

    # Граница месяца: переносим ближайшую границу на «сейчас» (позже сброса счётчика при
    # переходе на управляемый учёт) — воркер выдаёт новый базовый пакет и сбрасывает счётчик.
    forced_at = datetime.now(UTC)
    stand.db.execute(
        'UPDATE traffic_accounting_states SET next_refresh_at = now(), next_delivery_at = NULL WHERE subscription_id = $1',
        sub['id'],
    )
    wait_until(
        lambda: stand.db.fetchval(
            "SELECT count(*) FROM traffic_allowances WHERE subscription_id = $1 AND operation_key LIKE 'base:calendar:%'",
            sub['id'],
        ),
        timeout=120,
        what='новый базовый пакет на границе месяца',
    )
    state_row = stand.db.fetchrow('SELECT * FROM traffic_accounting_states WHERE subscription_id = $1', sub['id'])
    assert state_row['next_refresh_at'] > forced_at
    base = stand.db.fetchrow(
        "SELECT * FROM traffic_allowances WHERE subscription_id = $1 AND operation_key LIKE 'base:calendar:%'",
        sub['id'],
    )
    assert base['granted_bytes'] == tariff['traffic_limit_gb'] * GIB

    def counter_reset() -> dict[str, Any] | None:
        panel_user = stand.panel.user(panel_id)
        reset_at = panel_user.get('lastTrafficResetAt')
        if reset_at and datetime.fromisoformat(reset_at.replace('Z', '+00:00')) >= forced_at - timedelta(seconds=1):
            return panel_user
        return None

    wait_until(counter_reset, timeout=120, what='счётчик панели сброшен на границе месяца')
    final = wait_until(lambda: _invariant(stand, sub), timeout=60, what='инвариант после сброса')
    assert final['used'] == 0
    assert final['remaining'] >= tariff['traffic_limit_gb'] * GIB
