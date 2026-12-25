"""Which tariff periods may be sold or renewed — one rule for every surface.

The cabinet, the Mini App and the pricing engine used to each carry their own
copy of these checks, and the copies drifted: a period missing from
``tariff.period_prices`` was priced as 0 and sold for free wherever the copy was
absent. Every purchase and renewal entry point validates through this module
before pricing, and ``PricingEngine`` refuses an unknown period on its own as
a last line of defence.

The module has no database or pricing dependencies so that ``pricing_engine``
can import it without a cycle.
"""

from __future__ import annotations

from typing import Any

from app.config import settings


class TariffPeriodError(ValueError):
    """The requested period cannot be sold or renewed for this tariff.

    ``code`` is a stable machine-readable reason:

    - ``period_unavailable`` — the period is neither configured nor a valid
      custom-days value;
    - ``daily_tariff_period`` — a daily tariff is billed per day only;
    - ``invalid_price`` — the priced total is zero but the period is not
      explicitly configured as free.
    """

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _custom_days_price(tariff: Any, period_days: int) -> int | None:
    can_custom = getattr(tariff, 'can_purchase_custom_days', None)
    get_custom = getattr(tariff, 'get_price_for_custom_days', None)
    if not callable(can_custom) or not callable(get_custom):
        return None
    if not can_custom():
        return None
    return get_custom(period_days)


def is_tariff_period_offered(tariff: Any, period_days: Any) -> bool:
    """Whether ``period_days`` is a sellable period of ``tariff``.

    A daily tariff sells exactly one day. Any other tariff sells the periods
    present in ``period_prices`` (a configured price of 0 is a deliberate free
    period) and, when enabled, custom day counts within the tariff's range.
    """
    if type(period_days) is not int or period_days <= 0:
        return False
    if getattr(tariff, 'is_daily', False):
        return period_days == 1
    prices = getattr(tariff, 'period_prices', None) or {}
    if prices.get(str(period_days)) is not None:
        return True
    return _custom_days_price(tariff, period_days) is not None


def resolve_tariff_purchase_period(tariff: Any, period_days: Any) -> int:
    """Return the period to charge for a tariff purchase or raise.

    Daily tariffs are always bought for one day, whatever the client sent.
    """
    if getattr(tariff, 'is_daily', False):
        return 1
    if not is_tariff_period_offered(tariff, period_days):
        raise TariffPeriodError('period_unavailable', 'Selected period is not available for this tariff')
    return period_days


def get_subscription_renewal_periods(subscription: Any, tariff: Any = None) -> list[int]:
    """Periods a subscription may be renewed for, sorted ascending.

    An active tariff with configured prices renews for those periods. Otherwise
    the global renewal periods apply, and a tariff subscription keeps only those
    the tariff can still price. Daily tariffs are billed per day and have no
    renewal periods.
    """
    if tariff is None and getattr(subscription, 'tariff_id', None):
        tariff = getattr(subscription, 'tariff', None)
    if tariff is not None and getattr(tariff, 'is_daily', False):
        return []
    if tariff is not None and getattr(tariff, 'is_active', False) and getattr(tariff, 'period_prices', None):
        candidates = {int(period) for period in tariff.period_prices}
    else:
        candidates = {period for period in settings.get_available_renewal_periods() if period > 0}
    if tariff is not None:
        candidates = {period for period in candidates if is_tariff_period_offered(tariff, period)}
    return sorted(candidates)


def validate_subscription_renewal_period(subscription: Any, period_days: Any, tariff: Any = None) -> int:
    """Return ``period_days`` if the subscription may be renewed for it, else raise."""
    if tariff is None and getattr(subscription, 'tariff_id', None):
        tariff = getattr(subscription, 'tariff', None)
    if tariff is not None and getattr(tariff, 'is_daily', False):
        raise TariffPeriodError('daily_tariff_period', 'Daily tariffs are billed per day and cannot be renewed')
    if type(period_days) is not int or period_days not in get_subscription_renewal_periods(subscription, tariff):
        raise TariffPeriodError('period_unavailable', 'Selected renewal period is not available')
    return period_days


def ensure_tariff_total_payable(
    tariff: Any,
    period_days: int,
    *,
    final_total: int,
    original_total: int | None = None,
) -> None:
    """Reject a zero total unless the period is explicitly configured.

    A free period configured on purpose (``period_prices`` holds 0) is a
    legitimate product, as is a 100% discount on a priced period. A zero total
    for a period nobody priced is a misconfiguration and must not be sold.
    """
    if final_total > 0:
        return
    if original_total is not None and original_total > 0:
        return
    if tariff is not None and tariff.has_configured_price_for_period(period_days):
        return
    raise TariffPeriodError('invalid_price', 'Selected period has no configured price')
