"""Обратное направление: что бот забирает из панели в свою подписку.

Раньше это делали шесть независимых мапперов — массовая синхронизация, её
мультитарифная ветка, помощник обновления, кабинетная кнопка, вход по почте и
обработчики вебхуков. Каждый переносил свой набор полей по своим правилам:
``is_trial`` читали двое из шести, лимит устройств — четверо, а «когда доверять
дате панели» у каждого было своё.

Правило одно, решение владельца (2026-09-11): **панель — истина**. Панель сама
считает, когда кончится подписка; бот — касса, он пишет в панель только при
покупке, продлении и явных действиях админа, а синхронизация панель не трогает —
«в бота пишется истина панели».

Что это значит для маппера:

* **Дата окончания, статус, трафик, сквады, лимиты трафика и устройств** берутся
  из панели при любом статусе аккаунта. Дата — при расхождении больше минуты,
  трафик — больше 0.01 ГБ.
* **Статус**: ACTIVE с датой в будущем — живая (триал в боте остаётся триалом,
  панель их не различает), LIMITED, DISABLED и EXPIRED переносятся как есть,
  ACTIVE с прошедшей датой — истекла. Панель не назвала статус — статус не
  трогаем, а по своей дате истечение доводит мониторинг.
* **Сквады** — пустой список игнорируется: он значит «панель ещё не знает», а не
  «отобрать все инбаунды».
* От устаревшего снимка полного прохода защищает его возраст
  (``snapshot_taken_at``): подписку, изменённую в боте после снимка (оплата,
  продление), снимок не трогает — иначе он откатывал бы только что оплаченный
  срок. Расход трафика и ссылки переносятся всё равно.
* Пока открыт грейс-доступ, биллинговое состояние — собственность бота.

Политики ``ROUTINE`` (фоновое чтение), ``BULK_SNAPSHOT`` (полный проход) и
``ADMIN_PULL`` (кнопка «из панели в бота») теперь одно и то же — ``PANEL_TRUTH``;
имена оставлены, чтобы точки вызова говорили, откуда пришли. ``WEBHOOK`` —
событие панели: свежее любого снимка, но подписку, намеренно отключённую в боте
(обнуление админом), не воскрешает, и истёкшей её не делает — это работа
мониторинга с его уведомлениями.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import structlog

from app.database.models import SubscriptionStatus
from app.utils.subscription_utils import coerce_panel_device_limit
from app.utils.timezone import panel_datetime_to_utc


logger = structlog.get_logger(__name__)


#: Меньшую разницу дат считаем дрожанием часов, а не изменением.
_DATE_TOLERANCE_SECONDS = 60
#: Сколько после оплаты панель не может укоротить срок подписки (см. panel_date_behind_paid_renewal).
PAID_DATE_HOLD = timedelta(hours=48)
#: Меньшую разницу трафика не переносим — она набегает на каждом запросе.
_TRAFFIC_TOLERANCE_GB = 0.01
#: Статусы, из которых подписка ещё может уйти в «исчерпана» или «истекла».
_RENEWABLE_STATUSES = (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIAL.value)


@dataclass(frozen=True)
class ProjectionPolicy:
    """Насколько доверять панели. Готовые политики — ниже."""

    name: str
    #: Переносить ли дату окончания вообще.
    takes_date: bool = True
    #: Брать дату только у ACTIVE (у остальных там бывает искусственная дата).
    date_only_from_active: bool = True
    #: Как выводить статус: 'panel_truth' | 'webhook' | 'routine' (только для полей по умолчанию).
    status_mode: str = 'routine'
    #: Брать из панели лимит трафика (обычно его задаёт тариф).
    takes_traffic_limit: bool = False
    #: Брать из панели лимит устройств.
    takes_device_limit: bool = False
    #: Не переносить дату, пока подписка намеренно отключена в боте.
    respects_local_disable: bool = False
    #: Брать из панели сквады.
    takes_squads: bool = True


#: Панель — истина: дата, статус и лимиты при любом статусе аккаунта.
PANEL_TRUTH = ProjectionPolicy(
    'panel_truth',
    date_only_from_active=False,
    status_mode='panel_truth',
    takes_traffic_limit=True,
    takes_device_limit=True,
)
#: Фоновое чтение, полный проход и кнопка «из панели в бота» — одна и та же истина.
ROUTINE = replace(PANEL_TRUTH, name='routine')
BULK_SNAPSHOT = replace(PANEL_TRUTH, name='bulk_snapshot')
ADMIN_PULL = replace(PANEL_TRUTH, name='admin_pull')
#: Событие от панели: свежее любого снимка, но отключённую подписку не воскрешает.
WEBHOOK = ProjectionPolicy(
    'webhook',
    date_only_from_active=False,
    status_mode='webhook',
    takes_traffic_limit=True,
    respects_local_disable=True,
)


@dataclass(frozen=True)
class PanelSnapshot:
    """Что панель говорит про аккаунт, в терминах бота."""

    status: str | None = None
    expire_at: datetime | None = None
    traffic_used_gb: float | None = None
    traffic_limit_gb: int | None = None
    device_limit: int | None = None
    squads: tuple[str, ...] = ()
    short_uuid: str | None = None
    subscription_url: str | None = None
    crypto_link: str | None = None


def _field(panel_user, *names):
    """Достать поле и из словаря панели, и из разобранного объекта."""
    for name in names:
        if isinstance(panel_user, dict):
            if name in panel_user:
                return panel_user[name]
        elif hasattr(panel_user, name):
            return getattr(panel_user, name)
    return None


def _parse_date(value) -> datetime | None:
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return panel_datetime_to_utc(value)
    try:
        text = str(value).strip().replace('Z', '+00:00')
        return panel_datetime_to_utc(datetime.fromisoformat(text))
    except (TypeError, ValueError):
        logger.warning('Панель прислала дату, которую не разобрать', value=value)
        return None


def _squads(value) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        return ()
    uuids = []
    for squad in value:
        if isinstance(squad, dict) and squad.get('uuid'):
            uuids.append(squad['uuid'])
        elif isinstance(squad, str) and squad:
            uuids.append(squad)
    return tuple(uuids)


def read_panel_user(panel_user) -> PanelSnapshot:
    """Разобрать ответ панели — словарь или объект клиента — в снимок."""
    used_bytes = _field(panel_user, 'usedTrafficBytes', 'used_traffic_bytes')
    if used_bytes is None:
        # Расширенная схема панели прячет расход в userTraffic; плоского поля там нет.
        nested = _field(panel_user, 'userTraffic')
        if isinstance(nested, dict):
            used_bytes = nested.get('usedTrafficBytes')
    limit_bytes = _field(panel_user, 'trafficLimitBytes', 'traffic_limit_bytes')
    device_limit = _field(panel_user, 'hwidDeviceLimit', 'hwid_device_limit')
    crypto = _field(panel_user, 'subscriptionCryptoLink', 'happ_crypto_link')
    if crypto is None:
        happ = _field(panel_user, 'happ')
        if isinstance(happ, dict):
            crypto = happ.get('cryptoLink')

    status = _field(panel_user, 'status')
    # Клиент отдаёт статус перечислением, сырой ответ панели — строкой.
    status = getattr(status, 'value', status)
    return PanelSnapshot(
        status=str(status).upper() if status is not None else None,
        expire_at=_parse_date(_field(panel_user, 'expireAt', 'expire_at')),
        traffic_used_gb=(used_bytes / (1024**3)) if isinstance(used_bytes, int | float) else None,
        traffic_limit_gb=int(limit_bytes / (1024**3)) if isinstance(limit_bytes, int | float) else None,
        device_limit=coerce_panel_device_limit(device_limit) if device_limit is not None else None,
        squads=_squads(_field(panel_user, 'activeInternalSquads', 'active_internal_squads')),
        short_uuid=_field(panel_user, 'shortUuid', 'short_uuid') or None,
        subscription_url=_field(panel_user, 'subscriptionUrl', 'subscription_url') or None,
        crypto_link=crypto or None,
    )


#: Панель хранит миллисекунды и округляет; секунды хватает с запасом.
_GRACE_TAIL_TOLERANCE_SECONDS = 2

#: Поля подписки, по которым проекция узнаёт грейс. Подписку, загруженную до снимка
#: панели, перед переносом перечитывают целиком по этому списку: хранилище пишет их
#: до отправки оверлея, и только прочитанные после снимка видят любой грейс, который
#: снимок мог показать (сторож ``test_projection_reads_grace_marker_after_snapshot``).
GRACE_MARKER_FIELDS = ('grace_session_open', 'grace_tail_expire_at', 'grace_overlay_expire_at')


def panel_date_is_grace_tail(subscription, snapshot: PanelSnapshot) -> bool:
    """Совпадает ли дата в панели с той, что грейс-доступ там оставил."""
    tail = getattr(subscription, 'grace_tail_expire_at', None)
    if tail is None or snapshot.expire_at is None:
        return False
    return abs((panel_datetime_to_utc(tail) - snapshot.expire_at).total_seconds()) <= _GRACE_TAIL_TOLERANCE_SECONDS


def panel_date_is_grace_overlay(subscription, snapshot: PanelSnapshot) -> bool:
    """Совпадает ли дата в панели с «концом грейса», который выставил оверлей.

    Такую дату (``сейчас + срок грейса`` до миллисекунд) даёт только грейс: ни
    продление, ни админ её не повторят. Хранилище пишет её на подписку до
    отправки оверлея в панель и при закрытии сессии не стирает.
    """
    marker = getattr(subscription, 'grace_overlay_expire_at', None)
    if marker is None or snapshot.expire_at is None:
        return False
    return abs((panel_datetime_to_utc(marker) - snapshot.expire_at).total_seconds()) <= _GRACE_TAIL_TOLERANCE_SECONDS


def _tail_confirms_own_expiry(
    subscription, snapshot: PanelSnapshot, *, policy: ProjectionPolicy, trust_status: bool, now: datetime
) -> bool:
    """В хвосте грейса панель говорит «истёк», и по своей дате подписка тоже истекла."""
    if not trust_status or policy.status_mode == 'webhook' or snapshot.status != 'EXPIRED':
        return False
    if subscription.status not in _RENEWABLE_STATUSES or subscription.end_date is None:
        return False
    return panel_datetime_to_utc(subscription.end_date) <= now


def _next_status_from_webhook(subscription, snapshot: PanelSnapshot, *, now: datetime) -> str:
    """Статус по событию панели.

    Вебхук умеет включить подписку (панель сказала ACTIVE, срок ещё не вышел) и
    отключить (панель сказала DISABLED). Истечение он не объявляет: это делает
    мониторинг, у которого есть буфер и уведомления.
    """
    if snapshot.status == 'ACTIVE':
        end_date = panel_datetime_to_utc(subscription.end_date) if subscription.end_date else None
        if end_date is not None and end_date > now:
            return SubscriptionStatus.ACTIVE.value
    elif snapshot.status == 'DISABLED':
        return SubscriptionStatus.DISABLED.value
    return subscription.status


def _next_status_panel_truth(subscription, snapshot: PanelSnapshot, *, now: datetime) -> str:
    """Статус, как его видит панель — она истина.

    ACTIVE с датой в будущем — живая; триал в боте остаётся триалом, панель их не
    различает. ACTIVE с прошедшей датой — истекла: панель погасит аккаунт сама
    через минуту, бот не ждёт. LIMITED, DISABLED, EXPIRED — как есть. Панель не
    назвала статус (или дату не разобрать у ACTIVE) — не гадаем: по своей дате
    истечение доводит мониторинг, сверившись с панелью.
    """
    if snapshot.status == 'ACTIVE':
        if snapshot.expire_at is None:
            return subscription.status
        if snapshot.expire_at <= now:
            return SubscriptionStatus.EXPIRED.value
        if subscription.status == SubscriptionStatus.TRIAL.value:
            return subscription.status
        return SubscriptionStatus.ACTIVE.value
    if snapshot.status == 'LIMITED':
        return SubscriptionStatus.LIMITED.value
    if snapshot.status == 'DISABLED':
        return SubscriptionStatus.DISABLED.value
    if snapshot.status == 'EXPIRED':
        return SubscriptionStatus.EXPIRED.value
    return _next_status(subscription, snapshot, now=now)


def _next_status(subscription, snapshot: PanelSnapshot, *, now: datetime) -> str:
    end_date = panel_datetime_to_utc(subscription.end_date) if subscription.end_date else None

    if snapshot.status == 'ACTIVE' and end_date is not None and end_date > now:
        return SubscriptionStatus.ACTIVE.value
    if snapshot.status == 'LIMITED':
        return SubscriptionStatus.LIMITED.value
    if snapshot.status == 'DISABLED':
        return SubscriptionStatus.DISABLED.value
    if end_date is not None and end_date <= now:
        # Живую подписку синхронизация не гасит: продление могло случиться между
        # чтением панели и записью, и мы бы отобрали только что оплаченный срок.
        # Истечение доводит мидлвара, у неё для этого есть буфер.
        if subscription.status == SubscriptionStatus.ACTIVE.value:
            return subscription.status
        return SubscriptionStatus.EXPIRED.value
    return subscription.status


def panel_date_behind_paid_renewal(
    subscription,
    snapshot: PanelSnapshot,
    *,
    paid_at: datetime | None,
    now: datetime | None = None,
) -> bool:
    """Не принимать более короткий срок, пока локальное продление не подтверждено.

    Намерение хранится с end_date в БД и переживает рестарт/исчерпание повторов.
    Более позднее локальное изменение даты заменяет прежнее намерение.
    Без действующего намерения сохраняется прежняя защита PAID_DATE_HOLD
    после оплаты, в том числе после подтверждения. За пределами этого окна
    ручные изменения панели принимаются как раньше.
    """
    if snapshot.expire_at is None or getattr(subscription, 'end_date', None) is None:
        return False
    end_date = panel_datetime_to_utc(subscription.end_date)
    pending = getattr(subscription, 'pending_panel_expire_at', None)
    # A committed local renewal is not a time-limited guess. Keep its expiry
    # until the writer confirms it. A later local date change supersedes it.
    if isinstance(pending, datetime) and panel_datetime_to_utc(pending) == end_date:
        return (end_date - snapshot.expire_at).total_seconds() > _DATE_TOLERANCE_SECONDS
    if paid_at is None:
        return False
    moment = now or datetime.now(UTC)
    if moment - panel_datetime_to_utc(paid_at) > PAID_DATE_HOLD:
        return False
    return (end_date - snapshot.expire_at).total_seconds() > _DATE_TOLERANCE_SECONDS


def project_onto_subscription(
    subscription,
    snapshot: PanelSnapshot,
    *,
    now: datetime | None = None,
    policy: ProjectionPolicy = ROUTINE,
    grace_open: bool = False,
    trust_status: bool = True,
    snapshot_taken_at: datetime | None = None,
    paid_at: datetime | None = None,
) -> set[str]:
    """Перенести состояние панели в подписку. Возвращает имена изменённых полей.

    Неподтверждённое локальное продление удерживает свой срок без таймера.
    ``paid_at`` сохраняет прежний ``PAID_DATE_HOLD`` для записей без намерения: ранняя дата не переносится
    (см. ``panel_date_behind_paid_renewal``).

    ``policy`` — насколько доверять панели (см. ROUTINE / BULK_SNAPSHOT /
    ADMIN_PULL в начале модуля).

    ``trust_status=False`` — статус не трогать вовсе. Так помечают подписку,
    только что обновлённую вебхуком: свежая оплата важнее любого снимка.

    ``snapshot_taken_at`` — когда снимок был снят. Полный проход выгружает весь
    список панели и применяет его минутами позже; если подписку за это время
    изменили (оплатили, продлили, обнулили), снимок про неё уже врёт — тогда
    биллинговые поля не трогаем вовсе, а расход и ссылки переносим.

    Ссылки на подписку (``shortUuid``, url, крипто-ссылка) переносятся всегда:
    они описывают аккаунт панели, а не биллинговое состояние, и грейсу не мешают.
    """
    moment = now or datetime.now(UTC)
    changed: set[str] = set()
    managed = getattr(subscription, 'traffic_accounting_mode', 'legacy') in {'managed', 'migrating'}
    if managed:
        # Only a fresh snapshot under the accounting lease may reconcile quota
        # and quota-owned DISABLED. Bulk/event snapshots cannot carry that proof.
        policy = replace(policy, takes_traffic_limit=False)
        trust_status = False

    if snapshot_taken_at is not None:
        touched_at = max(
            (
                panel_datetime_to_utc(value)
                for value in (
                    getattr(subscription, 'updated_at', None),
                    getattr(subscription, 'last_webhook_update_at', None),
                )
                if value is not None
            ),
            default=None,
        )
        if touched_at is not None and touched_at > snapshot_taken_at:
            # Подписку изменили уже после того, как снимок был снят: применять
            # его поверх свежей правки — значит откатывать оплату.
            trust_status = False
            # Сквады — тоже: снимок со старыми сквадами откатывал бы сквады покупки
            # (или приносил сквад грейса, если снимок сняли во время грейса).
            policy = replace(
                policy, takes_date=False, takes_traffic_limit=False, takes_device_limit=False, takes_squads=False
            )

    if snapshot.short_uuid and subscription.remnawave_short_uuid != snapshot.short_uuid:
        subscription.remnawave_short_uuid = snapshot.short_uuid
        changed.add('remnawave_short_uuid')
    if snapshot.subscription_url and subscription.subscription_url != snapshot.subscription_url:
        subscription.subscription_url = snapshot.subscription_url
        changed.add('subscription_url')
        # A cached encrypted link encodes the previous URL. Leave it missing so
        # connection consumers can generate one for the new URL.
        if not snapshot.crypto_link and subscription.subscription_crypto_link:
            subscription.subscription_crypto_link = None
            changed.add('subscription_crypto_link')
    if snapshot.crypto_link and subscription.subscription_crypto_link != snapshot.crypto_link:
        subscription.subscription_crypto_link = snapshot.crypto_link
        changed.add('subscription_crypto_link')

    if snapshot.traffic_used_gb is not None and not managed:
        current = subscription.traffic_used_gb or 0.0
        if abs(current - snapshot.traffic_used_gb) > _TRAFFIC_TOLERANCE_GB:
            subscription.traffic_used_gb = snapshot.traffic_used_gb
            changed.add('traffic_used_gb')

    if grace_open or getattr(subscription, 'grace_session_open', False):
        # Грейс — временное состояние, которое бот держит сам: дату, статус,
        # лимит и сквады панель в это время не переписывает. Признак лежит на
        # самой подписке (его ведёт хранилище грейс-сессий в той же транзакции),
        # поэтому защищён любой вызывающий, даже забывший передать ``grace_open``:
        # 2026-09-15 мониторинг так перенёс в бота дату и сквад грейса, и воркер
        # принял это за продление.
        return changed

    if panel_date_is_grace_tail(subscription, snapshot):
        # Хвост грейса: в панели стоит дата, которую оставил сам грейс-доступ
        # (прошедшую дату PATCH не принимает, настоящую не вернуть). Это не
        # правка в панели и не продление — дату подписки не трогаем, иначе
        # истёкшая подписка «истекала» бы заново в конец грейса, а воркер
        # выдавал грейс снова. Настоящее продление в панели даёт другую дату
        # и импортируется как обычно.
        if _tail_confirms_own_expiry(subscription, snapshot, policy=policy, trust_status=trust_status, now=moment):
            # Панель погасила аккаунт, и собственный срок подписки вышел — «истекла»
            # правда. Платные гасит мониторинг по своей дате, а триал и суточную —
            # только этот импорт: без него они навсегда оставались «trial»/«active»
            # (стенд, 2026-09-15). В кандидаты грейса не метим — инцидент его уже получил.
            subscription.status = SubscriptionStatus.EXPIRED.value
            changed.add('status')
        return changed

    if panel_date_is_grace_overlay(subscription, snapshot):
        # Снимок оверлея, обработанный уже после закрытия грейса (досрочный откат,
        # конфликт, слив; снимок полного прохода, снятый раньше), — не продление:
        # признак открытой сессии уже снят, хвост — другая дата, а дата, сквад и
        # лимит в снимке — грейса.
        return changed

    # Срок в панели отстаёт от недавно оплаченного: запись нового срока в панель
    # не прошла. Устаревшую дату не берём — и статус, выведенный из неё, тоже.
    paid_date_held = panel_date_behind_paid_renewal(subscription, snapshot, paid_at=paid_at, now=moment)

    locally_disabled = subscription.status == SubscriptionStatus.DISABLED.value
    if (
        policy.takes_date
        and snapshot.expire_at is not None
        and (snapshot.status == 'ACTIVE' or not policy.date_only_from_active)
        and subscription.end_date is not None
        # Подписку обнулили в боте намеренно: старая дата из панели вернула бы
        # списанные дни.
        and not (policy.respects_local_disable and locally_disabled)
    ):
        end_date = panel_datetime_to_utc(subscription.end_date)
        if abs((end_date - snapshot.expire_at).total_seconds()) > _DATE_TOLERANCE_SECONDS and not paid_date_held:
            subscription.end_date = snapshot.expire_at
            changed.add('end_date')

    status_rules = {
        'panel_truth': _next_status_panel_truth,
        'webhook': _next_status_from_webhook,
        'routine': _next_status,
    }
    if not trust_status:
        new_status = subscription.status
    else:
        new_status = status_rules[policy.status_mode](subscription, snapshot, now=moment)
    if (
        paid_date_held
        and panel_datetime_to_utc(subscription.end_date) > moment
        and new_status == SubscriptionStatus.EXPIRED.value
        and snapshot.status in ('ACTIVE', 'EXPIRED')
    ):
        # «Истекла» здесь выведено из той же старой даты, которую мы только что
        # не приняли: ACTIVE с прошедшим сроком или EXPIRED, выставленный панелью
        # по нему. Иначе оплаченная подписка на всё окно удержания показывалась
        # истёкшей и попадала в кандидаты грейса. DISABLED и LIMITED — настоящие
        # действия (админ, трафик) и по-прежнему принимаются.
        new_status = subscription.status
    if (
        getattr(subscription, 'panel_disabled_at', None) is not None
        and trust_status
        and policy.status_mode != 'webhook'
        and snapshot.status in ('ACTIVE', 'LIMITED')
    ):
        # Отключение из панели держится, пока панель его держит: свежий снимок
        # показывает аккаунт включённым (включили, а событие потерялось).
        # Событию вебхука здесь не верим — оно бывает старше отключения;
        # включение по событию решает обработчик user.enabled.
        subscription.panel_disabled_at = None
        changed.add('panel_disabled_at')
    if new_status != subscription.status:
        subscription.status = new_status
        # Отключённую из панели подписку модель держит в DISABLED — тогда статус не изменился.
        if subscription.status == new_status:
            if new_status in (SubscriptionStatus.EXPIRED.value, SubscriptionStatus.LIMITED.value):
                subscription.grace_candidate_reason = new_status
                subscription.grace_candidate_at = moment
            changed.add('status')

    # Лимиты — тоже истина панели (правка там приезжает в бота); вебхук берёт
    # только лимит трафика, как и раньше.
    if (
        policy.takes_traffic_limit
        and snapshot.traffic_limit_gb is not None
        and subscription.traffic_limit_gb != snapshot.traffic_limit_gb
    ):
        subscription.traffic_limit_gb = snapshot.traffic_limit_gb
        changed.add('traffic_limit_gb')
    if (
        policy.takes_device_limit
        and snapshot.device_limit is not None
        and subscription.device_limit != snapshot.device_limit
    ):
        subscription.device_limit = snapshot.device_limit
        changed.add('device_limit')

    # Пустой список сквадов значит «панель ещё не знает», а не «отобрать все».
    if policy.takes_squads and snapshot.squads and set(snapshot.squads) != set(subscription.connected_squads or []):
        subscription.connected_squads = list(snapshot.squads)
        changed.add('connected_squads')

    return changed


def panel_status_for_new_subscription(snapshot: PanelSnapshot, *, now: datetime | None = None) -> str:
    """Статус подписки, которую бот заводит по уже существующему аккаунту панели.

    Отдельная функция, потому что подписки ещё нет — сравнивать не с чем, и всё
    решает панель: живая с будущей датой активна, с прошедшей истекла, остальное
    отключено.
    """
    moment = now or datetime.now(UTC)
    if snapshot.status == 'ACTIVE' and snapshot.expire_at is not None and snapshot.expire_at > moment:
        return SubscriptionStatus.ACTIVE.value
    if snapshot.expire_at is not None and snapshot.expire_at <= moment:
        return SubscriptionStatus.EXPIRED.value
    return SubscriptionStatus.DISABLED.value
