"""Which traffic packages a subscription may buy or switch to right now.

The menus only offer enabled packages, but a button stays pressable after the
operator changes the packages, and a saved cart outlives the menu. Confirm and
execute handlers therefore re-check the same rules as the entry handler and
take the package and its price from the current configuration, never from
callback data.
"""

from __future__ import annotations

from typing import Any

from app.config import settings
from app.utils.legacy_subscription import is_legacy_subscription


TOPUP_PAID_ONLY = 'paid_only'
TOPUP_LEGACY = 'legacy'
TOPUP_ALREADY_UNLIMITED = 'already_unlimited'
TOPUP_TARIFF_DISABLED = 'tariff_disabled'
TOPUP_DISABLED = 'disabled'
TOPUP_FIXED = 'fixed'

SWITCH_FIXED = 'fixed'
SWITCH_PAID_ONLY = 'paid_only'
SWITCH_LEGACY = 'legacy'
SWITCH_TARIFF_DISABLED = 'tariff_disabled'


def uses_tariff_traffic_packages(subscription: Any) -> bool:
    """Top-up packages come from the tariff, not from the global settings."""
    return bool(settings.is_tariffs_mode() and getattr(subscription, 'tariff_id', None))


def traffic_topup_rejection(subscription: Any, tariff: Any) -> str | None:
    """Return why traffic cannot be topped up, or None when it can."""
    if subscription is None or getattr(subscription, 'is_trial', False):
        return TOPUP_PAID_ONLY
    if is_legacy_subscription(subscription):
        return TOPUP_LEGACY
    if not subscription.traffic_limit_gb:
        return TOPUP_ALREADY_UNLIMITED
    if uses_tariff_traffic_packages(subscription):
        if tariff is None or not tariff.can_topup_traffic():
            return TOPUP_TARIFF_DISABLED
        return None
    if not settings.is_traffic_topup_enabled():
        return TOPUP_DISABLED
    if settings.is_traffic_topup_blocked():
        return TOPUP_FIXED
    return None


def offered_traffic_topup_price(subscription: Any, tariff: Any, traffic_gb: int) -> int | None:
    """Monthly base price of a top-up package the menu offers, else None.

    The menus list only enabled packages priced above zero, so a package that
    is unknown, disabled or free is not for sale.
    """
    if traffic_gb < 0:
        return None
    if uses_tariff_traffic_packages(subscription):
        price = tariff.get_traffic_topup_price(traffic_gb) if tariff is not None else None
    else:
        # 0 for a package that is unknown or disabled.
        price = settings.get_traffic_topup_price(traffic_gb)
    if price is None or int(price) <= 0:
        return None
    return int(price)


def traffic_switch_rejection(subscription: Any, tariff: Any) -> str | None:
    """Return why the traffic limit cannot be switched, or None when it can."""
    if settings.is_traffic_topup_blocked():
        return SWITCH_FIXED
    if subscription is None or getattr(subscription, 'is_trial', False):
        return SWITCH_PAID_ONLY
    if is_legacy_subscription(subscription):
        return SWITCH_LEGACY
    if getattr(subscription, 'tariff_id', None) and tariff is not None and not tariff.allow_traffic_topup:
        return SWITCH_TARIFF_DISABLED
    return None


def is_offered_traffic_switch_package(traffic_gb: int) -> bool:
    """The switch menu lists exactly the enabled traffic packages."""
    if traffic_gb < 0:
        return False
    return any(package['enabled'] and package['gb'] == traffic_gb for package in settings.get_traffic_packages())
