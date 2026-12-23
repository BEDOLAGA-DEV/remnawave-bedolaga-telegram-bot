"""Режим сброса MONTH_PAID_PERIOD: месячный цикл от начала оплаченного периода.

Оплатил 9 ноября на 360 дней с 200 ГБ в месяц — квота обновляется 9 декабря,
9 января и так далее. Досрочное продление начинает новый цикл в день, когда
начинается следующий оплаченный период; продление истёкшей подписки — в день,
когда доступ вернулся.

Панель такого календаря не знает, поэтому в неё уходит ``NO_RESET``:

* управляемый учёт ведёт календарь сам — ``next_base_refresh`` получает якоря
  отсюда, граница выдаёт новый ``base:calendar:*`` и разовый сброс счётчика;
* классический учёт (лимит = база + докупки, счётчик в панели) повторяет то,
  что панель делает для MONTH_ROLLING: на границе цикла бот обнуляет счётчик
  (``process_paid_period_resets``).

Состояние — два столбца подписки: якорь текущего цикла и начало уже
оплаченного следующего периода. Идемпотентность сброса в классическом режиме
держит сама панель: сбрасываем, только если её ``last_traffic_reset_at``
раньше границы, поэтому потерянный ответ или повтор после падения второй раз
счётчик не обнулят.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import structlog

from app.config import settings
from app.services.traffic_accounting_schedule import PAID_PERIOD_STRATEGY, last_paid_period_boundary


logger = structlog.get_logger(__name__)

#: Аккаунт, созданный чуть позже начала периода, сброса не требует.
_FRESH_ACCOUNT_TOLERANCE = timedelta(minutes=10)
_RESET_TIMEOUT_SECONDS = 15
#: Последняя обработанная граница по подписке. Только экономит запросы к панели:
#: после рестарта панель сама скажет, что сброс уже был.
_handled_boundaries: dict[int, datetime] = {}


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
    """Сдвинуть якоря при продлении на days > 0. Вызывает только extend_subscription.

    ``restarted`` — новый период начинается сейчас: подписка истекла, сменился
    тариф или оплачен триал. Иначе это досрочное продление: следующий период
    начнётся с прежней даты окончания. Если такой уже записан, остаётся более
    ранний — третий подряд оплаченный период цикл не перезапускает.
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


