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
оплаченного следующего периода. Двигает их только ОПЛАЧЕННЫЙ период: покупка,
продление, оплаченная смена тарифа. Бонусные дни (рефералка, промокод, колесо,
конкурс, дни от админа) якоря не трогают — иначе они давали бы лишнюю базу.
Все места, где начинается или продлевается оплаченный срок, зовут
``advance_paid_period``/``restart_paid_period`` (сторож
``tests/contracts/test_paid_term_moves_traffic_cycle_anchor.py``).

Классический сброс помнит обработанную границу в
``subscriptions.last_paid_reset_boundary_at``: после рестарта панель заново не
опрашивается. Первая граница после включения режима только записывается —
действовать начинаем со следующей, иначе включение режима обнулило бы счётчики
сразу. Идемпотентность самого сброса держит панель: сбрасываем, только если её
``last_traffic_reset_at`` раньше границы, поэтому потерянный ответ или повтор
после падения второй раз счётчик не обнулят.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

import structlog

from app.config import settings
from app.services.traffic_accounting_schedule import PAID_PERIOD_STRATEGY, last_paid_period_boundary
from app.services.traffic_cycle_anchor import (
    _aware,
    advance_paid_period,
    paid_period_anchors,
    restart_paid_period,
)


logger = structlog.get_logger(__name__)

__all__ = [
    'advance_paid_period',
    'align_managed_paid_period_refresh',
    'paid_period_anchors',
    'process_paid_period_resets',
    'reset_due',
    'restart_paid_period',
    'unissued_cycle_start',
]

#: Аккаунт, созданный чуть позже начала периода, сброса не требует.
_FRESH_ACCOUNT_TOLERANCE = timedelta(minutes=10)
_RESET_TIMEOUT_SECONDS = 15
#: Сколько подписок за проход сканирования классических сбросов и за сколько секунд.
RESET_SCAN_LIMIT = 50
RESET_SCAN_BUDGET_SECONDS = 30.0
_SCAN_PAGE = 500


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
    timezone = ZoneInfo(state.calendar_timezone)
    due = anchor if anchor >= now - timedelta(seconds=1) else None
    if due is None:
        # Цикл начался после последней выдачи базы (перезапуск рекуррентным
        # списанием, отложенная граница): база этого цикла должна сейчас.
        due = unissued_cycle_start(state, subscription, now=now, timezone=timezone)
    if due is None:
        due = next_base_refresh(
            PAID_PERIOD_STRATEGY,
            now=now,
            anchor=anchor,
            next_anchor=pending,
            timezone=timezone,
        )
    current = _aware(state.next_refresh_at)
    if current is None or due < current:
        state.next_refresh_at = due
        await db.flush()


def unissued_cycle_start(state, subscription, *, now: datetime, timezone: ZoneInfo) -> datetime | None:
    """Начало текущего цикла, если базу этого цикла управляемый учёт ещё не выдавал.

    Опора — ``last_base_operation_at``: каждая выдача базы (граница календаря,
    оплаченный грант, смена тарифа, миграция) её двигает. Цикл, начавшийся
    позже, — новый оплаченный период (возврат доступа, перезапуск) или
    граница, до которой воркер ещё не дошёл; в обоих случаях база в нём новая,
    а не остаток прежнего цикла. None — база цикла уже выдана или опоры нет.
    """
    last_base = _aware(getattr(state, 'last_base_operation_at', None))
    if last_base is None:
        return None
    anchor, pending = paid_period_anchors(subscription)
    boundary = last_paid_period_boundary(now=now, anchor=anchor, next_anchor=pending, timezone=timezone)
    return boundary if last_base < boundary <= now else None


def reset_due(panel, boundary: datetime) -> bool | None:
    """Нужен ли сброс счётчика для границы; None — панель не сообщает отметку сброса."""
    if not getattr(panel, 'last_traffic_reset_at_known', False):
        return None
    reference = _aware(getattr(panel, 'last_traffic_reset_at', None)) or _aware(getattr(panel, 'created_at', None))
    if reference is None:
        return None
    return reference < boundary - _FRESH_ACCOUNT_TOLERANCE


