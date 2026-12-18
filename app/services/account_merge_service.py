from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Literal

import structlog
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.auth_methods import OAUTH_PROVIDER_COLUMNS, compute_auth_methods
from app.database.crud.user import get_user_by_id, lock_user_for_update
from app.database.models import (
    AccessPolicy,
    AdminAuditLog,
    AdminRole,
    AdvertisingCampaign,
    AdvertisingCampaignRegistration,
    AnorePayment,
    BroadcastHistory,
    ButtonClickLog,
    CabinetRefreshToken,
    CloudPaymentsPayment,
    ContestAttempt,
    CryptoBotPayment,
    DiscountOffer,
    FreekassaPayment,
    GuestPurchase,
    HeleketPayment,
    KassaAiPayment,
    MulenPayPayment,
    NewsArticle,
    Pal24Payment,
    PartnerApplication,
    PartnerStatus,
    PayHotPayment,
    PinnedMessage,
    PlategaPayment,
    Poll,
    PollResponse,
    PromoCode,
    PromoCodeUse,
    PromoGroup,
    PromoOfferLog,
    PromoOfferTemplate,
    ReferralContest,
    ReferralContestEvent,
    ReferralEarning,
    RioPayPayment,
    SavedPaymentMethod,
    SentNotification,
    SeverPayPayment,
    Subscription,
    SubscriptionConversion,
    SubscriptionEvent,
    SubscriptionServer,
    SupportAuditLog,
    Ticket,
    TicketMessage,
    TicketNotification,
    Transaction,
    User,
    UserMessage,
    UserPromoGroup,
    UserRole,
    UserStatus,
    WataPayment,
    WelcomeText,
    WheelSpin,
    WithdrawalRequest,
    WithdrawalRequestStatus,
    YooKassaPayment,
)
from app.external.remnawave_api import RemnaWaveAPI
from app.services.panel_sync import patch_panel_account


logger = structlog.get_logger(__name__)

# OAuth-поля, которые можно перенести между аккаунтами (источник — OAUTH_PROVIDER_COLUMNS)
_OAUTH_FIELDS: tuple[str, ...] = tuple(OAUTH_PROVIDER_COLUMNS.values())

# Все платёжные таблицы с колонкой user_id
_PAYMENT_MODELS: tuple[type, ...] = (
    CloudPaymentsPayment,
    CryptoBotPayment,
    FreekassaPayment,
    HeleketPayment,
    KassaAiPayment,
    MulenPayPayment,
    Pal24Payment,
    PlategaPayment,
    RioPayPayment,
    SeverPayPayment,
    PayHotPayment,
    AnorePayment,
    WataPayment,
    YooKassaPayment,
)

# Приоритет партнёрских статусов (чем выше число — тем приоритетнее)
_PARTNER_STATUS_PRIORITY: dict[str, int] = {
    PartnerStatus.NONE.value: 0,
    PartnerStatus.REJECTED.value: 1,
    PartnerStatus.PENDING.value: 2,
    PartnerStatus.APPROVED.value: 3,
}


async def _count_referrals(db: AsyncSession, user_id: int) -> int:
    """Сколько людей пришло по реферальной ссылке аккаунта (User.referred_by_id)."""
    result = await db.execute(select(func.count()).select_from(User).where(User.referred_by_id == user_id))
    value = result.scalar()
    return int(value) if isinstance(value, int) else 0


