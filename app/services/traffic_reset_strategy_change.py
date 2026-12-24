"""Подписки, живущие по общей стратегии сброса трафика, догоняют её смену.

Подписки без своего режима тарифа (нет тарифа или ``traffic_reset_mode`` NULL)
живут по ``DEFAULT_TRAFFIC_RESET_STRATEGY``, но часть состояния бот хранит у
подписки. Сверка ``reconcile_default_reset_strategy`` идемпотентна и идёт при
старте и периодически из воркера учёта трафика (``set_value`` только будит её),
поэтому смена через админку, через ``.env`` с перезапуском, оборванный проход и
пакетная запись настроек без коммита сходятся одинаково:

* классический учёт, MONTH_PAID_PERIOD включён — ``last_paid_reset_boundary_at``
  чистится (как в ``update_tariff`` при включении режима на тарифе): первая
  граница только записывается, сбросы — со следующей. Пока чистка не закончена,
  сканирование классических сбросов подписки по общей стратегии не трогает
  (``inherited_paid_period_ready``): ворота закрываются ДО того, как новое
  значение попадает в память, иначе проход успел бы сбросить счётчики по
  устаревшим отметкам;
* классический учёт, сменилась стратегия панели — живые подписки небольшими
  пачками отправляются в панель обычным ``update_remnawave_user`` (panel_sync),
  чтобы панель не сбрасывала по старому календарю до следующей синхронизации.
  Курсор в записи двигается только за подтверждённой доставкой; не доставленные
  (сбой панели, открытый грейс — его ветка шлёт только карточку) остаются в
  списке повтора записи, пока не уйдут или не перестанут быть кандидатами. Если
  не прошёл ни один запрос, запись не меняется: панель недоступна целиком;
* управляемый учёт — ``business_strategy`` и ``next_refresh_at`` в
  ``traffic_accounting_states`` без выдачи базы и без запросов к панели. Выбор
  без состояния: всё, что по общей стратегии и с другой ``business_strategy``;
  запрос не индексируется, поэтому идёт только после старта, после смены
  значения и после ``kick`` — пока не останется расхождений.

``counter_reset_after`` не трогаем: это уже закоммиченное обновление базы, сброс
счётчика панели по нему обязан дойти. Якоря цикла ведутся для любого режима.

Что применено, помнит служебная строка ``system_settings`` (ключ ``STATE_KEY``,
как ``MENU_LAYOUT_CONFIG``): стратегия бота, стратегия панели и курсор пересылки
в панель. Строки берутся ``FOR UPDATE SKIP LOCKED`` по возрастанию id: сверка
никогда не ждёт чужих блокировок (дедлок с покупкой невозможен), занятое
добирает следующий проход.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import structlog


logger = structlog.get_logger(__name__)

SETTING_KEY = 'DEFAULT_TRAFFIC_RESET_STRATEGY'
STATE_KEY = 'TRAFFIC_DEFAULT_RESET_STRATEGY_STATE'
BATCH = 200
#: Сколько классических подписок за проход отправлять в панель и сколько одновременно.
RESYNC_PER_PASS = 20
RESYNC_CONCURRENCY = 4
RESYNC_TIMEOUT_SECONDS = 20

_settled = False
#: Пересчитать календари управляемого учёта (старт, kick, смена значения).
_managed_pending = True
_kick: asyncio.Event | None = None


def inherited_paid_period_ready() -> bool:
    """Общая стратегия применена к подпискам: сканированию сбросов можно их брать."""
    return _settled


def mark_unsettled() -> None:
    """Закрыть ворота сканирования ДО применения нового значения в памяти."""
    global _settled
    _settled = False


def kick() -> None:
    """Разбудить сверку (вызывается после сохранения настройки)."""
    global _managed_pending
    _managed_pending = True
    if _kick is not None:
        _kick.set()


async def wait_for_kick(timeout: float) -> None:
    global _kick
    if _kick is None:
        _kick = asyncio.Event()
    try:
        async with asyncio.timeout(timeout):
            await _kick.wait()
    except TimeoutError:
        # Никто не будил — обычный проход по расписанию.
        pass
    _kick.clear()


def _effective() -> tuple[str, str]:
    from app.services.panel_sync.traffic_strategy import default_reset_strategies

    return default_reset_strategies()


def _inherits_default():
    """SQL: подписка живёт по общей стратегии — без тарифа или тариф без своего режима."""
    from sqlalchemy import or_, select

    from app.database.models import Subscription, Tariff

    return or_(
        Subscription.tariff_id.is_(None),
        Subscription.tariff_id.in_(select(Tariff.id).where(Tariff.traffic_reset_mode.is_(None))),
    )


async def _load_record(session_factory) -> dict | None:
    from app.database.crud.system_setting import get_setting_value

    async with session_factory() as db:
        raw = await get_setting_value(db, STATE_KEY)
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    return record if isinstance(record, dict) and record.get('strategy') else None


async def _save_record(session_factory, record: dict) -> None:
    from app.database.crud.system_setting import upsert_system_setting

    async with session_factory() as db:
        await upsert_system_setting(db, STATE_KEY, json.dumps(record, sort_keys=True))
        await db.commit()


async def _clear_paid_period_markers(session_factory, batch: int) -> bool:
    """Снять отметки по пачкам; True — у подписок по общей стратегии отметок не осталось."""
    from sqlalchemy import func, select, update

    from app.database.models import Subscription

    cursor = 0
    while True:
        async with session_factory() as db:
            ids = list(
                await db.scalars(
                    select(Subscription.id)
                    .where(
                        _inherits_default(),
                        Subscription.last_paid_reset_boundary_at.is_not(None),
                        Subscription.id > cursor,
                    )
                    .order_by(Subscription.id)
                    .limit(batch)
                    .with_for_update(skip_locked=True)
                )
            )
            if not ids:
                break
            await db.execute(
                update(Subscription)
                .where(Subscription.id.in_(ids))
                .values(last_paid_reset_boundary_at=None, updated_at=Subscription.updated_at)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        cursor = ids[-1]
    async with session_factory() as db:
        left = await db.scalar(
            select(func.count())
            .select_from(Subscription)
            .where(_inherits_default(), Subscription.last_paid_reset_boundary_at.is_not(None))
        )
    return not left


def _recomputed_refresh(state, subscription, strategy: str, now: datetime) -> datetime | None:
    """Новый срок обновления управляемой базы по новой стратегии.

    Только раньше прежнего: текущая база истекает в прежнюю границу, и сдвиг
    позже оставил бы человека без базы до новой границы. Цена — если новая
    граница раньше, база этого цикла обновится досрочно (лишняя база один раз);
    это принятое поведение. С NO_RESET (срока не было) — следующая граница новой
    стратегии. На NO_RESET прежняя граница остаётся последней:
    ``reconcile_account_locked`` выдаёт на ней бессрочную базу.
    """
    from app.services.traffic_accounting_schedule import next_base_refresh
    from app.services.traffic_accounting_service import calendar_anchors
    from app.services.traffic_accounting_store import _aware

    current = _aware(state.next_refresh_at) if state.next_refresh_at is not None else None
    anchor, next_anchor = calendar_anchors(strategy, state, subscription)
    upcoming = next_base_refresh(
        strategy, now=now, anchor=anchor, next_anchor=next_anchor, timezone=ZoneInfo(state.calendar_timezone)
    )
    if upcoming is None or current is None:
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
                        TrafficAccountingState.business_strategy != strategy,
                    )
                    .order_by(TrafficAccountingState.subscription_id)
                    .limit(batch)
                    .with_for_update(of=TrafficAccountingState, skip_locked=True)
                    .execution_options(populate_existing=True)
                )
            ).all()
            if not rows:
                break
            for state, subscription in rows:
                # Готовый, приостановленный и ещё мигрирующий (prepared — его
                # бутстрап считает календарь от business_strategy) получают срок
                # новой стратегии; у безлимита срока нет.
                if state.phase in ('ready', 'suspended', 'prepared'):
                    state.next_refresh_at = _recomputed_refresh(state, subscription, strategy, now)
                state.business_strategy = strategy
            cursor = rows[-1][0].subscription_id
            changed += len(rows)
            await db.commit()
    return changed


async def _managed_mismatches(session_factory, strategy: str) -> int:
    from sqlalchemy import func, select

    from app.database.models import Subscription, TrafficAccountingState

    async with session_factory() as db:
        return await db.scalar(
            select(func.count())
            .select_from(TrafficAccountingState)
            .join(Subscription, Subscription.id == TrafficAccountingState.subscription_id)
            .where(_inherits_default(), TrafficAccountingState.business_strategy != strategy)
        )


async def push_through_panel_sync(session_factory, subscription_id: int) -> str:
    """Отправить подписку в панель обычным путём; 'done', 'failed' или 'deferred' (грейс)."""
    from app.database.crud.subscription import get_subscription_by_id
    from app.services.subscription_service import SubscriptionService

    service = SubscriptionService()
    if not service.is_configured:
        return 'failed'
    async with session_factory() as db:
        subscription = await get_subscription_by_id(db, subscription_id)
        if subscription is None:
            return 'done'
        if subscription.grace_session_open:
            return 'deferred'
        async with asyncio.timeout(RESYNC_TIMEOUT_SECONDS):
            result = await service.update_remnawave_user(db, subscription)
        if result is None:
            return 'failed'
        # Грейс открылся между чтением и записью: ушла только карточка аккаунта.
        return 'deferred' if subscription.grace_session_open else 'done'


async def _resync_candidates(session_factory, ids: list[int] | None, after: int | None, now: datetime, limit: int):
    from sqlalchemy import or_, select

    from app.database.models import Subscription, User

    query = (
        select(Subscription.id)
        .join(User, User.id == Subscription.user_id)
        .where(
            _inherits_default(),
            Subscription.traffic_accounting_mode == 'legacy',
            Subscription.status.in_(('active', 'trial', 'limited')),
            Subscription.end_date > now,
            User.status == 'active',
            or_(Subscription.remnawave_id.is_not(None), User.remnawave_id.is_not(None)),
        )
        .order_by(Subscription.id)
    )
    if ids is not None:
        query = query.where(Subscription.id.in_(ids))
    else:
        query = query.where(Subscription.id > after).limit(limit)
    async with session_factory() as db:
        return list(await db.scalars(query))


async def _resync_legacy_panel_strategy(session_factory, record: dict, now: datetime, push, limit: int) -> int:
    """Одна пачка пересылки в панель; курсор и список повтора — только по факту доставки."""
    retry = [int(item) for item in record.get('resync_retry') or []]
    cursor = record.get('resync_cursor')
    if cursor is None and not retry:
        return 0
    # Повтор — только тех, кто всё ещё кандидат (не истёк, не ушёл в управляемый учёт).
    retry = await _resync_candidates(session_factory, retry, None, now, limit) if retry else []
    batch = await _resync_candidates(session_factory, None, cursor, now, limit) if cursor is not None else []
    targets = retry + [item for item in batch if item not in retry]
    semaphore = asyncio.Semaphore(RESYNC_CONCURRENCY)

    async def deliver(subscription_id):
        async with semaphore:
            try:
                return await push(session_factory, subscription_id)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning(
                    'Panel strategy resync failed', subscription_id=subscription_id, error_type=type(error).__name__
                )
                return 'failed'

    outcomes = dict(zip(targets, await asyncio.gather(*(deliver(item) for item in targets)), strict=True))
    failed = [item for item, outcome in outcomes.items() if outcome == 'failed']
    if targets and len(failed) == len(targets):
        return 0  # панель недоступна: ничего не сдвигаем, повторим этим же составом
    record['resync_retry'] = [item for item, outcome in outcomes.items() if outcome != 'done']
    if cursor is not None:
        record['resync_cursor'] = batch[-1] if len(batch) == limit else None
    await _save_record(session_factory, record)
    return sum(1 for outcome in outcomes.values() if outcome == 'done')


async def _managed_pass(session_factory, business: str, moment: datetime, batch: int, *, force: bool) -> int:
    """Календари управляемого учёта — только когда есть повод, пока расхождения не кончатся."""
    global _managed_pending
    if not (force or _managed_pending):
        return 0
    # Повод снимается до работы (kick во время прохода не теряется), а ошибка или
    # занятые строки возвращают его: добрать следующим проходом.
    _managed_pending = False
    try:
        changed = await _recompute_managed_calendars(session_factory, business, moment, batch)
        left = await _managed_mismatches(session_factory, business)
    except BaseException:
        _managed_pending = True
        raise
    if left:
        _managed_pending = True
    return changed


async def reconcile_default_reset_strategy(
    session_factory=None,
    *,
    now: datetime | None = None,
    batch: int = BATCH,
    resync_limit: int = RESYNC_PER_PASS,
    push=None,
) -> dict[str, int | bool]:
    """Один идемпотентный проход сверки; повторять можно сколько угодно."""
    global _settled, _managed_pending
    from app.services.panel_sync.traffic_strategy import PAID_PERIOD_MODE

    if session_factory is None:
        from app.database.database import AsyncSessionLocal

        session_factory = AsyncSessionLocal
    moment = now or datetime.now(UTC)
    business, panel = _effective()
    result: dict[str, int | bool] = {'managed_calendars': 0, 'resynced': 0, 'settled': False}

    record = await _load_record(session_factory)
    if record is None:
        # Первый запуск: прежнее значение неизвестно — считаем, что всё уже ему соответствует.
        record = {'strategy': business, 'panel': panel, 'resync_cursor': None, 'resync_retry': []}
        await _save_record(session_factory, record)
    changed = record['strategy'] != business
    if changed:
        if business == PAID_PERIOD_MODE and not await _clear_paid_period_markers(session_factory, batch):
            # Часть строк была занята — ворота остаются закрытыми до следующего прохода.
            result['managed_calendars'] = await _managed_pass(session_factory, business, moment, batch, force=True)
            _managed_pending = True
            return result
        previous = record['strategy']
        record['strategy'] = business
        if record.get('panel') != panel:
            record['panel'] = panel
            record['resync_cursor'] = 0
        await _save_record(session_factory, record)
        logger.info('Default traffic reset strategy applied to subscriptions', previous=previous, current=business)
    # Значение могли поменять во время прохода — тогда ворота откроет следующий.
    _settled = _effective()[0] == record['strategy']
    result['settled'] = _settled
    result['managed_calendars'] = await _managed_pass(session_factory, business, moment, batch, force=changed)
    result['resynced'] = await _resync_legacy_panel_strategy(
        session_factory, record, moment, push or push_through_panel_sync, resync_limit
    )
    return result
