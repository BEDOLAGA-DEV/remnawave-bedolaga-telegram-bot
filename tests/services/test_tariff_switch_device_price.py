"""Цена смены тарифа с устройствами сверх нового тарифа — как у продления."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import product
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.pricing_engine import PricingEngine, pricing_engine
from app.services.tariff_switch_policy import switch_remaining_days
from app.utils.subscription_utils import resolve_tariff_purchase_device_limit


def _tariff(tariff_id: int = 1, *, daily: bool = False, price: int = 30000, devices: int = 1, unit: int | None = 3000):
    return SimpleNamespace(
        id=tariff_id,
        is_daily=daily,
        daily_price_kopeks=1000 if daily else 0,
        period_prices={} if daily else {'30': price},
        device_limit=devices,
        max_device_limit=None,
        device_price_kopeks=unit,
        get_available_periods=lambda: [] if daily else [30],
        get_shortest_period=lambda: None if daily else 30,
        get_price_for_period=lambda days: price,
        is_available_for_promo_group=lambda group: True,
    )


def _cost(source, target, device_limit):
    return pricing_engine.calculate_tariff_switch_cost(source, target, 10, device_limit=device_limit)


@pytest.mark.parametrize(
    ('source', 'target', 'base', 'devices'),
    [
        # Первый день суточного: месячная цена устройства / 30.
        (_tariff(1), _tariff(2, daily=True), 1000, 200),
        # С суточного на период: доп. устройства за купленный период.
        (_tariff(1, daily=True), _tariff(2), 30000, 6000),
        # Срок не меняется — доплаты за устройства нет, она войдёт в продление.
        (_tariff(1), _tariff(2, price=60000), 10000, 0),
        # У безлимита устройств доп. устройств не бывает.
        (_tariff(1), _tariff(2, daily=True, devices=0), 1000, 0),
    ],
)
def test_kept_devices_are_charged_where_the_switch_buys_time(source, target, base, devices):
    assert _cost(source, target, None).upgrade_cost == base
    assert _cost(source, target, 1).upgrade_cost == base
    result = _cost(source, target, 3)
    assert (result.upgrade_cost, result.raw_cost) == (base + devices, base + devices)


def test_switch_to_daily_equals_the_first_day_of_a_purchase():
    target = _tariff(2, daily=True)
    later = PricingEngine.daily_subscription_price(
        SimpleNamespace(device_limit=3, daily_devices_billing_version=1), target, None
    )
    assert _cost(_tariff(1), target, 3).upgrade_cost == later


@pytest.mark.parametrize(
    ('days_left', 'is_trial', 'expected'),
    [
        (5, False, 4),  # живая подписка: 3 докупленных сверх одного включённого
        (-1, False, 2),  # истёкшая: покупка заново
        (5, True, 2),  # пробная: устройства не оплачены
    ],
)
def test_only_a_live_paid_subscription_brings_its_devices(monkeypatch, days_left, is_trial, expected):
    monkeypatch.setattr(settings, 'MAX_DEVICES_LIMIT', 0)
    subscription = SimpleNamespace(
        tariff_id=1,
        tariff=_tariff(1),
        status='active',
        is_trial=is_trial,
        device_limit=4,
        end_date=datetime.now(UTC) + timedelta(days=days_left),
    )
    assert resolve_tariff_purchase_device_limit(_tariff(2, devices=2), subscription) == expected


@pytest.mark.parametrize('daily', [False, True])
@pytest.mark.parametrize('source', ['tariff', 'legacy'])
def test_nobody_pays_for_more_extra_devices_than_they_bought(monkeypatch, daily, source):
    """Все сочетания включённых, лимита и потолка: доп. устройств после смены не больше, чем до неё."""
    monkeypatch.setattr(settings, 'MAX_DEVICES_LIMIT', 0)
    end = datetime.now(UTC) + timedelta(days=5)
    for included, current, new_included, cap in product(range(5), range(9), range(5), (None, 3, 6)):
        old = _tariff(1, devices=included)
        monkeypatch.setattr(settings, 'DEFAULT_DEVICE_LIMIT', included)
        subscription = SimpleNamespace(
            tariff_id=None if source == 'legacy' else 1,
            tariff=None if source == 'legacy' else old,
            is_trial=False,
            device_limit=current,
            end_date=end,
        )
        bought = PricingEngine.extra_devices(subscription.tariff, current)
        target = _tariff(2, daily=daily, devices=new_included)
        target.max_device_limit = cap
        limit = resolve_tariff_purchase_device_limit(target, subscription)
        extra = PricingEngine.extra_devices(target, limit)
        case = (included, current, new_included, cap, limit)

        assert extra <= bought, case
        assert limit <= max(current, new_included), case
        if new_included == 0:
            assert limit == 0, case
            continue
        assert cap is None or limit <= cap, case
        assert limit >= min(new_included, cap or new_included), case
        # Продление на новом тарифе оплачивает ровно эти устройства.
        days = 1 if daily else 30
        price = PricingEngine.tariff_device_price(target, limit, days, daily_devices_billing_version=1)
        assert price == extra * (100 if daily else 3000), case


@pytest.mark.parametrize(
    ('included_now', 'current', 'bought'),
    [
        (2, 3, 1),
        # Админ поднял число включённых после покупки: докупленное устройство стало включённым.
        (3, 3, 0),
        # Админ снизил число включённых: разницу продление уже считает доп. устройством.
        (1, 3, 2),
        # Безлимитный прежний тариф доп. устройств не имеет.
        (0, 3, 0),
    ],
)
def test_bought_devices_are_what_the_renewal_bills_today(included_now, current, bought):
    tariff = _tariff(1, devices=included_now)

    assert PricingEngine.extra_devices(tariff, current) == bought
    assert PricingEngine.tariff_device_price(tariff, current, 30) == bought * 3000


@pytest.mark.parametrize(
    ('status', 'daily', 'live'),
    [
        ('active', True, True),  # ждёт списания или на паузе
        ('limited', True, True),
        ('disabled', True, False),  # остановлена: денег на день не хватило
        ('active', False, False),  # периодный тариф истёк
    ],
)
def test_daily_source_past_its_end_is_not_expired(status, daily, live):
    source = _tariff(1, daily=daily)
    subscription = SimpleNamespace(
        tariff_id=1,
        tariff=source,
        status=status,
        is_trial=False,
        device_limit=4,
        end_date=datetime.now(UTC) - timedelta(minutes=5),
    )

    assert switch_remaining_days(subscription) == int(live)
    assert resolve_tariff_purchase_device_limit(_tariff(2, devices=1), subscription) == (4 if live else 1)