async def align_managed_paid_period_refresh(db, subscription, *, now: datetime) -> None:
    """Подтянуть ближе уже запланированное обновление управляемой квоты.

    Только раньше, никогда позже: текущая база истекает в старую границу, и
    сдвиг вперёд оставил бы человека без базы. Перезапуск цикла (новый якорь
    = сейчас) делает обновление должным немедленно — в цикле, который начался
    с возвратом доступа, база новая.
    """
    if getattr(subscription, 'traffic_accounting_mode', None) != 'managed':
        return
    from sqlalchemy import select

    from app.database.models import TrafficAccountingState
    from app.services.traffic_accounting_schedule import next_base_refresh

    state = await db.scalar(
        select(TrafficAccountingState)
        .where(TrafficAccountingState.subscription_id == subscription.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if state is None or state.phase != 'ready' or state.business_strategy != PAID_PERIOD_STRATEGY:
        return
    anchor, pending = paid_period_anchors(subscription)
    due = anchor if anchor >= now - timedelta(seconds=1) else None
    if due is None:
        due = next_base_refresh(
            PAID_PERIOD_STRATEGY,
            now=now,
            anchor=anchor,
            next_anchor=pending,
            timezone=ZoneInfo(state.calendar_timezone),
        )
    current = _aware(state.next_refresh_at)
    if current is None or due < current:
        state.next_refresh_at = due
        await db.flush()


def reset_due(panel, boundary: datetime) -> bool | None:
    """Нужен ли сброс счётчика для границы; None — панель не сообщает отметку сброса."""
    if not getattr(panel, 'last_traffic_reset_at_known', False):
        return None
    reference = _aware(getattr(panel, 'last_traffic_reset_at', None)) or _aware(getattr(panel, 'created_at', None))
    if reference is None:
        return None
    return reference < boundary - _FRESH_ACCOUNT_TOLERANCE


async def _candidates(db, now: datetime):
    from sqlalchemy import and_, or_, select

    from app.database.models import Subscription, Tariff, User

    mode_condition = Tariff.traffic_reset_mode == PAID_PERIOD_STRATEGY
    if (settings.DEFAULT_TRAFFIC_RESET_STRATEGY or '').upper() == PAID_PERIOD_STRATEGY:
        mode_condition = or_(mode_condition, Tariff.traffic_reset_mode.is_(None))
    query = (
        select(
            Subscription.id,
            Subscription.traffic_cycle_anchor_at,
            Subscription.traffic_cycle_next_anchor_at,
            Subscription.start_date,
            Subscription.created_at,
        )
        .join(User, User.id == Subscription.user_id)
        .join(Tariff, Tariff.id == Subscription.tariff_id)
        .where(
            and_(
                mode_condition,
                Tariff.is_daily.is_(False),
                Subscription.traffic_accounting_mode == 'legacy',
                Subscription.status.in_(('active', 'limited')),
                Subscription.is_trial.is_(False),
                Subscription.traffic_limit_gb > 0,
                Subscription.end_date > now,
                Subscription.grace_session_open.is_(False),
                User.status == 'active',
            )
        )
        .order_by(Subscription.id)
    )
    return (await db.execute(query)).all()


async def _reset_one(db, api, subscription_id: int, now: datetime, timezone: ZoneInfo) -> bool:
    """Под блокировкой User → Subscription: миграция в учёт не пересечётся со сбросом."""
    from sqlalchemy import select

    from app.database.models import Subscription, User
    from app.services.panel_sync.identity import find_foreign_panel_owner
    from app.services.panel_sync.writer import reset_panel_traffic_counter

    owner_id = await db.scalar(select(Subscription.user_id).where(Subscription.id == subscription_id))
    if owner_id is None:
        return False
    user = await db.scalar(
        select(User).where(User.id == owner_id).with_for_update().execution_options(populate_existing=True)
    )
    subscription = await db.scalar(
        select(Subscription)
        .where(Subscription.id == subscription_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None or subscription is None or subscription.traffic_accounting_mode != 'legacy':
        return False
    anchor, pending = paid_period_anchors(subscription)
    boundary = last_paid_period_boundary(now=now, anchor=anchor, next_anchor=pending, timezone=timezone)
    if _handled_boundaries.get(subscription_id) == boundary:
        return False
    multi = settings.is_multi_tariff_enabled()
    panel_id = subscription.remnawave_id if multi else user.remnawave_id
    if not panel_id:
        return False
    if await find_foreign_panel_owner(db, user, subscription, panel_id, multi_tariff=multi) is not None:
        logger.warning(
            'Paid-period traffic reset skipped: panel account owned elsewhere', subscription_id=subscription_id
        )
        _handled_boundaries[subscription_id] = boundary
        return False
    async with asyncio.timeout(_RESET_TIMEOUT_SECONDS):
        panel = await api.get_user_by_id(panel_id)
        if panel is None or panel.id != panel_id:
            return False
        due = reset_due(panel, boundary)
        if due is None:
            # Без отметки сброса повтор нельзя отличить от первого запроса: не трогаем.
            logger.warning(
                'Paid-period traffic reset skipped: panel does not report lastTrafficResetAt',
                subscription_id=subscription_id,
            )
            _handled_boundaries[subscription_id] = boundary
            return False
        if due:
            response = await reset_panel_traffic_counter(api, user_id=panel_id)
            used = getattr(response, 'used_traffic_bytes', None)
            subscription.traffic_used_gb = (used or 0) / 1024**3
            logger.info(
                'Paid-period traffic counter reset',
                subscription_id=subscription_id,
                boundary=boundary.isoformat(),
            )
    _handled_boundaries[subscription_id] = boundary
    return bool(due)


async def process_paid_period_resets(session_factory, api, *, now: datetime | None = None) -> int:
    """Классический учёт: обнулить счётчик панели на границах MONTH_PAID_PERIOD."""
    moment = now or datetime.now(UTC)
    timezone = ZoneInfo(settings.REMNAWAVE_TRAFFIC_RESET_TIMEZONE)
    async with session_factory() as db:
        rows = await _candidates(db, moment)
    done = 0
    for row in rows:
        anchor, pending = paid_period_anchors(row)
        boundary = last_paid_period_boundary(now=moment, anchor=anchor, next_anchor=pending, timezone=timezone)
        if _handled_boundaries.get(row.id) == boundary:
            continue
        async with session_factory() as db:
            try:
                if await _reset_one(db, api, row.id, moment, timezone):
                    done += 1
                await db.commit()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                await db.rollback()
                logger.warning(
                    'Paid-period traffic reset deferred',
                    subscription_id=row.id,
                    error_type=type(error).__name__,
                )
    return done