async def _cancel_newer_pending_withdrawal(db: AsyncSession, primary: User, secondary: User) -> list[int]:
    """Заявки на вывод в ожидании у обоих аккаунтов: после объединения допустима одна.

    Остаётся более ранняя (без даты — считается поздней), более новая отменяется, и её
    удержание возвращается на баланс своего аккаунта — до переноса баланса, так что
    деньги приходят к основному аккаунту вместе с остальным балансом. Пользователи уже
    заблокированы: порядок блокировок «пользователь → заявка» соблюдён.
    """
    from app.services.referral_withdrawal_service import AUTO_CANCEL_MERGE_COMMENT, referral_withdrawal_service

    pending = (
        (
            await db.execute(
                select(WithdrawalRequest)
                .where(
                    WithdrawalRequest.user_id.in_((primary.id, secondary.id)),
                    WithdrawalRequest.status == WithdrawalRequestStatus.PENDING.value,
                )
                .order_by(WithdrawalRequest.created_at.asc().nulls_last(), WithdrawalRequest.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    if len({request.user_id for request in pending}) < 2:
        return []

    cancelled: list[int] = []
    for request in pending[1:]:
        owner = primary if request.user_id == primary.id else secondary
        if await referral_withdrawal_service.close_pending_request(
            db,
            request,
            owner,
            to_status=WithdrawalRequestStatus.CANCELLED.value,
            comment=AUTO_CANCEL_MERGE_COMMENT,
        ):
            cancelled.append(request.id)
    logger.warning(
        'Объединение аккаунтов: более новая заявка на вывод отменена',
        primary_id=primary.id,
        secondary_id=secondary.id,
        kept_request_id=pending[0].id,
        cancelled_request_ids=cancelled,
    )
    return cancelled


async def _promo_group_priority(db: AsyncSession, group_id: int | None) -> int:
    """Приоритет промогруппы по id; без группы — 0. Запросом, а не через relationship:
    ленивая связь в async-сессии не загружается."""
    if group_id is None:
        return 0
    result = await db.execute(select(PromoGroup.priority).where(PromoGroup.id == group_id))
    value = result.scalar()
    return int(value) if isinstance(value, int) else 0


def _build_subscription_preview(sub: Subscription | None) -> dict[str, Any] | None:
    """Формирует превью данных подписки."""
    if sub is None:
        return None
    tariff_name: str | None = None
    if sub.tariff:
        tariff_name = sub.tariff.name
    return {
        'status': sub.status,
        'is_trial': sub.is_trial,
        'end_date': sub.end_date,
        'traffic_limit_gb': sub.traffic_limit_gb,
        'traffic_used_gb': sub.traffic_used_gb,
        'device_limit': sub.device_limit,
        'tariff_name': tariff_name,
        'autopay_enabled': sub.autopay_enabled,
    }


def _build_user_preview(user: User) -> dict[str, Any]:
    """Формирует превью данных пользователя для предварительного просмотра мержа."""
    subs = getattr(user, 'subscriptions', None) or []
    return {
        'id': user.id,
        'username': user.username,
        'first_name': user.first_name,
        'email': user.email,
        'auth_methods': compute_auth_methods(user),
        'balance_kopeks': user.balance_kopeks,
        'subscription': _build_subscription_preview(subs[0] if subs else None),
        'subscriptions_count': len(subs),
        'created_at': user.created_at,
    }


async def get_merge_preview(
    db: AsyncSession,
    primary_user_id: int,
    secondary_user_id: int,
) -> dict[str, Any]:
    """Возвращает превью данных обоих аккаунтов для подтверждения мержа.

    Args:
        db: Сессия БД.
        primary_user_id: ID основного аккаунта (останется).
        secondary_user_id: ID вторичного аккаунта (будет поглощён).

    Returns:
        Словарь с ключами 'primary' и 'secondary', содержащими превью данных.

    Raises:
        ValueError: Если один из пользователей не найден или совпадают.
    """
    if primary_user_id == secondary_user_id:
        raise ValueError('primary_user_id и secondary_user_id не могут совпадать')

    primary = await get_user_by_id(db, primary_user_id)
    secondary = await get_user_by_id(db, secondary_user_id)

    if not primary:
        raise ValueError(f'Основной пользователь (id={primary_user_id}) не найден')
    if not secondary:
        raise ValueError(f'Вторичный пользователь (id={secondary_user_id}) не найден')

    return {
        'primary': _build_user_preview(primary),
        'secondary': _build_user_preview(secondary),
    }


@asynccontextmanager
async def _get_remnawave_api() -> AsyncIterator[RemnaWaveAPI]:
    """Создаёт экземпляр RemnaWave API клиента (паттерн из RemnaWaveService)."""
    auth_params = settings.get_remnawave_auth_params()
    base_url = (auth_params.get('base_url') or '').strip()
    api_key = (auth_params.get('api_key') or '').strip()

    if not base_url or not api_key:
        raise RuntimeError('RemnaWave API не настроен (REMNAWAVE_API_URL / REMNAWAVE_API_KEY)')

    api = RemnaWaveAPI(
        base_url=base_url,
        api_key=api_key,
        secret_key=auth_params.get('secret_key'),
        username=auth_params.get('username'),
        password=auth_params.get('password'),
        caddy_token=auth_params.get('caddy_token'),
        auth_type=auth_params.get('auth_type') or 'api_key',
    )
    async with api:
        yield api


async def _delete_remnawave_user_with_fallback(remnawave_id: int) -> None:
    """Убирает лишний аккаунт из RemnaWave. При неудаче — деактивирует как fallback.

    Что значит «убирает», решает ``REMNAWAVE_USER_DELETE_MODE``: при ``disable``
    аккаунт слитого профиля только отключается — админ, запретивший удаление
    аккаунтов панели, не ждёт исключения для мержа.
    """
    if settings.get_remnawave_user_delete_mode() != 'delete':
        try:
            async with _get_remnawave_api() as api:
                await api.disable_user(remnawave_id)
                logger.info(
                    'RemnaWave пользователь деактивирован при мерже (режим disable)',
                    remnawave_id=remnawave_id,
                )
        except Exception:
            logger.warning(
                'Не удалось деактивировать RemnaWave пользователя при мерже',
                remnawave_id=remnawave_id,
                exc_info=True,
            )
        return

    try:
        async with _get_remnawave_api() as api:
            # 3.0.0: DELETE отвечает 204/202 без тела, поля isDeleted больше нет —
            # успех это отсутствие исключения.
            await api.delete_user(remnawave_id)
            logger.info(
                'RemnaWave пользователь удалён при мерже',
                remnawave_id=remnawave_id,
            )
    except Exception:
        logger.warning(
            'Не удалось удалить RemnaWave пользователя, пробуем disable',
            remnawave_id=remnawave_id,
            exc_info=True,
        )
        try:
            async with _get_remnawave_api() as api:
                await api.disable_user(remnawave_id)
                logger.info(
                    'RemnaWave пользователь деактивирован как fallback при мерже',
                    remnawave_id=remnawave_id,
                )
        except Exception:
            logger.error(
                'Не удалось ни удалить, ни деактивировать RemnaWave пользователя',
                remnawave_id=remnawave_id,
                exc_info=True,
            )


async def flush_remnawave_deletions(remnawave_ids: list[int]) -> None:
    """Удаляет (или деактивирует как fallback) пользователей RemnaWave.

    Вызывается caller'ом ПОСЛЕ успешного db.commit() мержа: внешнее удаление
    нельзя откатить вместе с транзакцией, поэтому его откладывают до коммита,
    чтобы упавший мерж не оставил удалённого юзера в панели при rollback.
    Каждое удаление изолировано — сбой одного не мешает остальным.
    """
    for remnawave_id in remnawave_ids:
        await _delete_remnawave_user_with_fallback(remnawave_id)


async def _sync_transferred_subscriptions_to_panel(
    primary: User,
    transferred_subs: list[Subscription],
) -> None:
    """Updates RemnaWave panel description for subscriptions transferred to primary user.

    After account merge transfers subscriptions from secondary to primary,
    the panel still shows the old secondary user's telegramId/username in the
    description. This function patches each subscription in RemnaWave so admin
    views reflect the actual owner.

    Failures are logged per-subscription but never propagate — panel desync is
    non-fatal and can be fixed by a manual resync later.
    """
    subs_with_panel_id = [s for s in transferred_subs if getattr(s, 'remnawave_id', None)]
    if not subs_with_panel_id:
        return

    new_description = settings.format_remnawave_user_description(
        full_name=primary.full_name,
        username=primary.username,
        telegram_id=primary.telegram_id,
        email=getattr(primary, 'email', None),
        user_id=primary.id,
    )

    try:
        async with _get_remnawave_api() as api:
            for sub in subs_with_panel_id:
                try:
                    await patch_panel_account(
                        api,
                        user_id=sub.remnawave_id,
                        description=new_description,
                        telegram_id=primary.telegram_id,
                        email=getattr(primary, 'email', None),
                    )
                    logger.info(
                        'Synced transferred subscription description to panel',
                        subscription_id=sub.id,
                        remnawave_id=sub.remnawave_id,
                        primary_user_id=primary.id,
                    )
                except Exception:
                    logger.warning(
                        'Failed to sync transferred subscription to panel',
                        subscription_id=sub.id,
                        remnawave_id=sub.remnawave_id,
                        primary_user_id=primary.id,
                        exc_info=True,
                    )
    except Exception:
        logger.warning(
            'Failed to connect to RemnaWave API for post-merge sync',
            primary_user_id=primary.id,
            subscription_count=len(subs_with_panel_id),
            exc_info=True,
        )


# Предел обхода реферальной цепочки при слиянии. Совпадает по смыслу с
# MAX_REFERRAL_DEPTH в админской карте сети: страховка от порчи данных, а не
# продуктовое ограничение.
_MERGE_CHAIN_MAX_DEPTH = 50

# Сколько пар (реферер, реферал) пересчитывать по уровню за одно слияние.
# Слияния делает админ вручную и они редки, но выродившийся аккаунт с тысячами
# рефералов не должен превращать слияние в многоминутную операцию.
_MERGE_LEVEL_REPAIR_LIMIT = 500


async def _break_referral_cycle_through(db: AsyncSession, primary: User) -> bool:
    """Разорвать цикл, в который слияние могло замкнуть цепочку.

    Секция 9 переводит рефералов secondary на primary. Если primary сам был
    приглашён одним из них (X → secondary, primary → X), после перевода выходит
    primary → X → primary. Проверок self-referral для этого мало: петля из двух
    и более звеньев их не задевает.

    Цикл не подвешивает начисления — обход цепочки в движке наград защищён
    множеством посещённых, — но молча обрезает всю ветку до первого уровня:
    уровни 2+ перестают платить, и никто об этом не узнает.

    Рвётся ТОЛЬКО петля, проходящая через самого primary, — та, которую и создало
    слияние. Петля выше по цепочке (B→C→B) к слиянию отношения не имеет: снять там
    привязку primary значит уничтожить работающую связь с его законным реферером и
    при этом оставить настоящую петлю нетронутой. Такие данные чинятся отдельно и
    осознанно, а не побочным эффектом слияния аккаунтов.

    Какое из двух звеньев резать в петле через primary, задаёт секция 9: рефералы
    secondary становятся рефералами primary, значит связь «primary приглашён своим
    же новым рефералом» и есть лишняя.

    Флаш не нужен: перепривязка выше сделана ``update()``-запросами, которые уже
    ушли в БД, а собственная привязка primary читается из Python-атрибута.
    """
    seen = {primary.id}
    current_id = primary.referred_by_id
    depth = 0

    while current_id and depth < _MERGE_CHAIN_MAX_DEPTH:
        if current_id == primary.id:
            logger.warning(
                'Слияние замкнуло реферальную цепочку в цикл, привязка primary снята',
                primary_id=primary.id,
            )
            primary.referred_by_id = None
            return True
        if current_id in seen:
            logger.warning(
                'В реферальной цепочке выше primary есть цикл; слияние его не создавало и не чинит',
                primary_id=primary.id,
                repeated_id=current_id,
            )
            return False
        seen.add(current_id)
        result = await db.execute(select(User.referred_by_id).where(User.id == current_id))
        current_id = result.scalar_one_or_none()
        depth += 1

    return False


async def _repair_referral_levels(db: AsyncSession, primary: User) -> int:
    """Привести ``level`` перенесённых начислений в соответствие с новой цепочкой.

    Только для режима цепочки. В режиме рангов ``level`` означает не расстояние,
    а ступень партнёра, и пересчитывать его по глубине нельзя — вызывающий это
    и проверяет.

    Уровень строки — это расстояние между реферером и рефералом на момент
    начисления. Слияние это расстояние меняет: реферал уровня 2 у secondary может
    стать прямым рефералом primary. Перенесённая строка при этом сохраняет
    level=2, а ``count_level_payments`` для уровня 1 её не видит — и лимит
    ``max_payments`` для этой пары начинается заново, то есть пара получает
    оплату сверх настроенной.

    Пересчитывается только то, что можно посчитать: глубина от реферала вверх до
    primary. Если связь после слияния разорвана, уровень не трогаем — выдумывать
    его хуже, чем оставить исторический.
    """
    pairs_result = await db.execute(
        select(ReferralEarning.referral_id).where(ReferralEarning.user_id == primary.id).distinct()
    )
    referral_ids = [row[0] for row in pairs_result.all() if row[0] is not None]

    if len(referral_ids) > _MERGE_LEVEL_REPAIR_LIMIT:
        logger.warning(
            'Слишком много пар для пересчёта уровней, пересчёт пропущен',
            primary_id=primary.id,
            pairs=len(referral_ids),
        )
        return 0

    repaired = 0
    for referral_id in referral_ids:
        depth = await _distance_to_referrer(db, referral_id, primary.id)
        if depth is None:
            continue
        result = await db.execute(
            update(ReferralEarning)
            .where(
                ReferralEarning.user_id == primary.id,
                ReferralEarning.referral_id == referral_id,
                ReferralEarning.level != depth,
            )
            .values(level=depth)
        )
        repaired += result.rowcount or 0

    if repaired:
        logger.info('Уровни реферальных начислений пересчитаны после слияния', primary_id=primary.id, rows=repaired)
    return repaired


async def _distance_to_referrer(db: AsyncSession, referral_id: int, referrer_id: int) -> int | None:
    """Сколько звеньев вверх от реферала до реферера. ``None`` — связи нет."""
    seen = {referral_id}
    current_id = referral_id
    depth = 0

    while depth < _MERGE_CHAIN_MAX_DEPTH:
        result = await db.execute(select(User.referred_by_id).where(User.id == current_id))
        parent_id = result.scalar_one_or_none()
        if not parent_id or parent_id in seen:
            return None
        depth += 1
        if parent_id == referrer_id:
            return depth
        seen.add(parent_id)
        current_id = parent_id

    return None


async def _handle_subscription_merge(
    db: AsyncSession,
    primary: User,
    secondary: User,
    keep_subscription_from: Literal['primary', 'secondary'],
    deferred_remnawave_deletions: list[int],
) -> None:
    """Обрабатывает мерж подписок между двумя аккаунтами.

    Args:
        db: Сессия БД.
        primary: Основной пользователь.
        secondary: Вторичный пользователь.
        keep_subscription_from: 'primary' или 'secondary' — чью подписку оставить.
    """
    # Multi-tariff mode: transfer ALL subscriptions from secondary to primary
    # Handles uq_subscriptions_user_tariff_active: (user_id, tariff_id) WHERE status IN ('active','trial')
    if settings.is_multi_tariff_enabled():
        secondary_subs = list(getattr(secondary, 'subscriptions', None) or [])
        primary_subs = list(getattr(primary, 'subscriptions', None) or [])
        secondary_legacy_panel_id = secondary.remnawave_id

        # Build set of primary's active tariff_ids for conflict detection
        primary_active_tariff_ids: set[int] = set()
        for ps in primary_subs:
            if ps.tariff_id is not None and ps.status in ('active', 'trial'):
                primary_active_tariff_ids.add(ps.tariff_id)

        transferred: list[Subscription] = []
        if secondary_subs:
            for sub in secondary_subs:
                sub_tariff_id = getattr(sub, 'tariff_id', None)
                sub_remnawave_id = getattr(sub, 'remnawave_id', None)

                # Check for tariff conflict: primary already has active sub for the same tariff
                if (
                    sub_tariff_id is not None
                    and sub.status in ('active', 'trial')
                    and sub_tariff_id in primary_active_tariff_ids
                ):
                    # Resolve conflict: keep the subscription with the later end_date
                    primary_conflict = next(
                        (
                            ps
                            for ps in primary_subs
                            if ps.tariff_id == sub_tariff_id and ps.status in ('active', 'trial')
                        ),
                        None,
                    )
                    if primary_conflict:
                        primary_end = getattr(primary_conflict, 'end_date', None)
                        secondary_end = getattr(sub, 'end_date', None)
                        # None end_date = lifetime/unlimited → always wins over a finite date
                        secondary_wins = (secondary_end is None and primary_end is not None) or (
                            secondary_end is not None and primary_end is not None and secondary_end > primary_end
                        )
                        if secondary_wins:
                            # Secondary sub is better — expire primary's, transfer secondary's
                            logger.info(
                                'Tariff conflict resolved: secondary sub wins, expiring primary sub',
                                tariff_id=sub_tariff_id,
                                primary_sub_id=primary_conflict.id,
                                primary_end=str(primary_end),
                                secondary_sub_id=sub.id,
                                secondary_end=str(secondary_end),
                            )
                            primary_conflict.status = 'expired'
                            primary_conflict.autopay_enabled = False
                            await db.flush()
                            sub.user_id = primary.id
                            transferred.append(sub)
                        else:
                            # Primary sub is equal or better — expire secondary's, then transfer it as expired
                            logger.info(
                                'Tariff conflict resolved: primary sub kept, expiring secondary sub before transfer',
                                tariff_id=sub_tariff_id,
                                primary_sub_id=primary_conflict.id,
                                secondary_sub_id=sub.id,
                            )
                            sub.status = 'expired'
                            sub.autopay_enabled = False
                            sub.user_id = primary.id
                            transferred.append(sub)
                        continue

                sub.user_id = primary.id
                transferred.append(sub)
                logger.info(
                    'Transferred subscription during account merge',
                    subscription_id=sub.id,
                    tariff_id=sub_tariff_id,
                    from_user=secondary.id,
                    to_user=primary.id,
                    remnawave_id=sub_remnawave_id,
                )
                if sub_remnawave_id and secondary_legacy_panel_id and sub_remnawave_id == secondary_legacy_panel_id:
                    logger.warning(
                        'Transferred subscription remnawave_id matches secondary legacy panel id — manual panel review required',
                        subscription_id=sub.id,
                        remnawave_id=sub_remnawave_id,
                        secondary_user_id=secondary.id,
                        primary_user_id=primary.id,
                    )
            await db.flush()
            logger.info(
                'Мерж подписок (multi-tariff): перенесено подписок secondary на primary',
                count=len(transferred),
                primary_id=primary.id,
                secondary_id=secondary.id,
            )
            # Sync transferred subscriptions in RemnaWave panel so description
            # reflects the primary user (telegramId, username, email).
            await _sync_transferred_subscriptions_to_panel(primary, transferred)
        # Clean up legacy panel identity on secondary
        if secondary.remnawave_id:
            secondary.remnawave_id = None
        return

    # Legacy single-subscription mode
    primary_subs = getattr(primary, 'subscriptions', None) or []
    secondary_subs = getattr(secondary, 'subscriptions', None) or []
    primary_sub = primary_subs[0] if primary_subs else None
    secondary_sub = secondary_subs[0] if secondary_subs else None
    has_primary_sub = primary_sub is not None
    has_secondary_sub = secondary_sub is not None

    # Ни у кого нет подписки — ничего не делаем
    if not has_primary_sub and not has_secondary_sub:
        logger.info(
            'Мерж подписок: ни у кого нет подписки',
            primary_id=primary.id,
            secondary_id=secondary.id,
        )
        return

    # Подписка только у primary — удаляем RemnaWave юзера secondary (если есть)
    if has_primary_sub and not has_secondary_sub:
        if secondary.remnawave_id:
            deferred_remnawave_deletions.append(secondary.remnawave_id)
            secondary.remnawave_id = None
        logger.info(
            'Мерж подписок: оставлена подписка primary, secondary не имел подписки',
            primary_id=primary.id,
            secondary_id=secondary.id,
        )
        return

    # Подписка только у secondary — переносим на primary
    if not has_primary_sub and has_secondary_sub:
        assert secondary_sub is not None
        secondary_sub.user_id = primary.id
        # Переносим remnawave_id (clear→flush→assign — unique constraint safety)
        if secondary.remnawave_id:
            panel_id_to_transfer = secondary.remnawave_id
            secondary.remnawave_id = None
            await db.flush()
            primary.remnawave_id = panel_id_to_transfer
        await db.flush()
        logger.info(
            'Мерж подписок: перенесена подписка secondary на primary',
            primary_id=primary.id,
            secondary_id=secondary.id,
        )
        return

    # Обе подписки есть — выбираем по keep_subscription_from
    assert primary_sub is not None
    assert secondary_sub is not None

    if keep_subscription_from == 'secondary':
        # Удаляем подписку primary из RemnaWave
        if primary.remnawave_id:
            deferred_remnawave_deletions.append(primary.remnawave_id)
            primary.remnawave_id = None
        # СБП-автопродление Platega удаляемой подписки отменяем ДО delete: CASCADE
        # снесёт локальную запись, и Platega продолжила бы списывать в никуда.
        from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
        from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe
        from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

        await cancel_platega_recurring_for_subscription_safe(db, primary_sub.id, commit=False)
        await cancel_lava_recurring_for_subscription_safe(db, primary_sub.id, commit=False)
        await cancel_cashera_recurring_for_subscription_safe(db, primary_sub.id, commit=False)
        # Явно удаляем subscription_servers перед подпиской (CASCADE настроен, но делаем явно для ясности)
        await db.execute(delete(SubscriptionServer).where(SubscriptionServer.subscription_id == primary_sub.id))
        # Удаляем запись подписки primary
        await db.delete(primary_sub)
        await db.flush()
        # Переносим подписку secondary на primary
        secondary_sub.user_id = primary.id
        # Переносим remnawave_id (clear→flush→assign — unique constraint safety)
        if secondary.remnawave_id:
            panel_id_to_transfer = secondary.remnawave_id
            secondary.remnawave_id = None
            await db.flush()
            primary.remnawave_id = panel_id_to_transfer
        # Flush сразу — гарантируем, что DELETE предшествует UPDATE (unique constraint на subscription.user_id)
        await db.flush()
        logger.info(
            'Мерж подписок: оставлена подписка secondary, подписка primary удалена',
            primary_id=primary.id,
            secondary_id=secondary.id,
        )
    else:
        # keep_subscription_from == 'primary' (по умолчанию)
        # Удаляем подписку secondary из RemnaWave
        if secondary.remnawave_id:
            deferred_remnawave_deletions.append(secondary.remnawave_id)
            secondary.remnawave_id = None
        # СБП-автопродление Platega удаляемой подписки отменяем ДО delete (см. выше).
        from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
        from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe
        from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

        await cancel_platega_recurring_for_subscription_safe(db, secondary_sub.id, commit=False)
        await cancel_lava_recurring_for_subscription_safe(db, secondary_sub.id, commit=False)
        await cancel_cashera_recurring_for_subscription_safe(db, secondary_sub.id, commit=False)
        # Явно удаляем subscription_servers перед подпиской (CASCADE настроен, но делаем явно для ясности)
        await db.execute(delete(SubscriptionServer).where(SubscriptionServer.subscription_id == secondary_sub.id))
        # Удаляем запись подписки secondary
        await db.delete(secondary_sub)
        await db.flush()
        logger.info(
            'Мерж подписок: оставлена подписка primary, подписка secondary удалена',
            primary_id=primary.id,
            secondary_id=secondary.id,
        )


async def execute_merge(
    db: AsyncSession,
    primary_user_id: int,
    secondary_user_id: int,
    keep_subscription_from: Literal['primary', 'secondary'] = 'primary',
    provider: str | None = None,
    provider_id: str | None = None,
    deferred_remnawave_deletions: list[int] | None = None,
) -> User:
    """Выполняет атомарный мерж двух аккаунтов. Caller отвечает за commit/rollback.

    Переносит все данные с secondary на primary, помечает secondary как deleted.

    Args:
        db: Сессия БД (caller управляет транзакцией).
        primary_user_id: ID основного аккаунта.
        secondary_user_id: ID вторичного аккаунта.
        keep_subscription_from: 'primary' или 'secondary' — чью подписку оставить.
        provider: OAuth-провайдер, инициировавший мерж (для логирования).
        provider_id: ID провайдера (для логирования).

    Returns:
        Обновлённый объект primary User.

    Raises:
        ValueError: Если пользователь не найден, совпадают ID, или secondary уже удалён.
    """
    if keep_subscription_from not in ('primary', 'secondary'):
        raise ValueError("keep_subscription_from должен быть 'primary' или 'secondary'")

    if primary_user_id == secondary_user_id:
        raise ValueError('primary_user_id и secondary_user_id не могут совпадать')

    primary = await get_user_by_id(db, primary_user_id)
    secondary = await get_user_by_id(db, secondary_user_id)

    if not primary:
        raise ValueError(f'Основной пользователь (id={primary_user_id}) не найден')
    if not secondary:
        raise ValueError(f'Вторичный пользователь (id={secondary_user_id}) не найден')

    # Refresh before transferring identity: with autoflush=False a later refresh
    # discards pending login changes. Stable order prevents opposing merge locks.
    if isinstance(primary, User):
        for account in sorted((primary, secondary), key=lambda account: account.id):
            await lock_user_for_update(db, account)

    if primary.status == UserStatus.DELETED.value:
        raise ValueError(f'Основной пользователь (id={primary_user_id}) удалён')
    if secondary.status == UserStatus.DELETED.value:
        raise ValueError(f'Вторичный пользователь (id={secondary_user_id}) уже удалён')

    logger.info(
        'Начинаем мерж аккаунтов',
        primary_id=primary.id,
        secondary_id=secondary.id,
        keep_subscription_from=keep_subscription_from,
        provider=provider,
        provider_id=provider_id,
    )

    # 1. Перенос OAuth ID
    # Два прохода: сначала очищаем secondary (flush для освобождения unique constraint),
    # затем устанавливаем на primary. Без этого SQLAlchemy может отправить UPDATE primary
    # раньше UPDATE secondary, что вызовет UniqueViolation.
    # A merge can move or delete subscriptions and panel identities. Keep the
    # snapshot owner stable until every open grace overlay is restored.
    from app.services.grace_access_runtime import ensure_no_open_grace_for_users

    await ensure_no_open_grace_for_users(db, (primary_user_id, secondary_user_id))
    from app.services.payhot_recurrent_guard import stage_payhot_owner_cancellation

    # Consent belongs to the original payer, never silently move a bank mandate.
    await stage_payhot_owner_cancellation(db, primary_user_id, reason='account_merge')
    await stage_payhot_owner_cancellation(db, secondary_user_id, reason='account_merge')

    oauth_transfers: list[tuple[str, object]] = []
    for field in _OAUTH_FIELDS:
        secondary_value = getattr(secondary, field)
        primary_value = getattr(primary, field)
        if secondary_value and not primary_value:
            oauth_transfers.append((field, secondary_value))
            setattr(secondary, field, None)

    if oauth_transfers:
        await db.flush()  # Освобождаем unique constraints перед переносом
        for field, value in oauth_transfers:
            setattr(primary, field, value)
            logger.info(
                'Перенесён OAuth ID',
                field=field,
                primary_id=primary.id,
                secondary_id=secondary.id,
            )

    # 2. Перенос telegram_id (unique constraint — тот же паттерн: очистка → flush → установка)
    if secondary.telegram_id and not primary.telegram_id:
        transferred_tg_id = secondary.telegram_id
        secondary.telegram_id = None
        await db.flush()
        primary.telegram_id = transferred_tg_id
        logger.info(
            'Перенесён telegram_id',
            primary_id=primary.id,
            secondary_id=secondary.id,
        )

    # 3. Перенос email + password (unique constraint на email — тот же паттерн).
    # Email у аккаунта один, поэтому остаётся тот, за которым стоит способ входа:
    # пароль — осознанный логин, email от OAuth-провайдера — производный (сам вход
    # через провайдера сохраняется по provider id). Раньше email с паролем
    # поглощаемого аккаунта пропадал, стоило инициатору иметь любой email — хотя
    # страница объединения обещает «все способы входа объединятся» (жалоба 2026-09-14).
    # Источник подтверждения едет вместе с email: пустой источник считается доверенным
    # для ADMIN_EMAILS, и терять его — значит доверять непроверенному адресу.
    secondary_login_wins = bool(secondary.password_hash) and not primary.password_hash
    if secondary.email and (not primary.email or secondary_login_wins):
        replaced_email = primary.email
        transferred_email = secondary.email
        transferred_verified = secondary.email_verified
        transferred_verified_at = secondary.email_verified_at
        transferred_source = getattr(secondary, 'email_verification_source', None)
        transferred_password_hash = secondary.password_hash
        # Очищаем на secondary и flush перед установкой на primary
        secondary.email = None
        secondary.email_verified = False
        secondary.email_verified_at = None
        secondary.email_verification_source = None
        secondary.password_hash = None
        await db.flush()
        primary.email = transferred_email
        primary.email_verified = transferred_verified
        primary.email_verified_at = transferred_verified_at
        primary.email_verification_source = transferred_source
        primary.password_hash = transferred_password_hash
        # Хвосты, выданные на прежний адрес primary (или без адреса): ссылка
        # подтверждения, смена email и сброс пароля к перенесённому адресу не относятся.
        primary.email_verification_token = None
        primary.email_verification_expires = None
        primary.email_change_new = None
        primary.email_change_code = None
        primary.email_change_expires = None
        primary.password_reset_token = None
        primary.password_reset_expires = None
        logger.info(
            'Перенесены email и пароль',
            primary_id=primary.id,
            secondary_id=secondary.id,
            replaced_oauth_email=bool(replaced_email),
        )

    # Рефералов считаем ДО переназначения цепочки (§9): после него они все у primary.
    absorbed_referrals = await _count_referrals(db, secondary.id) if secondary.referral_code else 0
    keep_absorbed_referral_code = absorbed_referrals > 0 and await _count_referrals(db, primary.id) == 0

    # 3a. Две заявки на вывод в ожидании: более новая отменяется, удержание — на
    # баланс своего аккаунта до переноса баланса (иначе шаг 10 упрётся в индекс
    # «одна заявка в ожидании на пользователя»).
    if isinstance(primary, User):
        await _cancel_newer_pending_withdrawal(db, primary, secondary)

    # 4. Суммируем баланс (включая отрицательный — долг не должен исчезать)
    transferred_kopeks = secondary.balance_kopeks
    if transferred_kopeks != 0:
        primary.balance_kopeks += transferred_kopeks
        secondary.balance_kopeks = 0
        logger.info(
            'Перенесён баланс',
            primary_id=primary.id,
            secondary_id=secondary.id,
            transferred_kopeks=transferred_kopeks,
        )

    # 4a. Объединение булевых флагов (True побеждает — пользователь имел опыт)
    if secondary.has_had_paid_subscription and not primary.has_had_paid_subscription:
        primary.has_had_paid_subscription = True
    if secondary.has_made_first_topup and not primary.has_made_first_topup:
        primary.has_made_first_topup = True
    # Полученный триал тоже переносится (позднейшая отметка): объединение
    # аккаунтов не должно открывать триал заново.
    secondary_trial_used_at = getattr(secondary, 'trial_used_at', None)
    primary_trial_used_at = getattr(primary, 'trial_used_at', None)
    if secondary_trial_used_at is not None and (
        primary_trial_used_at is None or secondary_trial_used_at > primary_trial_used_at
    ):
        primary.trial_used_at = secondary_trial_used_at

    # 4b. Объединение ограничений (берём наиболее строгое)
    if secondary.restriction_topup and not primary.restriction_topup:
        primary.restriction_topup = True
    if secondary.restriction_subscription and not primary.restriction_subscription:
        primary.restriction_subscription = True
    if secondary.restriction_reason and not primary.restriction_reason:
        primary.restriction_reason = secondary.restriction_reason

    # 4c. Суммируем использованные промокоды
    if secondary.used_promocodes:
        primary.used_promocodes = (primary.used_promocodes or 0) + secondary.used_promocodes

    # Удаления пользователей из RemnaWave откладываем: внешний вызов нельзя
    # откатить вместе с БД. Если caller передал список — он выполнит удаления
    # ПОСЛЕ commit; иначе выполняем их в конце, когда вся работа с БД прошла.
    pending_remnawave_deletions: list[int] = (
        deferred_remnawave_deletions if deferred_remnawave_deletions is not None else []
    )

    # 5. Мерж подписок
    await _handle_subscription_merge(db, primary, secondary, keep_subscription_from, pending_remnawave_deletions)

    # 6. Переназначение транзакций
    await db.execute(update(Transaction).where(Transaction.user_id == secondary.id).values(user_id=primary.id))

    # PayHot financial delivery is durable; transfer its account target in the
    # same transaction as the invoice owner. Guest targets are purchase IDs.
    from app.services.payhot_recurrent_guard import ordinary_payhot_invoice_condition

    pending_payhot = await db.scalars(
        select(PayHotPayment)
        .where(
            PayHotPayment.user_id == secondary.id,
            ordinary_payhot_invoice_condition(),
            PayHotPayment.is_paid.is_(True),
            PayHotPayment.fulfillment_state['kind'].as_string() == 'topup',
            PayHotPayment.fulfillment_state['state'].as_string() != 'done',
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for payment in pending_payhot:
        state = dict(payment.fulfillment_state or {})
        if state.get('target_id') == secondary.id:
            payment.fulfillment_state = {**state, 'target_id': primary.id}

    # 7. Переназначение всех платёжных таблиц
    for payment_model in _PAYMENT_MODELS:
        transfer = update(payment_model).where(payment_model.user_id == secondary.id)
        if payment_model is PayHotPayment:
            transfer = transfer.where(ordinary_payhot_invoice_condition())
        await db.execute(transfer.values(user_id=primary.id))

    # 7b. Переназначение saved_payment_methods (FK без ondelete)
    await db.execute(
        update(SavedPaymentMethod).where(SavedPaymentMethod.user_id == secondary.id).values(user_id=primary.id)
    )

    # 8. Переназначение referral_earnings
    # 8a. Удаляем cross-referral записи между участниками мержа (иначе станут self-referral)
    await db.execute(
        delete(ReferralEarning).where(
            or_(
                and_(ReferralEarning.user_id == secondary.id, ReferralEarning.referral_id == primary.id),
                and_(ReferralEarning.user_id == primary.id, ReferralEarning.referral_id == secondary.id),
            )
        )
    )
    # 8b. Переназначение оставшихся записей.
    # Частичный уникальный индекс uq_referral_earnings_registration_pending
    # (user_id, referral_id) WHERE reason='referral_registration_pending'. Если оба
    # аккаунта приглашены одним реферером (или пригласили одного человека), перенос
    # создаёт дубликат → сначала удаляем коллизии, как в секциях 10c/10h.
    reg_pending = ReferralEarning.reason == 'referral_registration_pending'
    # (i) перенос user_id: убрать pending-строки secondary, дублирующие primary по referral_id
    primary_pending_referral_ids = select(ReferralEarning.referral_id).where(
        ReferralEarning.user_id == primary.id, reg_pending
    )
    await db.execute(
        delete(ReferralEarning).where(
            ReferralEarning.user_id == secondary.id,
            reg_pending,
            ReferralEarning.referral_id.in_(primary_pending_referral_ids),
        )
    )
    await db.execute(update(ReferralEarning).where(ReferralEarning.user_id == secondary.id).values(user_id=primary.id))
    # (ii) перенос referral_id: убрать pending-строки secondary, дублирующие primary по user_id
    primary_pending_user_ids = select(ReferralEarning.user_id).where(
        ReferralEarning.referral_id == primary.id, reg_pending
    )
    await db.execute(
        delete(ReferralEarning).where(
            ReferralEarning.referral_id == secondary.id,
            reg_pending,
            ReferralEarning.user_id.in_(primary_pending_user_ids),
        )
    )
    await db.execute(
        update(ReferralEarning).where(ReferralEarning.referral_id == secondary.id).values(referral_id=primary.id)
    )

    # 9. Переназначение реферальной цепочки (исключая self-referral)
    await db.execute(
        update(User).where(User.referred_by_id == secondary.id, User.id != primary.id).values(referred_by_id=primary.id)
    )
    # Если primary был приглашён secondary — очищаем (нельзя ссылаться на самого себя)
    if primary.referred_by_id == secondary.id:
        primary.referred_by_id = None

    # Переносим реферальную связь secondary → primary (если primary не имеет своей)
    if primary.referred_by_id is None and secondary.referred_by_id is not None:
        if secondary.referred_by_id != primary.id:
            primary.referred_by_id = secondary.referred_by_id

    # 9b. Петля из двух и более звеньев проверками на self-referral выше не ловится.
    await _break_referral_cycle_through(db, primary)

    # 9c. Уровень перенесённых начислений мог перестать соответствовать цепочке.
    # Только в режиме цепочки: там level — расстояние, и слияние его меняет.
    # В режиме рангов level это ступень партнёра, расстояние всегда 1, и пересчёт
    # переписал бы ранг в единицу — обнулив вместе с ним и учёт лимита выплат.
    if settings.is_referral_levels_scheme() and not settings.is_referral_tier_levels():
        await _repair_referral_levels(db, primary)

    # 10. Переназначение withdrawal_requests
    await db.execute(
        update(WithdrawalRequest).where(WithdrawalRequest.user_id == secondary.id).values(user_id=primary.id)
    )
    # processed_by — админский FK, обнуляем (не переносим на primary, чтобы не искажать аудит)
    await db.execute(
        update(WithdrawalRequest).where(WithdrawalRequest.processed_by == secondary.id).values(processed_by=None)
    )

    # 10a. Переназначение subscription_conversions, subscription_events, discount_offers
    await db.execute(
        update(SubscriptionConversion).where(SubscriptionConversion.user_id == secondary.id).values(user_id=primary.id)
    )
    await db.execute(
        update(SubscriptionEvent).where(SubscriptionEvent.user_id == secondary.id).values(user_id=primary.id)
    )
    await db.execute(update(DiscountOffer).where(DiscountOffer.user_id == secondary.id).values(user_id=primary.id))

    # 10b. Переназначение user_promo_groups (composite PK: user_id + promo_group_id)
    # Сначала удаляем дубликаты членства в группах, затем переназначаем оставшиеся
    primary_group_ids = select(UserPromoGroup.promo_group_id).where(UserPromoGroup.user_id == primary.id)
    await db.execute(
        delete(UserPromoGroup).where(
            UserPromoGroup.user_id == secondary.id,
            UserPromoGroup.promo_group_id.in_(primary_group_ids),
        )
    )
    await db.execute(update(UserPromoGroup).where(UserPromoGroup.user_id == secondary.id).values(user_id=primary.id))

    # 10c. Переназначение poll_responses (unique: poll_id + user_id)
    # Сначала удаляем дубликаты ответов на опросы, затем переназначаем оставшиеся
    primary_poll_ids = select(PollResponse.poll_id).where(PollResponse.user_id == primary.id)
    await db.execute(
        delete(PollResponse).where(
            PollResponse.user_id == secondary.id,
            PollResponse.poll_id.in_(primary_poll_ids),
        )
    )
    await db.execute(update(PollResponse).where(PollResponse.user_id == secondary.id).values(user_id=primary.id))

    # 10d. Переназначение promo_offer_logs (без unique constraint — простое переназначение)
    await db.execute(update(PromoOfferLog).where(PromoOfferLog.user_id == secondary.id).values(user_id=primary.id))

    # 10e. Переназначение advertising_campaign_registrations (unique: campaign_id + user_id)
    primary_campaign_ids = select(AdvertisingCampaignRegistration.campaign_id).where(
        AdvertisingCampaignRegistration.user_id == primary.id
    )
    await db.execute(
        delete(AdvertisingCampaignRegistration).where(
            AdvertisingCampaignRegistration.user_id == secondary.id,
            AdvertisingCampaignRegistration.campaign_id.in_(primary_campaign_ids),
        )
    )
    await db.execute(
        update(AdvertisingCampaignRegistration)
        .where(AdvertisingCampaignRegistration.user_id == secondary.id)
        .values(user_id=primary.id)
    )

    # 10f. Переназначение contest_attempts (unique: round_id + user_id)
    primary_round_ids = select(ContestAttempt.round_id).where(ContestAttempt.user_id == primary.id)
    await db.execute(
        delete(ContestAttempt).where(
            ContestAttempt.user_id == secondary.id,
            ContestAttempt.round_id.in_(primary_round_ids),
        )
    )
    await db.execute(update(ContestAttempt).where(ContestAttempt.user_id == secondary.id).values(user_id=primary.id))

    # 10g. Удаляем роли secondary (НЕ переносим — предотвращает эскалацию привилегий через мерж)
    await db.execute(delete(UserRole).where(UserRole.user_id == secondary.id))
    # assigned_by — админский FK, обнуляем (не переносим на primary, чтобы не искажать аудит)
    await db.execute(update(UserRole).where(UserRole.assigned_by == secondary.id).values(assigned_by=None))

    # 10h. Переназначение referral_contest_events (unique: contest_id + referral_id)
    # Удаляем cross-referral события между участниками мержа
    await db.execute(
        delete(ReferralContestEvent).where(
            or_(
                and_(ReferralContestEvent.referrer_id == secondary.id, ReferralContestEvent.referral_id == primary.id),
                and_(ReferralContestEvent.referrer_id == primary.id, ReferralContestEvent.referral_id == secondary.id),
            )
        )
    )
    # Дедупликация по (contest_id, referral_id) перед переназначением referral_id
    primary_referral_contest_ids = select(ReferralContestEvent.contest_id).where(
        ReferralContestEvent.referral_id == primary.id
    )
    await db.execute(
        delete(ReferralContestEvent).where(
            ReferralContestEvent.referral_id == secondary.id,
            ReferralContestEvent.contest_id.in_(primary_referral_contest_ids),
        )
    )
    await db.execute(
        update(ReferralContestEvent)
        .where(ReferralContestEvent.referral_id == secondary.id)
        .values(referral_id=primary.id)
    )
    await db.execute(
        update(ReferralContestEvent)
        .where(ReferralContestEvent.referrer_id == secondary.id)
        .values(referrer_id=primary.id)
    )

    # 10i. Переназначение promocode_uses (unique constraint: user_id + promocode_id)
    primary_promo_ids = select(PromoCodeUse.promocode_id).where(PromoCodeUse.user_id == primary.id)
    await db.execute(
        delete(PromoCodeUse).where(
            PromoCodeUse.user_id == secondary.id,
            PromoCodeUse.promocode_id.in_(primary_promo_ids),
        )
    )
    await db.execute(update(PromoCodeUse).where(PromoCodeUse.user_id == secondary.id).values(user_id=primary.id))

    # 10j. Переназначение partner_applications
    await db.execute(
        update(PartnerApplication).where(PartnerApplication.user_id == secondary.id).values(user_id=primary.id)
    )
    # processed_by — админский FK, обнуляем
    await db.execute(
        update(PartnerApplication).where(PartnerApplication.processed_by == secondary.id).values(processed_by=None)
    )

    # 10k. Переназначение tickets, ticket_messages, ticket_notifications
    await db.execute(update(Ticket).where(Ticket.user_id == secondary.id).values(user_id=primary.id))
    await db.execute(update(TicketMessage).where(TicketMessage.user_id == secondary.id).values(user_id=primary.id))
    await db.execute(
        update(TicketNotification).where(TicketNotification.user_id == secondary.id).values(user_id=primary.id)
    )

    # 10l. Переназначение wheel_spins
    await db.execute(update(WheelSpin).where(WheelSpin.user_id == secondary.id).values(user_id=primary.id))

    # 10m. Обновление FK ссылок в advertising_campaigns
    # partner_user_id — владение (переназначаем)
    await db.execute(
        update(AdvertisingCampaign)
        .where(AdvertisingCampaign.partner_user_id == secondary.id)
        .values(partner_user_id=primary.id)
    )
    # created_by — админский FK, обнуляем
    await db.execute(
        update(AdvertisingCampaign).where(AdvertisingCampaign.created_by == secondary.id).values(created_by=None)
    )

    # 10n. Переназначение sent_notifications
    await db.execute(
        update(SentNotification).where(SentNotification.user_id == secondary.id).values(user_id=primary.id)
    )

    # 10o. Переназначение button_click_logs
    await db.execute(update(ButtonClickLog).where(ButtonClickLog.user_id == secondary.id).values(user_id=primary.id))

    # 10p. Переназначение support_audit_logs
    # actor_user_id — кто действовал (админский FK), обнуляем
    await db.execute(
        update(SupportAuditLog).where(SupportAuditLog.actor_user_id == secondary.id).values(actor_user_id=None)
    )
    # target_user_id — над кем действовали (пользовательский FK), переназначаем
    await db.execute(
        update(SupportAuditLog).where(SupportAuditLog.target_user_id == secondary.id).values(target_user_id=primary.id)
    )

    # 10q. Переназначение admin_audit_log
    await db.execute(update(AdminAuditLog).where(AdminAuditLog.user_id == secondary.id).values(user_id=primary.id))

    # 10r. Обнуление created_by / admin_id FK ссылок в админских таблицах
    # (не переносим на primary — сохраняем целостность аудита; AdminAuditLog.user_id не nullable, переназначаем)
    await db.execute(update(PromoCode).where(PromoCode.created_by == secondary.id).values(created_by=None))
    await db.execute(update(ReferralContest).where(ReferralContest.created_by == secondary.id).values(created_by=None))
    await db.execute(
        update(PromoOfferTemplate).where(PromoOfferTemplate.created_by == secondary.id).values(created_by=None)
    )
    await db.execute(update(BroadcastHistory).where(BroadcastHistory.admin_id == secondary.id).values(admin_id=None))
    await db.execute(update(Poll).where(Poll.created_by == secondary.id).values(created_by=None))
    await db.execute(update(UserMessage).where(UserMessage.created_by == secondary.id).values(created_by=None))
    await db.execute(update(WelcomeText).where(WelcomeText.created_by == secondary.id).values(created_by=None))
    await db.execute(update(PinnedMessage).where(PinnedMessage.created_by == secondary.id).values(created_by=None))
    await db.execute(update(AdminRole).where(AdminRole.created_by == secondary.id).values(created_by=None))
    await db.execute(update(AccessPolicy).where(AccessPolicy.created_by == secondary.id).values(created_by=None))
    await db.execute(update(NewsArticle).where(NewsArticle.created_by == secondary.id).values(created_by=None))

    # 10s. Переназначение guest_purchases (оба FK — buyer_user_id и user_id)
    await db.execute(
        update(GuestPurchase).where(GuestPurchase.buyer_user_id == secondary.id).values(buyer_user_id=primary.id)
    )
    await db.execute(update(GuestPurchase).where(GuestPurchase.user_id == secondary.id).values(user_id=primary.id))

    # 11. Инвалидация refresh-токенов обоих пользователей (после мержа будет создан новый)
    now = datetime.now(UTC)
    await db.execute(
        update(CabinetRefreshToken)
        .where(
            CabinetRefreshToken.user_id.in_([primary.id, secondary.id]),
            CabinetRefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )

    # 12. Перенос partner_status (оставляем более приоритетный)
    primary_priority = _PARTNER_STATUS_PRIORITY.get(primary.partner_status, 0)
    secondary_priority = _PARTNER_STATUS_PRIORITY.get(secondary.partner_status, 0)
    if secondary_priority > primary_priority:
        primary.partner_status = secondary.partner_status
        logger.info(
            'Перенесён partner_status',
            primary_id=primary.id,
            secondary_id=secondary.id,
            new_status=primary.partner_status,
        )

    # 13. Перенос referral_commission_percent
    if secondary.referral_commission_percent is not None and primary.referral_commission_percent is None:
        primary.referral_commission_percent = secondary.referral_commission_percent
        logger.info(
            'Перенесён referral_commission_percent',
            primary_id=primary.id,
            secondary_id=secondary.id,
            value=primary.referral_commission_percent,
        )

    # 13a. Реферальный код — один на аккаунт. Остаётся тот, по которому люди уже
    # приходили: иначе разосланная ссылка поглощённого аккаунта умирает вместе с ним.
    # Оба в ходу или оба без рефералов — остаётся код инициатора.
    if keep_absorbed_referral_code:
        transferred_code = secondary.referral_code
        secondary.referral_code = None
        await db.flush()  # unique constraint
        primary.referral_code = transferred_code
        logger.info(
            'Перенесён реферальный код (по нему уже приходили люди)',
            primary_id=primary.id,
            secondary_id=secondary.id,
            referrals=absorbed_referrals,
        )

    # 13b. Промогруппа — остаётся более высокая по приоритету: скидки не должны пропасть.
    secondary_group_id = getattr(secondary, 'promo_group_id', None)
    if secondary_group_id is not None:
        primary_group_id = getattr(primary, 'promo_group_id', None)
        secondary_priority = await _promo_group_priority(db, secondary_group_id)
        primary_priority = await _promo_group_priority(db, primary_group_id)
        if primary_group_id is None or secondary_priority > primary_priority:
            primary.promo_group_id = secondary_group_id
            logger.info(
                'Перенесена промогруппа',
                primary_id=primary.id,
                secondary_id=secondary.id,
                promo_group_id=secondary_group_id,
            )

    # 13c. Дата регистрации — самая ранняя: «история сохранится».
    if secondary.created_at and (primary.created_at is None or secondary.created_at < primary.created_at):
        primary.created_at = secondary.created_at

    # 13d. Пустые поля профиля заполняем из поглощённого аккаунта; язык и заполненное не трогаем.
    for field in ('username', 'first_name', 'last_name'):
        if not getattr(primary, field, None) and getattr(secondary, field, None):
            setattr(primary, field, getattr(secondary, field))

    # 14. Помечаем secondary как удалённый и очищаем ВСЕ unique constraint и FK поля
    # NOTE: In multi-tariff mode, all secondary subscriptions were already transferred to primary
    # in _handle_subscription_merge. Do NOT clear their remnawave_id — they are now primary's subs.
    secondary.status = UserStatus.DELETED.value
    secondary.referral_code = None
    secondary.remnawave_id = None
    # Историческая колонка: не читается, но unique — на тумбстоуне обнуляем, чтобы
    # не держать констрейнт занятым (поведение сохранено с 2.8.x).
    secondary.remnawave_uuid = None
    secondary.referred_by_id = None
    secondary.email = None
    secondary.email_verified = False
    secondary.email_verified_at = None
    secondary.email_verification_source = None
    secondary.email_verification_token = None
    secondary.email_verification_expires = None
    secondary.email_change_new = None
    secondary.email_change_code = None
    secondary.email_change_expires = None
    secondary.password_hash = None
    secondary.password_reset_token = None
    secondary.password_reset_expires = None
    secondary.telegram_id = None
    for field in _OAUTH_FIELDS:
        if getattr(secondary, field) is not None:
            setattr(secondary, field, None)
    secondary.updated_at = now

    logger.info(
        'Мерж аккаунтов завершён',
        primary_id=primary.id,
        secondary_id=secondary.id,
        provider=provider,
    )

    # 15. flush (не commit — caller управляет транзакцией)
    await db.flush()

    # Если caller не взял отложенные удаления на себя (передал None) — выполняем
    # их здесь, после ВСЕЙ работы с БД. Сбой мержа выше (IntegrityError и т.п.)
    # происходит до этой точки, поэтому удалённого в панели юзера при откате не
    # останется. Идеальный путь (удаление строго после commit) — у caller'а,
    # передающего список (см. execute_merge_endpoint).
    if deferred_remnawave_deletions is None:
        await flush_remnawave_deletions(pending_remnawave_deletions)

    return primary
