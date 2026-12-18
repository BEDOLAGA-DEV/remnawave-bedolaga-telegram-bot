"""Классическая покупка подключает только продаваемые серверы.

``parse_selection`` раньше принимал любой UUID и лишь обрезал список, а
PricingEngine помечал недоступные, переполненные и чужие для промогруппы
серверы статусом, но продавал их. Уже подключённый сервер подписки остаётся
при продлении, даже если он с тех пор переполнен.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.services.pricing_engine import ServerSelectionError, pricing_engine
from app.services.subscription_purchase_service import (
    MiniAppSubscriptionPurchaseService,
    PurchaseDevicesConfig,
    PurchaseOptionsContext,
    PurchasePeriodConfig,
    PurchaseServerOption,
    PurchaseServersConfig,
    PurchaseTrafficConfig,
    PurchaseValidationError,
)


def _context(*, owned: frozenset[str] = frozenset()) -> PurchaseOptionsContext:
    options = [
        PurchaseServerOption(uuid='open', name='Open', price_per_month=0, price_label='0'),
        PurchaseServerOption(uuid='full', name='Full', price_per_month=0, price_label='0', is_available=False),
    ]
    period = PurchasePeriodConfig(
        id='days:30',
        days=30,
        months=1,
        label='30',
        base_price=1000,
        base_price_label='10',
        base_price_original=1000,
        base_price_original_label=None,
        discount_percent=0,
        per_month_price=1000,
        per_month_price_label='10',
        traffic=PurchaseTrafficConfig(selectable=False, mode='fixed', default_value=0, current_value=0),
        servers=PurchaseServersConfig(options=options, min_selectable=1, max_selectable=2, default_selection=['open']),
        devices=PurchaseDevicesConfig(
            minimum=1,
            maximum=5,
            default=1,
            current=1,
            price_per_device=0,
            discounted_price_per_device=0,
            price_label='',
        ),
    )
    return PurchaseOptionsContext(
        user=MagicMock(),
        subscription=None,
        currency='RUB',
        balance_kopeks=0,
        periods=[period],
        default_period=period,
        period_map={'days:30': period},
        server_uuid_to_id={'open': 1, 'full': 2},
        payload={},
        owned_server_uuids=owned,
    )


def _select(context, servers):
    return MiniAppSubscriptionPurchaseService().parse_selection(context, {'period_days': 30, 'servers': servers})


def test_selection_rejects_server_outside_catalog():
    with pytest.raises(PurchaseValidationError) as exc:
        _select(_context(), ['vip-only'])

    assert exc.value.code == 'invalid_servers'


def test_selection_rejects_unavailable_server_unless_already_connected():
    with pytest.raises(PurchaseValidationError) as exc:
        _select(_context(), ['full'])
    assert exc.value.code == 'server_unavailable'

    assert _select(_context(owned=frozenset({'full'})), ['full']).servers == ['full']


def test_selection_rejects_more_servers_than_allowed_instead_of_truncating():
    context = _context()
    context.default_period.servers.max_selectable = 1

    with pytest.raises(PurchaseValidationError):
        _select(context, ['open', 'full'])


def _squad(uuid: str, *, is_available=True, is_full=False, groups=()):
    return SimpleNamespace(
        squad_uuid=uuid,
        id=hash(uuid) % 1000,
        price_kopeks=0,
        is_available=is_available,
        is_full=is_full,
        allowed_promo_groups=[SimpleNamespace(id=group) for group in groups],
    )


@pytest.mark.parametrize(
    ('squad', 'status'),
    [
        (_squad('closed', is_available=False), 'unavailable'),
        (_squad('crowded', is_full=True), 'full'),
        (_squad('vip', groups=(2,)), 'not_allowed'),
    ],
)
async def test_new_classic_purchase_pricing_refuses_unsellable_server(squad, status):
    user = SimpleNamespace(promo_group_id=1, promo_group=None, get_primary_promo_group=lambda: None)
    with patch('app.services.pricing_engine.get_server_squads_by_uuids', return_value=[squad]):
        with pytest.raises(ServerSelectionError) as exc:
            await pricing_engine.calculate_classic_new_subscription_price(
                MagicMock(), 30, [squad.squad_uuid], 0, 1, user=user, kept_squads=frozenset()
            )
        assert exc.value.status == status

        kept = await pricing_engine.calculate_classic_new_subscription_price(
            MagicMock(), 30, [squad.squad_uuid], 0, 1, user=user, kept_squads=frozenset({squad.squad_uuid})
        )
    assert kept.is_tariff_mode is False
