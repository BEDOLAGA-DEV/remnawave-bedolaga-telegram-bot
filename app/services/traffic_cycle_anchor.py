"""Якоря цикла MONTH_PAID_PERIOD на подписке — без зависимостей от сервисов.

Отдельный модуль, потому что его зовёт и метод модели
``Subscription.extend_subscription``: тянуть оттуда ``traffic_paid_period``
(панель, учёт) значило бы замкнуть цикл импортов ``models`` → сервисы.
Правила — в докстринге ``app.services.traffic_paid_period``.
"""

from __future__ import annotations

from datetime import UTC, datetime


def _aware(value: datetime | None) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def paid_period_anchors(subscription) -> tuple[datetime, datetime | None]:
    """(якорь текущего цикла, начало следующего оплаченного периода или None)."""
    anchor = (
        _aware(getattr(subscription, 'traffic_cycle_anchor_at', None))
        or _aware(getattr(subscription, 'start_date', None))
        or _aware(getattr(subscription, 'created_at', None))
        or datetime.now(UTC)
    )
    return anchor, _aware(getattr(subscription, 'traffic_cycle_next_anchor_at', None))


def advance_paid_period(subscription, *, previous_end: datetime | None, now: datetime, restarted: bool) -> None:
    """Сдвинуть якоря при ОПЛАЧЕННОМ продлении. Бонусные дни сюда не приходят.

    ``restarted`` — новый период начинается сейчас: оплачена смена тарифа со
    сбросом трафика, оплачен триал, подписка заменена. Иначе это продление:
    истёкшая подписка начинает цикл сейчас, живая — с прежней даты окончания
    (досрочное продление). Если такая дата уже записана, остаётся более ранняя —
    третий подряд оплаченный период цикл не перезапускает.
    """
    anchor, pending = paid_period_anchors(subscription)
    if pending is not None and pending <= now:
        anchor, pending = pending, None
    previous_end = _aware(previous_end)
    if restarted or previous_end is None or previous_end <= now:
        anchor, pending = now, None
    elif pending is None:
        pending = previous_end
    subscription.traffic_cycle_anchor_at = anchor
    subscription.traffic_cycle_next_anchor_at = pending


def restart_paid_period(subscription, *, now: datetime) -> None:
    """Оплаченный срок начинается заново с ``now`` (замена, оплаченная смена тарифа)."""
    advance_paid_period(subscription, previous_end=None, now=now, restarted=True)
