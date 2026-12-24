"""Смена общей стратегии сброса трафика (``DEFAULT_TRAFFIC_RESET_STRATEGY``).

Подписки без своего режима тарифа (нет тарифа или ``traffic_reset_mode`` NULL)
живут по общей настройке, но часть состояния бот хранит у подписки:

* классический учёт — ``last_paid_reset_boundary_at``: отметка обработанной
  границы MONTH_PAID_PERIOD. Режим (снова) включён — старая отметка устарела, и
  первый проход сканирования сбросил бы счётчики сразу. Чистим так же, как
  ``update_tariff`` при включении режима на тарифе: первая граница только
  записывается, сбросы — со следующей;
* управляемый учёт — ``business_strategy`` и ``next_refresh_at`` в
  ``traffic_accounting_states``. Календарь пересчитывается без выдачи базы и без
  запросов к панели: срок обновления только приближается (текущая база истекает
  в прежнюю границу), со стратегии NO_RESET ставится следующая граница новой,
  на NO_RESET прежняя граница остаётся последней (``reconcile_account_locked``
  выдаёт там бессрочную базу).

``counter_reset_after`` не трогаем: это уже закоммиченное обновление базы,
сброс счётчика панели по нему обязан дойти. Якоря цикла
(``traffic_cycle_anchor_at``) ведутся для любого режима и от стратегии не зависят.

Записи в панель здесь нет вовсе: доставка идёт обычным воркером по мере
наступления границ. Состояния обрабатываются пачками, каждая — своя короткая
транзакция; повторный запуск ничего не меняет (берутся только состояния с
другой стратегией).
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import structlog


logger = structlog.get_logger(__name__)

SETTING_KEY = 'DEFAULT_TRAFFIC_RESET_STRATEGY'
_BATCH = 200


def _inherits_default():
    """SQL: подписка живёт по общей стратегии — без тарифа или тариф без своего режима."""
    from sqlalchemy import or_, select

    from app.database.models import Subscription, Tariff

    return or_(
        Subscription.tariff_id.is_(None),
        Subscription.tariff_id.in_(select(Tariff.id).where(Tariff.traffic_reset_mode.is_(None))),
    )


def _normalized(value) -> str:
    return str(value or '').strip().upper()


async def _clear_paid_period_markers(session_factory) -> int:
    from sqlalchemy import update

    from app.database.models import Subscription

    async with session_factory() as db:
        result = await db.execute(
            update(Subscription)
            .where(_inherits_default(), Subscription.last_paid_reset_boundary_at.is_not(None))
            .values(last_paid_reset_boundary_at=None, updated_at=Subscription.updated_at)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    return result.rowcount or 0


def _recomputed_refresh(state, subscription, strategy: str, now: datetime) -> datetime | None:
    from app.services.traffic_accounting_schedule import next_base_refresh
    from app.services.traffic_accounting_service import calendar_anchors
    from app.services.traffic_accounting_store import _aware

    current = _aware(state.next_refresh_at) if state.next_refresh_at is not None else None
    anchor, next_anchor = calendar_anchors(strategy, state, subscription)
    upcoming = next_base_refresh(
        strategy, now=now, anchor=anchor, next_anchor=next_anchor, timezone=ZoneInfo(state.calendar_timezone)
    )
    if upcoming is None or current is None:
        # На NO_RESET: прежняя граница — последняя. С NO_RESET: следующая граница новой.
        return current if upcoming is None else upcoming
    return min(current, upcoming)


async def _recompute_managed_calendars(session_factory, strategy: str, now: datetime, batch: int) -> int:
    from sqlalchemy import select

    from app.database.models import Subscription, TrafficAccountingState

    changed = 0
    cursor = 0
    while True:
        async with session_factory() as db:
            rows = (
                await db.execute(
                    select(TrafficAccountingState, Subscription)
                    .join(Subscription, Subscription.id == TrafficAccountingState.subscription_id)
                    .where(
                        _inherits_default(),
                        TrafficAccountingState.subscription_id > cursor,
                        TrafficAccountingState.phase == 'ready',
                        TrafficAccountingState.business_strategy != strategy,
                    )
                    .order_by(TrafficAccountingState.subscription_id)
                    .limit(batch)
                    .with_for_update(of=TrafficAccountingState)
                    .execution_options(populate_existing=True)
                )
            ).all()
            if not rows:
                return changed
            for state, subscription in rows:
                state.next_refresh_at = _recomputed_refresh(state, subscription, strategy, now)
                state.business_strategy = strategy
            cursor = rows[-1][0].subscription_id
            changed += len(rows)
            await db.commit()


async def apply_default_reset_strategy_change(
    previous, current, *, session_factory=None, now: datetime | None = None, batch: int = _BATCH
) -> dict[str, int]:
    """Привести состояние подписок, живущих по общей стратегии, к новой стратегии.

    Зовётся после того, как новое значение применено к ``settings``.
    """
    from app.services.panel_sync.traffic_strategy import PAID_PERIOD_MODE, get_business_reset_strategy

    if _normalized(previous) == _normalized(current):
        return {'legacy_markers': 0, 'managed_calendars': 0}
    if session_factory is None:
        from app.database.database import AsyncSessionLocal

        session_factory = AsyncSessionLocal
    moment = now or datetime.now(UTC)
    strategy = get_business_reset_strategy(None)
    markers = 0
    if strategy == PAID_PERIOD_MODE:
        markers = await _clear_paid_period_markers(session_factory)
    calendars = await _recompute_managed_calendars(session_factory, strategy, moment, batch)
    logger.info(
        'Default traffic reset strategy change applied to subscriptions',
        previous=_normalized(previous),
        current=_normalized(current),
        legacy_markers=markers,
        managed_calendars=calendars,
    )
    return {'legacy_markers': markers, 'managed_calendars': calendars}
