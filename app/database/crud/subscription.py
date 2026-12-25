import contextlib
import math
import secrets
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import and_, case, delete, false, func, inspect as sa_inspect, not_, select, update
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.exc import StaleDataError

from app.config import settings
from app.database.constants import ALIVE_SUBSCRIPTION_STATUSES as _ALIVE_SUBSCRIPTION_STATUSES
from app.database.crud.notification import clear_notifications
from app.database.models import (
    RequiredChannel,
    Subscription,
    SubscriptionServer,
    SubscriptionStatus,
    Tariff,
    Transaction,
    TransactionType,
    User,
    UserChannelSubscription,
    UserStatus,
)
from app.utils.subscription_time import ends_within_days
from app.utils.timezone import format_local_datetime, local_day_start


logger = structlog.get_logger(__name__)

# Статусы «живой» подписки — в app.database.constants; имя здесь оставлено для
# существующих импортов.
ALIVE_SUBSCRIPTION_STATUSES = _ALIVE_SUBSCRIPTION_STATUSES

# Кортеж для SQLAlchemy .in_() — вычисляется один раз, не аллоцируется при каждом вызове.
_ALIVE_SUBSCRIPTION_STATUSES_TUPLE: tuple[str, ...] = tuple(ALIVE_SUBSCRIPTION_STATUSES)

# Имя частичного уникального индекса, конфликт по которому мы ожидаем
# при гонке создания триальной подписки.
UQ_TRIAL_CONSTRAINT = 'uq_subscriptions_user_tariff_active'


def _is_trial_unique_violation(exc: IntegrityError) -> bool:
    """Проверяет, вызвана ли IntegrityError конфликтом по нашему constraint.

    Использует структурированное поле asyncpg (``exc.orig.constraint_name``),
    со строковым fallback на случай обёрток или будущей смены драйвера.
    """
    orig = exc.orig
    if orig is None:
        return False
    # asyncpg: UniqueViolationError.constraint_name
    name = getattr(orig, 'constraint_name', None)
    if name is not None:
        return name == UQ_TRIAL_CONSTRAINT
    # Строковый fallback — менее надёжен, но лучше чем ничего
    return UQ_TRIAL_CONSTRAINT.lower() in str(orig).lower()


def new_tariff_copy_key() -> str:
    """Ключ покупки копии тарифа — свой у каждой явной покупки копии.

    Создаётся, когда человек выбирает «купить ещё одну», и едет с покупкой до
    создания подписки. Повторная обработка той же покупки (двойной клик, повтор
    вебхука) упирается в уникальность ``copy_key`` — так же, как обычная покупка
    упирается в ``uq_subscriptions_user_tariff_active``.
    """
    return secrets.token_hex(16)


class TariffAlreadyActiveError(IntegrityError):
    """Живая подписка этого тарифа уже есть, а копию никто не просил.

    До копий этот случай ловил частичный уникальный индекс, и вызывающие
    обрабатывают его как ``IntegrityError`` (возврат денег, 409, «тариф уже
    активен»). Копия индексом не держится, поэтому рядом с живой копией обычная
    вставка индекс не заденет — проверка повторяет его в коде и падает тем же
    классом исключения.
    """

    def __init__(self, user_id: int, tariff_id: int):
        self.user_id = user_id
        self.tariff_id = tariff_id
        super().__init__(
            f'user {user_id} already has a live subscription of tariff {tariff_id}',
            None,
            Exception(UQ_TRIAL_CONSTRAINT),
        )


class TariffCopyLimitError(ValueError):
    """Ещё одна копия тарифа превысила бы ``MAX_ACTIVE_SUBSCRIPTIONS``.

    До копий число живых подписок в мультитарифе ограничивалось числом тарифов;
    копии это ограничение снимают, поэтому каждая новая копия сверяется с
    лимитом. ``ValueError`` — пути автопродления уже отдают такие ошибки
    клиенту как 400 с кодом в ``detail``.
    """

    code = 'max_subscriptions_reached'
    message = 'Maximum number of subscriptions reached'

    def __init__(self, user_id: int, max_subscriptions: int):
        self.user_id = user_id
        self.max_subscriptions = max_subscriptions
        super().__init__(self.code)

    def as_detail(self) -> dict:
        return {'code': self.code, 'message': self.message, 'max': self.max_subscriptions}


async def count_paid_live_subscriptions(db: AsyncSession, user_id: int) -> int:
    """Живые платные (не триальные) подписки человека — то, что держит лимит."""
    result = await db.execute(
        select(func.count(Subscription.id)).where(
            Subscription.user_id == user_id,
            Subscription.status.in_(_ALIVE_SUBSCRIPTION_STATUSES_TUPLE),
            Subscription.is_trial.is_(False),
        )
    )
    return int(result.scalar_one() or 0)


async def ensure_tariff_copy_allowed(db: AsyncSession, user_id: int) -> None:
    """Отказ ``TariffCopyLimitError``, если новая копия тарифа превысит лимит подписок.

    Вызывать до списания на каждом пути покупки копии; ``create_paid_subscription``
    и ``create_sbp_pending_subscription`` повторяют проверку как страховку.
    """
    limit = settings.get_max_active_subscriptions()
    if await count_paid_live_subscriptions(db, user_id) >= limit:
        raise TariffCopyLimitError(user_id, limit)


async def _copy_key_taken(db: AsyncSession, copy_key: str) -> bool:
    result = await db.execute(select(Subscription.id).where(Subscription.copy_key == copy_key).limit(1))
    return result.scalar_one_or_none() is not None


async def ensure_new_tariff_copy_allowed(db: AsyncSession, user_id: int, copy_key: str | None) -> None:
    """Страховка лимита для строки, которая станет новой копией.

    Повтор той же покупки (ключ уже стоит на строке) не проверяется: он упрётся
    в уникальность ``copy_key``, как и раньше.
    """
    if copy_key is None or await _copy_key_taken(db, copy_key):
        return
    await ensure_tariff_copy_allowed(db, user_id)


async def _has_live_subscription_of_tariff(
    db: AsyncSession,
    user_id: int,
    tariff_id: int,
    *,
    exclude_subscription_id: int | None = None,
    ordinary_only: bool = False,
) -> bool:
    """Есть ли у человека живая подписка тарифа (``ordinary_only`` — без ключа копии)."""
    conditions = [
        Subscription.user_id == user_id,
        Subscription.tariff_id == tariff_id,
        Subscription.status.in_(_ALIVE_SUBSCRIPTION_STATUSES_TUPLE),
    ]
    if exclude_subscription_id is not None:
        conditions.append(Subscription.id != exclude_subscription_id)
    if ordinary_only:
        conditions.append(Subscription.copy_key.is_(None))
    result = await db.execute(select(Subscription.id).where(*conditions).limit(1))
    return result.scalar_one_or_none() is not None


async def find_tariff_purchase_conflict(
    db: AsyncSession,
    user_id: int,
    tariff_id: int,
    target: Subscription | None,
    *,
    as_copy: bool = False,
) -> Subscription | None:
    """Живая подписка тарифа, в которую покупка упрётся по ``uq_subscriptions_user_tariff_active``.

    ``target`` — подписка, которую покупка продлит или оживит (``None`` — новая
    вставка). Копия и живая строка этого тарифа ни с чем не столкнутся: копию
    индекс не держит, а живая обычная строка тарифа у человека одна. Строка
    без тарифа или неживая обычная строка тарифа оживёт обычной и упрётся в
    живую обычную рядом. Новая обычная вставка, как и раньше, отказывает рядом
    с любой живой строкой тарифа (``create_paid_subscription`` проверит то же).
    """
    if as_copy:
        return None
    if target is not None and (
        getattr(target, 'copy_key', None) is not None
        or (target.tariff_id == tariff_id and target.status in ALIVE_SUBSCRIPTION_STATUSES)
    ):
        return None
    latest = await get_subscription_by_user_and_tariff(db, user_id, tariff_id)
    if latest is None or target is None:
        return latest
    if latest.copy_key is None:
        return latest if latest.id != target.id else None
    # Позже всех кончается копия — ищем живую обычную строку тарифа отдельно.
    result = await db.execute(
        select(Subscription)
        .where(
            Subscription.user_id == user_id,
            Subscription.tariff_id == tariff_id,
            Subscription.status.in_(_ALIVE_SUBSCRIPTION_STATUSES_TUPLE),
            Subscription.copy_key.is_(None),
            Subscription.id != target.id,
        )
        .order_by(Subscription.end_date.desc(), Subscription.id.desc())
        .limit(1)
    )
    return result.scalars().first()


async def ensure_tariff_copy_key(
    db: AsyncSession,
    subscription: Subscription,
    tariff_id: int | None,
    *,
    user_id: int | None = None,
) -> bool:
    """Пометить подписку копией, если она переходит на тариф, который уже живёт рядом.

    Для явных переводов конкретной подписки на тариф — смена тарифа, назначение
    админом, перенос при объединении аккаунтов: человек сам выбрал подписку, и
    если такой тариф у него уже есть, она становится ещё одной копией.

    Вызывать ДО записи нового ``tariff_id`` или ``user_id``: запрос здесь может
    вызвать автосброс сессии, и строка с уже записанным тарифом упрётся в
    ``uq_subscriptions_user_tariff_active`` раньше, чем получит ключ. При переносе
    на другой аккаунт его id передаётся в ``user_id``.
    """
    if tariff_id is None or getattr(subscription, 'copy_key', None) or not settings.is_multi_tariff_enabled():
        # Копии — часть мультитарифа; в одиночном режиме прежний отказ индекса.
        return False
    owner_id = user_id if user_id is not None else subscription.user_id
    if not await _has_live_subscription_of_tariff(
        db,
        owner_id,
        tariff_id,
        exclude_subscription_id=getattr(subscription, 'id', None),
        ordinary_only=True,
    ):
        return False
    subscription.copy_key = new_tariff_copy_key()
    logger.info(
        'Подписка переходит на уже имеющийся тариф — становится копией',
        subscription_id=getattr(subscription, 'id', None),
        user_id=owner_id,
        tariff_id=tariff_id,
    )
    return True