def _inherited_mode_ready() -> bool:
    """Общая стратегия — MONTH_PAID_PERIOD, и сверка уже сняла устаревшие отметки."""
    from app.services.traffic_reset_strategy_change import inherited_paid_period_ready

    return (settings.DEFAULT_TRAFFIC_RESET_STRATEGY or '').upper() == PAID_PERIOD_STRATEGY and (
        inherited_paid_period_ready()
    )


def _paid_period_mode_condition():
    """SQL: подписка в режиме MONTH_PAID_PERIOD (свой режим тарифа или общий по умолчанию)."""
    from sqlalchemy import and_, or_

    from app.database.models import Tariff

    condition = Tariff.traffic_reset_mode == PAID_PERIOD_STRATEGY
    if _inherited_mode_ready():
        # Подписка без тарифа (классический режим) живёт по общей настройке.
        condition = or_(condition, Tariff.id.is_(None), Tariff.traffic_reset_mode.is_(None))
    return and_(condition, or_(Tariff.id.is_(None), Tariff.is_daily.is_(False)))


def _active_limited_grace(subscription_id, now: datetime):
    """Только действующий грейс по трафику. Возврат условий тарифа выполняет штатная сверка грейса."""
    from sqlalchemy import exists

    from app.database.models import GraceAccessSessionModel as Grace

    return exists().where(
        Grace.subscription_id == subscription_id,
        Grace.reason == 'limited',
        Grace.state == 'active',
        Grace.grace_until > now,
    )


def is_reset_candidate(subscription, user, tariff, now: datetime, *, limited_grace: bool = False) -> bool:
    """Те же условия, что у выборки кандидатов, — для повторной проверки под блокировкой."""
    from app.services.panel_sync.traffic_strategy import get_business_reset_strategy

    end = _aware(getattr(subscription, 'end_date', None))
    return bool(
        user is not None
        and subscription is not None
        and getattr(user, 'status', None) == 'active'
        and subscription.traffic_accounting_mode == 'legacy'
        and subscription.status in ('active', 'limited')
        and not subscription.is_trial
        and (subscription.traffic_limit_gb or 0) > 0
        and end is not None
        and end > now
        and (not subscription.grace_session_open or limited_grace)
        and not (tariff is not None and getattr(tariff, 'is_daily', False))
        and get_business_reset_strategy(tariff) == PAID_PERIOD_STRATEGY
        and (getattr(tariff, 'traffic_reset_mode', None) is not None or _inherited_mode_ready())
    )


def _boundary_for(row, now: datetime, timezone: ZoneInfo) -> datetime | None:
    """Последняя наступившая граница цикла; None — цикл ещё не начался."""
    anchor, pending = paid_period_anchors(row)
    boundary = last_paid_period_boundary(now=now, anchor=anchor, next_anchor=pending, timezone=timezone)
    return boundary if boundary <= now else None


async def _candidate_page(db, now: datetime, after_id: int):
    from sqlalchemy import and_, or_, select

    from app.database.models import Subscription, Tariff, User

    query = (
        select(
            Subscription.id,
            Subscription.user_id,
            Subscription.remnawave_id,
            Subscription.traffic_cycle_anchor_at,
            Subscription.traffic_cycle_next_anchor_at,
            Subscription.last_paid_reset_boundary_at,
            Subscription.grace_session_open,
            Subscription.traffic_used_gb,
            Subscription.start_date,
            Subscription.created_at,
            User.remnawave_id.label('user_remnawave_id'),
        )
        .join(User, User.id == Subscription.user_id)
        .outerjoin(Tariff, Tariff.id == Subscription.tariff_id)
        .where(
            and_(
                _paid_period_mode_condition(),
                Subscription.id > after_id,
                Subscription.traffic_accounting_mode == 'legacy',
                Subscription.status.in_(('active', 'limited')),
                Subscription.is_trial.is_(False),
                Subscription.traffic_limit_gb > 0,
                Subscription.end_date > now,
                or_(Subscription.grace_session_open.is_(False), _active_limited_grace(Subscription.id, now)),
                User.status == 'active',
            )
        )
        .order_by(Subscription.id)
        .limit(_SCAN_PAGE)
    )
    return (await db.execute(query)).all()


