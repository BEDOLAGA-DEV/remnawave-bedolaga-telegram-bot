"""Buying a classic subscription again keeps still-active purchased traffic (#3384).

An expired subscription with a 100 GB base and 40 GB of active packages
(limit 140) is bought again for 100 GB. The limit must stay 140, so the base
derived as ``limit - purchased`` stays 100 instead of sticking at 60, and the
paid base grant follows ``RESET_TRAFFIC_ON_PAYMENT`` like every other paid path.
"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.config import settings
from app.handlers.subscription import purchase as telegram_purchase
from app.services import subscription_purchase_service as miniapp_purchase, traffic_base_grant_service as grants


NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
GIB = 1024**3


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz else NOW.replace(tzinfo=None)


class PurchasePersisted(BaseException):
    """Stop at the money commit, before panel side effects."""


def _expired_subscription_with_packages():
    return SimpleNamespace(
        id=7,
        user_id=42,
        is_trial=False,
        start_date=NOW - timedelta(days=40),
        end_date=NOW - timedelta(days=1),
        status='expired',
        is_active=False,
        traffic_limit_gb=140,
        purchased_traffic_gb=40,
        traffic_reset_at=NOW + timedelta(days=20),
        traffic_accounting_mode='managed',
        tariff_id=None,
        device_limit=2,
        connected_squads=['test-squad'],
    )


@pytest.mark.parametrize('flow', ['cabinet-miniapp', 'telegram'])
@pytest.mark.parametrize('reset_on_payment', [False, True])
async def test_classic_purchase_keeps_active_packages_and_honours_reset_setting(monkeypatch, flow, reset_on_payment):
    from app.database.crud import user as user_crud
    from app.services import grace_access_echo

    monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', reset_on_payment)
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'TRAFFIC_SELECTION_MODE', 'fixed')
    monkeypatch.setattr(settings, 'FIXED_TRAFFIC_LIMIT_GB', 100)
    monkeypatch.setattr(grace_access_echo, 'undo_grace_overlay_echo', AsyncMock())
    for guard in (
        'app.services.cispay_recurrent_guard.has_live_cispay',
        'app.services.payhot_recurrent_guard.has_live_payhot',
        'app.services.cispay_recurrent_guard.has_conflicting_cispay',
        'app.services.payhot_recurrent_guard.has_conflicting_payhot',
        'app.services.cispay_recurrent_guard._has_conflicting_cispay_only',
    ):
        monkeypatch.setattr(guard, AsyncMock(return_value=False))

    subscription = _expired_subscription_with_packages()
    packages = [
        SimpleNamespace(traffic_gb=20, expires_at=NOW + timedelta(days=20)),
        SimpleNamespace(traffic_gb=20, expires_at=NOW + timedelta(days=27)),
    ]
    staged = []

    async def capture_grant(db, sub, *, operation_key, reset_base=True):
        staged.append(
            {
                'base_bytes': max(0, sub.traffic_limit_gb - sub.purchased_traffic_gb) * GIB,
                'reset_base': reset_base,
                'operation_key': operation_key,
            }
        )

    monkeypatch.setattr(grants, 'stage_paid_base_grant', capture_grant)
    user = SimpleNamespace(id=42, language='ru', telegram_id=42, balance_kopeks=100000, subscription=subscription)
    monkeypatch.setattr(user_crud, 'lock_user_for_pricing', AsyncMock(return_value=user))
    db = AsyncMock()
    db.commit.side_effect = PurchasePersisted
    db.execute.return_value = SimpleNamespace(
        scalar_one_or_none=lambda: subscription,
        scalar_one=lambda: subscription,
        scalars=lambda: SimpleNamespace(all=lambda: packages),
    )
    if flow == 'cabinet-miniapp':
        m = miniapp_purchase
        monkeypatch.setattr(m, 'datetime', FrozenDateTime)
        monkeypatch.setattr(m, 'subtract_user_balance', AsyncMock(return_value=True))
        monkeypatch.setattr(m, 'create_transaction', AsyncMock(return_value=SimpleNamespace(id=102)))
        monkeypatch.setattr(
            'app.database.crud.subscription.deactivate_user_trial_subscriptions', AsyncMock(return_value=[])
        )
        pricing = SimpleNamespace(
            final_total=1000,
            base_original_total=1000,
            promo_discount_value=0,
            months=1,
            selection=SimpleNamespace(
                period=SimpleNamespace(days=30), traffic_value=100, devices=2, servers=['test-squad']
            ),
        )
        context = SimpleNamespace(user=user, subscription=subscription)
        operation = m.MiniAppSubscriptionPurchaseService().submit_purchase(db, context, pricing)
    else:
        from app.services.pricing_engine import PricingEngine, pricing_engine

        m = telegram_purchase
        monkeypatch.setattr(m, 'datetime', FrozenDateTime)
        monkeypatch.setattr(m, 'subtract_user_balance', AsyncMock(return_value=True))
        monkeypatch.setattr(m, 'create_transaction', AsyncMock(return_value=SimpleNamespace(id=102)))
        monkeypatch.setattr(m, 'save_subscription_checkout_draft', AsyncMock())
        monkeypatch.setattr(m, 'should_offer_checkout_resume', lambda *args: False)
        price = SimpleNamespace(final_total=1000, promo_offer_discount=0, breakdown={})
        monkeypatch.setattr(pricing_engine, 'calculate_classic_new_subscription_price', AsyncMock(return_value=price))
        details = defaultdict(
            int, servers_individual_prices=[], months_in_period=1, base_price_original=1000, base_price=1000
        )
        monkeypatch.setattr(PricingEngine, 'classic_pricing_to_purchase_details', Mock(return_value=details))
        state = SimpleNamespace(
            get_data=AsyncMock(
                return_value={'period_days': 30, 'total_price': 1000, 'devices': 2, 'countries': ['test-squad']}
            ),
            clear=AsyncMock(),
        )
        callback = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())
        operation = m.confirm_purchase(callback, state, user, db)

    with pytest.raises(PurchasePersisted):
        await operation

    assert subscription.end_date == NOW + timedelta(days=30)
    assert subscription.traffic_limit_gb == 140
    assert subscription.purchased_traffic_gb == 40
    assert subscription.traffic_reset_at == NOW + timedelta(days=20)
    assert len(staged) == 1
    assert staged[0]['base_bytes'] == 100 * GIB
    assert staged[0]['reset_base'] is reset_on_payment
    # Once both packages expire, the base derived from the invariant stays 100.
    assert subscription.traffic_limit_gb - subscription.purchased_traffic_gb == 100
