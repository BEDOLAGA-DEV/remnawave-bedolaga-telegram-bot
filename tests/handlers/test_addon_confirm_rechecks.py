"""Confirm and execute buttons re-check the add-on rules against current settings.

A Telegram button stays pressable after the operator changes packages or
limits, and a saved cart outlives the menu. The handlers that charge must
apply the same rules as the menu that offered the button: a package that is
no longer offered, a trial subscription, disabled top-up or a device count
above the maximum is refused before any debit, and the price segment of the
callback data is never trusted.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.database.crud.subscription as subscription_crud
import app.database.crud.user as user_crud
import app.handlers.subscription.devices as devices_module
import app.handlers.subscription.traffic as traffic_module
import app.services.subscription_auto_purchase_service as auto_purchase
import app.services.traffic_purchase_service as traffic_purchase
from app.config import Settings, settings
from app.services.traffic_option_rules import (
    is_offered_traffic_switch_package,
    offered_traffic_topup_price,
    traffic_topup_rejection,
)


@pytest.fixture(autouse=True)
def classic_settings(monkeypatch):
    monkeypatch.setattr(Settings, 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(Settings, 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'TRAFFIC_SELECTION_MODE', 'selectable')
    monkeypatch.setattr(settings, 'TRAFFIC_TOPUP_ENABLED', True)
    # Unlimited exists but is disabled; 10 and 100 GB are on sale.
    monkeypatch.setattr(settings, 'TRAFFIC_PACKAGES_CONFIG', '10:5000:true,100:15000:true,0:20000:false')
    monkeypatch.setattr(settings, 'TRAFFIC_TOPUP_PACKAGES_CONFIG', '10:5000:true,0:20000:false')
    monkeypatch.setattr(settings, 'DEVICES_SELECTION_ENABLED', True)
    monkeypatch.setattr(settings, 'PRICE_PER_DEVICE', 10000)
    monkeypatch.setattr(settings, 'DEFAULT_DEVICE_LIMIT', 1)
    monkeypatch.setattr(settings, 'MAX_DEVICES_LIMIT', 5)
    monkeypatch.setattr(settings, 'ALLOW_DEVICES_BELOW_TARIFF_LIMIT', True)


def _sub(**overrides) -> SimpleNamespace:
    base = dict(
        id=1,
        user_id=1,
        tariff_id=None,
        tariff=None,
        is_trial=False,
        status='active',
        traffic_limit_gb=10,
        purchased_traffic_gb=0,
        device_limit=3,
        end_date=datetime.now(UTC) + timedelta(days=20),
        remnawave_id=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _user() -> SimpleNamespace:
    return SimpleNamespace(id=1, telegram_id=777, language='ru', balance_kopeks=10_000_000, remnawave_id=None)


def _callback(data: str) -> MagicMock:
    callback = MagicMock()
    callback.data = data
    callback.answer = AsyncMock()
    callback.message.edit_text = AsyncMock()
    callback.message.answer = AsyncMock()
    return callback


def _assert_refused(callback: MagicMock) -> None:
    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.kwargs.get('show_alert') is True
    callback.message.edit_text.assert_not_called()


@pytest.fixture
def traffic_env(monkeypatch):
    """Stub everything after validation so a passed check is observable."""
    user = _user()
    debit = AsyncMock(return_value=True)
    prepare = AsyncMock(side_effect=lambda db, sub, requested_gb=None: (sub, None))
    monkeypatch.setattr(traffic_module, 'subtract_user_balance', debit)
    monkeypatch.setattr(traffic_module, 'create_transaction', AsyncMock())
    monkeypatch.setattr(traffic_module, 'reactivate_subscription', AsyncMock())
    monkeypatch.setattr(traffic_module, 'SubscriptionService', MagicMock())
    monkeypatch.setattr(traffic_purchase, 'prepare_traffic_purchase', prepare)
    monkeypatch.setattr(user_crud, 'lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr(
        traffic_module.PricingEngine, 'get_addon_discount_percent', staticmethod(lambda *args, **kwargs: 0)
    )
    return SimpleNamespace(user=user, debit=debit, prepare=prepare)


def _resolve(monkeypatch, module, sub) -> None:
    monkeypatch.setattr(module, '_resolve_subscription', AsyncMock(return_value=(sub, sub.id)))


# --- rules -----------------------------------------------------------------


def test_disabled_unlimited_topup_package_is_not_offered():
    sub = _sub()
    assert offered_traffic_topup_price(sub, None, 10) == 5000
    assert offered_traffic_topup_price(sub, None, 0) is None
    assert offered_traffic_topup_price(sub, None, 25) is None
    assert offered_traffic_topup_price(sub, None, -5) is None


def test_traffic_switch_package_must_be_enabled():
    assert is_offered_traffic_switch_package(100)
    assert not is_offered_traffic_switch_package(0)
    assert not is_offered_traffic_switch_package(999999)
    assert not is_offered_traffic_switch_package(-5)


def test_traffic_topup_rules_match_the_entry_menu(monkeypatch):
    assert traffic_topup_rejection(_sub(), None) is None
    assert traffic_topup_rejection(_sub(is_trial=True), None) == 'paid_only'
    assert traffic_topup_rejection(_sub(traffic_limit_gb=0), None) == 'already_unlimited'
    monkeypatch.setattr(settings, 'TRAFFIC_TOPUP_ENABLED', False)
    assert traffic_topup_rejection(_sub(), None) == 'disabled'


# --- add_traffic -----------------------------------------------------------


@pytest.mark.asyncio
async def test_add_traffic_refuses_disabled_unlimited_package(monkeypatch, traffic_env):
    sub = _sub()
    _resolve(monkeypatch, traffic_module, sub)
    callback = _callback('add_traffic_0')

    await traffic_module.add_traffic(callback, traffic_env.user, AsyncMock(), None)

    _assert_refused(callback)
    traffic_env.prepare.assert_not_awaited()
    traffic_env.debit.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_traffic_refuses_trial_subscription(monkeypatch, traffic_env):
    sub = _sub(is_trial=True)
    _resolve(monkeypatch, traffic_module, sub)
    callback = _callback('add_traffic_10')

    await traffic_module.add_traffic(callback, traffic_env.user, AsyncMock(), None)

    _assert_refused(callback)
    traffic_env.prepare.assert_not_awaited()
    traffic_env.debit.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_traffic_refuses_when_topup_is_disabled(monkeypatch, traffic_env):
    monkeypatch.setattr(settings, 'TRAFFIC_TOPUP_ENABLED', False)
    sub = _sub()
    _resolve(monkeypatch, traffic_module, sub)
    callback = _callback('add_traffic_10')

    await traffic_module.add_traffic(callback, traffic_env.user, AsyncMock(), None)

    _assert_refused(callback)
    traffic_env.prepare.assert_not_awaited()
    traffic_env.debit.assert_not_awaited()


# --- traffic switch --------------------------------------------------------


@pytest.mark.asyncio
async def test_traffic_switch_execute_refuses_disabled_unlimited_package(monkeypatch, traffic_env):
    sub = _sub()
    _resolve(monkeypatch, traffic_module, sub)
    callback = _callback('confirm_switch_traffic_0_0')

    await traffic_module.execute_switch_traffic(callback, traffic_env.user, AsyncMock(), None)

    _assert_refused(callback)
    traffic_env.debit.assert_not_awaited()
    assert sub.traffic_limit_gb == 10


@pytest.mark.asyncio
async def test_traffic_switch_execute_refuses_trial_subscription(monkeypatch, traffic_env):
    sub = _sub(is_trial=True)
    _resolve(monkeypatch, traffic_module, sub)
    callback = _callback('confirm_switch_traffic_100_0')

    await traffic_module.execute_switch_traffic(callback, traffic_env.user, AsyncMock(), None)

    _assert_refused(callback)
    traffic_env.debit.assert_not_awaited()
    assert sub.traffic_limit_gb == 10


@pytest.mark.asyncio
async def test_traffic_switch_execute_refuses_fixed_traffic_mode(monkeypatch, traffic_env):
    monkeypatch.setattr(settings, 'TRAFFIC_SELECTION_MODE', 'fixed')
    sub = _sub()
    _resolve(monkeypatch, traffic_module, sub)
    callback = _callback('confirm_switch_traffic_100_0')

    await traffic_module.execute_switch_traffic(callback, traffic_env.user, AsyncMock(), None)

    _assert_refused(callback)
    traffic_env.debit.assert_not_awaited()
    assert sub.traffic_limit_gb == 10


@pytest.mark.asyncio
async def test_traffic_switch_execute_charges_current_price_not_callback_price(monkeypatch, traffic_env):
    sub = _sub()
    _resolve(monkeypatch, traffic_module, sub)
    monkeypatch.setattr(
        'app.services.traffic_purchase_service.prepare_user_tariff_switch', AsyncMock(return_value=(sub, None))
    )
    callback = _callback('confirm_switch_traffic_100_1')

    await traffic_module.execute_switch_traffic(callback, traffic_env.user, AsyncMock(), None)

    traffic_env.debit.assert_awaited_once()
    charged = traffic_env.debit.await_args.args[2]
    assert charged > 1
    assert sub.traffic_limit_gb == 100


@pytest.mark.asyncio
async def test_traffic_switch_confirm_refuses_negative_limit(monkeypatch, traffic_env):
    sub = _sub()
    _resolve(monkeypatch, traffic_module, sub)
    callback = _callback('switch_traffic_-5')

    await traffic_module.confirm_switch_traffic(callback, traffic_env.user, AsyncMock(), None)

    _assert_refused(callback)


# --- devices ---------------------------------------------------------------


@pytest.fixture
def devices_env(monkeypatch):
    user = _user()
    debit = AsyncMock(return_value=True)
    monkeypatch.setattr(devices_module, 'subtract_user_balance', debit)
    monkeypatch.setattr(devices_module, 'create_transaction', AsyncMock())
    monkeypatch.setattr(devices_module, 'lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr(
        devices_module.PricingEngine, 'get_addon_discount_percent', staticmethod(lambda *args, **kwargs: 0)
    )
    return SimpleNamespace(user=user, debit=debit)


@pytest.mark.asyncio
async def test_device_change_execute_refuses_count_above_maximum(monkeypatch, devices_env):
    sub = _sub()
    _resolve(monkeypatch, devices_module, sub)
    callback = _callback('confirm_change_devices_50_0')

    await devices_module.execute_change_devices(callback, devices_env.user, AsyncMock(), None)

    _assert_refused(callback)
    devices_env.debit.assert_not_awaited()
    assert sub.device_limit == 3


@pytest.mark.asyncio
async def test_device_change_execute_refuses_trial_subscription(monkeypatch, devices_env):
    sub = _sub(is_trial=True)
    _resolve(monkeypatch, devices_module, sub)
    callback = _callback('confirm_change_devices_4_0')

    await devices_module.execute_change_devices(callback, devices_env.user, AsyncMock(), None)

    _assert_refused(callback)
    devices_env.debit.assert_not_awaited()
    assert sub.device_limit == 3


@pytest.mark.asyncio
async def test_device_change_confirm_refuses_trial_subscription(monkeypatch, devices_env):
    sub = _sub(is_trial=True)
    _resolve(monkeypatch, devices_module, sub)
    callback = _callback('change_devices_4')

    await devices_module.confirm_change_devices(callback, devices_env.user, AsyncMock(), None)

    _assert_refused(callback)


# --- saved traffic cart ----------------------------------------------------


@pytest.fixture
def auto_env(monkeypatch):
    user = _user()
    sub = _sub()
    debit = AsyncMock(return_value=True)
    delete_cart = AsyncMock()
    monkeypatch.setattr(subscription_crud, 'get_subscription_by_user_id', AsyncMock(return_value=sub))
    monkeypatch.setattr(
        traffic_purchase,
        'prepare_traffic_purchase',
        AsyncMock(side_effect=lambda db, s, requested_gb=None: (s, None)),
    )
    monkeypatch.setattr(traffic_purchase, 'add_subscription_traffic', AsyncMock())
    monkeypatch.setattr(user_crud, 'lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr(user_crud, 'subtract_user_balance', debit)
    monkeypatch.setattr(auto_purchase, '_delete_cart_for_subscription', delete_cart)
    monkeypatch.setattr(
        auto_purchase.PricingEngine,
        'calculate_traffic_discount',
        staticmethod(lambda base, *args, **kwargs: (base, 0, 0)),
    )
    return SimpleNamespace(user=user, sub=sub, debit=debit, delete_cart=delete_cart)


@pytest.mark.asyncio
async def test_saved_traffic_cart_is_dropped_when_topup_is_disabled(monkeypatch, auto_env):
    monkeypatch.setattr(settings, 'TRAFFIC_TOPUP_ENABLED', False)
    cart = {'cart_mode': 'add_traffic', 'traffic_gb': 10, 'price_kopeks': 3500, 'subscription_id': 1}

    result = await auto_purchase._auto_add_traffic(AsyncMock(), auto_env.user, cart)

    assert result is False
    auto_env.debit.assert_not_awaited()
    auto_env.delete_cart.assert_awaited_once()


@pytest.mark.asyncio
async def test_saved_traffic_cart_is_dropped_in_fixed_traffic_mode(monkeypatch, auto_env):
    monkeypatch.setattr(settings, 'TRAFFIC_SELECTION_MODE', 'fixed')
    cart = {'cart_mode': 'add_traffic', 'traffic_gb': 10, 'price_kopeks': 3500, 'subscription_id': 1}

    result = await auto_purchase._auto_add_traffic(AsyncMock(), auto_env.user, cart)

    assert result is False
    auto_env.debit.assert_not_awaited()
    auto_env.delete_cart.assert_awaited_once()