async def _mark_boundary(session_factory, subscription_id: int, boundary: datetime) -> None:
    """Граница обработана: сброс сделан, не нужен или невозможен. Только вперёд."""
    from sqlalchemy import or_, update

    from app.database.models import Subscription

    async with session_factory() as db:
        await db.execute(
            update(Subscription)
            .where(
                Subscription.id == subscription_id,
                or_(
                    Subscription.last_paid_reset_boundary_at.is_(None),
                    Subscription.last_paid_reset_boundary_at < boundary,
                ),
            )
            .values(last_paid_reset_boundary_at=boundary, updated_at=Subscription.updated_at)
            .execution_options(synchronize_session=False)
        )
        await db.commit()


async def _foreign_owner(session_factory, row, panel_id: int, multi: bool) -> bool:
    """Чужой аккаунт панели — читаем без блокировок, до запроса в панель."""
    from types import SimpleNamespace

    from app.services.panel_sync.identity import find_foreign_panel_owner

    async with session_factory() as db:
        user = SimpleNamespace(id=row.user_id, remnawave_id=row.user_remnawave_id)
        subscription = SimpleNamespace(id=row.id, user_id=row.user_id, remnawave_id=row.remnawave_id)
        return await find_foreign_panel_owner(db, user, subscription, panel_id, multi_tariff=multi) is not None


async def _apply_reset(
    session_factory, api, row, panel_id: int, boundary: datetime, now, timezone, *, confirmed_panel=None
) -> bool:
    """Под блокировкой User → Subscription заново проверить кандидата и сбросить счётчик.

    Запрос к панели за отметкой сброса уже сделан без блокировок; здесь только
    применение. Миграция в управляемый учёт, неподходящий грейс, истечение или смена режима,
    случившиеся между чтением и блокировкой, сброс отменяют.
    """
    from sqlalchemy import select

    from app.database.models import Subscription, Tariff, User
    from app.services.panel_sync.writer import reset_panel_traffic_counter

    subscription_id = row.id
    async with session_factory() as db:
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
        tariff = (
            await db.get(Tariff, subscription.tariff_id)
            if subscription is not None and subscription.tariff_id
            else None
        )
        limited_grace = bool(
            subscription is not None
            and subscription.grace_session_open
            and await db.scalar(select(_active_limited_grace(subscription_id, now)))
        )
        if (
            not is_reset_candidate(subscription, user, tariff, now, limited_grace=limited_grace)
            or _boundary_for(subscription, now, timezone) != boundary
        ):
            return False
        marker = _aware(subscription.last_paid_reset_boundary_at)
        if marker is None or marker >= boundary:
            return False
        multi = settings.is_multi_tariff_enabled()
        if (subscription.remnawave_id if multi else user.remnawave_id) != panel_id:
            return False  # аккаунт сменился после чтения панели
        if confirmed_panel is not None:
            # Ответ на сброс мог потеряться. Сверке грейса нужен фактический расход
            # после сброса. Если параллельная синхронизация изменила расход, перечитаем
            # панель на следующем проходе, не закрывая границу по устаревшему снимку.
            if not limited_grace or subscription.traffic_used_gb != row.traffic_used_gb:
                return False
            used = getattr(confirmed_panel.user_traffic, 'used_traffic_bytes', None)
            if type(used) not in (int, float) or not isfinite(used) or used < 0:
                return False
        else:
            async with asyncio.timeout(_RESET_TIMEOUT_SECONDS):
                response = await reset_panel_traffic_counter(api, user_id=panel_id)
            used = getattr(response, 'used_traffic_bytes', None)
        subscription.traffic_used_gb = (used or 0) / 1024**3
        subscription.last_paid_reset_boundary_at = boundary
        await db.commit()
    if confirmed_panel is not None:
        return False  # в этом проходе нового сброса не было
    logger.info('Paid-period traffic counter reset', subscription_id=subscription_id, boundary=boundary.isoformat())
    return True


