"""Calendar dates for managed base grants, matching Remnawave reset anchors.

Reference: remnawave/backend src/common/utils/get-next-traffic-reset-at.util.ts.
The caller must provide the panel calendar timezone; the bot's display timezone
is not evidence of the panel's timezone. This module does not switch strategies.

``MONTH_PAID_PERIOD`` has no panel equivalent: the cycle is anchored to the start
of the current paid period (``anchor``) and restarts at the start of an already
paid next period (``next_anchor``, set by an early renewal).

Month lengths differ from plan lengths: a 30-day plan bought on 1 February ends
on 3 March while the monthly boundary is 1 March. When a next paid period is
already known, a monthly boundary less than ``PAID_PERIOD_MERGE_WINDOW`` before
its start is skipped: the new period's own refresh replaces it, so the user
never gets two fresh bases a few days apart.
"""

from calendar import monthrange
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.services.traffic_accounting import AccountingConflict
from app.utils.timezone import local_day_start


def _month_after(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


PAID_PERIOD_STRATEGY = 'MONTH_PAID_PERIOD'
#: A monthly boundary this close before an already paid next period is skipped.
PAID_PERIOD_MERGE_WINDOW = timedelta(days=7)


def _add_months(local_anchor: datetime, months: int) -> datetime:
    """Same wall-clock time, day clamped to the month end; never drifts from the anchor."""
    index = local_anchor.month - 1 + months
    year, month = local_anchor.year + index // 12, index % 12 + 1
    return local_anchor.replace(year=year, month=month, day=min(local_anchor.day, monthrange(year, month)[1]))


def _paid_period_cycle(now: datetime, anchor: datetime, next_anchor: datetime | None, timezone: ZoneInfo):
    """Effective anchor and the still-future next-period start, in local time."""
    if now.tzinfo is None or anchor.tzinfo is None or (next_anchor is not None and next_anchor.tzinfo is None):
        raise AccountingConflict('Calendar timestamps must be timezone-aware')
    if next_anchor is not None and next_anchor <= now:
        return next_anchor.astimezone(timezone), None
    return anchor.astimezone(timezone), next_anchor


def last_paid_period_boundary(
    *, now: datetime, anchor: datetime, next_anchor: datetime | None, timezone: ZoneInfo
) -> datetime:
    """Latest cycle start at or before now (the anchor itself included)."""
    local_anchor, pending = _paid_period_cycle(now, anchor, next_anchor, timezone)
    if local_anchor > now:
        return local_anchor.astimezone(UTC)
    local_now = now.astimezone(timezone)
    months = (local_now.year - local_anchor.year) * 12 + local_now.month - local_anchor.month
    candidate = _add_months(local_anchor, months)
    if candidate > local_now:
        months -= 1
        candidate = _add_months(local_anchor, months)
    if pending is not None and months > 0 and candidate >= pending - PAID_PERIOD_MERGE_WINDOW:
        # Merged into the next paid period: that boundary never refreshes.
        candidate = _add_months(local_anchor, months - 1)
    return candidate.astimezone(UTC)


def next_paid_period_boundary(
    *, now: datetime, anchor: datetime, next_anchor: datetime | None, timezone: ZoneInfo
) -> datetime:
    """Next cycle start strictly after now; an earlier next-period start wins."""
    local_anchor, pending = _paid_period_cycle(now, anchor, next_anchor, timezone)
    if local_anchor > now:
        candidate = local_anchor
    else:
        local_now = now.astimezone(timezone)
        months = (local_now.year - local_anchor.year) * 12 + local_now.month - local_anchor.month
        candidate = _add_months(local_anchor, months)
        if candidate <= local_now:
            candidate = _add_months(local_anchor, months + 1)
    if pending is not None and candidate >= pending - PAID_PERIOD_MERGE_WINDOW:
        candidate = pending.astimezone(timezone)
    return candidate.astimezone(UTC)


def next_base_refresh(
    strategy: str,
    *,
    now: datetime,
    anchor: datetime,
    timezone: ZoneInfo,
    next_anchor: datetime | None = None,
) -> datetime | None:
    """Next boundary strictly after now, without drifting a month-end anchor."""
    if now.tzinfo is None or anchor.tzinfo is None:
        raise AccountingConflict('Calendar timestamps must be timezone-aware')
    if strategy == PAID_PERIOD_STRATEGY:
        return next_paid_period_boundary(now=now, anchor=anchor, next_anchor=next_anchor, timezone=timezone)
    local_now, local_anchor = now.astimezone(timezone), anchor.astimezone(timezone)
    midnight = local_day_start(now, tz=timezone).astimezone(timezone)
    if strategy == 'NO_RESET':
        return None
    if strategy == 'DAY':
        candidate = midnight + timedelta(minutes=5)
        if candidate <= local_now:
            candidate += timedelta(days=1)
    elif strategy == 'WEEK':
        candidate = midnight + timedelta(days=(-midnight.weekday()) % 7, minutes=15)
        if candidate <= local_now:
            candidate += timedelta(days=7)
    elif strategy in {'MONTH', 'MONTH_ROLLING'}:
        day = local_anchor.day if strategy == 'MONTH_ROLLING' else 1
        minute = 10 if strategy == 'MONTH_ROLLING' else 20

        def in_month(year: int, month: int) -> datetime:
            return datetime(year, month, min(day, monthrange(year, month)[1]), 0, minute, tzinfo=timezone)

        candidate = in_month(local_now.year, local_now.month)
        if candidate <= local_now:
            candidate = in_month(*_month_after(local_now.year, local_now.month))
        if strategy == 'MONTH_ROLLING':
            first = in_month(*_month_after(local_anchor.year, local_anchor.month))
            candidate = max(first, candidate)
    else:
        raise AccountingConflict('Unknown traffic reset strategy')
    return candidate.astimezone(UTC)
