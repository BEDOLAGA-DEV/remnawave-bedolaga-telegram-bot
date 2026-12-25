"""Переход с действующей платной подписки на бесплатный (0₽) тариф запрещён.

При ``TARIFF_SWITCH_RESET_FREE_DAYS`` остаток бесплатного тарифа на платный не
переносится. Мгновенная смена, смена с выбором периода и покупка бесплатного тарифа
поверх платной подписки переносили оплаченные дни на бесплатный тариф, и при
возврате на платный они сгорали: одно нажатие «Бесплатно» — и оплаченные месяцы
пропадали. Теперь все три операции в боте, кабинете и мини-приложении отказывают
и объясняют причину пользователю.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

import app.database.crud.subscription as subscription_crud
import app.database.crud.tariff as tariff_crud
import app.database.crud.user as user_crud
import app.handlers.subscription.tariff_purchase as tp
import app.services.checkout_squad_validation as squad_validation
import app.services.cispay_recurrent_guard as cispay_guard
import app.services.pricing_engine as pricing_module
import app.services.subscription_auto_purchase_service as auto_purchase
import app.services.traffic_purchase_service as traffic_purchase
from app.cabinet.routes.subscription_modules import purchase as cabinet_purchase, tariff_switch as cabinet_switch
from app.cabinet.schemas.subscription import TariffPurchaseRequest
from app.config import Settings, settings
from app.database.models import Tariff, User
from app.services.tariff_switch_policy import (
    PAID_TO_FREE_SWITCH_BLOCKED_CODE,
    paid_to_free_switch_blocked,
    paid_to_free_switch_blocked_for,
    paid_to_free_switch_error,
    paid_to_free_switch_message,
)
from app.webapi.routes import miniapp


def _tariff(tariff_id: int, name: str, price: int) -> Tariff:
    return Tariff(
        id=tariff_id,
        name=name,
        is_active=True,
        is_daily=False,
        period_prices={'30': price},
        daily_price_kopeks=0,
        traffic_limit_gb=0,
        device_limit=1,
        allowed_squads=['squad'],
    )


FREE = _tariff(10, 'Бесплатно', 0)
FREE_2 = _tariff(11, 'Бесплатно 2', 0)
PAID = _tariff(5, 'Премиум', 40000)
PAID_2 = _tariff(6, 'Лучшая цена', 60000)
TARIFFS = {t.id: t for t in (FREE, FREE_2, PAID, PAID_2)}
REASON = paid_to_free_switch_message('ru')


def _sub(**overrides) -> SimpleNamespace:
    base = dict(
        id=1,
        user_id=1,
        tariff_id=PAID.id,
        tariff=PAID,
        is_trial=False,
        end_date=datetime.now(UTC) + timedelta(days=164),
        actual_status='active',
        status='active',
        device_limit=8,
        traffic_accounting_mode=None,
        is_daily_paused=False,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _reset_free_days_on(monkeypatch):
    monkeypatch.setattr(settings, 'TARIFF_SWITCH_RESET_FREE_DAYS', True)
    monkeypatch.setattr(Settings, 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(Settings, 'is_tariffs_mode', lambda self: True)

    async def fake_get_tariff(db, tariff_id):
        return TARIFFS.get(tariff_id)

    monkeypatch.setattr(tariff_crud, 'get_tariff_by_id', fake_get_tariff)
    monkeypatch.setattr(tp, 'get_tariff_by_id', fake_get_tariff)
    return fake_get_tariff


# --- правило ----------------------------------------------------------------------


def test_active_paid_subscription_cannot_move_to_free_tariff():
    assert paid_to_free_switch_blocked(_sub(), PAID, FREE) is True


def test_subscription_without_tariff_counts_as_paid():
    """Подписка, купленная до режима тарифов, — платная: её дни тоже сгорели бы."""
    assert paid_to_free_switch_blocked(_sub(tariff_id=None), None, FREE) is True


def test_naive_end_date_is_read_as_utc():
    naive_future = (datetime.now(UTC) + timedelta(days=3)).replace(tzinfo=None)
    assert paid_to_free_switch_blocked(_sub(end_date=naive_future), PAID, FREE) is True


@pytest.mark.parametrize(
    ('subscription', 'source', 'target'),
    [
        pytest.param(_sub(), PAID, PAID_2, id='paid-to-paid'),
        pytest.param(_sub(is_trial=True), PAID, FREE, id='trial'),
        pytest.param(_sub(end_date=datetime.now(UTC) - timedelta(minutes=1)), PAID, FREE, id='expired'),
        pytest.param(_sub(end_date=None), PAID, FREE, id='no-end-date'),
        pytest.param(_sub(tariff_id=FREE.id), FREE, FREE_2, id='free-to-free'),
        pytest.param(_sub(tariff_id=FREE.id), FREE, FREE, id='free-renewal'),
        pytest.param(None, None, FREE, id='no-subscription'),
        pytest.param(_sub(), PAID, None, id='no-target'),
        pytest.param(
            _sub(tariff_id=7, end_date=datetime.now(UTC) + timedelta(hours=20)),
            Tariff(id=7, name='Сутки', is_daily=True, daily_price_kopeks=1000, period_prices={}),
            FREE,
            id='daily-paid-source',
        ),
    ],
)
def test_other_transitions_stay_allowed(subscription, source, target):
    assert paid_to_free_switch_blocked(subscription, source, target) is False


def test_allowed_when_free_days_are_carried_back(monkeypatch):
    """Без TARIFF_SWITCH_RESET_FREE_DAYS остаток переносится и обратно — терять нечего."""
    monkeypatch.setattr(settings, 'TARIFF_SWITCH_RESET_FREE_DAYS', False)
    assert paid_to_free_switch_blocked(_sub(), PAID, FREE) is False


async def test_loader_reads_the_subscription_tariff():
    assert await paid_to_free_switch_blocked_for(None, _sub(), FREE) is True
    assert await paid_to_free_switch_blocked_for(None, _sub(tariff_id=FREE.id), FREE_2) is False


def test_reason_is_localized_and_fits_telegram_alert():
    assert REASON.startswith('⚠️ Переход на бесплатный тариф недоступен')
    assert "can't switch to the free tariff" in paid_to_free_switch_message('en')
    for language in ('ru', 'en', 'ua', 'zh', 'fa'):
        assert len(paid_to_free_switch_message(language)) <= 200
    assert paid_to_free_switch_error('ru') == {'code': PAID_TO_FREE_SWITCH_BLOCKED_CODE, 'message': REASON}


# --- бот --------------------------------------------------------------------------


def _callback(data: str) -> MagicMock:
    callback = MagicMock()
    callback.data = data
    callback.answer = AsyncMock()
    callback.message.edit_text = AsyncMock()
    callback.message.answer = AsyncMock()
    return callback


def _bot_user() -> User:
    # Настоящая модель, а не MagicMock: у подменного объекта любое поле истинно,
    # и тест молча меняет ветку, как только код начинает читать новое поле.
    return User(id=1, language='ru', balance_kopeks=1_000_000)


def _state(data: dict | None = None) -> AsyncMock:
    state = AsyncMock()
    state.get_data = AsyncMock(return_value=data or {})
    state.get_state = AsyncMock(return_value=None)
    return state


def _assert_refused_with_reason(callback: MagicMock) -> None:
    callback.answer.assert_awaited_once_with(REASON, show_alert=True)
    callback.message.edit_text.assert_not_called()


def _patch_bot_switch(monkeypatch, subscription) -> MagicMock:
    user = _bot_user()
    monkeypatch.setattr(tp, '_resolve_switch_subscription', AsyncMock(return_value=(subscription, subscription.id)))
    monkeypatch.setattr(tp, '_reject_unavailable_tariff', AsyncMock(return_value=False))
    monkeypatch.setattr(user_crud, 'lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr(tp, 'subtract_user_balance', AsyncMock())
    monkeypatch.setattr(
        traffic_purchase, 'prepare_user_tariff_switch', AsyncMock(side_effect=lambda db, sub: (sub, None))
    )
    return user


async def test_bot_instant_switch_preview_explains_refusal(monkeypatch):
    user = _patch_bot_switch(monkeypatch, _sub())
    callback = _callback(f'instant_sw_preview:{FREE.id}')

    await tp.preview_instant_switch(callback, user, AsyncMock(), _state({'current_tariff_id': PAID.id}))

    _assert_refused_with_reason(callback)


async def test_bot_instant_switch_confirm_refuses_without_switching(monkeypatch):
    user = _patch_bot_switch(monkeypatch, _sub())
    callback = _callback(f'instant_sw_confirm:{FREE.id}')

    await tp.confirm_instant_switch(callback, user, AsyncMock(), _state())

    _assert_refused_with_reason(callback)
    tp.subtract_user_balance.assert_not_called()


async def test_bot_period_switch_tariff_choice_explains_refusal(monkeypatch):
    user = _patch_bot_switch(monkeypatch, _sub())
    monkeypatch.setattr(tp, '_calculate_instant_switch_cost', lambda *args: (0, False))
    callback = _callback(f'tariff_sw_select:{FREE.id}')

    await tp.select_tariff_switch(callback, user, AsyncMock(), _state())

    _assert_refused_with_reason(callback)


async def test_bot_period_switch_period_choice_explains_refusal(monkeypatch):
    user = _patch_bot_switch(monkeypatch, _sub())
    quote = SimpleNamespace(final_total=0, original_total=0, promo_group_discount=0, promo_offer_discount=0)
    monkeypatch.setattr(
        pricing_module,
        'pricing_engine',
        SimpleNamespace(calculate_tariff_purchase_price=AsyncMock(return_value=quote)),
    )
    callback = _callback(f'tariff_sw_period:{FREE.id}:30')

    await tp.select_tariff_switch_period(callback, user, AsyncMock(), _state({'current_tariff_id': PAID.id}))

    _assert_refused_with_reason(callback)


async def test_bot_period_switch_confirm_refuses_without_charging(monkeypatch):
    subscription = _sub()
    user = _patch_bot_switch(monkeypatch, subscription)
    db = MagicMock()
    db.scalar = AsyncMock(return_value=subscription)
    callback = _callback(f'tariff_sw_confirm:{FREE.id}:30')

    await tp.confirm_tariff_switch(callback, user, db, _state())

    _assert_refused_with_reason(callback)
    tp.subtract_user_balance.assert_not_called()


async def test_bot_free_tariff_purchase_choice_explains_refusal(monkeypatch):
    monkeypatch.setattr(tp, '_resolve_purchase_subscription', AsyncMock(return_value=_sub()))
    callback = _callback(f'tariff_select:{FREE.id}')

    await tp.select_tariff(callback, _bot_user(), AsyncMock(), _state())

    _assert_refused_with_reason(callback)


async def test_bot_free_tariff_purchase_confirm_refuses_without_buying(monkeypatch):
    user = _bot_user()
    monkeypatch.setattr(tp, '_resolve_purchase_subscription', AsyncMock(return_value=_sub()))
    monkeypatch.setattr(tp, '_reject_unavailable_tariff', AsyncMock(return_value=False))
    monkeypatch.setattr(tp, '_reject_unavailable_checkout_squads', AsyncMock(return_value=False))
    monkeypatch.setattr(user_crud, 'lock_user_for_pricing', AsyncMock(return_value=user))
    buy = AsyncMock(return_value=True)
    monkeypatch.setattr(auto_purchase, '_auto_purchase_tariff', buy)

    identity = {'tariff_id': FREE.id, 'period_days': 30}
    token = auto_purchase._saved_tariff_checkout_external_id(user.id, identity).rsplit(':', 1)[-1][:24]
    state = _state({'restored_tariff_checkout': {'cart': dict(identity), 'identity': identity}})
    callback = _callback(f'tariff_confirm:{FREE.id}:30:{token}')

    await tp.confirm_tariff_purchase(callback, user, AsyncMock(), state)

    _assert_refused_with_reason(callback)
    buy.assert_not_awaited()


async def test_auto_purchase_refuses_free_tariff_over_paid_subscription(monkeypatch):
    """Корзина (например, после пополнения) не обходит запрет: покупки нет."""
    user = SimpleNamespace(id=1, balance_kopeks=0)
    monkeypatch.setattr(user_crud, 'lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr(subscription_crud, 'get_subscription_by_user_id', AsyncMock(return_value=_sub()))
    monkeypatch.setattr(subscription_crud, 'get_subscription_by_user_and_tariff', AsyncMock(return_value=None))
    monkeypatch.setattr(cispay_guard, 'require_no_cispay', AsyncMock())
    db = MagicMock()
    db.scalar = AsyncMock(return_value=None)
    charge = AsyncMock(return_value=True)
    monkeypatch.setattr(user_crud, 'subtract_user_balance', charge)

    bought = await auto_purchase._auto_purchase_tariff(db, user, {'tariff_id': FREE.id, 'period_days': 30})

    assert bought is False
    charge.assert_not_called()


# --- кабинет ----------------------------------------------------------------------


def _assert_api_refusal(error: pytest.ExceptionInfo) -> None:
    assert error.value.status_code == 400
    assert error.value.detail == {'code': PAID_TO_FREE_SWITCH_BLOCKED_CODE, 'message': REASON}


async def test_cabinet_switch_preview_explains_refusal(monkeypatch):
    tariff_switch = cabinet_switch
    monkeypatch.setattr(tariff_switch, '_resolve_switch_subscription', AsyncMock(return_value=_sub()))
    monkeypatch.setattr(tariff_switch, 'get_tariff_by_id', tp.get_tariff_by_id)

    with pytest.raises(HTTPException) as error:
        await tariff_switch.preview_tariff_switch(
            TariffPurchaseRequest(tariff_id=FREE.id, period_days=30),
            user=SimpleNamespace(id=1, language='ru'),
            db=AsyncMock(),
            subscription_id=None,
        )

    _assert_api_refusal(error)


async def test_cabinet_switch_refuses(monkeypatch):
    tariff_switch = cabinet_switch
    subscription = _sub()
    user = SimpleNamespace(id=1, language='ru')
    monkeypatch.setattr(tariff_switch, '_resolve_switch_subscription', AsyncMock(return_value=subscription))
    monkeypatch.setattr(tariff_switch, 'get_tariff_by_id', tp.get_tariff_by_id)
    monkeypatch.setattr(traffic_purchase, 'prepare_user_tariff_switch', AsyncMock(return_value=(subscription, None)))
    monkeypatch.setattr(user_crud, 'lock_user_for_pricing', AsyncMock(return_value=user))

    with pytest.raises(HTTPException) as error:
        await tariff_switch.switch_tariff(
            TariffPurchaseRequest(tariff_id=FREE.id, period_days=30), user=user, db=AsyncMock(), subscription_id=None
        )

    _assert_api_refusal(error)


async def test_cabinet_free_tariff_purchase_refuses(monkeypatch):
    purchase = cabinet_purchase
    monkeypatch.setattr(purchase, 'get_subscription_by_user_id', AsyncMock(return_value=_sub()))
    monkeypatch.setattr(cispay_guard, 'require_no_cispay', AsyncMock())

    with pytest.raises(HTTPException) as error:
        await purchase._resolve_tariff_purchase_target(
            AsyncMock(),
            SimpleNamespace(id=1, language='ru'),
            FREE,
            TariffPurchaseRequest(tariff_id=FREE.id, period_days=30),
        )

    _assert_api_refusal(error)


# --- мини-приложение --------------------------------------------------------------


def _patch_miniapp(monkeypatch, subscription):
    user = SimpleNamespace(id=1, language='ru', subscriptions=[subscription], balance_kopeks=0)
    monkeypatch.setattr(miniapp, '_authorize_miniapp_user', AsyncMock(return_value=user))
    monkeypatch.setattr(miniapp, 'get_tariff_by_id', tp.get_tariff_by_id)
    monkeypatch.setattr(traffic_purchase, 'prepare_user_tariff_switch', AsyncMock(return_value=(subscription, None)))
    monkeypatch.setattr(user_crud, 'lock_user_for_pricing', AsyncMock(return_value=user))
    return miniapp, user


async def test_miniapp_switch_preview_explains_refusal(monkeypatch):
    miniapp, _ = _patch_miniapp(monkeypatch, _sub())

    with pytest.raises(HTTPException) as error:
        await miniapp.preview_tariff_switch_endpoint(
            miniapp.MiniAppTariffSwitchRequest(init_data='signed', tariff_id=FREE.id), db=AsyncMock()
        )

    _assert_api_refusal(error)


async def test_miniapp_switch_refuses(monkeypatch):
    miniapp, _ = _patch_miniapp(monkeypatch, _sub())

    with pytest.raises(HTTPException) as error:
        await miniapp.switch_tariff_endpoint(
            miniapp.MiniAppTariffSwitchRequest(init_data='signed', tariff_id=FREE.id), db=AsyncMock()
        )

    _assert_api_refusal(error)


async def test_miniapp_free_tariff_purchase_refuses_without_charging(monkeypatch):
    miniapp, _ = _patch_miniapp(monkeypatch, _sub())
    quote = SimpleNamespace(final_total=0, original_total=0, promo_offer_discount=0, breakdown={})
    monkeypatch.setattr(
        pricing_module,
        'pricing_engine',
        SimpleNamespace(calculate_tariff_purchase_price=AsyncMock(return_value=quote)),
    )
    monkeypatch.setattr(pricing_module.PricingEngine, 'resolve_promo_group', staticmethod(lambda user: None))
    monkeypatch.setattr(Tariff, 'is_available_for_promo_group', lambda self, promo_group_id: True)
    monkeypatch.setattr(squad_validation, 'validate_checkout_squads', AsyncMock())
    monkeypatch.setattr(miniapp, 'get_subscription_by_user_id', AsyncMock(return_value=_sub()))
    monkeypatch.setattr(
        'app.services.traffic_purchase_service.settle_packages_before_switch', AsyncMock(return_value=False)
    )
    charge = AsyncMock(return_value=True)
    monkeypatch.setattr(miniapp, 'subtract_user_balance', charge)

    payload = miniapp.MiniAppTariffPurchaseRequest(initData='signed', tariffId=FREE.id, periodDays=30)
    with pytest.raises(HTTPException) as error:
        await miniapp.purchase_tariff_endpoint(payload, db=AsyncMock())

    _assert_api_refusal(error)
    charge.assert_not_called()