async def _process_due(session_factory, api, row, boundary: datetime, now, timezone) -> bool:
    multi = settings.is_multi_tariff_enabled()
    panel_id = row.remnawave_id if multi else row.user_remnawave_id
    if not panel_id:
        await _mark_boundary(session_factory, row.id, boundary)
        return False
    if await _foreign_owner(session_factory, row, panel_id, multi):
        logger.warning('Paid-period traffic reset skipped: panel account owned elsewhere', subscription_id=row.id)
        await _mark_boundary(session_factory, row.id, boundary)
        return False
    async with asyncio.timeout(_RESET_TIMEOUT_SECONDS):
        panel = await api.get_user_by_id(panel_id)
    if panel is None or panel.id != panel_id:
        return False
    due = reset_due(panel, boundary)
    if due is None:
        # Без отметки сброса повтор нельзя отличить от первого запроса: не трогаем.
        logger.warning(
            'Paid-period traffic reset skipped: panel does not report lastTrafficResetAt', subscription_id=row.id
        )
    if due:
        return await _apply_reset(session_factory, api, row, panel_id, boundary, now, timezone)
    if due is False and row.grace_session_open and panel.last_traffic_reset_at is not None:
        return await _apply_reset(session_factory, api, row, panel_id, boundary, now, timezone, confirmed_panel=panel)
    await _mark_boundary(session_factory, row.id, boundary)
    return False


class PaidPeriodResetScan:
    """Проход по классическим подпискам MONTH_PAID_PERIOD с лимитом и бюджетом времени.

    Курсор по id переживает проходы: подписки, не успевшие в этот проход (или
    упавшие), идут первыми в следующем, а не в конец очереди за свежими.
    """

    def __init__(self, *, limit: int = RESET_SCAN_LIMIT, budget_seconds: float = RESET_SCAN_BUDGET_SECONDS):
        if limit <= 0 or budget_seconds <= 0:
            raise ValueError('Scan limits must be positive')
        self.limit = limit
        self.budget_seconds = budget_seconds
        self.cursor = 0

    async def _rows(self, session_factory, now: datetime):
        """После курсора до конца, затем с начала до курсора; страница — своя короткая сессия."""
        start = self.cursor
        for after, upto in ((start, None), (0, start)) if start else ((0, None),):
            while True:
                async with session_factory() as db:
                    page = await _candidate_page(db, now, after)
                if not page:
                    break
                for row in page:
                    if upto is not None and row.id > upto:
                        return
                    yield row
                after = page[-1].id

    async def run(self, session_factory, api, *, now: datetime | None = None) -> int:
        moment = now or datetime.now(UTC)
        timezone = ZoneInfo(settings.REMNAWAVE_TRAFFIC_RESET_TIMEZONE)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.budget_seconds
        done = attempted = 0
        async for row in self._rows(session_factory, moment):
            if attempted >= self.limit or loop.time() >= deadline:
                break
            boundary = _boundary_for(row, moment, timezone)
            if boundary is None:
                continue
            marker = _aware(row.last_paid_reset_boundary_at)
            if marker is not None and marker >= boundary:
                continue
            if marker is None:
                # Первый проход после включения режима: граница только записывается,
                # сбрасывать начинаем со следующей.
                await _mark_boundary(session_factory, row.id, boundary)
                continue
            attempted += 1
            self.cursor = row.id
            try:
                if await _process_due(session_factory, api, row, boundary, moment, timezone):
                    done += 1
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning(
                    'Paid-period traffic reset deferred', subscription_id=row.id, error_type=type(error).__name__
                )
        return done


_default_scan = PaidPeriodResetScan()


async def process_paid_period_resets(session_factory, api, *, now: datetime | None = None, scan=None) -> int:
    """Классический учёт: обнулить счётчик панели на границах MONTH_PAID_PERIOD."""
    return await (scan or _default_scan).run(session_factory, api, now=now)
