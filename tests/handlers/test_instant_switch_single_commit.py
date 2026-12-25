"""Мгновенная смена тарифа в боте: списание, новый тариф и запись в истории — одним commit.

Панель, события и уведомление админу идут только после commit, а ключ операции
учёта трафика берётся из записи в истории, а не из текущего времени.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.handlers.subscription.tariff_purchase as tp
from app.database.models import Tariff
from app.services.pricing_engine import TariffSwitchResult, pricing_engine
from app.services.tariff_switch_policy import TariffSwitchLimits


OLD_TARIFF = Tariff(
    id=1,
    name='Старый',
    is_active=True,
    is_daily=False,
    period_prices={'30': 10000},
    daily_price_kopeks=0,
    traffic_limit_gb=50,
    device_limit=2,
)
NEW_TARIFF = Tariff(
    id=2,
    name='Новый',
    is_active=True,
    is_daily=False,
    period_prices={'30': 30000},
    daily_price_kopeks=0,
    traffic_limit_gb=100,
    device_limit=3,
    allowed_squads=['squad-1'],
)


def _subscription():
    return SimpleNamespace(
        id=7,
        user_id=1,
        tariff_id=OLD_TARIFF.id,
        tariff=OLD_TARIFF,
        is_trial=False,
        status='active',
        end_date=datetime.now(UTC) + timedelta(days=20),
        device_limit=2,
        traffic_limit_gb=50,
        traffic_used_gb=10.0,
        purchased_traffic_gb=0,
        traffic_reset_at=None,
        connected_squads=[],
        daily_devices_billing_version=0,
        remnawave_id=None,
        traffic_accounting_mode='legacy',
    )


@pytest.fixture
def flow(monkeypatch):
    import app.database.crud.transaction as transaction_crud
    import app.database.crud.user as user_crud
    import app.services.grace_access_echo as grace
    import app.services.traffic_accounting_service as accounting
    import app.services.traffic_purchase_service as purchase

    calls: list[tuple] = []
    sub = _subscription()
    db_user = MagicMock(id=1, language='ru', balance_kopeks=100_000, remnawave_id=None)
    panel = object()

    async def get_tariff(db, tariff_id):
        return {OLD_TARIFF.id: OLD_TARIFF, NEW_TARIFF.id: NEW_TARIFF}.get(tariff_id)

    async def charge(*args, **kwargs):
        calls.append(('charge', kwargs.get('commit', True)))
        return True

    async def create_transaction(db, **kwargs):
        calls.append(('create_transaction', kwargs.get('commit', True), kwargs['amount_kopeks']))
        return SimpleNamespace(id=555)

    async def change_tariff(db, subscription, accounting_panel, *, operation_key, reset_base):
        calls.append(('accounting', operation_key))

    async def set_limit(db, subscription, tariff):
        subscription.traffic_limit_gb = tariff.traffic_limit_gb

    async def commit():
        calls.append(('commit',))

    async def emit(*args, **kwargs):
        calls.append(('emit', kwargs['amount_kopeks']))

    async def notify(*args, **kwargs):
        calls.append(('admin', args[3].id if args[3] is not None else None))

    async def panel_sync(db, subscription, **kwargs):
        calls.append(('panel',))
        return object()

    db = AsyncMock()
    db.commit = AsyncMock(side_effect=commit)

    monkeypatch.setattr(tp.settings, 'TARIFF_SWITCH_RESET_FREE_DAYS', False)
    monkeypatch.setattr(tp.settings, 'TARIFF_SWITCH_UPGRADE_ENABLED', True)
    monkeypatch.setattr(tp.settings, 'TARIFF_SWITCH_DOWNGRADE_ENABLED', True)
    monkeypatch.setattr(type(tp.settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(tp, 'get_tariff_by_id', get_tariff)
    monkeypatch.setattr(tp, '_resolve_switch_subscription', AsyncMock(return_value=(sub, sub.id)))
    monkeypatch.setattr(tp, '_reject_unavailable_tariff', AsyncMock(return_value=False))
    monkeypatch.setattr(tp, '_reject_paid_to_free_switch', AsyncMock(return_value=False))
    monkeypatch.setattr(tp, '_reject_unavailable_checkout_squads', AsyncMock(return_value=False))
    monkeypatch.setattr(tp, 'subtract_user_balance', charge)
    monkeypatch.setattr(tp, 'apply_tariff_traffic_limit', set_limit)
    limits = TariffSwitchLimits(traffic_limit_gb=100, kept_traffic_gb=0, device_limit=2, extra_devices=0)
    monkeypatch.setattr(tp, 'tariff_switch_limits', AsyncMock(return_value=limits))
    monkeypatch.setattr('app.services.tariff_switch_policy.TariffSwitchLimits.terms', lambda *_: 'shown')
    monkeypatch.setattr(tp, 'create_transaction', create_transaction)
    monkeypatch.setattr(tp, 'should_create_panel_account', AsyncMock(return_value=False))
    monkeypatch.setattr(
        tp, 'SubscriptionService', lambda: SimpleNamespace(update_remnawave_user=panel_sync, create_remnawave_user=None)
    )
    monkeypatch.setattr(
        tp, 'AdminNotificationService', lambda bot: SimpleNamespace(send_subscription_purchase_notification=notify)
    )
    switch_cost = {'value': 20000}
    monkeypatch.setattr(
        pricing_engine,
        'calculate_tariff_switch_cost',
        lambda *args, **kwargs: TariffSwitchResult(
            upgrade_cost=switch_cost['value'],
            is_upgrade=switch_cost['value'] > 0,
            raw_cost=switch_cost['value'],
            group_discount_pct=0,
            offer_discount_pct=0,
        ),
    )
    monkeypatch.setattr(user_crud, 'lock_user_for_pricing', AsyncMock(return_value=db_user))
    monkeypatch.setattr(purchase, 'prepare_user_tariff_switch', AsyncMock(return_value=(sub, panel)))
    monkeypatch.setattr(accounting, 'change_managed_tariff_locked', change_tariff)
    monkeypatch.setattr(grace, 'undo_grace_overlay_echo', AsyncMock())
    monkeypatch.setattr(transaction_crud, 'emit_transaction_side_effects', emit)

    callback = MagicMock()
    callback.data = f'instant_sw_confirm:{NEW_TARIFF.id}:shown'
    callback.answer = AsyncMock()
    callback.message.edit_text = AsyncMock()
    callback.message.answer = AsyncMock()
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={})
    return SimpleNamespace(calls=calls, callback=callback, db=db, db_user=db_user, state=state, switch_cost=switch_cost)


async def test_paid_switch_records_transaction_in_the_debit_commit(flow):
    await tp.confirm_instant_switch(flow.callback, flow.db_user, flow.db, flow.state)

    calls = flow.calls
    names = [c[0] for c in calls]
    # Первый commit — на входе (учёт открывает свою сессию); дальше один commit на всё списание.
    debit_commit = names.index('commit', names.index('charge'))
    assert names.count('commit') == 2
    assert ('charge', False) in calls[:debit_commit]
    assert ('create_transaction', False, 20000) in calls[:debit_commit]
    assert ('accounting', 'user-switch:555') in calls[:debit_commit]
    # После commit: события, уведомление админу, затем панель.
    assert names[debit_commit + 1 :] == ['emit', 'admin', 'panel']
    assert ('admin', 555) in calls


async def test_free_switch_keys_accounting_by_its_history_record(flow):
    flow.switch_cost['value'] = 0
    await tp.confirm_instant_switch(flow.callback, flow.db_user, flow.db, flow.state)

    calls = flow.calls
    names = [c[0] for c in calls]
    debit_commit = len(names) - 1 - names[::-1].index('commit')
    assert 'charge' not in names
    assert ('create_transaction', False, 0) in calls[:debit_commit]
    assert ('accounting', 'user-switch:555') in calls[:debit_commit]
    # Бесплатная смена денег не двигает: ни событий оплаты, ни уведомления о покупке.
    assert names[debit_commit + 1 :] == ['panel']