async def _latest_expired_subscription_of_tariff(db: AsyncSession, user_id: int, tariff_id: int) -> Subscription | None:
    """Последняя истёкшая подписка тарифа — её покупка копии реанимирует вместо вставки."""
    result = await db.execute(
        select(Subscription)
        .where(
            Subscription.user_id == user_id,
            Subscription.tariff_id == tariff_id,
            Subscription.status == SubscriptionStatus.EXPIRED.value,
        )
        .order_by(Subscription.end_date.desc(), Subscription.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def generate_unique_short_id(db: AsyncSession, max_attempts: int = 10) -> str:
    """Generate a unique remnawave_short_id (6 hex chars) with collision check."""
    for _ in range(max_attempts):
        short_id = secrets.token_hex(3)
        existing = await db.execute(select(Subscription.id).where(Subscription.remnawave_short_id == short_id).limit(1))
        if existing.scalar_one_or_none() is None:
            return short_id
    # Fallback: 8 chars for extra entropy
    return secrets.token_hex(4)


_WEBHOOK_GUARD_SECONDS = 60


def is_recently_updated_by_webhook(subscription: Subscription) -> bool:
    """Return True if subscription was updated by webhook within guard window."""
    if not subscription.last_webhook_update_at:
        return False
    elapsed = (datetime.now(UTC) - subscription.last_webhook_update_at).total_seconds()
    return elapsed < _WEBHOOK_GUARD_SECONDS


def calc_device_limit_on_tariff_switch(
    current_device_limit: int | None,
    purchased_devices: int,
    new_tariff_device_limit: int | None,
    max_device_limit: int | None = None,
) -> int:
    """Лимит устройств после смены тарифа пользователем.

    Переходят только докупленные устройства: включённые в прежний тариф на новом не
    становятся платными. Докупленные занимают место в большем тарифе, а не добавляются
    к нему (2 + 1 докупленное → тариф на 4: останется 4). Поэтому сверх нового тарифа
    никогда не окажется больше устройств, чем человек докупил.

    ``purchased_devices`` считает ``PricingEngine.extra_devices`` — то же число, за
    которое платит продление прежнего тарифа. Ноль у нового тарифа — без ограничения.
    """
    new_base = new_tariff_device_limit if new_tariff_device_limit is not None else 1
    if new_base == 0:
        return 0
    limit = max(new_base, min(current_device_limit or 0, new_base + purchased_devices))

    effective_max = max_device_limit or (settings.MAX_DEVICES_LIMIT if settings.MAX_DEVICES_LIMIT > 0 else None)
    return min(limit, effective_max) if effective_max else limit


def calc_device_limit_on_admin_tariff_change(
    current_device_limit: int | None,
    old_tariff_device_limit: int | None,
    new_tariff_device_limit: int | None,
    max_device_limit: int | None = None,
) -> int:
    """Calculate device_limit when an admin changes the tariff (one user or bulk action).

    An admin change is a relabel, not a purchase: nothing is charged and the
    extra devices are already paid until the end date. So the extra devices
    (limit above the old tariff's base) are carried over onto the new base,
    capped at max_device_limit. Without a known old base nothing is carried.
    A new tariff with a zero base is unlimited and stays unlimited (0).

    A switch made by the user follows another rule
    (calc_device_limit_on_tariff_switch): purchased devices fill the new base first.
    """
    extra_devices = 0
    if old_tariff_device_limit:
        current = current_device_limit or old_tariff_device_limit
        extra_devices = max(0, current - old_tariff_device_limit)

    new_base = new_tariff_device_limit if new_tariff_device_limit is not None else 1
    if new_base == 0:
        return 0
    total = new_base + extra_devices

    effective_max = max_device_limit or (settings.MAX_DEVICES_LIMIT if settings.MAX_DEVICES_LIMIT > 0 else None)
    if effective_max and total > effective_max:
        total = effective_max

    return total


def is_active_paid_subscription(subscription: Subscription | None) -> bool:
    """Return True if subscription is active, paid (non-trial), and not expired."""
    if not subscription:
        return False
    return (
        not subscription.is_trial
        and subscription.status == SubscriptionStatus.ACTIVE.value
        and subscription.end_date is not None
        and subscription.end_date > datetime.now(UTC)
    )


async def get_subscription_by_user_id(db: AsyncSession, user_id: int) -> Subscription | None:
    """Get primary subscription for user.

    Returns the first active/trial subscription, or the most recently created one.
    Multi-tariff compatible: prioritizes active subscriptions.
    For multi-tariff operations on a specific subscription, use get_subscription_by_id_for_user().
    """
    from app.database.models import SubscriptionStatus

    result = await db.execute(
        select(Subscription)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(Subscription.user_id == user_id)
        .order_by(
            # Active/trial subscriptions first, then by end_date (most remaining time)
            case(
                (Subscription.status == SubscriptionStatus.ACTIVE.value, 0),
                (Subscription.status == SubscriptionStatus.TRIAL.value, 1),
                else_=2,
            ),
            Subscription.end_date.desc().nulls_last(),
            Subscription.created_at.desc(),
        )
        .limit(1)
    )
    subscription = result.scalar_one_or_none()

    if subscription:
        logger.info(
            '🔍 Загружена подписка для пользователя статус',
            subscription_id=subscription.id,
            user_id=user_id,
            status=subscription.status,
        )
        subscription = await check_and_update_subscription_status(db, subscription)

    return subscription


def apply_trial_conversion_defaults(subscription: Subscription) -> None:
    """Настройки, которые подписка получает, перестав быть триалом.

    У триала ``autopay_enabled`` всегда False: автоплатёж для пробника запрещён —
    включение отклоняют и бот, и кабинет, а выборка автоплатежей фильтрует
    ``is_trial``. Значит, на триальной строке пользователь этот флаг выставить не
    мог, и затирать тут нечего: реальное значение по ``DEFAULT_AUTOPAY_ENABLED``
    подписка должна получать ровно в момент, когда становится платной.

    Вызывать ТОЛЬКО там, где строка действительно БЫЛА триалом. На продлении уже
    платной подписки это затрёт осознанный выбор пользователя — поэтому
    ``_revive_paid_subscription`` и админское продление, где ``is_trial = False``
    ставится и для не-триалов, сюда не заходят.
    """
    subscription.autopay_enabled = settings.is_autopay_enabled_by_default()


async def _mark_trial_used(db: AsyncSession, user_id: int) -> None:
    """Записывает человеку факт получения триала — в том же коммите, что и подписку.

    Отметка живёт отдельно от строк подписок: удаление подписки право на
    триал не возвращает (см. User.is_trial_already_used).
    """
    user = await db.get(User, user_id)
    if user is not None:
        user.trial_used_at = datetime.now(UTC)


async def _lock_and_mark_paid_trial(db: AsyncSession, user_id: int, subscription_id: int) -> None:
    """Отмечает триал, оплаченный внешним платежом, под блокировкой пользователя.

    Порядок блокировок User → Subscription: строка пользователя берётся до
    смены статуса подписки, так что параллельная активация триала (бот, кабинет,
    Mini App, второй платёж) видит эту отметку после коммита. Деньги к этому
    моменту уже получены провайдером, поэтому повторный триал не отклоняется, а
    только пишется в лог: отказ оставил бы оплату без подписки.
    """
    from app.database.crud.user import lock_user_for_pricing

    # populate_existing внутри блокировки перезаписал бы несохранённые правки.
    await db.flush()
    user = await lock_user_for_pricing(db, user_id)
    if user.is_trial_already_used():
        logger.warning(
            'Оплаченный триал активируется повторно: триал уже был получен',
            user_id=user_id,
            subscription_id=subscription_id,
        )
    user.trial_used_at = datetime.now(UTC)


async def create_trial_subscription(
    db: AsyncSession,
    user_id: int,
    duration_days: int = None,
    traffic_limit_gb: int = None,
    device_limit: int | None = None,
    squad_uuid: str = None,
    connected_squads: list[str] = None,
    tariff_id: int | None = None,
) -> Subscription:
    """Создает триальную подписку.

    Args:
        connected_squads: Список UUID сквадов (если указан, squad_uuid игнорируется)
        tariff_id: ID тарифа (для режима тарифов)
    """
    duration_days = duration_days or settings.TRIAL_DURATION_DAYS
    # 0 ГБ — это осознанный БЕЗЛИМИТ (валидное значение), поэтому отличаем
    # «не передано» (None → берём конфиг) от «0» (оставляем безлимит). `or` тут
    # затирал бы намеренный безлимит триал-тарифа значением TRIAL_TRAFFIC_LIMIT_GB.
    if traffic_limit_gb is None:
        traffic_limit_gb = settings.TRIAL_TRAFFIC_LIMIT_GB
    if device_limit is None:
        device_limit = settings.TRIAL_DEVICE_LIMIT

    # Если переданы connected_squads, используем их.
    # Иначе используем squad_uuid или все доступные сквады по умолчанию.
    final_squads = []
    if connected_squads:
        final_squads = connected_squads
    elif squad_uuid:
        final_squads = [squad_uuid]
    else:
        try:
            from app.database.crud.server_squad import get_effective_tariff_squad_uuids

            final_squads = await get_effective_tariff_squad_uuids(db, None)
            if final_squads:
                logger.debug(
                    'Выбраны дефолтные сквады для триальной подписки пользователя',
                    final_squads=final_squads,
                    user_id=user_id,
                )
        except Exception as error:
            logger.error('Не удалось получить сквад для триальной подписки пользователя', user_id=user_id, error=error)

    # Начало и конец — от одного момента: запросы ниже не должны укорачивать триал.
    start_date = datetime.now(UTC)
    end_date = start_date + timedelta(days=duration_days)

    # Check for existing PENDING trial subscription (retry after failed payment)
    # In multi-tariff mode, only reuse a subscription for the SAME tariff to avoid
    # overwriting a paid subscription for a different tariff.
    existing = None
    if settings.is_multi_tariff_enabled() and tariff_id is not None:
        for sub in await get_active_subscriptions_by_user_id(db, user_id):
            if sub.tariff_id == tariff_id:
                existing = sub
                break
    else:
        existing = await get_subscription_by_user_id(db, user_id)

    if existing and existing.is_trial and existing.status == SubscriptionStatus.PENDING.value:
        await _mark_trial_used(db, user_id)
        existing.status = SubscriptionStatus.ACTIVE.value
        existing.start_date = start_date
        existing.end_date = end_date
        existing.traffic_limit_gb = traffic_limit_gb
        existing.device_limit = device_limit
        existing.connected_squads = final_squads
        if existing.tariff_id != tariff_id:
            existing.daily_devices_billing_version = 0
        existing.tariff_id = tariff_id
        if not existing.remnawave_short_id:
            existing.remnawave_short_id = await generate_unique_short_id(db)
        await db.commit()
        await db.refresh(existing)
        logger.info(
            '🎁 Обновлена PENDING триальная подписка для пользователя', existing_id=existing.id, user_id=user_id
        )
        return existing

    # Идемпотентность: если живая (active/trial/limited) подписка на этот тариф уже
    # существует (например, из-за двойного клика / гонки запросов), не пытаемся
    # вставить дубликат — иначе сработает частичный UNIQUE
    # ``uq_subscriptions_user_tariff_active`` и упадём с IntegrityError. Возвращаем
    # существующую подписку как результат активации.
    # Проверяем явно только «живые» статусы: в single-tariff ветке existing приходит
    # из get_subscription_by_user_id(), который может вернуть EXPIRED/DISABLED —
    # в этом случае нужно создать новый триал, а не вернуть устаревшую запись.
    # PENDING уже обработан блоком выше и сюда не доходит.
    if existing and existing.status in ALIVE_SUBSCRIPTION_STATUSES:
        logger.info(
            '🎁 Живая подписка для пользователя уже существует — возвращаем её без INSERT',
            existing_id=existing.id,
            existing_status=existing.status,
            existing_is_trial=existing.is_trial,
            user_id=user_id,
        )
        return existing

    short_id = await generate_unique_short_id(db)

    subscription = Subscription(
        user_id=user_id,
        status=SubscriptionStatus.ACTIVE.value,
        is_trial=True,
        start_date=start_date,
        end_date=end_date,
        traffic_limit_gb=traffic_limit_gb,
        device_limit=device_limit,
        connected_squads=final_squads,
        autopay_enabled=False,
        autopay_days_before=settings.DEFAULT_AUTOPAY_DAYS_BEFORE,
        tariff_id=tariff_id,
        remnawave_short_id=short_id,
    )

    await _mark_trial_used(db, user_id)
    db.add(subscription)
    try:
        await db.commit()
    except IntegrityError as exc:
        # Всегда откатываем транзакцию и убираем объект из сессии — независимо от
        # причины ошибки, сессию нельзя оставлять в broken-состоянии.
        await db.rollback()
        with contextlib.suppress(InvalidRequestError):
            db.expunge(subscription)

        # Пробрасываем ошибки, не связанные с конфликтом по нашему уникальному индексу,
        # чтобы не маскировать неожиданные IntegrityError из других constraint'ов.
        if not _is_trial_unique_violation(exc):
            raise

        logger.warning(
            '⚠️ Гонка при создании триальной подписки — подписка уже создана параллельно',
            user_id=user_id,
            tariff_id=tariff_id,
        )
        if settings.is_multi_tariff_enabled() and tariff_id is not None:
            concurrent = await get_subscription_by_user_and_tariff(db, user_id, tariff_id)
        else:
            concurrent = await get_subscription_by_user_id(db, user_id)
        if concurrent:
            return concurrent
        raise
    await db.refresh(subscription)

    logger.info(
        f'🎁 Создана триальная подписка для пользователя {user_id}'
        + (f' с тарифом {tariff_id}' if tariff_id is not None else '')
    )

    if final_squads:
        try:
            from app.database.crud.server_squad import (
                add_user_to_servers,
                get_server_ids_by_uuids,
            )

            server_ids = await get_server_ids_by_uuids(db, final_squads)
            if server_ids:
                await add_user_to_servers(db, server_ids)
                logger.info('📈 Обновлен счетчик пользователей для триальных сквадов', final_squads=final_squads)
            else:
                logger.warning('⚠️ Не удалось найти серверы для обновления счетчика (сквады)', final_squads=final_squads)
        except Exception as error:
            logger.error(
                '⚠️ Ошибка обновления счетчика пользователей для триальных сквадов',
                final_squads=final_squads,
                error=error,
            )

    return subscription


async def _revive_paid_subscription(
    db: AsyncSession,
    subscription: Subscription,
    *,
    duration_days: int,
    traffic_limit_gb: int,
    device_limit: int | None,
    connected_squads: list[str] | None,
    update_server_counters: bool,
    commit: bool,
    remember_purchase_period: bool = False,
) -> Subscription:
    """Revive/extend an existing (possibly expired) tariff subscription in place.

    Backs the one-subscription-per-tariff invariant in multi-tariff mode: instead
    of inserting a duplicate, reuse the record (keeping its Remnawave link).
    Mirrors the classic extend branch — extend from the current end_date if still
    alive, otherwise start a fresh period from now and reset used traffic.
    """
    # Оверлей грейса, осевший в подписке (v4.10–4.11), — не её срок: вернуть до расчёта.
    from app.services.grace_access_echo import undo_grace_overlay_echo

    await undo_grace_overlay_echo(db, subscription)
    now = datetime.now(UTC)
    was_alive = subscription.end_date is not None and subscription.end_date > now
    was_trial = subscription.is_trial
    if was_trial:
        apply_trial_conversion_defaults(subscription)
        subscription._converted_from_trial = True

    if remember_purchase_period:
        subscription.last_purchased_period_days = duration_days
    subscription.is_trial = False
    subscription.status = SubscriptionStatus.ACTIVE.value
    # Неистёкшие докупки оплачены отдельно и живут до своего срока, даже если сама подписка истекла.
    await _apply_base_limit_preserving_active_purchases(db, subscription, traffic_limit_gb, now=now)
    if device_limit is not None:
        subscription.device_limit = device_limit
    if connected_squads is not None and (connected_squads or was_trial):
        subscription.connected_squads = list(connected_squads)

    previous_end = subscription.end_date
    base_date = subscription.end_date if was_alive else now
    if not was_alive:
        subscription.start_date = now
        subscription.traffic_used_gb = 0.0
    subscription.end_date = base_date + timedelta(days=duration_days)
    subscription.pending_panel_expire_at = subscription.end_date
    from app.services.traffic_paid_period import advance_paid_period

    advance_paid_period(subscription, previous_end=previous_end, now=now, restarted=was_trial)
    subscription.updated_at = now

    if getattr(subscription, 'traffic_accounting_mode', None) == 'managed':
        from uuid import uuid4

        from app.services.traffic_base_grant_service import stage_paid_base_grant

        await stage_paid_base_grant(
            db, subscription, operation_key=f'revive:{uuid4().hex}', reset_base=not was_alive or was_trial
        )

    if commit:
        await db.commit()
        await db.refresh(subscription)
    else:
        await db.flush()

    try:
        killed = await deactivate_user_trial_subscriptions(
            db, subscription.user_id, exclude_subscription_id=subscription.id
        )
        if killed:
            logger.info(
                'Deactivated trial subscriptions on paid revive',
                user_id=subscription.user_id,
                killed_count=len(killed),
            )
    except Exception as trial_err:
        logger.warning('Failed to deactivate trials on paid revive', error=trial_err)

    squad_uuids = list(subscription.connected_squads or [])
    if update_server_counters and squad_uuids:
        try:
            from app.database.crud.server_squad import (
                add_user_to_servers,
                get_server_ids_by_uuids,
            )

            server_ids = await get_server_ids_by_uuids(db, squad_uuids)
            if server_ids:
                await add_user_to_servers(db, server_ids)
        except Exception as error:
            logger.warning('Failed to bump server counters on paid revive', error=error)

    logger.info(
        '♻️ Реанимирована подписка вместо создания дубля',
        user_id=subscription.user_id,
        subscription_id=subscription.id,
        tariff_id=subscription.tariff_id,
        was_alive=was_alive,
    )
    return subscription


async def _resolve_connected_squads(
    db: AsyncSession,
    connected_squads: list[str] | None,
    *,
    user_id: int,
) -> list[str]:
    """Fallback: если connected_squads пустой — берём первый доступный сквад.

    Общий для вставки новой платной подписки и конверсии триала: без него
    конверсия молча оставила бы юзера на триальных сквадах при пустом списке,
    тогда как вставка подключала бы fallback-сквад.
    """
    final_squads = list(connected_squads or [])
    if not final_squads:
        try:
            from app.database.crud.server_squad import get_available_server_squads

            available = await get_available_server_squads(db)
            if available:
                final_squads = [available[0].squad_uuid]
                logger.warning(
                    '⚠️ connected_squads пустой при создании подписки, используем fallback сквад',
                    user_id=user_id,
                    fallback_squad=final_squads[0],
                )
        except Exception as error:
            logger.error('❌ Не удалось получить fallback сквад', user_id=user_id, error=error)
    return final_squads


async def _convert_trial_subscription_to_paid(
    db: AsyncSession,
    trial_subscription: Subscription,
    *,
    tariff_id: int,
    duration_days: int,
    traffic_limit_gb: int,
    device_limit: int | None,
    connected_squads: list[str] | None,
    commit: bool,
    copy_key: str | None = None,
    remember_purchase_period: bool = False,
) -> Subscription | None:
    """Convert a live or expired trial into the purchased paid tariff in place.

    Multi-tariff used to INSERT a fresh subscription (→ a brand-new Remnawave
    user) on the first paid purchase and merely disable the trial row, so the
    user got a NEW link/panel user while the dead trial kept showing in the
    cabinet (prod report 2026-07). Reusing the trial row keeps the SAME
    Remnawave user/link the user already configured during the trial — the
    callers' "update, don't create" panel sync kicks in automatically because
    the row carries ``remnawave_id``. ``extend_subscription`` does the heavy
    lifting: tariff change with TRIAL_ADD_REMAINING_DAYS_TO_PAID carry-over,
    ``is_trial`` reset (+ the ``_converted_from_trial`` marker), traffic/device
    limits, daily flags and deactivation of any other trials.

    Server counters are deliberately NOT bumped here: the trial row already
    incremented them at trial creation, and the old insert path's +1 was paired
    with the killed trial's separate decrement — re-adding on an in-place
    conversion would double-count the same subscription.

    Returns ``None`` when, under the row lock, the candidate turns out to no
    longer be a convertible trial — a concurrent purchase already converted it.
    Without this re-check two concurrent purchases of different tariffs would
    both convert the SAME row and the second would silently overwrite the
    first's tariff (money lost with no exception). The caller falls back to
    the plain insert, which is exactly the pre-conversion behaviour.
    """
    try:
        await _lock_subscription_row(db, trial_subscription)
        await db.refresh(trial_subscription, ['is_trial', 'status', 'tariff_id', 'end_date'])
    except Exception as lock_error:
        logger.warning(
            'Не удалось перечитать кандидата конверсии триала под локом — обычная вставка',
            subscription_id=trial_subscription.id,
            error=lock_error,
        )
        return None
    convertible_statuses = (*_ALIVE_SUBSCRIPTION_STATUSES_TUPLE, SubscriptionStatus.EXPIRED.value)
    if not trial_subscription.is_trial or trial_subscription.status not in convertible_statuses:
        logger.info(
            'Кандидат конверсии триала уже недоступен (конкурентная покупка) — обычная вставка',
            subscription_id=trial_subscription.id,
            user_id=trial_subscription.user_id,
        )
        return None

    final_squads = await _resolve_connected_squads(db, connected_squads, user_id=trial_subscription.user_id)
    if copy_key is not None:
        # Триал становится копией тарифа: ключ — до записи тарифа, иначе строка
        # столкнётся с уже живой подпиской этого тарифа в частичном индексе.
        trial_subscription.copy_key = copy_key
    subscription = await extend_subscription(
        db,
        trial_subscription,
        days=duration_days,
        remember_purchase_period=remember_purchase_period,
        tariff_id=tariff_id,
        traffic_limit_gb=traffic_limit_gb,
        device_limit=device_limit if device_limit is not None else settings.DEFAULT_DEVICE_LIMIT,
        connected_squads=final_squads or None,
        reset_used_traffic=True if trial_subscription.status == SubscriptionStatus.EXPIRED.value else None,
        paid_traffic_reset=True,
        commit=commit,
        paid_period=True,
    )

    logger.info(
        '🎓 Триал конвертирован в купленный тариф вместо создания новой подписки',
        user_id=subscription.user_id,
        subscription_id=subscription.id,
        tariff_id=tariff_id,
    )
    return subscription


async def _trial_conversion_candidate(
    db: AsyncSession,
    user_id: int,
    same_tariff_existing: Subscription | None,
) -> Subscription | None:
    """Единое правило выбора кандидата конверсии триала при платной покупке.

    Живой триал ПОКУПАЕМОГО тарифа (переданный ``same_tariff_existing``)
    приоритетнее любого другого: его конверсия гарантированно не столкнётся с
    ``uq_subscriptions_user_tariff_active``. Иначе — живой триал, а если его нет —
    последний истёкший. DISABLED не конвертируем.
    """
    if (
        same_tariff_existing is not None
        and same_tariff_existing.is_trial
        and same_tariff_existing.status in _ALIVE_SUBSCRIPTION_STATUSES_TUPLE
    ):
        return same_tariff_existing
    alive_trial = await get_alive_trial_subscription(db, user_id)
    if alive_trial is not None:
        return alive_trial
    result = await db.execute(
        select(Subscription)
        .where(
            Subscription.user_id == user_id,
            Subscription.is_trial.is_(True),
            Subscription.status == SubscriptionStatus.EXPIRED.value,
        )
        .order_by(Subscription.end_date.desc(), Subscription.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _same_tariff_purchase_target(
    db: AsyncSession,
    user_id: int,
    tariff_id: int,
    *,
    as_copy: bool,
) -> Subscription | None:
    """Подписка покупаемого тарифа, которую платная покупка увидит первой.

    Обычная покупка смотрит на свежайшую подписку тарифа (живую или нет) и
    реанимирует её, только если она истекла. Покупка копии рядом с живой
    подпиской тарифа реанимирует истёкшую копию, если она есть, — человек сохраняет
    её ссылку и аккаунт панели, — а живые не трогает.
    """
    if as_copy:
        return await _latest_expired_subscription_of_tariff(db, user_id, tariff_id)
    return await get_subscription_by_user_and_tariff(db, user_id, tariff_id, include_inactive=True)


async def resolve_trial_conversion_candidate(
    db: AsyncSession,
    user_id: int,
    tariff_id: int,
    *,
    as_copy: bool = False,
) -> Subscription | None:
    """Кандидат конверсии триала, каким его увидит ``create_paid_subscription``.

    Для вызывающих, которым кандидат нужен ДО ``create_paid_subscription``
    (кабинет исключает его из раннего убийства триалов). Повторяет приоритеты
    create_paid_subscription через тот же ``_trial_conversion_candidate``:
    если у юзера есть EXPIRED подписка ПОКУПАЕМОГО тарифа, создание уйдёт в
    revive-ветку (#3004) и конверсии не будет — возвращаем None, чтобы
    вызывающий обращался с триалом по-старому (kill + перенос остатка +
    отключение панельного юзера). ``as_copy`` — покупка копии тарифа, её
    передают и в ``create_paid_subscription`` (через ``copy_key``).
    """
    existing = await _same_tariff_purchase_target(db, user_id, tariff_id, as_copy=as_copy)
    if existing is not None and existing.status == SubscriptionStatus.EXPIRED.value:
        return None
    return await _trial_conversion_candidate(db, user_id, existing)


async def create_paid_subscription(
    db: AsyncSession,
    user_id: int,
    duration_days: int,
    traffic_limit_gb: int = 0,
    device_limit: int | None = None,
    connected_squads: list[str] = None,
    update_server_counters: bool = False,
    is_trial: bool = False,
    tariff_id: int | None = None,
    commit: bool = True,
    conversion_trial: Subscription | None = None,
    copy_key: str | None = None,
    remember_purchase_period: bool = False,
) -> Subscription:
    # Multi-tariff: an ordinary purchase keeps ONE subscription per (user, tariff).
    # If a subscription for this tariff has EXPIRED, revive it in place instead of
    # inserting a duplicate — the partial unique index only guards the alive
    # statuses, so expired duplicates otherwise piled up. This includes an EXPIRED
    # TRIAL of the same tariff: re-purchasing converts it in place
    # (_revive_paid_subscription sets is_trial=False and resets traffic BEFORE the
    # trial-cleanup, so no self-deactivation) — the user keeps the SAME Remnawave
    # user/link instead of getting a brand-new one (#3004, prod report 2026-06).
    # This makes the bot/guest paths match the cabinet purchase flow. Scope still
    # narrow: an ACTIVE/LIMITED tariff falls through to the insert (its unique-index
    # "already active" handling); classic mode (tariff_id is None) creates fresh.
    #
    # ``copy_key`` — the user explicitly bought ANOTHER copy of a tariff they
    # already have live. The copy revives an expired subscription of that tariff
    # if there is one (keeping its link), otherwise converts a trial or inserts a
    # new row; every path stamps the key, so the copy never collides with the live
    # ordinary subscription in the partial index.
    if copy_key is not None and not settings.is_multi_tariff_enabled():
        # Копии — часть мультитарифа; в одиночном режиме ключ не должен обходить индекс.
        copy_key = None
    as_copy = copy_key is not None
    if as_copy and not is_trial:
        await ensure_new_tariff_copy_allowed(db, user_id, copy_key)
    if not is_trial and tariff_id is not None and settings.is_multi_tariff_enabled():
        _existing = await _same_tariff_purchase_target(db, user_id, tariff_id, as_copy=as_copy)
        if _existing is not None and _existing.status == SubscriptionStatus.EXPIRED.value:
            if as_copy:
                _existing.copy_key = copy_key
            return await _revive_paid_subscription(
                db,
                _existing,
                duration_days=duration_days,
                remember_purchase_period=remember_purchase_period,
                traffic_limit_gb=traffic_limit_gb,
                device_limit=device_limit,
                connected_squads=connected_squads,
                update_server_counters=update_server_counters,
                commit=commit,
            )

        # Paid purchase while a live or expired TRIAL exists —
        # usually of a DIFFERENT tariff: convert that trial row in place instead
        # of inserting a new subscription. Otherwise the user gets a brand-new
        # Remnawave user/link while the killed trial keeps hanging in the
        # cabinet (prod report 2026-07: триал → покупка тарифа → «две подписки»,
        # см. скрин #disabled + #created). Mirrors the classic-mode purchase,
        # which has always converted the trial in place. ``conversion_trial``
        # lets callers that pre-resolved the candidate (cabinet, via
        # ``resolve_trial_conversion_candidate``) pass it through instead of a
        # second lookup; the selection rule is shared either way.
        _trial_candidate = conversion_trial
        if _trial_candidate is None:
            _trial_candidate = await _trial_conversion_candidate(db, user_id, _existing)
        if _trial_candidate is not None:
            _converted = await _convert_trial_subscription_to_paid(
                db,
                _trial_candidate,
                tariff_id=tariff_id,
                duration_days=duration_days,
                remember_purchase_period=remember_purchase_period,
                traffic_limit_gb=traffic_limit_gb,
                device_limit=device_limit,
                connected_squads=connected_squads,
                commit=commit,
                copy_key=copy_key,
            )
            if _converted is not None:
                return _converted
            # Гонка: кандидат уже конвертирован конкурентной покупкой — падаем
            # в обычную вставку (две платные подписки, как до фикса).

    if tariff_id is not None and not as_copy and await _has_live_subscription_of_tariff(db, user_id, tariff_id):
        # Тот же отказ, что давал частичный индекс до копий: рядом с живой копией
        # обычная вставка индекс не задела бы и молча завела бы ещё одну подписку.
        raise TariffAlreadyActiveError(user_id, tariff_id)

    # Начало и конец — от одного момента: запросы ниже не должны укорачивать срок.
    start_date = datetime.now(UTC)
    end_date = start_date + timedelta(days=duration_days)

    if device_limit is None:
        device_limit = settings.DEFAULT_DEVICE_LIMIT

    final_squads = await _resolve_connected_squads(db, connected_squads, user_id=user_id)

    short_id = await generate_unique_short_id(db)

    subscription = Subscription(
        user_id=user_id,
        status=SubscriptionStatus.ACTIVE.value,
        is_trial=is_trial,
        last_purchased_period_days=duration_days if remember_purchase_period and not is_trial else None,
        start_date=start_date,
        end_date=end_date,
        traffic_limit_gb=traffic_limit_gb,
        device_limit=device_limit,
        connected_squads=final_squads,
        pending_panel_expire_at=end_date,
        autopay_enabled=settings.is_autopay_enabled_by_default(),
        autopay_days_before=settings.DEFAULT_AUTOPAY_DAYS_BEFORE,
        tariff_id=tariff_id,
        remnawave_short_id=short_id,
        copy_key=copy_key,
    )

    db.add(subscription)
    if commit:
        await db.commit()
        await db.refresh(subscription)
    else:
        await db.flush()

    # Kill all trial subscriptions when creating a paid subscription
    # Trial = probe, must die on any paid purchase (regardless of path: bot, cabinet, webhook)
    if not is_trial:
        try:
            killed = await deactivate_user_trial_subscriptions(db, user_id, exclude_subscription_id=subscription.id)
            if killed:
                logger.info(
                    'Deactivated trial subscriptions on paid purchase',
                    user_id=user_id,
                    killed_count=len(killed),
                )
        except Exception as trial_err:
            logger.warning('Failed to deactivate trials on paid purchase', error=trial_err)

    logger.info(
        '💎 Создана платная подписка',
        user_id=user_id,
        subscription_id=subscription.id,
        status=subscription.status,
    )

    squad_uuids = list(final_squads)
    if update_server_counters and squad_uuids:
        try:
            from app.database.crud.server_squad import (
                add_user_to_servers,
                get_server_ids_by_uuids,
            )

            server_ids = await get_server_ids_by_uuids(db, squad_uuids)
            if server_ids:
                await add_user_to_servers(db, server_ids)
                logger.info(
                    '📈 Обновлен счетчик пользователей для платной подписки пользователя (сквады:)',
                    user_id=user_id,
                    squad_uuids=squad_uuids,
                )
            else:
                logger.warning(
                    '⚠️ Не удалось найти серверы для обновления счетчика платной подписки пользователя (сквады:)',
                    user_id=user_id,
                    squad_uuids=squad_uuids,
                )
        except Exception as error:
            logger.error(
                '⚠️ Ошибка обновления счетчика пользователей серверов для платной подписки пользователя',
                user_id=user_id,
                error=error,
            )

    return subscription


async def replace_subscription(
    db: AsyncSession,
    subscription: Subscription,
    *,
    duration_days: int,
    traffic_limit_gb: int,
    device_limit: int,
    connected_squads: list[str],
    is_trial: bool,
    tariff_id: int | None = None,
    autopay_enabled: bool | None = None,
    autopay_days_before: int | None = None,
    update_server_counters: bool = False,
    commit: bool = True,
) -> Subscription:
    """Перезаписывает параметры существующей подписки пользователя."""

    # Lock — защита от гонки с параллельным add_subscription_traffic / housekeeping
    # (юзер мог докупить трафик ровно в момент replace). Берём ДО любых мутаций.
    await _lock_subscription_row(db, subscription)

    current_time = datetime.now(UTC)
    old_squads = set(subscription.connected_squads or [])

    # Fallback: если connected_squads пустой — берём первый доступный сквад
    final_connected = list(connected_squads or [])
    if not final_connected:
        try:
            from app.database.crud.server_squad import get_available_server_squads

            available = await get_available_server_squads(db)
            if available:
                final_connected = [available[0].squad_uuid]
                logger.warning(
                    '⚠️ connected_squads пустой при замене подписки, используем fallback сквад',
                    subscription_id=subscription.id,
                    fallback_squad=final_connected[0],
                )
        except Exception as error:
            logger.error('❌ Не удалось получить fallback сквад', subscription_id=subscription.id, error=error)

    new_squads = set(final_connected)

    new_autopay_enabled = subscription.autopay_enabled if autopay_enabled is None else autopay_enabled
    new_autopay_days_before = subscription.autopay_days_before if autopay_days_before is None else autopay_days_before

    if tariff_id is not None:
        if subscription.tariff_id != tariff_id:
            subscription.daily_devices_billing_version = 0
        subscription.tariff_id = tariff_id
    subscription.status = SubscriptionStatus.ACTIVE.value
    subscription.is_trial = is_trial
    subscription.start_date = current_time
    subscription.end_date = current_time + timedelta(days=duration_days)
    subscription.pending_panel_expire_at = subscription.end_date
    from app.services.traffic_paid_period import restart_paid_period

    restart_paid_period(subscription, now=current_time)
    subscription.traffic_limit_gb = traffic_limit_gb
    subscription.traffic_used_gb = 0.0

    # Неистёкшие докупки оплачены отдельно и живут до своего срока, даже если сама подписка истекла.
    await _apply_base_limit_preserving_active_purchases(db, subscription, traffic_limit_gb, now=current_time)
    subscription.device_limit = device_limit
    subscription.connected_squads = list(new_squads)
    subscription.subscription_url = None
    subscription.subscription_crypto_link = None
    subscription.remnawave_short_uuid = None
    subscription.autopay_enabled = new_autopay_enabled
    subscription.autopay_days_before = new_autopay_days_before
    subscription.updated_at = current_time

    if getattr(subscription, 'traffic_accounting_mode', None) == 'managed':
        from uuid import uuid4

        from app.services.traffic_base_grant_service import stage_paid_base_grant

        await stage_paid_base_grant(db, subscription, operation_key=f'replace:{uuid4().hex}')

    if commit:
        await db.commit()
        await db.refresh(subscription)
    else:
        await db.flush()

    # Очищаем старые записи об отправленных уведомлениях при замене подписки
    # (аналогично extend_subscription), чтобы новые уведомления отправлялись корректно
    await clear_notifications(db, subscription.id, commit=commit)

    if update_server_counters:
        try:
            from app.database.crud.server_squad import (
                get_server_ids_by_uuids,
                update_server_user_counts,
            )

            squads_to_remove = old_squads - new_squads
            squads_to_add = new_squads - old_squads

            remove_ids = await get_server_ids_by_uuids(db, list(squads_to_remove)) if squads_to_remove else []
            add_ids = await get_server_ids_by_uuids(db, list(squads_to_add)) if squads_to_add else []

            if remove_ids or add_ids:
                await update_server_user_counts(
                    db,
                    add_ids=add_ids or None,
                    remove_ids=remove_ids or None,
                )

            logger.info(
                '♻️ Обновлены параметры подписки',
                subscription_id=subscription.id,
                squads_to_remove_count=len(squads_to_remove),
                squads_to_add_count=len(squads_to_add),
            )
        except Exception as error:
            logger.error(
                '⚠️ Ошибка обновления счетчиков серверов при замене подписки',
                subscription_id=subscription.id,
                error=error,
            )

    return subscription


class SubscriptionChangedUnderLock(RuntimeError):
    """Пока ждали lock, подписку изменили так, что решение вызывающего устарело.

    Например, её отключили (DISABLED), а продление подняло бы её обратно в
    ACTIVE, или сменили тариф, а вызывающий считал условия по прежнему. Вызывающий
    откатывает транзакцию и сообщает о неудаче; повтор увидит свежее состояние.
    """

    def __init__(self, subscription_id: int, fields: Iterable[str]) -> None:
        self.subscription_id = subscription_id
        self.fields = tuple(sorted(fields))
        super().__init__(f'subscription {subscription_id} changed while waiting for its lock: {", ".join(self.fields)}')


# Поля, которые перечитываются под lock'ом. Трафик меняет параллельный
# add_subscription_traffic, срок/статус/тариф — параллельные продления, смена
# тарифа, отключение.
_LOCK_TRAFFIC_FIELDS = ('traffic_limit_gb', 'purchased_traffic_gb', 'traffic_reset_at', 'traffic_accounting_mode')
# panel_disabled_at: продление не должно поднять подписку, которую панель отключила, пока ждали lock.
_LOCK_STATE_FIELDS = ('end_date', 'status', 'is_trial', 'tariff_id', 'panel_disabled_at')
_NOT_LOADED = object()


async def _lock_subscription_row(db: AsyncSession, subscription: Subscription) -> frozenset[str]:
    """Берёт `SELECT ... FOR UPDATE` lock на строку Subscription и перечитывает
    атрибуты, которые могли поменяться, пока ждали lock.

    Без refresh()'а после lock'а мы продолжили бы читать stale значения из
    ORM identity map (они были загружены ДО lock'а): TOCTOU был бы закрыт
    только для записи, но не для чтения. Refresh подтягивает свежие значения,
    взятые уже под lock'ом, поэтому helper'ы видят актуальный state.

    Идемпотентно: повторный lock в той же транзакции — noop (Postgres держит
    лок до конца транзакции).

    Значения, которые вызывающий уже поменял в этой транзакции (обнулил срок
    триала, вернул лимит из оверлея грейса), не трогаем — refresh их бы стёр.
    Если вызывающий поменял лимит трафика, а докупки под lock'ом изменились,
    сохраняем его базу: лимит сдвигается на разницу докупок.

    Возвращает имена перечитанных полей, значение которых под lock'ом оказалось
    другим, чем видел вызывающий. При смене тарифа загруженная связь ``tariff``
    перечитывается вместе с ``tariff_id``.
    """
    await db.execute(select(Subscription.id).where(Subscription.id == subscription.id).with_for_update())
    state = sa_inspect(subscription, raiseerr=False)
    if state is None:
        await db.refresh(subscription, list(_LOCK_TRAFFIC_FIELDS))
        return frozenset()

    names = (*_LOCK_TRAFFIC_FIELDS, *_LOCK_STATE_FIELDS)
    pending = {name for name in names if state.attrs[name].history.has_changes()}
    fresh = [name for name in names if name not in pending]
    before = {name: state.dict.get(name, _NOT_LOADED) for name in fresh}
    if fresh:
        # Пустой список refresh() понял бы как «все атрибуты» и стёр бы изменения вызывающего.
        await db.refresh(subscription, fresh)

    changed = frozenset(
        name for name in fresh if before[name] is not _NOT_LOADED and state.dict.get(name) != before[name]
    )
    if 'traffic_limit_gb' in pending and 'purchased_traffic_gb' in changed and subscription.traffic_limit_gb:
        delta = (subscription.purchased_traffic_gb or 0) - (before['purchased_traffic_gb'] or 0)
        subscription.traffic_limit_gb = max(subscription.traffic_limit_gb + delta, 0)
    if 'tariff_id' in changed and 'tariff' in state.dict:
        await db.refresh(subscription, ['tariff'])
    return changed


async def _housekeep_expired_purchases(
    db: AsyncSession,
    subscription: Subscription,
    *,
    now: datetime,
) -> int:
    """Удаляет истёкшие TrafficPurchase и приводит инвариант к актуальному.

    Используется как fallback на путях, где база не меняется (например, продление
    того же тарифа в multi-tariff): надо просто подчистить просрочку и привести
    `purchased_traffic_gb` / `traffic_reset_at` к реальности.

    Вычисляет `base = max(current_total - old_purchased, 0)` и пересобирает
    `total = base + new_purchased`. Это устойчиво к лёгкому рассинхрону инварианта
    (детерминированная сходимость), в отличие от вычитания `expired_gb`, которое
    бы пропагандировало старую ошибку.

    Тарифная подписка пересобирается от базы ТАРИФА (см. ``_tariff_base_traffic_limit``);
    без тарифа безлимит (current_total == 0) не трогает.

    Возвращает текущий `purchased_traffic_gb` после housekeeping.
    """
    from app.database.models import TrafficPurchase

    # Lock subscription row — защита от lost update с конкурентным add_subscription_traffic
    await _lock_subscription_row(db, subscription)

    # Тарифная подписка: база — тариф, поверх — активные докупки. Так ЛЮБОЕ
    # продление возвращает подписку к условиям тарифа, в том числе ту, которой
    # прежняя ошибка (база из FIXED_TRAFFIC_LIMIT_GB) выдала безлимит.
    tariff_base = await _tariff_base_traffic_limit(db, subscription)
    if tariff_base is not None:
        # Тариф без лимита (0) — тоже условие тарифа: подписка безлимитная, даже
        # если в ней остался чужой лимит (грейс ставил «расход + 1 ГБ», правка
        # админом). Раньше ноль проходил мимо, и безлимит не возвращался при
        # продлении (жалоба 2026-09-15). Докупки с безлимитом не складываются.
        purchased, _ = await _apply_base_limit_preserving_active_purchases(
            db, subscription, tariff_base, now=now, defer_expired_drop=not settings.RESET_TRAFFIC_ON_PAYMENT
        )
        return purchased

    current_total = subscription.traffic_limit_gb or 0

    # Классическая безлимитная подписка (без тарифа, лимит 0) — housekeeping
    # только истёкших, инвариант не трогаем. Тарифную решает база тарифа выше.
    if current_total == 0:
        await db.execute(
            delete(TrafficPurchase)
            .where(
                TrafficPurchase.subscription_id == subscription.id,
                TrafficPurchase.expires_at <= now,
            )
            .execution_options(synchronize_session='fetch')
        )
        subscription.purchased_traffic_gb = 0
        subscription.traffic_reset_at = None
        return 0

    old_purchased = subscription.purchased_traffic_gb or 0
    # Восстанавливаем базу из текущего инварианта — это единственный известный
    # источник информации о базовом лимите в multi-tariff без знания тарифа.
    base_limit = max(current_total - old_purchased, 0)

    await db.execute(
        delete(TrafficPurchase)
        .where(
            TrafficPurchase.subscription_id == subscription.id,
            TrafficPurchase.expires_at <= now,
        )
        .execution_options(synchronize_session='fetch')
    )
    active_result = await db.execute(
        select(TrafficPurchase).where(
            TrafficPurchase.subscription_id == subscription.id,
            TrafficPurchase.expires_at > now,
        )
    )
    active_packages = active_result.scalars().all()

    purchased_gb = sum(p.traffic_gb for p in active_packages) if active_packages else 0
    nearest_expiry = min((p.expires_at for p in active_packages), default=None)

    subscription.traffic_limit_gb = base_limit + purchased_gb
    subscription.purchased_traffic_gb = purchased_gb
    subscription.traffic_reset_at = nearest_expiry

    return purchased_gb


async def _expired_purchase_drop_must_wait(
    db: AsyncSession,
    subscription: Subscription,
    tariff_base: int,
    *,
    now: datetime,
) -> bool:
    """Не ронять лимит истёкшей докупки на продлении, пока панель не сбросит used.

    То же правило, что у ``DailySubscriptionService._should_defer_limit_drop``:
    если после уборки истёкших пакетов лимит станет меньше уже израсходованного,
    а панель сама обнулит used (MONTH/MONTH_ROLLING/DAY/WEEK), понижение ждёт
    этого сброса. Без него продление в окне «докупка истекла — сброс ещё не
    наступил» отрезает человека в момент оплаты: лимит падает до базы тарифа,
    used остаётся прежним, панель ставит LIMITED. Истёкшие пакеты остаются в
    базе, после сброса их уберёт ежедневная уборка докупок.

    Сервис читает актуальный расход панели без commit и изменения подписки.
    Кэш расхода в БД может устареть. При недоступности панели сохраняем пакет:
    ежедневная уборка повторит проверку. Окно ожидания ограничено 40 днями.
    """
    from app.database.models import TrafficPurchase

    if tariff_base <= 0:
        return False  # безлимит — за лимит не уйти

    purchases = (
        (await db.execute(select(TrafficPurchase).where(TrafficPurchase.subscription_id == subscription.id)))
        .scalars()
        .all()
    )
    expired = [p for p in purchases if p.expires_at.replace(tzinfo=p.expires_at.tzinfo or UTC) <= now]
    if not expired:
        return False

    new_limit = tariff_base + sum(p.traffic_gb for p in purchases if p not in expired)
    if new_limit >= (subscription.traffic_limit_gb or 0):
        return False

    # Защита от вечного откладывания при рассинхроне стратегий бота и панели —
    # тот же порог, что у ежедневной уборки.
    latest_expiry = max(p.expires_at.replace(tzinfo=p.expires_at.tzinfo or UTC) for p in expired)
    if now - latest_expiry > timedelta(days=40):
        return False

    from app.database.crud.tariff import get_tariff_by_id
    from app.services.panel_sync.traffic_strategy import counter_resets_periodically

    tariff = await get_tariff_by_id(db, subscription.tariff_id) if subscription.tariff_id else None
    if not counter_resets_periodically(tariff):
        return False  # счётчик сам не обнулится — ждать нечего

    from app.services.traffic_package_usage import read_panel_used_gb

    used_gb = await read_panel_used_gb(db, subscription)
    if used_gb is not None and used_gb <= new_limit:
        return False

    logger.info(
        '⏸️ Продление: понижение лимита истёкшей докупки отложено до сброса used панелью',
        subscription_id=subscription.id,
        current_limit_gb=subscription.traffic_limit_gb,
        new_limit_gb=new_limit,
        used_gb=used_gb,
    )
    return True


async def _tariff_base_traffic_limit(db: AsyncSession, subscription: Subscription) -> int | None:
    """Базовый лимит трафика по тарифу подписки; ``None`` — подписка без тарифа.

    Тариф — источник правды для базы: его лимит (0 — безлимит) плюс активные
    докупки и есть трафик подписки. Тариф с произвольным трафиком хранит выбор
    человека в самой подписке — тогда база берётся оттуда, а к лимиту тарифа
    возвращаемся, только если она потеряна.
    """
    if subscription.tariff_id is None:
        return None
    from app.database.crud.tariff import get_tariff_by_id

    tariff = await get_tariff_by_id(db, subscription.tariff_id)
    if tariff is None:
        return None
    if getattr(tariff, 'custom_traffic_enabled', False):
        current_base = max((subscription.traffic_limit_gb or 0) - (subscription.purchased_traffic_gb or 0), 0)
        if current_base > 0:
            return current_base
    return max(0, int(tariff.traffic_limit_gb or 0))


async def _resolve_base_traffic_limit(db: AsyncSession, subscription: Subscription) -> int:
    """Базовый лимит трафика подписки (без докупок) для пересборки при продлении.

    Тарифная подписка — по тарифу (``_tariff_base_traffic_limit``). Классическая
    (без тарифа): в фиксированном режиме — настройка, иначе единственный источник —
    текущий инвариант ``total = base + purchased``. Глобальные настройки трафика
    описывают классический режим и к тарифной подписке отношения не имеют.
    """
    tariff_base = await _tariff_base_traffic_limit(db, subscription)
    if tariff_base is not None:
        return tariff_base
    if settings.is_traffic_fixed():
        return settings.get_fixed_traffic_limit()
    return max((subscription.traffic_limit_gb or 0) - (subscription.purchased_traffic_gb or 0), 0)


async def reconcile_tariff_traffic_limit(
    db: AsyncSession, subscription: Subscription, *, now: datetime | None = None
) -> None:
    """Вернуть тарифную подписку к условиям тарифа: база тарифа + активные докупки.

    ``extend_subscription`` делает это на каждом продлении сам. Отдельный вход нужен
    продлениям, которые идут мимо него — рекуррентным списаниям Lava и Platega,
    продлевающим через метод модели, — иначе подписка, которой прошлая ошибка
    выдала безлимит, на таком продлении так и оставалась бы безлимитной.
    Подписку без тарифа не трогает. Оверлей грейса, осевший в подписке, отсюда не
    убрать — к этому моменту дату уже сдвинули; такие продления зовут
    ``undo_grace_overlay_echo`` до расчёта срока (сторож
    ``test_renewal_undoes_grace_echo_first``).
    """
    if subscription.tariff_id is None:
        return
    await _housekeep_expired_purchases(db, subscription, now=now or datetime.now(UTC))


async def _apply_base_limit_preserving_active_purchases(
    db: AsyncSession,
    subscription: Subscription,
    base_limit_gb: int,
    *,
    now: datetime,
    defer_expired_drop: bool = False,
) -> tuple[int, int]:
    """Пересобирает `traffic_limit_gb` инвариант после смены базового лимита.

    Истёкшие `TrafficPurchase` (expires_at <= now) удаляются — это нормальный housekeeping.
    Активные пакеты (expires_at > now) **сохраняются**: они куплены отдельно за деньги,
    у каждого свой срок жизни, и renewal/смена тарифа основной подписки не должна их
    обнулять. Без этого юзер видит «трафик слетел после продления».

    Если `base_limit_gb == 0` (безлимит) — total и `purchased_traffic_gb` равны 0: докупки
    с безлимитом не складываются. Сами строки активных пакетов остаются до своего срока,
    чтобы возврат на лимитный тариф вернул оплаченный трафик.

    Возвращает (active_purchased_gb, fresh_total_limit_gb).
    """
    from app.database.models import TrafficPurchase

    # Lock subscription row — защита от lost update с конкурентным add_subscription_traffic
    await _lock_subscription_row(db, subscription)

    if base_limit_gb == 0:
        await db.execute(
            delete(TrafficPurchase)
            .where(TrafficPurchase.subscription_id == subscription.id, TrafficPurchase.expires_at <= now)
            .execution_options(synchronize_session='fetch')
        )
        subscription.traffic_limit_gb = 0
        subscription.purchased_traffic_gb = 0
        subscription.traffic_reset_at = None
        return 0, 0

    # Only same-tariff renewals without a traffic reset opt into this policy.
    # Rebuild with all retained packages so an explicit custom base still applies.
    if defer_expired_drop and await _expired_purchase_drop_must_wait(db, subscription, base_limit_gb, now=now):
        packages = list(
            (await db.scalars(select(TrafficPurchase).where(TrafficPurchase.subscription_id == subscription.id))).all()
        )
        purchased = sum(package.traffic_gb for package in packages)
        subscription.purchased_traffic_gb = purchased
        subscription.traffic_limit_gb = base_limit_gb + purchased
        subscription.traffic_reset_at = min((package.expires_at for package in packages), default=None)
        return purchased, subscription.traffic_limit_gb

    await db.execute(
        delete(TrafficPurchase)
        .where(
            TrafficPurchase.subscription_id == subscription.id,
            TrafficPurchase.expires_at <= now,
        )
        .execution_options(synchronize_session='fetch')
    )
    active_result = await db.execute(
        select(TrafficPurchase).where(
            TrafficPurchase.subscription_id == subscription.id,
            TrafficPurchase.expires_at > now,
        )
    )
    active_packages = active_result.scalars().all()

    purchased_gb = sum(p.traffic_gb for p in active_packages) if active_packages else 0
    nearest_expiry = min((p.expires_at for p in active_packages), default=None)

    subscription.traffic_limit_gb = base_limit_gb + purchased_gb
    subscription.purchased_traffic_gb = purchased_gb
    subscription.traffic_reset_at = nearest_expiry

    return purchased_gb, subscription.traffic_limit_gb


def should_carry_trial_remaining_days() -> bool:
    """Переносить ли остаток триальных дней на платную подписку при переходе.

    ``TARIFF_SWITCH_RESET_FREE_DAYS`` — мастер-переключатель сброса бесплатного
    периода: пока он включён, остаток триала НЕ переносится ни на одном пути
    покупки, даже если ``TRIAL_ADD_REMAINING_DAYS_TO_PAID=true`` (иначе флаг сброса
    оставался мёртвым для триалов — «бесплатная версия» бота это именно триал, а
    не 0₽-тариф). Перенос возможен только когда сброс ВЫКЛЮЧЕН и явно включён
    ``TRIAL_ADD_REMAINING_DAYS_TO_PAID``.
    """
    return bool(settings.TRIAL_ADD_REMAINING_DAYS_TO_PAID and not settings.TARIFF_SWITCH_RESET_FREE_DAYS)


def _should_carry_remaining_days(*, is_trial: bool, source_is_free: bool) -> bool:
    """Переносить ли остаток дней при СМЕНЕ тарифа на новый срок.

    - Триал: по ``should_carry_trial_remaining_days`` (TARIFF_SWITCH_RESET_FREE_DAYS
      перебивает TRIAL_ADD_REMAINING_DAYS_TO_PAID).
    - Бесплатный 0₽ тариф (``source_is_free`` уже учитывает TARIFF_SWITCH_RESET_FREE_DAYS):
      не переносим — наспамленные дни нельзя бесплатно унести на платный тариф.
    - Обычная платная подписка: переносим как раньше.
    """
    if is_trial:
        return should_carry_trial_remaining_days()
    if source_is_free:
        return False
    return True


async def _is_free_source_tariff(db: AsyncSession, tariff_id: int) -> bool:
    """True, если исходный тариф полностью бесплатный (0₽).

    Любая ошибка → False (переносим дни как раньше), чтобы смена тарифа никогда
    не падала из-за этой проверки.
    """
    try:
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, tariff_id)
        return bool(tariff is not None and tariff.is_free)
    except Exception as e:
        logger.warning('Не удалось определить бесплатность исходного тарифа', tariff_id=tariff_id, error=e)
        return False


async def extend_subscription(
    db: AsyncSession,
    subscription: Subscription,
    days: int,
    *,
    tariff_id: int | None = None,
    traffic_limit_gb: int | None = None,
    device_limit: int | None = None,
    connected_squads: list[str] | None = None,
    convert_trial: bool = True,
    paid_trial_conversion: bool = False,
    reset_used_traffic: bool | None = None,
    paid_traffic_reset: bool | None = None,
    commit: bool = True,
    provider_charge: bool = False,
    remember_purchase_period: bool = False,
    paid_period: bool = False,
) -> Subscription:
    """Продлевает подписку на указанное количество дней.

    Args:
        db: Сессия базы данных
        subscription: Подписка для продления
        days: Количество дней для продления
        tariff_id: ID тарифа (опционально, для режима тарифов)
        traffic_limit_gb: Лимит трафика ГБ (опционально, для режима тарифов)
        device_limit: Лимит устройств (опционально, для режима тарифов)
        connected_squads: Список UUID сквадов (опционально, для режима тарифов)
        convert_trial: снимать ли триальный флаг при передаче tariff_id.
            True (по умолчанию) — для НАСТОЯЩИХ покупок тарифа. Передавайте
            False для бесплатного релейбла/смены тарифа без оплаты, иначе триал
            превратится в фантомную платную подписку и попадёт в авто-продление
            (баг #629889).
        paid_trial_conversion: явная покупка после триала без смены тарифа;
            не использовать для бонусов, промокодов или оплаты самого пробника.
        reset_used_traffic: решение вызывающего, обнулять ли израсходованный
            трафик при переданном ``traffic_limit_gb``. Вызывающий тем же решением
            сбрасывает (или нет) счётчик в панели — иначе бот показывает расход 0,
            а панель настоящий. ``None`` — прежнее правило: при смене тарифа по
            ``RESET_TRAFFIC_ON_TARIFF_SWITCH``, при продлении всегда.
        paid_period: дни ОПЛАЧЕНЫ (покупка, продление, оплаченная смена тарифа).
            Только такие дни двигают якоря цикла MONTH_PAID_PERIOD. Бонусы,
            промокоды, колесо, конкурсы и дни от админа оставляют ``False``:
            иначе они считались бы досрочным продлением и давали лишнюю базу.
    """
    current_time = datetime.now(UTC)

    # Lock + refresh traffic-полей ДО любых чтений и расчёта base_limit для веток.
    # Защищает от гонки с параллельным add_subscription_traffic (тот тоже берёт lock).
    # Повторный lock в той же транзакции — noop (SubscriptionRenewalService уже мог
    # взять lock через with_for_update).
    changed_under_lock = await _lock_subscription_row(db, subscription)
    if (
        days > 0
        and 'status' in changed_under_lock
        and subscription.status == SubscriptionStatus.DISABLED.value
        and getattr(subscription, 'panel_disabled_at', None) is None
    ):
        # Вызывающий видел подписку живой, а её отключили, пока он ждал lock.
        # Продление подняло бы её в ACTIVE и отменило чужое решение. Тот, кто
        # продлевает отключённую подписку намеренно, видит DISABLED до lock'а.
        # Отключение из панели — не отказ: оплаченные дни добавляются, а подписка
        # остаётся отключённой (ниже), как при любом продлении такой подписки.
        raise SubscriptionChangedUnderLock(subscription.id, ['status'])
    if 'tariff_id' in changed_under_lock and (
        tariff_id is not None
        or traffic_limit_gb is not None
        or device_limit is not None
        or connected_squads is not None
    ):
        # Условия (и цену) вызывающий считал по тарифу, которого у подписки уже нет.
        raise SubscriptionChangedUnderLock(subscription.id, ['tariff_id'])
    if not provider_charge:
        from app.services.cispay_recurrent_guard import has_live_cispay
        from app.services.payhot_recurrent_guard import CONFLICT_MESSAGE, has_live_payhot

        if await has_live_payhot(db, subscription.id):
            raise ValueError(CONFLICT_MESSAGE)
        if await has_live_cispay(db, subscription.id):
            raise ValueError('Сначала отключите автоплатёж CisPay и дождитесь подтверждения отключения.')
    if remember_purchase_period and days > 0:
        subscription.last_purchased_period_days = days
    original_base_gb = max(0, (subscription.traffic_limit_gb or 0) - (subscription.purchased_traffic_gb or 0))

    if days > 0:
        # Оверлей грейса, осевший в подписке (v4.10–4.11 принимали его за продление
        # в панели), — не условия подписки: сквад грейса, «расход + квота», дата
        # конца грейса. Возвращаем прежние значения до расчёта нового срока.
        from app.services.grace_access_echo import undo_grace_overlay_echo

        await undo_grace_overlay_echo(db, subscription)

    logger.info('🔄 Продление подписки', subscription_id=subscription.id, days=days)
    logger.info(
        '📊 Текущие параметры подписки',
        status=subscription.status,
        end_date=subscription.end_date,
        tariff_id=subscription.tariff_id,
    )

    # Определяем, происходит ли СМЕНА тарифа (а не продление того же)
    # Включает переход из классического режима (tariff_id=None) в тарифный
    was_trial = subscription.is_trial
    is_trial_conversion = was_trial and convert_trial and (tariff_id is not None or paid_trial_conversion)
    previous_tariff_id = subscription.tariff_id
    is_tariff_change = tariff_id is not None and (subscription.tariff_id is None or tariff_id != subscription.tariff_id)

    # Флаг: была ли housekeeping-ветка вызвана. Если нет — в конце прогоним
    # _housekeep_expired_purchases как fallback, чтобы истёкшие пакеты не копились
    # на путях renewal в multi-tariff (SubscriptionRenewalService и т.п.).
    _housekeeping_done = False

    # Определяем, была ли подписка истёкшей ДО продления (статус меняется ниже)
    was_expired = subscription.status in (
        SubscriptionStatus.EXPIRED.value,
        SubscriptionStatus.DISABLED.value,
        SubscriptionStatus.LIMITED.value,
    ) or (subscription.end_date is not None and subscription.end_date <= current_time)

    if is_tariff_change:
        logger.info('🔄 Обнаружена СМЕНА тарифа', tariff_id=subscription.tariff_id, tariff_id_2=tariff_id)

    previous_end_date = subscription.end_date
    if days < 0:
        subscription.end_date = subscription.end_date + timedelta(days=days)
        logger.info('📅 Срок подписки уменьшен', abs=abs(days), end_date=subscription.end_date)
    elif is_tariff_change or is_trial_conversion:
        # При СМЕНЕ тарифа сохраняем оставшееся время активной подписки.
        # НЕ переносим дни, если исходная подписка — триал (без
        # TRIAL_ADD_REMAINING_DAYS_TO_PAID) ИЛИ бесплатный 0₽ тариф
        # (TARIFF_SWITCH_RESET_FREE_DAYS) — иначе наспамленные на бесплатке дни
        # бесплатно уносятся на платный тариф.
        remaining_seconds = 0
        if subscription.end_date and subscription.end_date > current_time:
            source_is_free = bool(
                settings.TARIFF_SWITCH_RESET_FREE_DAYS
                and subscription.tariff_id  # ещё старый тариф — переназначается ниже
                and await _is_free_source_tariff(db, subscription.tariff_id)
            )
            if _should_carry_remaining_days(is_trial=subscription.is_trial, source_is_free=source_is_free):
                remaining = subscription.end_date - current_time
                remaining_seconds = max(0, remaining.total_seconds())
                logger.info(
                    '🎁 Обнаружен остаток подписки, будет добавлен к новому сроку',
                    remaining_seconds=int(remaining_seconds),
                    subscription_id=subscription.id,
                    is_trial=subscription.is_trial,
                )
            elif source_is_free:
                logger.info(
                    '🧹 Смена с бесплатного тарифа: остаток дней не переносится',
                    subscription_id=subscription.id,
                    source_tariff_id=subscription.tariff_id,
                )
        subscription.end_date = current_time + timedelta(days=days, seconds=remaining_seconds)
        subscription.start_date = current_time
        logger.info(
            '📅 СМЕНА тарифа: срок начинается с текущей даты + дней + остаток',
            days=days,
            remaining_seconds=int(remaining_seconds),
        )
    elif subscription.end_date > current_time:
        # Подписка активна - просто добавляем дни к текущей дате окончания
        # БЕЗ бонусных дней (они уже учтены в end_date)
        subscription.end_date = subscription.end_date + timedelta(days=days)
        logger.info('📅 Подписка активна, добавляем дней к текущей дате окончания', days=days)
    else:
        # Подписка истекла - начинаем с текущей даты
        subscription.end_date = current_time + timedelta(days=days)
        logger.info('📅 Подписка истекла, устанавливаем новую дату окончания', days=days)

    if days > 0 and paid_period:
        # Якоря цикла MONTH_PAID_PERIOD ведём для любого тарифа: его могут
        # перевести в этот режим позже. Смена тарифа перезапускает цикл, только
        # если по тем же правилам обнуляется расход (оплаченное переключение);
        # бесплатное переключение свежей базы не даёт.
        from app.services.traffic_paid_period import advance_paid_period

        switch_restarts = is_tariff_change and (
            reset_used_traffic if reset_used_traffic is not None else settings.RESET_TRAFFIC_ON_TARIFF_SWITCH
        )
        lapsed = previous_end_date is None or previous_end_date <= current_time
        # Живая подписка, сменившая тариф без сброса расхода, остаётся в своём цикле.
        if not is_tariff_change or switch_restarts or is_trial_conversion or lapsed:
            advance_paid_period(
                subscription,
                previous_end=previous_end_date,
                now=current_time,
                restarted=bool(is_trial_conversion or switch_restarts),
            )

    # УДАЛЕНО: Автоматическая конвертация триала по длительности
    # Теперь триал конвертируется ТОЛЬКО после успешного коммита продления
    # и ТОЛЬКО вызывающей функцией (например, _auto_extend_subscription)

    # Логируем статус подписки перед проверкой
    logger.info(
        '🔄 Продление подписки текущий статус: дни',
        subscription_id=subscription.id,
        status=subscription.status,
        days=days,
    )

    if days > 0 and getattr(subscription, 'panel_disabled_at', None) is not None:
        # Срок продлевается, но отключение из панели снимают только панель и админ:
        # иначе продление (на бесплатном тарифе — за 0 ₽) было бы кнопкой
        # «включить» для подписки, отключённой лимитером.
        logger.info(
            '🔄 Подписка продлена, но остаётся отключённой из панели',
            subscription_id=subscription.id,
            status=subscription.status,
        )
    elif days > 0 and subscription.status in (
        SubscriptionStatus.EXPIRED.value,
        SubscriptionStatus.DISABLED.value,
        SubscriptionStatus.LIMITED.value,
    ):
        previous_status = subscription.status
        subscription.status = SubscriptionStatus.ACTIVE.value
        logger.info(
            '🔄 Статус подписки изменён с на ACTIVE', subscription_id=subscription.id, previous_status=previous_status
        )
    elif days > 0 and subscription.status == SubscriptionStatus.TRIAL.value:
        subscription.status = SubscriptionStatus.ACTIVE.value
        logger.info('🔄 Статус подписки изменён с trial на ACTIVE', subscription_id=subscription.id)
    elif days > 0 and subscription.status == SubscriptionStatus.PENDING.value:
        logger.warning('⚠️ Попытка продлить PENDING подписку', subscription_id=subscription.id, days=days)

    # Обновляем параметры тарифа, если переданы
    if tariff_id is not None:
        old_tariff_id = subscription.tariff_id
        if subscription.tariff_id != tariff_id:
            subscription.daily_devices_billing_version = 0
        subscription.tariff_id = tariff_id
        logger.info('📦 Обновлен тариф подписки', old_tariff_id=old_tariff_id, tariff_id=tariff_id)

    if is_trial_conversion:
        subscription.is_trial = False
        subscription._converted_from_trial = True
        apply_trial_conversion_defaults(subscription)
        logger.info('🎓 Подписка конвертирована из триала в платную', subscription_id=subscription.id)
        # The paid quota must not inherit usage from the trial, regardless of
        # the ordinary renewal/switch reset toggles. Bonuses never enter here.
        reset_used_traffic = True
        subscription.traffic_used_gb = 0.0

    if traffic_limit_gb is not None:
        old_traffic = subscription.traffic_limit_gb
        # Сброс использованного трафика: при смене тарифа — по настройке, при продлении — всегда;
        # вызывающий, который сам решает про панель, передаёт своё решение.
        if reset_used_traffic is not None:
            if reset_used_traffic:
                subscription.traffic_used_gb = 0.0
        elif is_tariff_change:
            if settings.RESET_TRAFFIC_ON_TARIFF_SWITCH:
                subscription.traffic_used_gb = 0.0
        else:
            subscription.traffic_used_gb = 0.0

        if is_tariff_change or was_expired:
            # Базовый лимит обновляется (новый тариф или подписка истекала). Истёкшие
            # TrafficPurchase убираем, ЕЩЁ АКТИВНЫЕ — сохраняем: их купили отдельно
            # за деньги, у них собственный срок жизни. Раньше тут был хардкод DELETE
            # ВСЕХ пакетов — отсюда юзерский баг «трафик слетел после продления».
            purchased, new_total = await _apply_base_limit_preserving_active_purchases(
                db,
                subscription,
                traffic_limit_gb,
                now=current_time,
                defer_expired_drop=(
                    subscription.tariff_id is not None
                    and not is_tariff_change
                    and reset_used_traffic is False
                    and not was_trial
                ),
            )
            reason = 'смена тарифа' if is_tariff_change else 'подписка была истёкшей'
            logger.info(
                '📊 Обновлен лимит трафика (активные докупки сохранены)',
                old_traffic=old_traffic,
                new_total=new_total,
                preserved_purchased=purchased,
                reason=reason,
            )
            _housekeeping_done = True
        else:
            # Подписка активна, тот же тариф — сохраняем докупленный трафик.
            # Также проводим housekeeping: истёкшие TrafficPurchase удаляются,
            # purchased_traffic_gb пересчитывается из активных.
            purchased, new_total = await _apply_base_limit_preserving_active_purchases(
                db,
                subscription,
                traffic_limit_gb,
                now=current_time,
                defer_expired_drop=(
                    subscription.tariff_id is not None
                    and not is_tariff_change
                    and reset_used_traffic is False
                    and not was_trial
                ),
            )
            logger.info(
                '📊 Обновлен лимит трафика (активные докупки сохранены)',
                old_traffic=old_traffic,
                new_total=new_total,
                preserved_purchased=purchased,
            )
            _housekeeping_done = True
    elif settings.RESET_TRAFFIC_ON_PAYMENT:
        subscription.traffic_used_gb = 0.0
        if subscription.tariff_id is None or was_expired:
            # Истекают только истёкшие пакеты, активные сохраняются.
            # Раньше тут был хардкод DELETE всех TrafficPurchase — отсюда жалобы
            # «при продлении докупленный трафик слетел».
            # Базу решает тариф подписки, если он есть (см. _resolve_base_traffic_limit):
            # раньше сюда попадала и истёкшая ТАРИФНАЯ подписка, а базу ей считали
            # по правилам классического режима — из FIXED_TRAFFIC_LIMIT_GB, и при нуле
            # там человек после продления получал безлимит вместо лимита тарифа.
            base_limit = await _resolve_base_traffic_limit(db, subscription)
            purchased, _ = await _apply_base_limit_preserving_active_purchases(
                db, subscription, base_limit, now=current_time
            )
            logger.info(
                '🔄 Сброс использованного трафика; активные докупки сохранены',
                was_expired=was_expired,
                tariff_id=subscription.tariff_id,
                base_limit=base_limit,
                preserved_purchased=purchased,
            )
            _housekeeping_done = True
        else:
            # Активная подписка в режиме тарифов — сохраняем purchased_traffic_gb и traffic_reset_at
            logger.info('🔄 Сбрасываем использованный трафик, докупленный сохранен (режим тарифов)')

    if device_limit is not None:
        old_devices = subscription.device_limit
        subscription.device_limit = device_limit
        logger.info('📱 Обновлен лимит устройств', old_devices=old_devices, device_limit=device_limit)

    if connected_squads is not None:
        # Не перезаписываем существующие сквады пустым списком
        if connected_squads or not subscription.connected_squads or is_trial_conversion:
            old_squads = subscription.connected_squads
            subscription.connected_squads = connected_squads
            logger.info('🌍 Обновлены сквады', old_squads=old_squads, connected_squads=connected_squads)
        else:
            logger.warning(
                '⚠️ Попытка перезаписать сквады пустым списком, сохраняем текущие',
                subscription_id=subscription.id,
                current_squads=subscription.connected_squads,
            )

    # Обработка daily полей при смене тарифа
    if is_tariff_change and tariff_id is not None:
        # Получаем информацию о новом тарифе для проверки is_daily
        from app.database.crud.tariff import get_tariff_by_id

        new_tariff = await get_tariff_by_id(db, tariff_id)
        old_was_daily = (
            getattr(subscription, 'is_daily_paused', False)
            or getattr(subscription, 'last_daily_charge_at', None) is not None
        )

        if new_tariff and getattr(new_tariff, 'is_daily', False):
            # Переход на суточный тариф - сбрасываем флаги
            subscription.is_daily_paused = False
            subscription.last_daily_charge_at = None  # Будет установлено при первом списании
            if previous_tariff_id is not None:
                from app.utils.subscription_utils import daily_devices_billing_version_after_switch

                subscription.daily_devices_billing_version = daily_devices_billing_version_after_switch(
                    new_tariff, subscription.device_limit
                )
            logger.info('🔄 Переход на суточный тариф: сброшены daily флаги')
        elif old_was_daily:
            # Переход с суточного на обычный тариф - очищаем daily поля
            subscription.is_daily_paused = False
            subscription.last_daily_charge_at = None
            logger.info('🔄 Переход с суточного тарифа: очищены daily флаги')

    # В режиме fixed_with_topup при продлении базовый лимит возвращаем к
    # fixed_limit, но активные TrafficPurchase сохраняем (накопительно).
    # Раньше здесь был хардкод DELETE всех пакетов — это самая частая причина
    # репорта «трафик слетел». Теперь fixed_limit = base, активные докупки
    # суммируются поверх через helper, инвариант сохраняется.
    if traffic_limit_gb is None and settings.is_traffic_fixed() and days > 0 and subscription.tariff_id is None:
        fixed_limit = settings.get_fixed_traffic_limit()
        old_limit = subscription.traffic_limit_gb
        old_purchased = subscription.purchased_traffic_gb or 0
        expected_total = fixed_limit + old_purchased
        # Триггерим пересчёт только если состояние реально устарело (нужен
        # housekeeping истёкших пакетов или base сменился).
        if subscription.traffic_limit_gb != expected_total or old_purchased > 0:
            purchased, new_total = await _apply_base_limit_preserving_active_purchases(
                db, subscription, fixed_limit, now=current_time
            )
            logger.info(
                '🔄 Продление в fixed_with_topup: base + активные докупки',
                old_limit=old_limit,
                fixed_base=fixed_limit,
                preserved_purchased=purchased,
                new_total=new_total,
            )
            _housekeeping_done = True

    # Fallback housekeeping: для путей renewal в multi-tariff (например,
    # SubscriptionRenewalService) ни одна из веток выше не сработала, но просрочка
    # пакетов всё равно копится. Здесь подчищаем истёкшие TrafficPurchase и
    # приводим инвариант `total = base + purchased` к реальности.
    #
    # Ошибки не глотаем: helper мог частично применить изменения, и тихий swallow
    # привёл бы к коммиту половинного состояния. Пробрасываем — caller откатит.
    if days > 0 and not _housekeeping_done:
        await _housekeep_expired_purchases(db, subscription, now=current_time)

    if days > 0:
        subscription.pending_panel_expire_at = subscription.end_date
    subscription.updated_at = current_time

    # Only a caller's explicit paid/reset decision creates an entitlement.
    # Bonus/promocode/day-only callers leave the default None, even when the
    # global payment-reset setting is enabled. Persist before either commit mode.
    requested_base_reset = reset_used_traffic is True or (reset_used_traffic is None and paid_traffic_reset is True)
    current_base_gb = max(0, (subscription.traffic_limit_gb or 0) - (subscription.purchased_traffic_gb or 0))
    account_suspended = False
    if getattr(subscription, 'traffic_accounting_mode', None) == 'managed':
        from app.database.models import TrafficAccountingState

        account_suspended = (
            await db.scalar(
                select(TrafficAccountingState.phase).where(TrafficAccountingState.subscription_id == subscription.id)
            )
            == 'suspended'
        )
    if days > 0 and paid_period and not account_suspended:
        from app.services.traffic_paid_period import align_managed_paid_period_refresh

        await align_managed_paid_period_refresh(db, subscription, now=current_time)
    # None means a day-only bonus, False an explicit paid extension without
    # reset, True a paid reset. Bonus days cannot re-arm a retired zero limit.
    rearm_suspended = account_suspended and days > 0 and paid_traffic_reset is not None
    if (
        rearm_suspended
        or requested_base_reset
        or is_tariff_change
        or current_base_gb != original_base_gb
        or (was_trial and not subscription.is_trial)
    ):
        from uuid import uuid4

        from app.services.traffic_base_grant_service import stage_paid_base_grant

        await stage_paid_base_grant(
            db, subscription, operation_key=f'extend:{uuid4().hex}', reset_base=requested_base_reset
        )

    from app.services.traffic_accounting_sync import stage_managed_sync

    if not account_suspended:
        await stage_managed_sync(db, subscription)
    if commit:
        await db.commit()
        await db.refresh(subscription, ['tariff'])
    else:
        await db.flush()

    # Best-effort cleanup: the extension is already committed above. A failure here
    # must not propagate — a caller that wraps extend_subscription in a compensating
    # refund guard would otherwise roll back (a no-op for the committed extension) and
    # refund a subscription that was actually delivered.
    try:
        if commit:
            await clear_notifications(db, subscription.id, commit=True)
        else:
            # Транзакция вызывающего ещё открыта: ошибка запроса прервала бы её
            # целиком (PostgreSQL), и его commit молча стал бы откатом. SAVEPOINT
            # откатывает только эту уборку.
            async with db.begin_nested():
                await clear_notifications(db, subscription.id, commit=False)
    except Exception as clear_err:
        logger.warning('Failed to clear notifications on extend', error=clear_err)
        if commit:
            # A failed internal commit leaves the session in an errored state; reset it
            # so the caller can keep using it (the extension itself is already durable).
            try:
                await db.rollback()
            except Exception as rollback_err:
                logger.debug('Откат сессии после ошибки очистки уведомлений не удался', error=str(rollback_err))

    # Ручное продление (баланс/промокод/бонусные дни админа) при живой привязке
    # Lava: двигаем ближайшее автосписание на добавленные дни, иначе Lava спишет
    # за период, который пользователь уже оплатил другим способом. Наше
    # собственное рекуррентное списание сюда не заходит — оно продлевает через
    # метод модели Subscription.extend_subscription.
    # Только при commit=True: с commit=False вызывающий держит собственную
    # открытую транзакцию, которая ещё может откатиться — сдвигать дату
    # списания на стороне Lava до её коммита нельзя (откатить сдвиг нечем).
    if days > 0 and commit:
        try:
            from app.services.payment.lava import shift_lava_next_charge_after_manual_extension

            await shift_lava_next_charge_after_manual_extension(db, subscription.id, days)
        except Exception as lava_err:  # pragma: no cover - хелпер сам best-effort
            logger.warning('Failed to shift Lava next charge on extend', error=lava_err)

    # Kill other trial subscriptions if this extension converts trial to paid
    if not subscription.is_trial and days > 0:
        try:
            if commit:
                killed = await deactivate_user_trial_subscriptions(
                    db, subscription.user_id, exclude_subscription_id=subscription.id
                )
            else:
                async with db.begin_nested():
                    killed = await deactivate_user_trial_subscriptions(
                        db, subscription.user_id, exclude_subscription_id=subscription.id
                    )
            if killed:
                logger.info(
                    'Deactivated trial subscriptions on extend',
                    user_id=subscription.user_id,
                    killed_count=len(killed),
                )
        except Exception as trial_err:
            logger.warning('Failed to deactivate trials on extend', error=trial_err)

    logger.info('✅ Подписка продлена', end_date=subscription.end_date)
    logger.info('📊 Новые параметры подписки', status=subscription.status, end_date=subscription.end_date)

    return subscription


async def add_subscription_devices(db: AsyncSession, subscription: Subscription, devices: int) -> Subscription:
    # Lock subscription to prevent concurrent modifications
    locked_result = await db.execute(
        select(Subscription)
        .where(Subscription.id == subscription.id)
        .options(selectinload(Subscription.tariff))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    subscription = locked_result.scalar_one()

    # Check max device limit
    max_devices = settings.MAX_DEVICES_LIMIT
    new_limit = (subscription.device_limit or 1) + devices
    if max_devices > 0 and new_limit > max_devices:
        logger.warning(
            '📱 Попытка превысить лимит устройств',
            user_id=subscription.user_id,
            current=subscription.device_limit,
            requested=devices,
            max_devices=max_devices,
        )
        new_limit = max_devices

    # Check tariff max device limit
    tariff_max = subscription.tariff.max_device_limit if subscription.tariff else None
    if tariff_max is not None and tariff_max > 0 and new_limit > tariff_max:
        logger.warning(
            '📱 Попытка превысить лимит устройств тарифа',
            user_id=subscription.user_id,
            current=subscription.device_limit,
            requested=devices,
            tariff_max_devices=tariff_max,
        )
        new_limit = tariff_max

    if subscription.device_limit != new_limit:
        from app.services.cispay_recurrent_guard import stage_cispay_cancellation

        await stage_cispay_cancellation(db, subscription.id, reason='price_changed')
    subscription.device_limit = new_limit
    subscription.updated_at = datetime.now(UTC)

    await db.commit()
    await db.refresh(subscription)

    logger.info('📱 К подписке пользователя добавлено устройств', user_id=subscription.user_id, devices=devices)

    # Доп. устройства меняют цену продления — привязка провайдерского
    # автопродления с прежней суммой перестала её покрывать.
    from app.services.recurrent_amount import sync_recurrent_bindings_after_price_change

    await sync_recurrent_bindings_after_price_change(db, subscription.id)

    return subscription


async def add_subscription_squad(db: AsyncSession, subscription: Subscription, squad_uuid: str) -> Subscription:
    if squad_uuid not in subscription.connected_squads:
        subscription.connected_squads = subscription.connected_squads + [squad_uuid]
        subscription.updated_at = datetime.now(UTC)

        await db.commit()
        await db.refresh(subscription)

        logger.info('🌍 К подписке пользователя добавлен сквад', user_id=subscription.user_id, squad_uuid=squad_uuid)

    return subscription


async def remove_subscription_squad(db: AsyncSession, subscription: Subscription, squad_uuid: str) -> Subscription:
    if squad_uuid in subscription.connected_squads:
        squads = subscription.connected_squads.copy()
        squads.remove(squad_uuid)
        subscription.connected_squads = squads
        subscription.updated_at = datetime.now(UTC)

        await db.commit()
        await db.refresh(subscription)

        logger.info('🚫 Из подписки пользователя удален сквад', user_id=subscription.user_id, squad_uuid=squad_uuid)

    return subscription


async def decrement_subscription_server_counts(
    db: AsyncSession,
    subscription: Subscription | None,
    *,
    subscription_servers: Iterable[SubscriptionServer] | None = None,
) -> None:
    """Decrease server counters linked to the provided subscription."""

    if not subscription:
        return

    # Save ID before any DB operations that might invalidate the ORM object
    sub_id = subscription.id

    server_ids: set[int] = set()

    if subscription_servers is not None:
        for sub_server in subscription_servers:
            if sub_server and sub_server.server_squad_id is not None:
                server_ids.add(sub_server.server_squad_id)
    else:
        try:
            ids_from_links = await get_subscription_server_ids(db, sub_id)
            server_ids.update(ids_from_links)
        except Exception as error:
            logger.error('⚠️ Не удалось получить серверы подписки для уменьшения счетчика', sub_id=sub_id, error=error)

    connected_squads = list(subscription.connected_squads or [])
    if connected_squads:
        try:
            from app.database.crud.server_squad import get_server_ids_by_uuids

            squad_server_ids = await get_server_ids_by_uuids(db, connected_squads)
            server_ids.update(squad_server_ids)
        except Exception as error:
            logger.error('⚠️ Не удалось сопоставить сквады подписки с серверами', sub_id=sub_id, error=error)

    if not server_ids:
        return

    try:
        from app.database.crud.server_squad import remove_user_from_servers

        # Use savepoint so StaleDataError rollback doesn't affect the parent transaction
        async with db.begin_nested():
            await remove_user_from_servers(db, list(server_ids))
    except StaleDataError:
        logger.warning(
            '⚠️ Подписка уже удалена (StaleDataError), пропускаем декремент серверов',
            sub_id=sub_id,
            list=list(server_ids),
        )
    except Exception as error:
        logger.error(
            '⚠️ Ошибка уменьшения счетчика пользователей серверов для подписки',
            list=list(server_ids),
            sub_id=sub_id,
            error=error,
        )


_AUTOPAY_PERIOD_UNSET = object()


async def update_subscription_autopay(
    db: AsyncSession,
    subscription: Subscription,
    enabled: bool,
    days_before: int | None = None,
    period_days: int | object | None = _AUTOPAY_PERIOD_UNSET,
) -> Subscription:
    subscription.autopay_enabled = enabled
    if days_before is not None:
        subscription.autopay_days_before = days_before
    # Sentinel lets callers distinguish "don't touch" (default) from
    # "clear to NULL/default" (explicit None).
    if period_days is not _AUTOPAY_PERIOD_UNSET:
        subscription.autopay_period_days = period_days  # type: ignore[assignment]
    subscription.updated_at = datetime.now(UTC)

    await db.commit()
    await db.refresh(subscription)

    if enabled:
        # Взаимоисключение движков продления ЦЕНТРАЛИЗОВАНО здесь: включение
        # balance-autopay отменяет активное СБП-автопродление Platega. Точечные
        # вызовы на отдельных поверхностях (бот/кабинет) пропускали новые точки
        # включения (миниапп, админ-тоглы) — и юзер платил дважды за цикл.
        try:
            from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
            from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe
            from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

            await cancel_platega_recurring_for_subscription_safe(db, subscription.id)
            await cancel_lava_recurring_for_subscription_safe(db, subscription.id)
            await cancel_cashera_recurring_for_subscription_safe(db, subscription.id)
        except Exception as platega_error:  # pragma: no cover - хелпер сам best-effort
            logger.warning(
                'Не удалось отменить СБП-автопродление при включении автоплатежа',
                subscription_id=getattr(subscription, 'id', None),
                error=str(platega_error),
            )

    status = 'включен' if enabled else 'выключен'
    logger.info('💳 Автоплатеж для подписки пользователя', user_id=subscription.user_id, status=status)
    return subscription


async def deactivate_subscription(
    db: AsyncSession,
    subscription: Subscription,
    *,
    commit: bool = True,
    channel_pause: bool = False,
    panel_disable: bool = False,
) -> Subscription:
    """Отключить подписку.

    ``channel_pause=True`` — только для паузы за выход из обязательного канала:
    такую паузу (и только её) снимает возвращение в канал. Любое другое
    отключение метку паузы стирает, даже если подписка уже была DISABLED, —
    иначе реподписка сняла бы отключение админа или панели.

    ``panel_disable=True`` — подписку отключили в панели (лимитер устройств, админ
    в панели), а бот только узнал об этом. Такое отключение бот сам не снимает
    (см. ``Subscription.panel_disabled_at``).
    """
    now = datetime.now(UTC)
    if panel_disable:
        subscription.panel_disabled_at = now
    subscription.status = SubscriptionStatus.DISABLED.value
    subscription.channel_paused_at = now if channel_pause else None
    subscription.updated_at = now

    if commit:
        await db.commit()
        await db.refresh(subscription)

    logger.info('❌ Подписка пользователя деактивирована', user_id=subscription.user_id)
    return subscription


async def reset_subscription(db: AsyncSession, subscription: Subscription, *, commit: bool = True) -> Subscription:
    """Полностью обнулить подписку «как будто пользователь её не оформлял», НЕ удаляя
    пользователя из БД (тикеты и аккаунт сохраняются).

    Снимает накопленные дни (в т.ч. наспамленные на бесплатном тарифе), сбрасывает
    трафик и доступ к серверам, помечает подписку DISABLED. Доступ в панели RemnaWave
    снимается вызывающей стороной (``disable_remnawave_user``). После этого пользователь
    может купить тариф с нуля и сам выбрать срок.
    """
    now = datetime.now(UTC)
    subscription.status = SubscriptionStatus.DISABLED.value
    subscription.channel_paused_at = None  # отключение админа, а не пауза за канал
    subscription.end_date = now  # обнуляем срок — наспамленные дни больше не переносятся
    subscription.connected_squads = []
    subscription.traffic_used_gb = 0.0
    subscription.autopay_enabled = False  # не списывать за обнулённую подписку
    subscription.updated_at = now

    if commit:
        await db.commit()
        await db.refresh(subscription)

    logger.info(
        '🧹 Подписка обнулена администратором (пользователь и тикеты сохранены)',
        subscription_id=subscription.id,
        user_id=subscription.user_id,
    )
    return subscription


async def reactivate_subscription(db: AsyncSession, subscription: Subscription, *, commit: bool = True) -> Subscription:
    """Реактивация подписки (например, после повторной подписки на канал или докупки трафика).

    Активирует если подписка была DISABLED или EXPIRED и ещё не истекла по времени.
    Не логирует если реактивация не требуется.
    """
    # A managed quota disable is LIMITED. DISABLED belongs to an administrator
    # or another policy and must never be lifted by buying an allowance.
    if (
        getattr(subscription, 'traffic_accounting_mode', None) in ('managed', 'migrating')
        and subscription.status == SubscriptionStatus.DISABLED.value
    ):
        return subscription

    # То же для отключения из панели в любом режиме: снимают его только панель и
    # админ (см. Subscription.panel_disabled_at).
    if getattr(subscription, 'panel_disabled_at', None) is not None:
        logger.info(
            'Реактивация пропущена: подписка отключена из панели',
            subscription_id=subscription.id,
            user_id=subscription.user_id,
        )
        return subscription

    now = datetime.now(UTC)

    # Тихо выходим если реактивация не нужна (уже активна или другой статус)
    reactivatable_statuses = {
        SubscriptionStatus.DISABLED.value,
        SubscriptionStatus.EXPIRED.value,
        SubscriptionStatus.LIMITED.value,
    }
    if subscription.status not in reactivatable_statuses:
        return subscription

    if not subscription.end_date or subscription.end_date <= now:
        return subscription

    old_status = subscription.status
    subscription.status = SubscriptionStatus.ACTIVE.value
    subscription.updated_at = now

    if commit:
        await db.commit()
        await db.refresh(subscription)

    logger.info(
        '✅ Подписка реактивирована',
        subscription_id=subscription.id,
        user_id=subscription.user_id,
        old_status=old_status,
    )

    return subscription


async def get_expiring_subscriptions(db: AsyncSession, days_before: int = 3) -> list[Subscription]:
    from app.database.models import Tariff

    threshold_date = datetime.now(UTC) + timedelta(days=days_before)

    result = await db.execute(
        select(Subscription)
        .join(User, Subscription.user_id == User.id)
        .outerjoin(Tariff, Subscription.tariff_id == Tariff.id)
        .options(selectinload(Subscription.user), selectinload(Subscription.tariff))
        .where(
            and_(
                Subscription.status == SubscriptionStatus.ACTIVE.value,
                User.status == UserStatus.ACTIVE.value,
                Subscription.end_date <= threshold_date,
                Subscription.end_date > datetime.now(UTC),
                # Не включаем активные суточные подписки — у них end_date всегда +24ч
                ~and_(
                    Tariff.is_daily.is_(True),
                    Subscription.is_daily_paused.is_(False),
                ),
            )
        )
    )
    return result.scalars().all()


async def get_expired_subscriptions(db: AsyncSession) -> list[Subscription]:
    from app.database.models import Tariff

    result = await db.execute(
        select(Subscription)
        .join(User, Subscription.user_id == User.id)
        .outerjoin(Tariff, Subscription.tariff_id == Tariff.id)
        .options(selectinload(Subscription.user), selectinload(Subscription.tariff))
        .where(
            and_(
                Subscription.status == SubscriptionStatus.ACTIVE.value,
                User.status == UserStatus.ACTIVE.value,
                Subscription.end_date <= datetime.now(UTC),
                # Не трогаем активные суточные подписки — ими управляет DailySubscriptionService
                ~and_(
                    Tariff.is_daily.is_(True),
                    Subscription.is_daily_paused.is_(False),
                ),
            )
        )
    )
    return result.scalars().all()


async def get_subscriptions_for_autopay(db: AsyncSession) -> list[Subscription]:
    current_time = datetime.now(UTC)

    result = await db.execute(
        select(Subscription)
        .join(User, Subscription.user_id == User.id)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(
            and_(
                Subscription.status == SubscriptionStatus.ACTIVE.value,
                User.status == UserStatus.ACTIVE.value,
                Subscription.autopay_enabled == True,
                Subscription.is_trial == False,
            )
        )
    )
    all_autopay_subscriptions = result.scalars().all()

    ready_for_autopay = []
    for subscription in all_autopay_subscriptions:
        # Суточные подписки имеют свой механизм продления (DailySubscriptionService),
        # глобальный autopay на них не распространяется
        if subscription.tariff and getattr(subscription.tariff, 'is_daily', False):
            continue

        if subscription.end_date > current_time and ends_within_days(
            subscription.end_date, subscription.autopay_days_before, current_time
        ):
            ready_for_autopay.append(subscription)

    return ready_for_autopay


async def get_subscriptions_statistics(db: AsyncSession) -> dict:
    total_result = await db.execute(select(func.count(Subscription.id)))
    total_subscriptions = total_result.scalar()

    active_result = await db.execute(
        select(func.count(Subscription.id)).where(Subscription.status == SubscriptionStatus.ACTIVE.value)
    )
    active_subscriptions = active_result.scalar()

    trial_result = await db.execute(
        select(func.count(Subscription.id)).where(
            and_(Subscription.is_trial == True, Subscription.status == SubscriptionStatus.ACTIVE.value)
        )
    )
    trial_subscriptions = trial_result.scalar()

    paid_subscriptions = active_subscriptions - trial_subscriptions

    now = datetime.now(UTC)
    today_start = local_day_start(now)
    week_ago = today_start - timedelta(days=7)
    month_ago = today_start - timedelta(days=30)

    today_result = await db.execute(
        select(func.count(Transaction.id)).where(
            and_(
                Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value,
                Transaction.is_completed.is_(True),
                Transaction.created_at >= today_start,
            )
        )
    )
    purchased_today = today_result.scalar() or 0

    week_result = await db.execute(
        select(func.count(Transaction.id)).where(
            and_(
                Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value,
                Transaction.is_completed.is_(True),
                Transaction.created_at >= week_ago,
            )
        )
    )
    purchased_week = week_result.scalar() or 0

    month_result = await db.execute(
        select(func.count(Transaction.id)).where(
            and_(
                Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value,
                Transaction.is_completed.is_(True),
                Transaction.created_at >= month_ago,
            )
        )
    )
    purchased_month = month_result.scalar() or 0

    try:
        from app.database.crud.subscription_conversion import get_conversion_statistics

        conversion_stats = await get_conversion_statistics(db)

        trial_to_paid_conversion = conversion_stats.get('conversion_rate', 0)
        renewals_count = conversion_stats.get('month_conversions', 0)

        logger.info('📊 Статистика конверсии из таблицы conversions:')
        logger.info('Общее количество конверсий', get=conversion_stats.get('total_conversions', 0))
        logger.info('Процент конверсии', trial_to_paid_conversion=trial_to_paid_conversion)
        logger.info('Конверсий за месяц', renewals_count=renewals_count)

    except ImportError:
        logger.warning('⚠️ Таблица subscription_conversions не найдена, используем старую логику')

        users_with_paid_result = await db.execute(
            select(func.count(User.id)).where(User.has_had_paid_subscription == True)
        )
        users_with_paid = users_with_paid_result.scalar()

        total_users_result = await db.execute(select(func.count(User.id)))
        total_users = total_users_result.scalar()

        if total_users > 0:
            trial_to_paid_conversion = round((users_with_paid / total_users) * 100, 1)
        else:
            trial_to_paid_conversion = 0

        renewals_count = 0

    return {
        'total_subscriptions': total_subscriptions,
        'active_subscriptions': active_subscriptions,
        'trial_subscriptions': trial_subscriptions,
        'paid_subscriptions': paid_subscriptions,
        'purchased_today': purchased_today,
        'purchased_week': purchased_week,
        'purchased_month': purchased_month,
        'trial_to_paid_conversion': trial_to_paid_conversion,
        'renewals_count': renewals_count,
    }


async def get_trial_statistics(db: AsyncSession) -> dict:
    now = datetime.now(UTC)

    total_trials_result = await db.execute(select(func.count(Subscription.id)).where(Subscription.is_trial.is_(True)))
    total_trials = total_trials_result.scalar() or 0

    active_trials_result = await db.execute(
        select(func.count(Subscription.id)).where(
            Subscription.is_trial.is_(True),
            Subscription.end_date > now,
            Subscription.status.in_([SubscriptionStatus.TRIAL.value, SubscriptionStatus.ACTIVE.value]),
        )
    )
    active_trials = active_trials_result.scalar() or 0

    resettable_trials_result = await db.execute(
        select(func.count(Subscription.id))
        .join(User, Subscription.user_id == User.id)
        .where(
            Subscription.is_trial.is_(True),
            Subscription.end_date <= now,
            User.has_had_paid_subscription.is_(False),
        )
    )
    resettable_trials = resettable_trials_result.scalar() or 0

    return {
        'used_trials': total_trials,
        'active_trials': active_trials,
        'resettable_trials': resettable_trials,
    }


async def wipe_trial_subscriptions(db: AsyncSession, subscriptions) -> int:
    """Снимает доступ и удаляет переданные триал-подписки — единый код для ботовой
    кнопки «Сбросить триалы» и кабинетного per-user сброса.

    Что делаем с панельным аккаунтом, решает ``REMNAWAVE_USER_DELETE_MODE``: ``delete``
    сносит его, ``disable`` только отключает (аккаунт остаётся жить, и следующая
    покупка/триал включат его же). Раньше режим читался только при полном удалении
    пользователя, и сброс триала удалял аккаунт вопреки настройке.

    Панель-юзер удаляется ПЕРВЫМ, и только при успехе сносится строка в БД. Порядок
    «панель → БД» делает операцию race-safe относительно синка панель→бот: когда удаляем
    строку, панель-юзера уже нет — воскрешать (как is_trial=False) нечего. Удаления в
    панели идут параллельно с ограничением (Semaphore) на ОДНОМ клиенте API (как массовый
    синк) — операция тяжёлая. Подписку, у которой удаление в панели не удалось (транзиент),
    в БД НЕ трогаем (иначе снова orphan + воскрешение) — её подхватит следующий запуск.
    Чистит ссылку на удалённый аккаунт у `User` (в мультитарифе — только совпадающий
    id, аккаунт живой соседней подписки остаётся). НЕ коммитит — это делает
    вызывающий; исключение — когда НИ ОДНО панельное удаление не удалось: тогда в БД
    мутировать нечего и транзакция откатывается, чтобы снять grace-локи pre-delete
    guard'а (не вызывайте с несохранёнными изменениями в сессии). Возвращает число
    реально удалённых подписок.
    """
    if not subscriptions:
        return 0

    from app.services.grace_access_runtime import ensure_no_open_grace_for_subscriptions

    await ensure_no_open_grace_for_subscriptions(
        db,
        tuple(int(subscription.id) for subscription in subscriptions),
    )

    import asyncio

    from sqlalchemy import update

    from app.external.remnawave_api import RemnaWaveInvalidUserIdError
    from app.services.subscription_service import SubscriptionService

    is_multi = settings.is_multi_tariff_enabled()
    delete_panel_user = settings.get_remnawave_user_delete_mode() == 'delete'
    service = SubscriptionService()
    # subscription.id → id удалённого в панели аккаунта: в мультитарифе по нему
    # стирается ссылка у человека (см. конец функции).
    deleted_panel_ids: dict[int, int] = {}

    if service.is_configured:
        semaphore = asyncio.Semaphore(5)

        async with service.get_api_client() as api:

            async def _delete_panel_user(subscription) -> bool:
                panel_user_id = (
                    subscription.remnawave_id
                    if is_multi
                    else (subscription.user.remnawave_id if subscription.user else None)
                )
                if not panel_user_id:
                    # Отличаем «панельного юзера никогда не было» от «числовой id
                    # ещё не проставлен бэкфилом». Во втором случае удалить
                    # локальную строку значит осиротить ЖИВОЙ панельный аккаунт:
                    # он останется ACTIVE и продолжит занимать лицензию, а связи
                    # с ботом уже не будет. Отличить может только сама панель —
                    # гадать нельзя: строка с shortUuid, которого панель не знает,
                    # иначе блокировала бы сброс триала навсегда (бэкфил такую
                    # тоже не разрешает — по построению).
                    stale_short_uuid = (subscription.remnawave_short_uuid or '').strip()
                    if not stale_short_uuid:
                        return True  # в панели нечего удалять
                    async with semaphore:
                        try:
                            adopted = await api.get_user_by_short_uuid(stale_short_uuid)
                        except Exception as error:
                            logger.error(
                                'Не удалось проверить short_uuid в панели — триал не сбрасываем',
                                subscription_id=subscription.id,
                                remnawave_short_uuid=stale_short_uuid,
                                error=error,
                            )
                            return False
                    if adopted is None:
                        return True  # панель этого shortUuid не знает — удалять нечего
                    panel_user_id = adopted.id
                async with semaphore:
                    try:
                        if delete_panel_user:
                            await api.delete_user(panel_user_id)
                            deleted_panel_ids[subscription.id] = panel_user_id
                        else:
                            await api.disable_user(panel_user_id)
                        return True
                    except RemnaWaveInvalidUserIdError as error:
                        # Битая ссылка в БД, а не «панель-юзера нет»: удалять по такому
                        # идентификатору нечего, но и строку сносить нельзя — иначе можно
                        # осиротить живого панельного юзера. Оставляем на разбор оператору.
                        logger.error(
                            'Непригодный идентификатор панель-юзера при сбросе триала',
                            panel_user_id=panel_user_id,
                            subscription_id=subscription.id,
                            error=error,
                        )
                        return False
                    except Exception as error:
                        msg = str(error).lower()
                        if 'not found' in msg or 'not exist' in msg or 'already disabled' in msg:
                            if delete_panel_user:
                                deleted_panel_ids[subscription.id] = panel_user_id
                            return True  # уже удалён/отключён — считаем успехом
                        logger.error(
                            'Не удалось снять панель-юзера при сбросе триала',
                            panel_user_id=panel_user_id,
                            subscription_id=subscription.id,
                            delete_mode=settings.get_remnawave_user_delete_mode(),
                            error=error,
                        )
                        return False

            panel_results = await asyncio.gather(
                *(_delete_panel_user(subscription) for subscription in subscriptions),
                return_exceptions=True,
            )

        to_reset = [sub for sub, ok in zip(subscriptions, panel_results, strict=False) if ok is True]
    else:
        # Панель не настроена — orphan'ить нечего, чистим только БД.
        to_reset = list(subscriptions)

    if not to_reset:
        # Release the pre-delete transaction lock when every external delete
        # failed and there is intentionally nothing to mutate in the database.
        await db.rollback()
        return 0

    for subscription in to_reset:
        try:
            await decrement_subscription_server_counts(db, subscription)
        except Exception as error:  # pragma: no cover - defensive logging
            logger.error(
                'Не удалось обновить счётчики серверов при сбросе триала', subscription_id=subscription.id, error=error
            )

    subscription_ids = [subscription.id for subscription in to_reset]
    subscription_users = {subscription.id: subscription.user_id for subscription in to_reset}

    try:
        await db.execute(delete(SubscriptionServer).where(SubscriptionServer.subscription_id.in_(subscription_ids)))
    except Exception as error:  # pragma: no cover - defensive logging
        logger.error('Ошибка удаления серверных связей триалов', subscription_ids=subscription_ids, error=error)
        raise

    await db.execute(delete(Subscription).where(Subscription.id.in_(subscription_ids)))

    # Это сброс триала: отметку «триал получен» снимаем вместе со строкой, иначе
    # кнопка «Сбросить триалы» перестала бы открывать триал заново.
    await db.execute(update(User).where(User.id.in_(list(set(subscription_users.values())))).values(trial_used_at=None))

    # single-tariff: панель-юзер на уровне пользователя — чистим устаревшую панельную
    # идентичность, чтобы синк по ней ничего не восстанавливал. Историческую колонку
    # remnawave_uuid обнуляем заодно: панель-юзера больше нет, и её единственный
    # оставшийся потребитель — one-shot бэкфил, который иначе попробует её разрезолвить.
    # В режиме disable аккаунт остался жив: связь с ним стирать нельзя, иначе следующая
    # покупка заведёт рядом дубль вместо того, чтобы включить отключённый аккаунт.
    if not is_multi and delete_panel_user:
        user_ids = list({subscription.user_id for subscription in to_reset})
        await db.execute(update(User).where(User.id.in_(user_ids)).values(remnawave_id=None, remnawave_uuid=None))
    elif is_multi:
        # Мультитариф: первый аккаунт записан и человеку. Оставить там id удалённого
        # аккаунта — отдать его следующей покупке (should_create_panel_account привяжет
        # «свободный аккаунт человека» к новой строке → «User not found» каскадом).
        # Стираем только совпадающий id: аккаунт живой соседней подписки не трогаем.
        for subscription_id, user_id in subscription_users.items():
            dead_panel_id = deleted_panel_ids.get(subscription_id)
            if dead_panel_id:
                await db.execute(
                    update(User).where(User.id == user_id, User.remnawave_id == dead_panel_id).values(remnawave_id=None)
                )

    return len(to_reset)


async def reset_trials_for_users_without_paid_subscription(db: AsyncSession) -> int:
    """Bulk-сброс истёкших триалов у неплативших (кнопка «Сбросить триалы» в боте).

    Выбирает истёкшие триалы неплативших и делегирует снос в `wipe_trial_subscriptions`
    (общий код с кабинетным per-user сбросом), затем коммитит.
    """
    now = datetime.now(UTC)

    result = await db.execute(
        select(Subscription)
        .options(selectinload(Subscription.user))
        .join(User, Subscription.user_id == User.id)
        .where(
            Subscription.is_trial.is_(True),
            Subscription.end_date <= now,
            User.has_had_paid_subscription.is_(False),
        )
    )

    subscriptions = result.scalars().unique().all()
    if not subscriptions:
        return 0

    reset_count = await wipe_trial_subscriptions(db, subscriptions)

    if reset_count:
        try:
            await db.commit()
        except Exception as error:  # pragma: no cover - defensive logging
            await db.rollback()
            logger.error('Ошибка сохранения сброса триалов', error=error)
            raise

    logger.info('♻️ Сброшено триальных подписок (удалены из панели)', reset_count=reset_count)
    return reset_count


async def update_subscription_usage(db: AsyncSession, subscription: Subscription, used_gb: float) -> Subscription:
    subscription.traffic_used_gb = used_gb
    subscription.updated_at = datetime.now(UTC)

    await db.commit()
    await db.refresh(subscription)

    return subscription


async def get_all_subscriptions(db: AsyncSession, page: int = 1, limit: int = 10) -> tuple[list[Subscription], int]:
    count_result = await db.execute(select(func.count(Subscription.id)))
    total_count = count_result.scalar()

    offset = (page - 1) * limit

    result = await db.execute(
        select(Subscription)
        .options(selectinload(Subscription.user), selectinload(Subscription.tariff))
        .order_by(Subscription.created_at.desc())
        .offset(offset)
        .limit(limit)
    )

    subscriptions = result.scalars().all()

    return subscriptions, total_count


async def get_subscriptions_batch(
    db: AsyncSession,
    offset: int = 0,
    limit: int = 500,
) -> list[Subscription]:
    """Получает подписки пачками для синхронизации. Загружает связанных пользователей и тарифы."""
    result = await db.execute(
        select(Subscription)
        .options(selectinload(Subscription.user), selectinload(Subscription.tariff))
        .order_by(Subscription.id)
        .offset(offset)
        .limit(limit)
    )
    return list(result.scalars().all())


async def add_subscription_servers(
    db: AsyncSession, subscription: Subscription, server_squad_ids: list[int], paid_prices: list[int] = None
) -> Subscription:
    await db.refresh(subscription)

    if paid_prices is None:
        now = datetime.now(UTC)
        days_remaining = max(1, math.ceil((subscription.end_date - now).total_seconds() / 86400))
        paid_prices = []

        from app.database.models import ServerSquad

        for server_id in server_squad_ids:
            result = await db.execute(select(ServerSquad.price_kopeks).where(ServerSquad.id == server_id))
            server_price_per_month = result.scalar() or 0
            total_price_for_period = int(server_price_per_month * days_remaining / 30)
            paid_prices.append(total_price_for_period)

    for i, server_id in enumerate(server_squad_ids):
        subscription_server = SubscriptionServer(
            subscription_id=subscription.id,
            server_squad_id=server_id,
            paid_price_kopeks=paid_prices[i] if i < len(paid_prices) else 0,
        )
        db.add(subscription_server)

    await db.commit()
    await db.refresh(subscription)

    logger.info(
        '🌐 К подписке добавлено серверов с ценами',
        subscription_id=subscription.id,
        server_squad_ids_count=len(server_squad_ids),
        paid_prices=paid_prices,
    )
    return subscription


async def get_subscription_server_ids(db: AsyncSession, subscription_id: int) -> list[int]:
    result = await db.execute(
        select(SubscriptionServer.server_squad_id).where(SubscriptionServer.subscription_id == subscription_id)
    )
    return [row[0] for row in result.fetchall()]


async def remove_subscription_servers(db: AsyncSession, subscription_id: int, server_squad_ids: list[int]) -> bool:
    try:
        from sqlalchemy import delete

        from app.database.models import SubscriptionServer

        await db.execute(
            delete(SubscriptionServer).where(
                SubscriptionServer.subscription_id == subscription_id,
                SubscriptionServer.server_squad_id.in_(server_squad_ids),
            )
        )

        await db.commit()
        logger.info('🗑️ Удалены серверы из подписки', server_squad_ids=server_squad_ids, subscription_id=subscription_id)
        return True

    except Exception as e:
        logger.error('Ошибка удаления серверов из подписки', error=e)
        await db.rollback()
        return False


async def expire_subscription(db: AsyncSession, subscription: Subscription) -> Subscription:
    subscription.status = SubscriptionStatus.EXPIRED.value
    subscription.updated_at = datetime.now(UTC)

    await db.commit()
    await db.refresh(subscription)

    logger.info('⏰ Подписка пользователя помечена как истёкшая', user_id=subscription.user_id)
    return subscription


async def expire_subscription_if_still_due(db: AsyncSession, subscription: Subscription) -> bool:
    """Погасить подписку, только если в базе она всё ещё ACTIVE с прошедшей датой.

    Мониторинг решает по объекту, прочитанному чуть раньше; продление, закоммиченное
    между чтением и записью, обычная запись статуса затёрла бы — оплаченная подписка
    стала бы истёкшей. Условие в самом UPDATE делает проверку и запись одним шагом.
    Возвращает, погашена ли подписка этим вызовом.
    """
    now = datetime.now(UTC)
    result = await db.execute(
        update(Subscription)
        .where(
            Subscription.id == subscription.id,
            Subscription.status == SubscriptionStatus.ACTIVE.value,
            Subscription.end_date <= now,
        )
        .values(status=SubscriptionStatus.EXPIRED.value, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    await db.refresh(subscription)
    expired = result.rowcount == 1
    if expired:
        logger.info('⏰ Подписка пользователя помечена как истёкшая', user_id=subscription.user_id)
    return expired


async def check_and_update_subscription_status(db: AsyncSession, subscription: Subscription) -> Subscription:
    current_time = datetime.now(UTC)

    logger.info(
        '🔍 Проверка статуса подписки',
        subscription_id=subscription.id,
        subscription_status=subscription.status,
        format_local_datetime=format_local_datetime(subscription.end_date),
        format_local_datetime_2=format_local_datetime(current_time),
    )

    # Для суточных тарифов с паузой не меняем статус на expired
    # (время "заморожено" пока пользователь на паузе)
    is_daily_paused = getattr(subscription, 'is_daily_paused', False)
    if is_daily_paused:
        logger.info('⏸️ Суточная подписка на паузе, пропускаем проверку истечения', subscription_id=subscription.id)
        return subscription

    # Активные суточные подписки управляются DailySubscriptionService — не экспайрим их тут.
    # end_date у них всего +24ч, и между проверками (30 мин) она может формально истечь.
    # Используем getattr(subscription, 'tariff', None) вместо property is_daily_tariff,
    # т.к. property может вызвать MissingGreenlet при ленивой загрузке в async-контексте.
    tariff = getattr(subscription, 'tariff', None)
    is_active_daily = tariff is not None and getattr(tariff, 'is_daily', False) and not is_daily_paused
    if is_active_daily:
        logger.debug(
            '⏩ Активная суточная подписка — пропускаем проверку истечения (управляет DailySubscriptionService)',
            subscription_id=subscription.id,
        )
        return subscription

    if subscription.status == SubscriptionStatus.ACTIVE.value and subscription.end_date <= current_time:
        # Детальное логирование для отладки проблемы с деактивацией
        time_diff = current_time - subscription.end_date
        logger.warning(
            '⏰ DEACTIVATION: подписка деактивируется в check_and_update_subscription_status',
            subscription_id=subscription.id,
            user_id=subscription.user_id,
            end_date=subscription.end_date,
            current_time=current_time,
            time_diff=time_diff,
        )

        subscription.status = SubscriptionStatus.EXPIRED.value
        subscription.updated_at = current_time

        await db.commit()
        await db.refresh(subscription)

        logger.info("⏰ Статус подписки пользователя изменен на 'expired'", user_id=subscription.user_id)
    elif subscription.status == SubscriptionStatus.PENDING.value:
        logger.info('ℹ️ Проверка PENDING подписки статус остается без изменений', subscription_id=subscription.id)

    return subscription


async def create_subscription_no_commit(
    db: AsyncSession,
    user_id: int,
    status: str = 'trial',
    is_trial: bool = True,
    end_date: datetime = None,
    traffic_limit_gb: int = 10,
    traffic_used_gb: float = 0.0,
    device_limit: int = 1,
    connected_squads: list = None,
    remnawave_short_uuid: str = None,
    subscription_url: str = '',
    subscription_crypto_link: str = '',
    autopay_enabled: bool | None = None,
    autopay_days_before: int | None = None,
) -> Subscription:
    """
    Создает подписку без немедленного коммита для пакетной обработки
    """

    if end_date is None:
        end_date = datetime.now(UTC) + timedelta(days=3)

    if connected_squads is None:
        connected_squads = []

    short_id = await generate_unique_short_id(db)
    subscription = Subscription(
        user_id=user_id,
        status=status,
        is_trial=is_trial,
        end_date=end_date,
        traffic_limit_gb=traffic_limit_gb,
        traffic_used_gb=traffic_used_gb,
        device_limit=device_limit,
        connected_squads=connected_squads,
        remnawave_short_uuid=remnawave_short_uuid,
        remnawave_short_id=short_id,
        subscription_url=subscription_url,
        subscription_crypto_link=subscription_crypto_link,
        autopay_enabled=(settings.is_autopay_enabled_by_default() if autopay_enabled is None else autopay_enabled),
        autopay_days_before=(
            settings.DEFAULT_AUTOPAY_DAYS_BEFORE if autopay_days_before is None else autopay_days_before
        ),
    )

    db.add(subscription)

    # Выполняем flush, чтобы получить присвоенный первичный ключ
    await db.flush()

    # Не коммитим сразу, оставляем для пакетной обработки
    logger.info('✅ Подготовлена подписка для пользователя (ожидает коммита)', user_id=user_id)
    return subscription


async def create_subscription(
    db: AsyncSession,
    user_id: int,
    status: str = 'trial',
    is_trial: bool = True,
    end_date: datetime = None,
    traffic_limit_gb: int = 10,
    traffic_used_gb: float = 0.0,
    device_limit: int = 1,
    connected_squads: list = None,
    remnawave_short_uuid: str = None,
    subscription_url: str = '',
    subscription_crypto_link: str = '',
    autopay_enabled: bool | None = None,
    autopay_days_before: int | None = None,
) -> Subscription:
    if end_date is None:
        end_date = datetime.now(UTC) + timedelta(days=3)

    if connected_squads is None:
        connected_squads = []

    short_id = await generate_unique_short_id(db)
    subscription = Subscription(
        user_id=user_id,
        status=status,
        is_trial=is_trial,
        end_date=end_date,
        traffic_limit_gb=traffic_limit_gb,
        traffic_used_gb=traffic_used_gb,
        device_limit=device_limit,
        connected_squads=connected_squads,
        remnawave_short_uuid=remnawave_short_uuid,
        remnawave_short_id=short_id,
        subscription_url=subscription_url,
        subscription_crypto_link=subscription_crypto_link,
        autopay_enabled=(settings.is_autopay_enabled_by_default() if autopay_enabled is None else autopay_enabled),
        autopay_days_before=(
            settings.DEFAULT_AUTOPAY_DAYS_BEFORE if autopay_days_before is None else autopay_days_before
        ),
    )

    db.add(subscription)
    await db.commit()
    await db.refresh(subscription)

    logger.info('✅ Создана подписка для пользователя', user_id=user_id)
    return subscription


async def create_pending_subscription(
    db: AsyncSession,
    user_id: int,
    duration_days: int,
    traffic_limit_gb: int = 0,
    device_limit: int = 1,
    connected_squads: list[str] = None,
    payment_method: str = 'pending',
    total_price_kopeks: int = 0,
    is_trial: bool = False,
    tariff_id: int | None = None,
) -> Subscription:
    """Creates a pending subscription that will be activated after payment.

    Args:
        is_trial: If True, marks the subscription as a trial subscription.
    """
    trial_label = 'триальная ' if is_trial else ''
    current_time = datetime.now(UTC)
    end_date = current_time + timedelta(days=duration_days)

    if settings.is_multi_tariff_enabled() and tariff_id:
        active_subs = await get_active_subscriptions_by_user_id(db, user_id)
        existing_subscription = next((s for s in active_subs if s.tariff_id == tariff_id), None)
        if not existing_subscription:
            # Also check non-active subs for this tariff
            result = await db.execute(
                select(Subscription)
                .where(
                    Subscription.user_id == user_id,
                    Subscription.tariff_id == tariff_id,
                )
                .order_by(Subscription.created_at.desc())
                .limit(1)
            )
            existing_subscription = result.scalar_one_or_none()
    else:
        existing_subscription = await get_subscription_by_user_id(db, user_id)

    if existing_subscription:
        if (
            existing_subscription.status == SubscriptionStatus.ACTIVE.value
            and existing_subscription.end_date > current_time
        ):
            logger.warning(
                '⚠️ Попытка создать pending подписку для активного пользователя . Возвращаем существующую запись.',
                trial_label=trial_label,
                user_id=user_id,
            )
            return existing_subscription

        existing_subscription.status = SubscriptionStatus.PENDING.value
        existing_subscription.is_trial = is_trial
        existing_subscription.start_date = current_time
        existing_subscription.end_date = end_date
        existing_subscription.traffic_limit_gb = traffic_limit_gb
        existing_subscription.device_limit = device_limit
        existing_subscription.connected_squads = connected_squads or []
        existing_subscription.traffic_used_gb = 0.0
        existing_subscription.updated_at = current_time
        if tariff_id is not None:
            if existing_subscription.tariff_id != tariff_id:
                existing_subscription.daily_devices_billing_version = 0
            existing_subscription.tariff_id = tariff_id

        await db.commit()
        await db.refresh(existing_subscription)

        logger.info(
            '♻️ Обновлена ожидающая подписка',
            trial_label=trial_label,
            user_id=user_id,
            existing_subscription_id=existing_subscription.id,
            payment_method=payment_method,
        )
        return existing_subscription

    short_id = await generate_unique_short_id(db)
    subscription = Subscription(
        user_id=user_id,
        status=SubscriptionStatus.PENDING.value,
        is_trial=is_trial,
        start_date=current_time,
        end_date=end_date,
        traffic_limit_gb=traffic_limit_gb,
        device_limit=device_limit,
        connected_squads=connected_squads or [],
        tariff_id=tariff_id,
        autopay_enabled=settings.is_autopay_enabled_by_default(),
        autopay_days_before=settings.DEFAULT_AUTOPAY_DAYS_BEFORE,
        remnawave_short_id=short_id,
    )

    db.add(subscription)
    await db.commit()
    await db.refresh(subscription)

    logger.info(
        '💳 Создана ожидающая подписка',
        trial_label=trial_label,
        user_id=user_id,
        subscription_id=subscription.id,
        payment_method=payment_method,
    )

    return subscription


async def create_sbp_pending_subscription(
    db: AsyncSession,
    user_id: int,
    tariff: Tariff,
    *,
    device_limit: int | None = None,
    commit: bool = True,
    copy_key: str | None = None,
) -> Subscription:
    """Заготовка подписки под СБП-оформление (покупка через Platega-рекуррент).

    ``copy_key`` — заготовка под копию тарифа, который у человека уже живёт:
    первый чардж сделает её живой, и без ключа она упёрлась бы в частичный индекс.

    Создаётся сразу ИСТЁКШЕЙ (end_date=сейчас): доступ не выдаётся, панель не
    трогается. Первый CONFIRMED-чардж Platega продлит её по каденсу —
    ``extend_subscription`` переводит EXPIRED → ACTIVE (PENDING не подошёл бы:
    его чардж-коллбек не активирует), а синк панели в коллбеке создаст
    panel-юзера. Если юзер так и не подтвердит привязку в банке — остаётся
    безвредная истёкшая запись без доступа.
    """
    if copy_key is not None and not settings.is_multi_tariff_enabled():
        copy_key = None
    await ensure_new_tariff_copy_allowed(db, user_id, copy_key)
    squads = list(tariff.allowed_squads or [])
    if not squads:
        # Пустой allowed_squads = «все серверы» — зеркально покупке с баланса
        # (tariff_purchase.py).
        from app.database.crud.server_squad import get_all_server_squads

        all_servers, _ = await get_all_server_squads(db, available_only=True)
        squads = [s.squad_uuid for s in all_servers if s.squad_uuid]

    now = datetime.now(UTC)
    short_id = await generate_unique_short_id(db)
    subscription = Subscription(
        user_id=user_id,
        status=SubscriptionStatus.EXPIRED.value,
        is_trial=False,
        start_date=now,
        end_date=now,
        traffic_limit_gb=tariff.traffic_limit_gb,
        device_limit=tariff.device_limit if device_limit is None else device_limit,
        connected_squads=squads,
        tariff_id=tariff.id,
        autopay_enabled=False,
        autopay_days_before=settings.DEFAULT_AUTOPAY_DAYS_BEFORE,
        remnawave_short_id=short_id,
        copy_key=copy_key,
    )

    db.add(subscription)
    if commit:
        await db.commit()
        await db.refresh(subscription)
    else:
        await db.flush()

    logger.info(
        '⚡ Создана СБП-заготовка подписки (активируется первым списанием)',
        user_id=user_id,
        subscription_id=subscription.id,
        tariff_id=tariff.id,
    )
    return subscription


# Обратная совместимость: алиас для триальной подписки
async def create_pending_trial_subscription(
    db: AsyncSession,
    user_id: int,
    duration_days: int,
    traffic_limit_gb: int = 0,
    device_limit: int = 1,
    connected_squads: list[str] = None,
    payment_method: str = 'pending',
    total_price_kopeks: int = 0,
    tariff_id: int | None = None,
) -> Subscription:
    """Creates a pending trial subscription. Wrapper for create_pending_subscription with is_trial=True."""
    return await create_pending_subscription(
        db=db,
        user_id=user_id,
        duration_days=duration_days,
        traffic_limit_gb=traffic_limit_gb,
        device_limit=device_limit,
        connected_squads=connected_squads,
        payment_method=payment_method,
        total_price_kopeks=total_price_kopeks,
        is_trial=True,
        tariff_id=tariff_id,
    )


async def activate_pending_subscription(
    db: AsyncSession,
    user_id: int,
    period_days: int = None,
    subscription_id: int | None = None,
) -> Subscription | None:
    """Активирует pending подписку пользователя, меняя её статус на ACTIVE."""
    logger.info(
        'Активация pending подписки: пользователь период дней',
        user_id=user_id,
        period_days=period_days,
        subscription_id=subscription_id,
    )

    # Находим pending подписку пользователя (последнюю созданную при наличии нескольких)
    conditions = [
        Subscription.user_id == user_id,
        Subscription.status == SubscriptionStatus.PENDING.value,
    ]
    if subscription_id is not None:
        conditions.append(Subscription.id == subscription_id)

    result = await db.execute(
        select(Subscription).where(and_(*conditions)).order_by(Subscription.created_at.desc()).limit(1)
    )
    pending_subscription = result.scalar_one_or_none()

    if not pending_subscription:
        logger.warning('Не найдена pending подписка для пользователя', user_id=user_id)
        return None

    logger.info(
        'Найдена pending подписка для пользователя статус',
        pending_subscription_id=pending_subscription.id,
        user_id=user_id,
        status=pending_subscription.status,
    )

    if pending_subscription.is_trial:
        await _lock_and_mark_paid_trial(db, user_id, pending_subscription.id)

    # Обновляем статус подписки на ACTIVE
    current_time = datetime.now(UTC)
    pending_subscription.status = SubscriptionStatus.ACTIVE.value

    # Если указан период, обновляем дату окончания
    if period_days is not None:
        effective_start = pending_subscription.start_date or current_time
        effective_start = max(effective_start, current_time)
        pending_subscription.end_date = effective_start + timedelta(days=period_days)
        if period_days > 0 and not pending_subscription.is_trial:
            pending_subscription.last_purchased_period_days = period_days

    # Обновляем дату начала, если она не установлена или в прошлом
    if not pending_subscription.start_date or pending_subscription.start_date < current_time:
        pending_subscription.start_date = current_time
    from app.services.traffic_paid_period import restart_paid_period

    restart_paid_period(pending_subscription, now=pending_subscription.start_date)

    pending_subscription.pending_panel_expire_at = pending_subscription.end_date
    await db.commit()
    await db.refresh(pending_subscription)

    logger.info(
        'Подписка пользователя активирована, ID', user_id=user_id, pending_subscription_id=pending_subscription.id
    )

    return pending_subscription


async def activate_pending_trial_subscription(
    db: AsyncSession,
    subscription_id: int,
    user_id: int,
) -> Subscription | None:
    """Активирует pending триальную подписку по её ID после оплаты."""
    logger.info(
        'Активация pending триальной подписки',
        subscription_id=subscription_id,
        user_id=user_id,
    )

    # Находим pending подписку по ID
    result = await db.execute(
        select(Subscription).where(
            and_(
                Subscription.id == subscription_id,
                Subscription.user_id == user_id,
                Subscription.status == SubscriptionStatus.PENDING.value,
                Subscription.is_trial == True,
            )
        )
    )
    pending_subscription = result.scalar_one_or_none()

    if not pending_subscription:
        logger.warning(
            'Не найдена pending триальная подписка для пользователя', subscription_id=subscription_id, user_id=user_id
        )
        return None

    logger.info(
        'Найдена pending триальная подписка статус',
        pending_subscription_id=pending_subscription.id,
        status=pending_subscription.status,
    )

    await _lock_and_mark_paid_trial(db, user_id, pending_subscription.id)
    if pending_subscription.status != SubscriptionStatus.PENDING.value:
        # Пока ждали блокировку, ту же подписку активировал параллельный вебхук.
        logger.warning(
            'Триальная подписка уже активирована параллельно', subscription_id=subscription_id, user_id=user_id
        )
        return None

    # Обновляем статус подписки на ACTIVE
    current_time = datetime.now(UTC)
    pending_subscription.status = SubscriptionStatus.ACTIVE.value

    # Обновляем даты
    if not pending_subscription.start_date or pending_subscription.start_date < current_time:
        pending_subscription.start_date = current_time

    # Пересчитываем end_date на основе duration_days если есть
    duration_days = pending_subscription.duration_days if hasattr(pending_subscription, 'duration_days') else None
    if duration_days:
        pending_subscription.end_date = current_time + timedelta(days=duration_days)
    elif pending_subscription.end_date and pending_subscription.end_date < current_time:
        # Если end_date в прошлом, пересчитываем
        from app.config import settings

        pending_subscription.end_date = current_time + timedelta(days=settings.TRIAL_DURATION_DAYS)

    pending_subscription.pending_panel_expire_at = pending_subscription.end_date
    await db.commit()
    await db.refresh(pending_subscription)

    logger.info(
        'Триальная подписка активирована для пользователя',
        pending_subscription_id=pending_subscription.id,
        user_id=user_id,
    )

    return pending_subscription


# ==================== СУТОЧНЫЕ ПОДПИСКИ ====================


async def get_daily_subscriptions_for_charge(db: AsyncSession) -> list[Subscription]:
    """
    Получает все суточные подписки, которые нужно обработать для списания.

    Критерии:
    - Тариф подписки суточный (is_daily=True)
    - Подписка активна
    - Подписка не приостановлена пользователем
    - Прошло более 24 часов с последнего списания (или списания ещё не было)
    """
    from app.database.models import Tariff

    now = datetime.now(UTC)
    one_day_ago = now - timedelta(hours=24)

    query = (
        select(Subscription)
        .join(Tariff, Subscription.tariff_id == Tariff.id)
        .join(User, Subscription.user_id == User.id)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(
            and_(
                Tariff.is_daily.is_(True),
                Tariff.is_active.is_(True),
                Subscription.status == SubscriptionStatus.ACTIVE.value,
                User.status == UserStatus.ACTIVE.value,
                Subscription.is_daily_paused.is_(False),
                Subscription.is_trial.is_(False),  # Не списываем с триальных подписок
                # Уже выданные дни (включая промокод) должны закончиться до новой оплаты.
                (Subscription.end_date.is_(None) | (Subscription.end_date <= now)),
                # Списания ещё не было ИЛИ прошло более 24 часов
                ((Subscription.last_daily_charge_at.is_(None)) | (Subscription.last_daily_charge_at < one_day_ago)),
            )
        )
    )

    result = await db.execute(query)
    subscriptions = result.scalars().all()

    logger.info('🔍 Найдено суточных подписок для списания', subscriptions_count=len(subscriptions))

    return list(subscriptions)


def _channel_pause_in_force():
    """Подписка на паузе за выход из канала, и человек туда ещё не вернулся.

    Метка паузы одна не годится: после истёкших суток её никто не снимет, и вернувшийся
    в канал остался бы без подписки. Поэтому смотрим и на записанное членство.
    """
    if not settings.CHANNEL_IS_REQUIRED_SUB:
        return false()
    return and_(
        Subscription.channel_paused_at.is_not(None),
        select(UserChannelSubscription.id)
        .join(RequiredChannel, RequiredChannel.channel_id == UserChannelSubscription.channel_id)
        .where(
            UserChannelSubscription.telegram_id == User.telegram_id,
            UserChannelSubscription.is_member.is_(False),
            RequiredChannel.is_active.is_(True),
        )
        .correlate(User)
        .exists(),
    )


async def get_channel_paused_subscription_ids(db: AsyncSession, user_id: int) -> set[int]:
    """Подписки человека, которые нельзя возобновлять, пока он не вернулся в канал."""
    result = await db.execute(
        select(Subscription.id)
        .join(User, Subscription.user_id == User.id)
        .where(User.id == user_id, _channel_pause_in_force())
    )
    return set(result.scalars().all())


async def get_disabled_daily_subscriptions_for_resume(
    db: AsyncSession,
) -> list[Subscription]:
    """
    Получает список DISABLED суточных подписок, которые можно возобновить.
    Подписки с достаточным балансом пользователя будут возобновлены.
    """
    from app.database.models import Tariff, User

    query = (
        select(Subscription)
        .join(Tariff, Subscription.tariff_id == Tariff.id)
        .join(User, Subscription.user_id == User.id)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(
            and_(
                Tariff.is_daily.is_(True),
                Tariff.is_active.is_(True),
                Subscription.status == SubscriptionStatus.DISABLED.value,
                User.status == UserStatus.ACTIVE.value,
                Subscription.is_trial.is_(False),
                # Не возобновляем подписки, приостановленные пользователем вручную
                # is_(False) не ловит NULL, поэтому добавляем OR is_(None)
                (Subscription.is_daily_paused.is_(False) | Subscription.is_daily_paused.is_(None)),
                # Отключённую из панели возобновление не включит — и списывать за неё нельзя.
                Subscription.panel_disabled_at.is_(None),
                # Вышедшему из обязательного канала подписку вернёт возвращение в канал, а не оплата.
                not_(_channel_pause_in_force()),
                # Баланс пользователя > 0 (permissive pre-filter;
                # actual discounted price check happens in _process_single_charge)
                User.balance_kopeks > 0,
            )
        )
    )

    result = await db.execute(query)
    subscriptions = result.scalars().all()

    logger.info('🔍 Найдено DISABLED суточных подписок для возобновления', subscriptions_count=len(subscriptions))

    return list(subscriptions)


async def get_expired_daily_subscriptions_for_recovery(db: AsyncSession) -> list[Subscription]:
    """
    Получает EXPIRED суточные подписки, которые были ошибочно экспайрены
    middleware или check_and_update_subscription_status.

    Суточные подписки не должны экспайриться — ими управляет DailySubscriptionService.
    Если баланс пользователя достаточен, подписку нужно восстановить и списать.
    """
    from app.database.models import Tariff

    # Берём только недавно экспайренные (до 24ч) — старые не трогаем
    recovery_threshold = datetime.now(UTC) - timedelta(hours=24)

    query = (
        select(Subscription)
        .join(Tariff, Subscription.tariff_id == Tariff.id)
        .join(User, Subscription.user_id == User.id)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(
            and_(
                Tariff.is_daily.is_(True),
                Tariff.is_active.is_(True),
                Subscription.status == SubscriptionStatus.EXPIRED.value,
                User.status == UserStatus.ACTIVE.value,
                # is_(False) не ловит NULL, поэтому добавляем OR is_(None)
                (Subscription.is_daily_paused.is_(False) | Subscription.is_daily_paused.is_(None)),
                Subscription.is_trial.is_(False),
                not_(_channel_pause_in_force()),
                # Только недавно экспайренные
                Subscription.updated_at >= recovery_threshold,
                # Баланс > 0 (permissive pre-filter;
                # actual discounted price check happens in _process_single_charge)
                User.balance_kopeks > 0,
            )
        )
    )

    result = await db.execute(query)
    subscriptions = result.scalars().all()

    if subscriptions:
        logger.warning(
            '⚠️ Найдено EXPIRED суточных подписок для восстановления (ошибочно экспайрены)',
            subscriptions_count=len(subscriptions),
        )

    return list(subscriptions)


async def get_limited_daily_subscriptions_for_recovery(db: AsyncSession) -> list[Subscription]:
    """Суточные подписки, застрявшие в LIMITED (панель зарезала их по лимиту трафика).

    Списание берёт только ACTIVE, авто-возобновление знает про DISABLED и
    EXPIRED — LIMITED не подхватывал никто, и оплаченная суточная подписка
    оставалась в этом статусе навсегда.

    Берём только те, у которых наступили следующие сутки: возврат идёт вместе
    со списанием за новый день, и обнулять счётчик раньше срока нельзя — это
    выдало бы за календарный день две квоты вместо одной.
    """
    from app.database.models import Tariff

    now = datetime.now(UTC)
    one_day_ago = now - timedelta(hours=24)

    query = (
        select(Subscription)
        .join(Tariff, Subscription.tariff_id == Tariff.id)
        .join(User, Subscription.user_id == User.id)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(
            and_(
                Tariff.is_daily.is_(True),
                Tariff.is_active.is_(True),
                Subscription.status == SubscriptionStatus.LIMITED.value,
                User.status == UserStatus.ACTIVE.value,
                # is_(False) не ловит NULL, поэтому добавляем OR is_(None)
                (Subscription.is_daily_paused.is_(False) | Subscription.is_daily_paused.is_(None)),
                Subscription.is_trial.is_(False),
                # Баланс > 0 (грубый пред-фильтр; цену со скидкой считает _process_single_charge)
                User.balance_kopeks > 0,
                ((Subscription.last_daily_charge_at.is_(None)) | (Subscription.last_daily_charge_at < one_day_ago)),
            )
        )
    )

    result = await db.execute(query)
    subscriptions = result.scalars().all()

    if subscriptions:
        logger.info(
            '🔍 Найдено суточных подписок с исчерпанным трафиком для возврата',
            subscriptions_count=len(subscriptions),
        )

    return list(subscriptions)


async def pause_daily_subscription(
    db: AsyncSession,
    subscription: Subscription,
) -> Subscription:
    """Приостанавливает суточную подписку (списание не будет происходить)."""
    if not subscription.is_daily_tariff:
        logger.warning('Попытка приостановить не-суточную подписку', subscription_id=subscription.id)
        return subscription

    subscription.is_daily_paused = True
    await db.commit()
    await db.refresh(subscription)

    logger.info(
        '⏸️ Суточная подписка приостановлена пользователем',
        subscription_id=subscription.id,
        user_id=subscription.user_id,
    )

    return subscription


async def resume_daily_subscription(
    db: AsyncSession,
    subscription: Subscription,
    *,
    commit: bool = True,
) -> Subscription:
    """Возобновляет суточную подписку (списание продолжится)."""
    if not subscription.is_daily_tariff:
        logger.warning('Попытка возобновить не-суточную подписку', subscription_id=subscription.id)
        return subscription

    subscription.is_daily_paused = False

    # Восстанавливаем статус ACTIVE если подписка была DISABLED/EXPIRED/LIMITED
    if subscription.status in (
        SubscriptionStatus.DISABLED.value,
        SubscriptionStatus.EXPIRED.value,
        SubscriptionStatus.LIMITED.value,
    ):
        previous_status = subscription.status
        subscription.status = SubscriptionStatus.ACTIVE.value
        # Обновляем время последнего списания для корректного расчёта следующего
        subscription.last_daily_charge_at = datetime.now(UTC)
        subscription.end_date = datetime.now(UTC) + timedelta(days=1)
        subscription.pending_panel_expire_at = subscription.end_date
        logger.info(
            '✅ Суточная подписка восстановлена из в ACTIVE',
            subscription_id=subscription.id,
            previous_status=previous_status,
        )

    if commit:
        await db.commit()
        await db.refresh(subscription)
    else:
        await db.flush()

    logger.info(
        '▶️ Суточная подписка возобновлена пользователем', subscription_id=subscription.id, user_id=subscription.user_id
    )

    return subscription


async def update_daily_charge_time(
    db: AsyncSession,
    subscription: Subscription,
    charge_time: datetime = None,
    *,
    commit: bool = True,
) -> Subscription:
    """Обновляет время последнего суточного списания и продлевает подписку на 1 день."""
    now = charge_time or datetime.now(UTC)
    subscription.last_daily_charge_at = now

    # Продлеваем подписку на 1 день от текущего момента
    new_end_date = now + timedelta(days=1)
    if subscription.end_date is None or subscription.end_date < new_end_date:
        subscription.end_date = new_end_date
        subscription.pending_panel_expire_at = subscription.end_date
        logger.info('📅 Продлена подписка', subscription_id=subscription.id, new_end_date=new_end_date)

    if commit:
        await db.commit()
        await db.refresh(subscription)
    else:
        await db.flush()

    return subscription


async def suspend_daily_subscription_insufficient_balance(
    db: AsyncSession,
    subscription: Subscription,
) -> Subscription:
    """
    Приостанавливает подписку из-за недостатка баланса.
    Отличается от pause_daily_subscription тем, что меняет статус на DISABLED.
    """
    subscription.status = SubscriptionStatus.DISABLED.value
    await db.commit()
    await db.refresh(subscription)

    logger.info(
        '⚠️ Суточная подписка приостановлена: недостаточно средств',
        subscription_id=subscription.id,
        user_id=subscription.user_id,
    )

    return subscription


async def get_subscription_with_tariff(
    db: AsyncSession,
    user_id: int,
) -> Subscription | None:
    """Получает подписку пользователя с загруженным тарифом."""
    result = await db.execute(
        select(Subscription)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(Subscription.user_id == user_id)
        .order_by(Subscription.created_at.desc())
        .limit(1)
    )
    subscription = result.scalar_one_or_none()

    if subscription:
        subscription = await check_and_update_subscription_status(db, subscription)

    return subscription


async def toggle_daily_subscription_pause(
    db: AsyncSession,
    subscription: Subscription,
) -> Subscription:
    """Переключает состояние паузы суточной подписки."""
    if subscription.is_daily_paused:
        return await resume_daily_subscription(db, subscription)
    return await pause_daily_subscription(db, subscription)


# ── Multi-tariff CRUD functions ──────────────────────────────────────────────


async def get_active_subscriptions_by_user_id(db: AsyncSession, user_id: int) -> list[Subscription]:
    """Get all active/trial/limited subscriptions for a user.

    Includes LIMITED status because those subscriptions still have time remaining
    (just ran out of traffic) and should be treated as "alive" for renewal,
    duplicate prevention, and display purposes.
    """
    result = await db.execute(
        select(Subscription)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(
            Subscription.user_id == user_id,
            Subscription.status.in_(_ALIVE_SUBSCRIPTION_STATUSES_TUPLE),
        )
        .order_by(Subscription.created_at.desc())
    )
    return list(result.scalars().all())


async def get_subscription_by_id_for_user(db: AsyncSession, subscription_id: int, user_id: int) -> Subscription | None:
    """Get subscription by ID with ownership check (IDOR protection)."""
    result = await db.execute(
        select(Subscription)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(
            Subscription.id == subscription_id,
            Subscription.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def get_subscription_by_id(db: AsyncSession, subscription_id: int) -> Subscription | None:
    """Get subscription by ID (admin use only, no ownership check)."""
    result = await db.execute(
        select(Subscription)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(Subscription.id == subscription_id)
    )
    return result.scalar_one_or_none()


async def get_subscription_by_user_and_tariff(
    db: AsyncSession,
    user_id: int,
    tariff_id: int,
    *,
    include_inactive: bool = False,
) -> Subscription | None:
    """Get a subscription for a specific user+tariff combination.

    By default matches only "alive" subscriptions (active/trial/limited) — those
    still have time remaining and should be extended rather than duplicated.

    With ``include_inactive=True`` also matches EXPIRED/DISABLED subscriptions, so
    a re-purchase of a tariff whose subscription has already lapsed revives that
    record instead of spawning a duplicate. The partial unique index
    ``uq_subscriptions_user_tariff_active`` only guards the alive statuses, so
    without this expired duplicates of the same tariff piled up for users.
    Prefers the freshest candidate (latest end_date) — an alive one, if any.

    A user may hold several live copies of one tariff; callers that have nobody
    to ask (rewards, coupons, webhooks) get the copy with the latest end date.
    Where the user chooses, list them with
    ``get_live_subscriptions_by_user_and_tariff`` instead.
    """
    statuses = _ALIVE_SUBSCRIPTION_STATUSES_TUPLE
    if include_inactive:
        statuses += (SubscriptionStatus.EXPIRED.value, SubscriptionStatus.DISABLED.value)

    result = await db.execute(
        select(Subscription)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(
            Subscription.user_id == user_id,
            Subscription.tariff_id == tariff_id,
            Subscription.status.in_(statuses),
        )
        .order_by(Subscription.end_date.desc(), Subscription.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_subscription_by_copy_key(db: AsyncSession, copy_key: str, user_id: int) -> Subscription | None:
    """Подписка, купленная (или реанимированная) покупкой копии с этим ключом."""
    result = await db.execute(
        select(Subscription)
        .options(selectinload(Subscription.tariff))
        .where(Subscription.copy_key == copy_key, Subscription.user_id == user_id)
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_live_subscriptions_by_user_and_tariff(
    db: AsyncSession,
    user_id: int,
    tariff_id: int,
    *,
    include_trial: bool = False,
) -> list[Subscription]:
    """Все живые платные подписки человека на тариф — копии, между которыми он выбирает.

    Непустой список на витрине означает вопрос «продлить имеющуюся или купить ещё
    одну». Триал сюда не входит: платная покупка его конвертирует, а не продлевает.
    """
    conditions = [
        Subscription.user_id == user_id,
        Subscription.tariff_id == tariff_id,
        Subscription.status.in_(_ALIVE_SUBSCRIPTION_STATUSES_TUPLE),
    ]
    if not include_trial:
        conditions.append(Subscription.is_trial.is_(False))
    result = await db.execute(
        select(Subscription)
        .options(selectinload(Subscription.tariff))
        .where(*conditions)
        .order_by(Subscription.end_date.desc(), Subscription.id.desc())
    )
    return list(result.scalars().all())


async def get_alive_trial_subscription(db: AsyncSession, user_id: int) -> Subscription | None:
    """Alive (active/trial/limited) trial subscription of the user, if any.

    LIMITED is included on purpose: an exhausted-traffic trial is exactly the
    «попробовал → покупаю» case and must convert on purchase, not hang around
    next to the new paid subscription. But an ACTIVE/TRIAL trial always beats a
    LIMITED one regardless of end_date — the non-limited trial carries the link
    the user is actually using, and converting the wrong row would kill their
    working link right after payment. Ties break by freshest ``end_date``.
    """
    result = await db.execute(
        select(Subscription)
        .options(selectinload(Subscription.tariff))
        .where(
            Subscription.user_id == user_id,
            Subscription.is_trial.is_(True),
            Subscription.status.in_(_ALIVE_SUBSCRIPTION_STATUSES_TUPLE),
        )
        .order_by(
            case((Subscription.status == SubscriptionStatus.LIMITED.value, 1), else_=0),
            Subscription.end_date.desc(),
            Subscription.created_at.desc(),
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def deactivate_user_trial_subscriptions(
    db: AsyncSession,
    user_id: int,
    *,
    exclude_subscription_id: int | None = None,
) -> list[Subscription]:
    """Deactivate all trial subscriptions for a user.

    Called when user purchases a paid tariff — trial is a probe that must die on purchase.
    Returns remaining trial time in seconds (for TRIAL_ADD_REMAINING_DAYS_TO_PAID).
    Handles both tariff-based and squad-based trials uniformly. LIMITED
    (traffic-exhausted) trials are included: they are alive per the partial
    unique index and used to survive every paid purchase, hanging in the
    cabinet next to the new subscription.
    """
    result = await db.execute(
        select(Subscription).where(
            Subscription.user_id == user_id,
            Subscription.is_trial.is_(True),
            Subscription.status.in_(
                [
                    SubscriptionStatus.ACTIVE.value,
                    SubscriptionStatus.TRIAL.value,
                    SubscriptionStatus.LIMITED.value,
                ]
            ),
        )
    )
    trial_subs = list(result.scalars().all())

    deactivated = []
    for sub in trial_subs:
        if exclude_subscription_id and sub.id == exclude_subscription_id:
            continue
        sub.status = SubscriptionStatus.DISABLED.value
        sub.is_trial = False
        sub.autopay_enabled = False
        sub.updated_at = datetime.now(UTC)
        deactivated.append(sub)
        logger.info(
            'Trial subscription deactivated on paid purchase',
            subscription_id=sub.id,
            user_id=user_id,
            tariff_id=sub.tariff_id,
        )

    if deactivated:
        await db.flush()

    return deactivated


async def get_all_subscriptions_by_user_id(db: AsyncSession, user_id: int) -> list[Subscription]:
    """Get all subscriptions for a user (any status).

    Ordering: active first, then trial, then everything else — newest first within each group.
    """
    result = await db.execute(
        select(Subscription)
        .options(
            selectinload(Subscription.user),
            selectinload(Subscription.tariff),
        )
        .where(Subscription.user_id == user_id)
        .order_by(
            case(
                (Subscription.status == SubscriptionStatus.ACTIVE.value, 0),
                (Subscription.status == SubscriptionStatus.TRIAL.value, 1),
                else_=2,
            ),
            Subscription.created_at.desc(),
        )
    )
    return list(result.scalars().all())
