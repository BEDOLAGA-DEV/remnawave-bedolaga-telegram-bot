"""Admin routes for managing users in cabinet."""

import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import Integer, delete as sa_delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.cabinet.routes.subscription_modules.helpers import _load_traffic_accounting_fields
from app.cabinet.utils.device_ownership import verify_hwid_belongs_to_user
from app.config import settings
from app.database.crud.campaign import get_campaign_registration_by_user
from app.database.crud.subscription import (
    SubscriptionChangedUnderLock,
    extend_subscription,
)
from app.database.crud.subscription_segments import segment_condition, subscription_segment
from app.database.crud.tariff import get_tariff_by_id
from app.database.crud.user import (
    add_user_balance,
    delete_user as soft_delete_user,
    get_referrals,
    get_user_by_id,
    get_user_by_telegram_id,
    get_users_count,
    get_users_list,
    get_users_spending_stats,
    get_users_statistics,
    subtract_user_balance,
)
from app.database.crud.user_device_alias import (
    delete_alias,
    get_aliases_for_user,
    normalize_alias,
    set_alias,
)
from app.database.crud.user_promo_group import sync_user_primary_promo_group
from app.database.models import (
    GuestPurchase,
    PaymentMethod,
    PromoGroup,
    ReferralEarning,
    Subscription,
    SubscriptionServer,
    SubscriptionStatus,
    TrafficPurchase,
    Transaction,
    TransactionType,
    User,
    UserPromoGroup,
    UserStatus,
)
from app.services.panel_sync import (
    ADMIN_PULL,
    GRACE_MARKER_FIELDS,
    ROUTINE,
    PanelAccountOwnedByAnotherUser,
    find_foreign_panel_owner,
    is_subscription_live,
    link_subscription_panel_identity,
    project_onto_subscription,
    read_panel_user,
)
from app.services.panel_sync.fields import narrow_push_fields
from app.services.permission_service import PermissionService
from app.services.rbac_bootstrap_service import has_proven_email
from app.services.user_activity_service import UnknownActivityTypes, UserActivityResponse, collect_user_activity
from app.utils.device_client import parse_client_app
from app.utils.subscription_time import local_days_until
from app.utils.subscription_utils import coerce_panel_device_limit
from app.utils.timezone import local_day_start, panel_datetime_to_utc

from ..auth.session_lifecycle import revoke_all_cabinet_sessions
from ..dependencies import get_cabinet_db, require_permission
from ..schemas.users import (
    AdminUserGiftItem,
    AdminUserGiftsResponse,
    AssignReferrerRequest,
    AssignReferrerResponse,
    DeleteDeviceResponse,
    DeleteUserRequest,
    DeleteUserResponse,
    DeviceInfo,
    DisableUserRequest,
    DisableUserResponse,
    DisputeDepositRequest,
    DisputeDepositResponse,
    FullDeleteUserRequest,
    FullDeleteUserResponse,
    PanelSyncStatusResponse,
    PanelUserInfo,
    PeriodPriceInfo,
    RemoveReferralResponse,
    RemoveReferrerResponse,
    RenameDeviceRequest,
    RenameDeviceResponse,
    ResetDevicesResponse,
    ResetSubscriptionRequest,
    ResetSubscriptionResponse,
    ResetTrialRequest,
    ResetTrialResponse,
    SendUserMessageRequest,
    SendUserMessageResponse,
    SortByEnum,
    SortOrderEnum,
    SubscriptionListItem,
    SyncFromPanelRequest,
    SyncFromPanelResponse,
    SyncToPanelRequest,
    SyncToPanelResponse,
    TrafficPurchaseItem,
    UpdateBalanceRequest,
    UpdateBalanceResponse,
    UpdatePromoGroupRequest,
    UpdatePromoGroupResponse,
    UpdateReferralCommissionRequest,
    UpdateReferralCommissionResponse,
    UpdateRestrictionsRequest,
    UpdateRestrictionsResponse,
    UpdateSubscriptionRequest,
    UpdateSubscriptionResponse,
    UpdateUserStatusRequest,
    UpdateUserStatusResponse,
    UserAvailableTariffItem,
    UserAvailableTariffsResponse,
    UserByRemnawaveResponse,
    UserDetailResponse,
    UserDevicesResponse,
    UserListItem,
    UserNodeUsageItem,
    UserNodeUsageResponse,
    UserPanelInfoResponse,
    UserPromoGroupInfo,
    UserReferralInfo,
    UsersListResponse,
    UsersStatsResponse,
    UserStatusEnum,
    UserSubscriptionInfo,
    UserTransactionItem,
)


logger = structlog.get_logger(__name__)

router = APIRouter(prefix='/admin/users', tags=['Cabinet Admin Users'])


async def _get_owned_subscription_or_404(db: AsyncSession, subscription_id: int, user_id: int) -> Subscription:
    """Load a subscription only when it belongs to the route's user.

    Subscription ids are not authorization credentials: every admin
    multi-tariff operation that receives one must constrain this lookup by the
    path user id as well.  A single not-found response deliberately prevents
    distinguishing an absent row from somebody else's subscription.
    """
    result = await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.user_id == user_id,
        )
    )
    subscription = result.scalar_one_or_none()
    if not subscription:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Subscription not found for this user')
    return subscription


#: Что именно строка списка обязана показать — зависит от открытой выборки.
HIGHLIGHT_TRAFFIC = 'traffic'
HIGHLIGHT_STATUS_PREFIX = 'status:'


def _soonest(subscriptions: list[Subscription]) -> Subscription:
    """Ближайшая к окончанию — по ней человек и оценивает, что у него кончается."""
    return min(subscriptions, key=lambda s: (s.end_date is None, s.end_date))


def _row_subscription(subs: list[Subscription], highlight: str | None) -> Subscription | None:
    """Подписка, которую показывает строка списка.

    По умолчанию — ближайшая к окончанию среди живых: так строка совпадает с
    сортировкой по окончанию (при мультитарифе иначе выходило расхождение —
    список отсортирован по одной дате, а в строке показана другая).

    Но если выборка нашла человека по конкретной подписке, показать надо именно
    её. В «Трафике на исходе» строка показывала полосу «0 / 600 ГБ» у человека,
    который попал туда из-за другого тарифа, забитого под завязку, — и выборка
    выглядела сломанной.
    """
    if not subs:
        return None

    if highlight == HIGHLIGHT_TRAFFIC:
        # Те же кандидаты, что в traffic_low: старый/отключённый тариф с
        # большим расходом не должен вытеснять подписку, по которой найден человек.
        with_limit = [
            s
            for s in subs
            if s.status
            in (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIAL.value, SubscriptionStatus.LIMITED.value)
            and s.end_date is not None
            and not s.is_expired
            and (s.traffic_limit_gb or 0) > 0
        ]
        if with_limit:
            return max(with_limit, key=lambda s: (s.traffic_used_gb or 0.0) / s.traffic_limit_gb)
    elif highlight and highlight.startswith(HIGHLIGHT_STATUS_PREFIX):
        wanted = highlight.removeprefix(HIGHLIGHT_STATUS_PREFIX)
        same_status = [s for s in subs if subscription_segment(s) == wanted]
        if same_status:
            return _soonest(same_status)

    live = [s for s in subs if s.is_active]
    return _soonest(live) if live else subs[0]


def _grace_until(subscription: Subscription | None) -> datetime | None:
    """До какого числа открыт временный доступ; ``None`` — обычная подписка.

    Пока грейс-сессия открыта, в панели стоит её оверлей: человек с истёкшей
    подпиской продолжает пользоваться VPN. По списку это было не отличить от
    просто истёкшей — админ видел «истекла» и не понимал, почему человек в сети.
    """
    if subscription is None or not subscription.grace_session_open:
        return None
    return subscription.grace_overlay_expire_at


def _build_user_list_item(user: User, spending_stats: dict = None, highlight: str | None = None) -> UserListItem:
    """Build UserListItem from User model."""
    stats = spending_stats or {}
    user_stats = stats.get(user.id, {'total_spent': 0, 'purchase_count': 0})

    subscription_status = None
    subscription_is_trial = False
    subscription_end_date = None
    has_subscription = False
    tariff_id = None
    tariff_name = None
    traffic_used_gb = 0.0
    traffic_limit_gb = 0
    device_limit = 0
    days_remaining = 0

    subs = getattr(user, 'subscriptions', None) or []
    subscription = _row_subscription(subs, highlight)
    if subscription:
        has_subscription = True
        # Сегмент, а не сырой статус: чип строки показывает «Триал N дн.» и «истекла»
        # ровно по тем же правилам, по которым человек попал в выборку.
        subscription_status = subscription_segment(subscription)
        subscription_is_trial = subscription.is_trial
        subscription_end_date = subscription.end_date
        tariff_id = subscription.tariff_id
        tariff_name = subscription.tariff.name if subscription.tariff else None
        traffic_used_gb = subscription.traffic_used_gb or 0.0
        traffic_limit_gb = subscription.traffic_limit_gb or 0
        device_limit = subscription.device_limit or 0
        if subscription.end_date:
            days_remaining = local_days_until(subscription.end_date)

    # Build per-subscription list (always — bulk actions need it for any mode)
    sub_list: list[SubscriptionListItem] = []
    if subs:
        for s in subs:
            s_days = 0
            if s.end_date:
                s_delta = s.end_date - datetime.now(UTC)
                s_days = max(0, s_delta.days)
            sub_list.append(
                SubscriptionListItem(
                    id=s.id,
                    tariff_id=s.tariff_id,
                    tariff_name=s.tariff.name if s.tariff else None,
                    status=s.status,
                    is_trial=bool(s.is_trial),
                    end_date=s.end_date,
                    days_remaining=s_days,
                    traffic_used_gb=s.traffic_used_gb or 0.0,
                    traffic_limit_gb=s.traffic_limit_gb or 0,
                    device_limit=s.device_limit or 0,
                    grace_until=_grace_until(s),
                )
            )

    return UserListItem(
        id=user.id,
        telegram_id=user.telegram_id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        full_name=user.full_name,
        status=user.status,
        balance_kopeks=user.balance_kopeks,
        balance_rubles=user.balance_rubles,
        created_at=user.created_at,
        last_activity=user.last_activity,
        has_subscription=has_subscription,
        subscription_status=subscription_status,
        subscription_is_trial=subscription_is_trial,
        subscription_end_date=subscription_end_date,
        tariff_id=tariff_id,
        tariff_name=tariff_name,
        traffic_used_gb=traffic_used_gb,
        traffic_limit_gb=traffic_limit_gb,
        device_limit=device_limit,
        days_remaining=days_remaining,
        grace_until=_grace_until(subscription),
        subscriptions=sub_list,
        promo_group_id=user.promo_group_id,
        promo_group_name=user.promo_group.name if user.promo_group else None,
        total_spent_kopeks=user_stats.get('total_spent', 0),
        purchase_count=user_stats.get('purchase_count', 0),
        has_restrictions=user.has_restrictions,
        restriction_topup=user.restriction_topup,
        restriction_subscription=user.restriction_subscription,
    )


def _build_subscription_info(subscription: Subscription, tariff_name: str | None = None) -> UserSubscriptionInfo:
    """Build UserSubscriptionInfo from Subscription model."""
    days_remaining = 0
    is_active = False

    if subscription.end_date:
        days_remaining = local_days_until(subscription.end_date)
        is_active = subscription.status == SubscriptionStatus.ACTIVE.value and subscription.end_date > datetime.now(UTC)

    return UserSubscriptionInfo(
        id=subscription.id,
        remnawave_id=subscription.remnawave_id,
        status=subscription.status,
        is_trial=subscription.is_trial,
        start_date=subscription.start_date,
        end_date=subscription.end_date,
        traffic_limit_gb=subscription.traffic_limit_gb,
        traffic_used_gb=subscription.traffic_used_gb or 0.0,
        device_limit=subscription.device_limit,
        tariff_id=subscription.tariff_id,
        tariff_name=tariff_name,
        autopay_enabled=subscription.autopay_enabled,
        is_active=is_active,
        days_remaining=days_remaining,
        grace_until=_grace_until(subscription),
    )


async def _build_subscription_info_async(db: AsyncSession, subscription: Subscription) -> UserSubscriptionInfo:
    """Build UserSubscriptionInfo from Subscription model, fetching tariff name and traffic purchases."""
    tariff_name = None
    if subscription.tariff_id:
        tariff = await get_tariff_by_id(db, subscription.tariff_id)
        if tariff:
            tariff_name = tariff.name

    # Fetch traffic purchases
    now = datetime.now(UTC)
    tp_query = (
        select(TrafficPurchase)
        .where(TrafficPurchase.subscription_id == subscription.id)
        .order_by(TrafficPurchase.created_at.desc())
    )
    tp_result = await db.execute(tp_query)
    purchases = tp_result.scalars().all()

    traffic_purchase_items = []
    for p in purchases:
        days_remaining = local_days_until(p.expires_at, now)
        is_expired = now >= p.expires_at
        traffic_purchase_items.append(
            TrafficPurchaseItem(
                id=p.id,
                traffic_gb=p.traffic_gb,
                expires_at=p.expires_at,
                created_at=p.created_at,
                days_remaining=days_remaining,
                is_expired=is_expired,
            )
        )

    info = _build_subscription_info(subscription, tariff_name=tariff_name)
    info.purchased_traffic_gb = getattr(subscription, 'purchased_traffic_gb', 0) or 0
    info.traffic_purchases = traffic_purchase_items

    # Управляемый учёт: расход и остаток — из учёта, как у пользователя. Сырой
    # счётчик панели при этом не сбрасывается вместе с базой и показывается
    # отдельно (UserPanelInfoResponse), а не как расход подписки.
    # Во время миграции (``migrating``) учёт уже ведёт баланс, если его состояние
    # готово (``traffic_accounting_summary`` тогда отвечает ``managed``); иначе
    # остаётся классический расход.
    accounting_mode = getattr(subscription, 'traffic_accounting_mode', None)
    if accounting_mode in ('managed', 'migrating'):
        accounting = await _load_traffic_accounting_fields(db, subscription)
        if accounting_mode == 'managed' or accounting.get('traffic_accounting_mode') == 'managed':
            info = info.model_copy(update={k: v for k, v in accounting.items() if k in type(info).model_fields})

    # Platega SBP auto-renewal status — admin-only, needs a DB query, so it
    # lives here rather than in the sync builder. Gated to avoid a needless
    # query when the feature is off.
    if settings.is_platega_recurrent_enabled():
        from app.database.crud import platega_subscription as sub_crud

        record = await sub_crud.get_active_platega_subscription_by_subscription(db, subscription.id)
        if record:
            info.sbp_recurring_status = record.status
            info.sbp_recurring_id = record.id

    return info


async def _sync_subscription_to_panel(
    db: AsyncSession,
    user: User,
    subscription: Subscription,
    reset_traffic: bool = False,
    reset_traffic_reason: str | None = None,
    pinned_subscription_identity: bool = False,
) -> dict:
    """Отправить подписку пользователя в панель Remnawave.

    Сборка запроса, поиск аккаунта, создание/обновление и запись связи живут в
    ``app/services/panel_sync`` — здесь остаётся только то, что специфично для
    кабинета: грейс-безопасные обёртки записи, сброс трафика по требованию
    админа и словарь изменений для ответа ручки.
    """
    if pinned_subscription_identity and not subscription.remnawave_id:
        # Fail-closed по задумке: подменять личность выбранной подписки пользовательским
        # идентификатором нельзя. Но вызывающие результат не смотрят и отвечают админу
        # success=True, поэтому без лога «продлил, а в панели не изменилось»
        # диагностировать нечем.
        logger.warning(
            'Skipped panel sync: selected subscription has no panel user id',
            user_id=getattr(user, 'id', None),
            subscription_id=getattr(subscription, 'id', None),
        )
        return {'skipped': True, 'reason': 'Selected subscription has no panel user id'}

    try:
        from app.config import settings
        from app.services.grace_access_runtime import (
            create_panel_user_grace_safe,
            update_panel_user_grace_safe,
        )
        from app.services.panel_sync import push_subscription
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        if not service.is_configured:
            logger.warning('Remnawave not configured, skipping panel sync for user', user_id=user.id)
            return {'skipped': True, 'reason': 'Remnawave not configured'}

        # Тариф нужен для стратегии сброса трафика и внешнего сквада; без
        # предзагрузки обращение к нему в async-контексте роняет запрос.
        try:
            await db.refresh(subscription, ['tariff'])
        except Exception:
            pass

        changes: dict = {}
        async with service.get_api_client() as api:
            result = await push_subscription(
                api,
                user,
                subscription,
                db=db,
                multi_tariff=pinned_subscription_identity or settings.is_multi_tariff_enabled(),
                pinned=pinned_subscription_identity,
                update_call=lambda **kwargs: update_panel_user_grace_safe(api, subscription.id, **kwargs),
                create_call=lambda **kwargs: create_panel_user_grace_safe(
                    api,
                    subscription.id,
                    adopt_short_uuid=subscription.remnawave_short_uuid,
                    **kwargs,
                ),
            )

            changes['action'] = result.action
            changes['panel_user_id'] = result.panel_user_id
            if result.action == 'created':
                logger.info('Created user in Remnawave panel', user_id=user.id, panel_user_id=result.panel_user_id)
            else:
                logger.info('Updated user in Remnawave panel', user_id=user.id)

            if (
                reset_traffic
                and result.panel_user_id
                and getattr(subscription, 'traffic_accounting_mode', None) not in ('managed', 'migrating')
            ):
                try:
                    await api.reset_user_traffic(result.panel_user_id)
                    changes['traffic_reset'] = True
                    reason_text = f' ({reset_traffic_reason})' if reset_traffic_reason else ''
                    logger.info('Reset RemnaWave traffic for user', user_id=user.id, reason=reason_text)
                except Exception as reset_exc:
                    logger.warning('Failed to reset RemnaWave traffic', user_id=user.id, error=reset_exc)

            user.last_remnawave_sync = datetime.now(UTC)
            await db.commit()

        return changes

    except Exception as e:
        logger.error('Error syncing user to panel', user_id=user.id, error=e)
        return {'error': str(e)}


@router.get('', response_model=UsersListResponse)
async def list_users(
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    search: str | None = Query(None, max_length=255),
    email: str | None = Query(None, max_length=255),
    status: UserStatusEnum | None = Query(None),
    subscription_status: str | None = Query(None, max_length=20),
    tariff_id: str | None = Query(None, max_length=255),
    promo_group_id: int | None = Query(None),
    campaign_id: int | None = Query(None),
    partner_id: int | None = Query(None),
    expires_within_days: int | None = Query(None, ge=0, le=365),
    active_within_minutes: int | None = Query(None, ge=1, le=1440),
    has_restrictions: bool | None = Query(None),
    has_subscription: bool | None = Query(None),
    purchase_count: int | None = Query(None, ge=0, le=0),
    traffic_used_percent_min: int | None = Query(None, ge=1, le=100),
    online: bool | None = Query(None),
    in_grace: bool | None = Query(None),
    sort_by: SortByEnum = Query(SortByEnum.CREATED_AT),
    sort_order: SortOrderEnum | None = Query(None),
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get paginated list of users with filtering and sorting.

    - **offset**: Pagination offset
    - **limit**: Number of users per page (max 200)
    - **search**: Search by telegram_id, username, first_name, last_name, email
    - **email**: Search by email
    - **status**: Filter by user status (active, blocked, deleted)
    - **expires_within_days**: Active subscription ends within N days (daily tariffs excluded)
    - **active_within_minutes**: Last activity in the bot or cabinet within N minutes
    - **online**: Only users connected to the VPN right now (by the panel's onlineAt)
    - **in_grace**: Only users with temporary access open right now (the «temporary until» mark); false — everyone else
    - **has_restrictions** / **has_subscription**: Restriction flags / any subscription at all
    - **purchase_count**: Only 0 is supported — users without a completed subscription payment
    - **traffic_used_percent_min**: Live subscription with at least N % of its traffic limit used (unlimited excluded)
    - **sort_by**: Sort field (created_at, balance, traffic, last_activity, total_spent, purchase_count, subscription_end_date, grace_until)
    - **sort_order**: asc / desc; omitted — soonest first for subscription_end_date and grace_until, largest/newest first otherwise
    """
    # Convert status enum to model enum
    user_status = None
    if status:
        user_status = UserStatus(status.value)

    # Map sort options
    order_by_balance = sort_by == SortByEnum.BALANCE
    order_by_traffic = sort_by == SortByEnum.TRAFFIC
    order_by_last_activity = sort_by == SortByEnum.LAST_ACTIVITY
    order_by_total_spent = sort_by == SortByEnum.TOTAL_SPENT
    order_by_purchase_count = sort_by == SortByEnum.PURCHASE_COUNT
    order_by_subscription_end = sort_by == SortByEnum.SUBSCRIPTION_END_DATE
    order_by_grace = sort_by == SortByEnum.GRACE_UNTIL

    # Parse comma-separated tariff_ids
    tariff_ids: list[int] | None = None
    if tariff_id:
        try:
            tariff_ids = [int(x.strip()) for x in tariff_id.split(',') if x.strip()]
        except ValueError:
            tariff_ids = None

    # «Онлайн» — подключение к VPN по панели, а не кнопки в боте (см. app/services/panel_online.py).
    # Отметка «в сети» нужна каждой строке, поэтому снимок отметок берём всегда; он
    # кэшируется на 20 секунд, а «кто онлайн» пересчитывается здесь, на момент ответа, —
    # иначе кэш ещё двадцать секунд называл бы онлайн тех, кого панель уже погасила.
    # Без ответа панели фильтр «онлайн» не угадывает, а честно отказывает.
    from app.services.panel_online import get_online_snapshot

    snapshot = await get_online_snapshot()
    if online and snapshot is None:
        raise HTTPException(
            status_code=503,
            detail='Панель не ответила — не удалось узнать, кто сейчас подключён. Попробуйте ещё раз.',
        )
    connected = snapshot.connected_now() if snapshot is not None else None
    online_filter = connected if online else None

    users = await get_users_list(
        db=db,
        offset=offset,
        limit=limit,
        search=search,
        email=email,
        status=user_status,
        subscription_status=subscription_status,
        tariff_ids=tariff_ids,
        promo_group_id=promo_group_id,
        campaign_id=campaign_id,
        partner_id=partner_id,
        expires_within_days=expires_within_days,
        active_within_minutes=active_within_minutes,
        has_restrictions=has_restrictions,
        has_subscription=has_subscription,
        purchase_count=purchase_count,
        traffic_used_percent_min=traffic_used_percent_min,
        connected=online_filter,
        in_grace=in_grace,
        order_by_balance=order_by_balance,
        order_by_traffic=order_by_traffic,
        order_by_last_activity=order_by_last_activity,
        order_by_total_spent=order_by_total_spent,
        order_by_purchase_count=order_by_purchase_count,
        order_by_subscription_end=order_by_subscription_end,
        order_by_grace=order_by_grace,
        sort_descending=None if sort_order is None else sort_order == SortOrderEnum.DESC,
    )

    total = await get_users_count(
        db=db,
        status=user_status,
        search=search,
        email=email,
        subscription_status=subscription_status,
        tariff_ids=tariff_ids,
        promo_group_id=promo_group_id,
        campaign_id=campaign_id,
        partner_id=partner_id,
        expires_within_days=expires_within_days,
        active_within_minutes=active_within_minutes,
        has_restrictions=has_restrictions,
        has_subscription=has_subscription,
        purchase_count=purchase_count,
        traffic_used_percent_min=traffic_used_percent_min,
        connected=online_filter,
        in_grace=in_grace,
    )

    # Get spending stats for all users
    user_ids = [u.id for u in users]
    spending_stats = await get_users_spending_stats(db, user_ids) if user_ids else {}

    # Строка обязана показать ту подписку, по которой человек попал в выборку,
    # иначе у владельца нескольких тарифов «Трафик на исходе» рисует полосу
    # пустого тарифа. См. tests/cabinet/test_admin_users_multi_tariff_and_grace.py.
    if traffic_used_percent_min is not None:
        highlight = HIGHLIGHT_TRAFFIC
    elif subscription_status:
        highlight = f'{HIGHLIGHT_STATUS_PREFIX}{subscription_status}'
    else:
        highlight = None

    items = [
        _build_user_list_item(u, spending_stats, highlight=highlight).model_copy(
            update={
                'is_online': connected.has_user(u) if connected is not None else None,
                'online_at': snapshot.online_at_for(u) if snapshot is not None else None,
            }
        )
        for u in users
    ]

    return UsersListResponse(
        users=items,
        total=total,
        offset=offset,
        limit=limit,
    )


@router.get('/stats', response_model=UsersStatsResponse)
async def get_users_stats(
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get overall users statistics."""
    stats = await get_users_statistics(db)

    # Get subscription stats
    # Те же сегменты, что у фильтров списка: плитки и выборки не должны расходиться.
    _stats_now = datetime.now(UTC)
    sub_stats_query = select(
        func.count(Subscription.id).label('total'),
        func.sum(func.cast(segment_condition('active', _stats_now), Integer)).label('active'),
        func.sum(func.cast(segment_condition('trial', _stats_now), Integer)).label('trial'),
        func.sum(func.cast(segment_condition('expired', _stats_now), Integer)).label('expired'),
    )
    sub_result = await db.execute(sub_stats_query)
    sub_row = sub_result.one_or_none()

    users_with_subscription = sub_row.total or 0 if sub_row else 0
    users_with_active = sub_row.active or 0 if sub_row else 0
    users_with_trial = sub_row.trial or 0 if sub_row else 0
    users_with_expired = sub_row.expired or 0 if sub_row else 0

    # Get balance stats
    balance_query = select(
        func.sum(User.balance_kopeks).label('total'),
        func.avg(User.balance_kopeks).label('avg'),
    ).where(User.status == UserStatus.ACTIVE.value)
    balance_result = await db.execute(balance_query)
    balance_row = balance_result.one_or_none()
    total_balance = balance_row.total or 0 if balance_row else 0
    avg_balance = int(balance_row.avg or 0) if balance_row else 0

    # Get activity stats
    now = datetime.now(UTC)
    today_start = local_day_start(now)
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)

    active_today_q = select(func.count(User.id)).where(
        User.last_activity >= today_start,
        User.status == UserStatus.ACTIVE.value,
    )
    active_week_q = select(func.count(User.id)).where(
        User.last_activity >= week_ago,
        User.status == UserStatus.ACTIVE.value,
    )
    active_month_q = select(func.count(User.id)).where(
        User.last_activity >= month_ago,
        User.status == UserStatus.ACTIVE.value,
    )

    active_today = (await db.execute(active_today_q)).scalar() or 0
    active_week = (await db.execute(active_week_q)).scalar() or 0
    active_month = (await db.execute(active_month_q)).scalar() or 0

    return UsersStatsResponse(
        total_users=stats['total_users'],
        active_users=stats['active_users'],
        blocked_users=stats['blocked_users'],
        deleted_users=stats['deleted_users'],
        new_today=stats['new_today'],
        new_week=stats['new_week'],
        new_month=stats['new_month'],
        users_with_subscription=users_with_subscription,
        users_with_active_subscription=users_with_active,
        users_with_trial=users_with_trial,
        users_with_expired_subscription=users_with_expired,
        total_balance_kopeks=total_balance,
        total_balance_rubles=total_balance / 100,
        avg_balance_kopeks=avg_balance,
        active_today=active_today,
        active_week=active_week,
        active_month=active_month,
    )


# === User Detail ===


@router.get('/by-remnawave/{remnawave_identifier}', response_model=UserByRemnawaveResponse)
async def get_user_by_remnawave_identifier(
    remnawave_identifier: str,
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Resolve an exact Remnawave identifier through its owning subscription only.

    В 3.0.0 панельный пользователь идентифицируется числовым id, поэтому прежняя
    валидация через ``UUID()`` отвергала ровно то, что админ копирует из панели.
    ``shortUuid`` принимается тоже: он пережил 3.0.0 и остаётся второй строкой,
    которую видно в панели (и единственной у подписок без числового id).
    """
    identifier = (remnawave_identifier or '').strip()
    # Та же граница, что и в клиенте: `isdigit()` истинен для '²'/'٥', на
    # которых int() либо падает, либо молча даёт ЧУЖОЙ id.
    if identifier.isascii() and identifier.isdigit():
        panel_user_id = int(identifier)
        # BigInteger: значение вне диапазона — не «не найдено», а мусор на входе.
        if not 0 < panel_user_id < 2**63:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid Remnawave identifier')
        condition = Subscription.remnawave_id == panel_user_id
    elif identifier:
        condition = Subscription.remnawave_short_uuid == identifier
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid Remnawave identifier')

    matches = (await db.execute(select(Subscription).where(condition).limit(2))).scalars().all()
    if not matches:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail='Remnawave identifier is not linked to a subscription'
        )
    if len(matches) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Remnawave identifier is linked to multiple subscriptions',
        )

    subscription = matches[0]
    return UserByRemnawaveResponse(
        user_id=subscription.user_id,
        subscription_id=subscription.id,
        matched_remnawave_id=subscription.remnawave_id,
    )


def _sales_mode_fields() -> dict:
    """Режим продаж для карточки: в классике тарифа нет, в мультитарифе подписок несколько."""
    return {
        'sales_mode': settings.get_sales_mode(),
        'multi_tariff_enabled': settings.is_multi_tariff_enabled(),
    }


@router.get('/{user_id}', response_model=UserDetailResponse)
async def get_user_detail(
    user_id: int,
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get detailed user information by ID."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    # Get spending stats
    spending_stats = await get_users_spending_stats(db, [user.id])
    user_stats = spending_stats.get(user.id, {'total_spent': 0, 'purchase_count': 0})

    # Build subscription info (all subscriptions + legacy single)
    subs = getattr(user, 'subscriptions', None) or []
    all_subscriptions_info = []
    for sub in subs:
        all_subscriptions_info.append(await _build_subscription_info_async(db, sub))

    # Legacy: pick first active or most recent for backward compat
    subscription_info = None
    primary_sub = next((s for s in subs if s.is_active), subs[0] if subs else None)
    if primary_sub:
        subscription_info = await _build_subscription_info_async(db, primary_sub)

    # Build promo group info
    promo_group_info = None
    if user.promo_group:
        promo_group_info = UserPromoGroupInfo(
            id=user.promo_group.id,
            name=user.promo_group.name,
            is_default=user.promo_group.is_default,
        )

    # Get referrals count
    referrals = await get_referrals(db, user.id)
    referrals_count = len(referrals)

    # Calculate total referral earnings (canonical source: ReferralEarning)
    referral_earnings_q = select(func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0)).where(
        ReferralEarning.user_id == user.id
    )
    referral_earnings = (await db.execute(referral_earnings_q)).scalar() or 0

    # Get referrer info
    referred_by_username = None
    if user.referred_by_id:
        referrer_q = select(User).where(User.id == user.referred_by_id)
        referrer_result = await db.execute(referrer_q)
        referrer = referrer_result.scalar_one_or_none()
        if referrer:
            referred_by_username = referrer.username or referrer.full_name

    referral_info = UserReferralInfo(
        referral_code=user.referral_code or '',
        referrals_count=referrals_count,
        total_earnings_kopeks=referral_earnings,
        commission_percent=user.referral_commission_percent,
        referred_by_id=user.referred_by_id,
        referred_by_username=referred_by_username,
    )

    # Get recent transactions
    transactions_q = (
        select(Transaction).where(Transaction.user_id == user.id).order_by(Transaction.created_at.desc()).limit(20)
    )
    transactions_result = await db.execute(transactions_q)
    transactions = transactions_result.scalars().all()

    _EXPENSE_TYPES = {
        TransactionType.WITHDRAWAL.value,
        TransactionType.SUBSCRIPTION_PAYMENT.value,
        TransactionType.GIFT_PAYMENT.value,
    }

    recent_transactions = [
        UserTransactionItem(
            id=t.id,
            type=t.type,
            amount_kopeks=-abs(t.amount_kopeks) if t.type in _EXPENSE_TYPES else t.amount_kopeks,
            amount_rubles=-abs(t.amount_kopeks) / 100 if t.type in _EXPENSE_TYPES else t.amount_kopeks / 100,
            description=t.description,
            payment_method=t.payment_method,
            is_completed=t.is_completed,
            created_at=t.created_at,
            disputed_at=t.disputed_at,
            dispute_reason=t.dispute_reason,
        )
        for t in transactions
    ]

    # Get campaign info
    campaign_name = None
    campaign_id = None
    campaign_reg = await get_campaign_registration_by_user(db, user.id)
    if campaign_reg and campaign_reg.campaign:
        campaign_name = campaign_reg.campaign.name
        campaign_id = campaign_reg.campaign.id

    return UserDetailResponse(
        **_sales_mode_fields(),
        id=user.id,
        telegram_id=user.telegram_id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        full_name=user.full_name,
        status=user.status,
        language=user.language,
        balance_kopeks=user.balance_kopeks,
        balance_rubles=user.balance_rubles,
        email=user.email,
        email_verified=user.email_verified,
        email_proven=has_proven_email(user),
        created_at=user.created_at,
        updated_at=user.updated_at,
        last_activity=user.last_activity,
        cabinet_last_login=user.cabinet_last_login,
        subscription=subscription_info,
        subscriptions=all_subscriptions_info,
        promo_group=promo_group_info,
        referral=referral_info,
        total_spent_kopeks=user_stats.get('total_spent', 0),
        purchase_count=user_stats.get('purchase_count', 0),
        used_promocodes=user.used_promocodes or 0,
        has_had_paid_subscription=user.has_had_paid_subscription,
        lifetime_used_traffic_bytes=user.lifetime_used_traffic_bytes or 0,
        campaign_name=campaign_name,
        campaign_id=campaign_id,
        restriction_topup=user.restriction_topup,
        restriction_subscription=user.restriction_subscription,
        restriction_reason=user.restriction_reason,
        promo_offer_discount_percent=user.promo_offer_discount_percent,
        promo_offer_discount_source=user.promo_offer_discount_source,
        promo_offer_discount_expires_at=user.promo_offer_discount_expires_at,
        recent_transactions=recent_transactions,
        remnawave_id=(
            primary_sub.remnawave_id
            if settings.is_multi_tariff_enabled() and primary_sub and primary_sub.remnawave_id
            else user.remnawave_id
        ),
    )


@router.get('/by-telegram/{telegram_id}', response_model=UserDetailResponse)
async def get_user_by_telegram(
    telegram_id: int,
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get user by Telegram ID."""
    user = await get_user_by_telegram_id(db, telegram_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )
    return await get_user_detail(user.id, admin, db)


# === Panel Info ===


@router.get('/{user_id}/panel-info', response_model=UserPanelInfoResponse)
async def get_user_panel_info(
    user_id: int,
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff panel lookup'),
):
    """Get user panel info from Remnawave (config links, traffic, connection data)."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    panel_user_id = None
    if subscription_id is not None:
        panel_user_id = (await _get_owned_subscription_or_404(db, subscription_id, user_id)).remnawave_id
        if panel_user_id is None:
            return UserPanelInfoResponse(found=False)

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        if not service.is_configured:
            return UserPanelInfoResponse(found=False)

        async with service.get_api_client() as api:
            panel_user = None

            if subscription_id is not None and panel_user_id:
                panel_user = await api.get_user_by_id(panel_user_id)
            # Legacy fallback is only for callers that did not select a subscription.
            elif subscription_id is None and user.remnawave_id:
                panel_user = await api.get_user_by_id(user.remnawave_id)

            # Fallback: search by telegram_id (single-tariff only)
            if (
                not panel_user
                and subscription_id is None
                and not settings.is_multi_tariff_enabled()
                and user.telegram_id
            ):
                panel_users = await api.find_users_by_telegram_id(user.telegram_id)
                if panel_users:
                    panel_user = panel_users[0]

            # Fallback: search by email (single-tariff, OAuth users)
            if not panel_user and subscription_id is None and not settings.is_multi_tariff_enabled() and user.email:
                panel_users_by_email = await api.find_users_by_email(user.email)
                if panel_users_by_email:
                    panel_user = panel_users_by_email[0]

            if not panel_user:
                return UserPanelInfoResponse(found=False)

            # Resolve last connected node name via accessible nodes (lighter than get_all_nodes)
            last_node_name = None
            last_node_uuid = None
            if panel_user.user_traffic and panel_user.user_traffic.last_connected_node_uuid:
                last_node_uuid = panel_user.user_traffic.last_connected_node_uuid
                try:
                    accessible = await api.get_user_accessible_nodes(panel_user.id)
                    for node in accessible:
                        if node.uuid == last_node_uuid:
                            last_node_name = node.node_name
                            break
                except Exception:
                    logger.warning('Failed to resolve node name for user', user_id=user_id)

            return UserPanelInfoResponse(
                found=True,
                trojan_password=panel_user.trojan_password,
                vless_uuid=panel_user.vless_uuid,
                ss_password=panel_user.ss_password,
                subscription_url=panel_user.subscription_url,
                happ_link=panel_user.happ_link,
                used_traffic_bytes=panel_user.used_traffic_bytes,
                lifetime_used_traffic_bytes=panel_user.lifetime_used_traffic_bytes,
                traffic_limit_bytes=panel_user.traffic_limit_bytes,
                first_connected_at=panel_user.first_connected_at,
                online_at=panel_user.online_at,
                last_connected_node_uuid=last_node_uuid,
                last_connected_node_name=last_node_name,
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error('Error getting panel info for user', user_id=user_id, error=e)
        return UserPanelInfoResponse(found=False)


@router.get('/{user_id}/subscription-request-history')
async def get_subscription_request_history(
    user_id: int,
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff'),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
):
    """Get subscription request history from RemnaWave panel."""
    from app.database.crud.user import get_user_by_id

    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')

    panel_user_id = None
    if subscription_id is not None:
        panel_user_id = (await _get_owned_subscription_or_404(db, subscription_id, user_id)).remnawave_id
    else:
        panel_user_id = getattr(user, 'remnawave_id', None)

    if not panel_user_id:
        return {'total': 0, 'records': []}

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        if not service.is_configured:
            return {'total': 0, 'records': []}

        async with service.get_api_client() as api:
            # offset/limit остаются в сигнатуре ради совместимости вызывающих:
            # панель их не принимала ни в 2.8, ни в 3.0 и всегда отдаёт последние
            # записи целиком — поведение эндпоинта от них никогда не зависело.
            result = await api.get_subscription_request_history(panel_user_id)
            return result
    except Exception as e:
        logger.error('Error getting subscription request history', user_id=user_id, error=e)
        return {'total': 0, 'records': []}


@router.get('/{user_id}/node-usage', response_model=UserNodeUsageResponse)
async def get_user_node_usage(
    user_id: int,
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff'),
):
    """Get user per-node traffic usage (always 30 days with daily breakdown)."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    # Resolve panel user id
    _panel_user_id = None
    if settings.is_multi_tariff_enabled() and subscription_id:
        from app.database.crud.subscription import get_subscription_by_id_for_user

        sub = await get_subscription_by_id_for_user(db, subscription_id, user_id)
        if sub:
            _panel_user_id = sub.remnawave_id
    else:
        _panel_user_id = user.remnawave_id

    if not _panel_user_id:
        return UserNodeUsageResponse(items=[])

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        if not service.is_configured:
            return UserNodeUsageResponse(items=[])

        end_date = datetime.now(UTC)
        start_date = end_date - timedelta(days=30)
        start_str = start_date.strftime('%Y-%m-%d')
        end_str = end_date.strftime('%Y-%m-%d')

        async with service.get_api_client() as api:
            # Get user's accessible nodes (1 API call)
            accessible_nodes = await api.get_user_accessible_nodes(_panel_user_id)

            # Get user bandwidth stats (1 API call)
            # Response: {categories: [dates], series: [{uuid, name, countryCode, total, data: [daily]}, ...]}
            stats = await api.get_bandwidth_stats_user(_panel_user_id, start_str, end_str)

            categories: list[str] = []
            series_map: dict[str, dict] = {}
            if isinstance(stats, dict):
                categories = stats.get('categories', [])
                for s in stats.get('series', []):
                    series_map[s['uuid']] = {
                        'name': s.get('name', ''),
                        'country_code': s.get('countryCode', ''),
                        'total': int(s.get('total', 0)),
                        'daily': [int(v) for v in s.get('data', [])],
                    }

            # Build items: accessible nodes + any extra from stats
            items = []
            seen_uuids: set[str] = set()
            for node in accessible_nodes:
                seen_uuids.add(node.uuid)
                sr = series_map.get(node.uuid)
                items.append(
                    UserNodeUsageItem(
                        node_uuid=node.uuid,
                        node_name=sr['name'] if sr else node.node_name,
                        country_code=sr['country_code'] if sr else node.country_code,
                        total_bytes=sr['total'] if sr else 0,
                        daily_bytes=sr['daily'] if sr else [],
                    )
                )
            for nid, sr in series_map.items():
                if nid not in seen_uuids:
                    items.append(
                        UserNodeUsageItem(
                            node_uuid=nid,
                            node_name=sr['name'],
                            country_code=sr['country_code'],
                            total_bytes=sr['total'],
                            daily_bytes=sr['daily'],
                        )
                    )

            items.sort(key=lambda x: x.total_bytes, reverse=True)
            return UserNodeUsageResponse(items=items, categories=categories)

    except Exception as e:
        logger.error('Error getting node usage for user', user_id=user_id, error=e)
        return UserNodeUsageResponse(items=[])


# === Balance Management ===


@router.post('/{user_id}/balance', response_model=UpdateBalanceResponse)
async def update_user_balance(
    user_id: int,
    request: UpdateBalanceRequest,
    admin: User = Depends(require_permission('users:balance')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Update user balance.

    - Positive amount: adds to balance
    - Negative amount: subtracts from balance
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    old_balance = user.balance_kopeks

    if request.amount_kopeks >= 0:
        # Add balance
        success = await add_user_balance(
            db=db,
            user=user,
            amount_kopeks=request.amount_kopeks,
            description=request.description,
            create_transaction=request.create_transaction,
            transaction_type=TransactionType.DEPOSIT,
            payment_method=PaymentMethod.MANUAL,
        )
    else:
        # Subtract balance
        amount_to_subtract = abs(request.amount_kopeks)
        if user.balance_kopeks < amount_to_subtract:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f'Insufficient balance. Current: {user.balance_kopeks}, requested: {amount_to_subtract}',
            )
        success = await subtract_user_balance(
            db=db,
            user=user,
            amount_kopeks=amount_to_subtract,
            description=request.description,
            create_transaction=request.create_transaction,
            payment_method=PaymentMethod.MANUAL,
        )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to update balance',
        )

    # Refresh user
    await db.refresh(user)

    logger.info(
        'Admin updated balance for user',
        admin_id=admin.id,
        user_id=user_id,
        old_balance=old_balance,
        balance_kopeks=user.balance_kopeks,
        amount_kopeks=format(request.amount_kopeks, '+d'),
    )

    return UpdateBalanceResponse(
        success=True,
        old_balance_kopeks=old_balance,
        new_balance_kopeks=user.balance_kopeks,
        message=f'Balance updated: {old_balance / 100:.2f}₽ -> {user.balance_kopeks / 100:.2f}₽',
    )


# === Subscription Management ===


@router.post('/{user_id}/subscription', response_model=UpdateSubscriptionResponse)
async def update_user_subscription(
    user_id: int,
    request: UpdateSubscriptionRequest,
    admin: User = Depends(require_permission('users:subscription')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Update user subscription.

    Actions:
    - **extend**: Extend subscription by X days
    - **set_end_date**: Set specific end date
    - **change_tariff**: Change subscription tariff
    - **set_traffic**: Set traffic limit and/or used traffic
    - **toggle_autopay**: Enable/disable autopay
    - **cancel**: Cancel subscription (set status to expired)
    - **activate**: Activate subscription
    - **create**: Create new subscription if not exists
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    subs = getattr(user, 'subscriptions', None) or []
    is_multi_tariff = settings.is_multi_tariff_enabled()

    # Select target subscription
    if request.subscription_id is not None and request.action != 'create':
        subscription = await _get_owned_subscription_or_404(db, request.subscription_id, user_id)
    else:
        subscription = next((s for s in subs if s.is_active), subs[0] if subs else None)

    if subscription is not None and request.action != 'create':
        from app.services.cispay_recurrent_guard import require_no_cispay

        try:
            # add_traffic first runs the accounting preflight in its own
            # transactions, which take the same User lock; holding it here would
            # make that preflight wait for this request. The branch rechecks
            # under the User lock before it mutates the subscription.
            await require_no_cispay(
                db,
                user_id=user_id,
                subscription_id=subscription.id,
                lock_user=request.action != 'add_traffic',
            )
        except ValueError as error:
            await db.rollback()
            raise HTTPException(status_code=409, detail=str(error)) from None

    if request.action == 'create':
        # In multi-tariff mode, allow creating additional subscriptions
        if subscription and not is_multi_tariff:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='User already has a subscription. Enable multi-tariff mode to add more.',
            )

        # Тариф у пользователя уже живёт: создание админом — явная новая подписка,
        # она становится ещё одной копией тарифа.
        copy_key = None
        if is_multi_tariff and request.tariff_id:
            from app.database.crud.subscription import get_subscription_by_user_and_tariff, new_tariff_copy_key

            if await get_subscription_by_user_and_tariff(db, user.id, request.tariff_id):
                from app.database.crud.subscription import TariffCopyLimitError, ensure_tariff_copy_allowed

                try:
                    await ensure_tariff_copy_allowed(db, user.id)
                except TariffCopyLimitError as error:
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=error.as_detail()) from error
                copy_key = new_tariff_copy_key()

        from app.database.crud.subscription import create_paid_subscription

        days = request.days or 30
        is_trial = request.is_trial or False
        traffic_limit = request.traffic_limit_gb or 100
        device_limit = request.device_limit or 1
        connected_squads = []

        # Get tariff for settings if provided
        if request.tariff_id:
            tariff = await get_tariff_by_id(db, request.tariff_id)
            if tariff:
                if not request.traffic_limit_gb:
                    traffic_limit = tariff.traffic_limit_gb
                if not request.device_limit:
                    device_limit = tariff.device_limit
                if tariff.allowed_squads:
                    connected_squads = tariff.allowed_squads

        from sqlalchemy.exc import IntegrityError

        try:
            new_sub = await create_paid_subscription(
                db=db,
                user_id=user.id,
                duration_days=days,
                traffic_limit_gb=traffic_limit,
                device_limit=device_limit,
                is_trial=is_trial,
                tariff_id=request.tariff_id,
                connected_squads=connected_squads,
                copy_key=copy_key,
            )
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail='User already has an active subscription for this tariff. Extend it instead.',
            )

        # Sync to Remnawave panel
        await _sync_subscription_to_panel(db, user, new_sub)

        logger.info('Admin created subscription for user', admin_id=admin.id, user_id=user_id)

        return UpdateSubscriptionResponse(
            success=True,
            message=f'Subscription created for {days} days',
            subscription=await _build_subscription_info_async(db, new_sub),
        )

    if not subscription:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User has no subscription',
        )

    if request.action == 'extend':
        if not request.days or request.days <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Days must be a positive integer',
            )

        try:
            await extend_subscription(db, subscription, request.days)
        except SubscriptionChangedUnderLock:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail='Subscription changed while it was being extended; reload it and try again',
            ) from None
        await db.refresh(subscription)

        # Sync to Remnawave panel
        await _sync_subscription_to_panel(
            db, user, subscription, pinned_subscription_identity=request.subscription_id is not None
        )

        logger.info(
            'Admin extended subscription for user by days', admin_id=admin.id, user_id=user_id, days=request.days
        )

        return UpdateSubscriptionResponse(
            success=True,
            message=f'Subscription extended by {request.days} days',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'shorten':
        if not request.days or request.days <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Days must be a positive integer',
            )

        # Сокращение через отрицательный аргумент: extend_subscription(-N) уменьшает end_date
        await extend_subscription(db, subscription, -request.days, commit=False)
        now = datetime.now(UTC)
        if subscription.end_date <= now:
            subscription.status = SubscriptionStatus.EXPIRED.value
            subscription.grace_suppressed_until = now
        await db.commit()
        await db.refresh(subscription)

        # Check if subscription expired after shortening
        if subscription.end_date <= now:
            subscription.status = SubscriptionStatus.EXPIRED.value
            await db.commit()
            await db.refresh(subscription)

        # Sync to Remnawave panel
        await _sync_subscription_to_panel(
            db, user, subscription, pinned_subscription_identity=request.subscription_id is not None
        )

        logger.info(
            'Admin shortened subscription for user by days', admin_id=admin.id, user_id=user_id, days=request.days
        )

        return UpdateSubscriptionResponse(
            success=True,
            message=f'Subscription shortened by {request.days} days',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'set_end_date':
        if not request.end_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='end_date parameter is required',
            )

        subscription.end_date = request.end_date
        if request.end_date > datetime.now(UTC):
            subscription.status = SubscriptionStatus.ACTIVE.value
        else:
            subscription.status = SubscriptionStatus.EXPIRED.value
            subscription.grace_suppressed_until = datetime.now(UTC)

        await db.commit()
        await db.refresh(subscription)

        # Sync to Remnawave panel
        await _sync_subscription_to_panel(
            db, user, subscription, pinned_subscription_identity=request.subscription_id is not None
        )

        logger.info('Admin set end_date for user subscription', admin_id=admin.id, user_id=user_id)

        return UpdateSubscriptionResponse(
            success=True,
            message=f'Subscription end date set to {request.end_date.isoformat()}',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'change_tariff':
        if request.tariff_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='tariff_id parameter is required',
            )

        tariff = await get_tariff_by_id(db, request.tariff_id)
        if not tariff:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Tariff not found',
            )

        # Preserve extra purchased devices above the old tariff's base limit
        from app.database.crud.subscription import calc_device_limit_on_admin_tariff_change
        from app.services.tariff_switch_policy import apply_tariff_traffic_limit
        from app.services.traffic_accounting_service import change_managed_tariff_locked
        from app.services.traffic_purchase_service import prepare_user_tariff_switch

        await db.commit()  # учёт открывает свои сессии и ждал бы блокировку этой
        subscription, managed_panel = await prepare_user_tariff_switch(db, subscription)
        if managed_panel is not None and subscription.tariff_id == tariff.id:
            return UpdateSubscriptionResponse(success=True, message='Tariff already selected')
        tariff_changed = subscription.tariff_id != tariff.id

        old_tariff = await get_tariff_by_id(db, subscription.tariff_id) if subscription.tariff_id else None

        if subscription.tariff_id != request.tariff_id:
            subscription.daily_devices_billing_version = 0
            from app.database.crud.subscription import ensure_tariff_copy_key

            # Тариф уже есть в другой подписке — эта станет его копией.
            await ensure_tariff_copy_key(db, subscription, request.tariff_id)
        subscription.tariff_id = request.tariff_id
        if managed_panel is not None:
            subscription.tariff = tariff
        # Оплаченный трафик живёт до своего срока и после смены тарифа администратором
        await apply_tariff_traffic_limit(db, subscription, tariff)
        subscription.device_limit = calc_device_limit_on_admin_tariff_change(
            current_device_limit=subscription.device_limit,
            old_tariff_device_limit=old_tariff.device_limit if old_tariff else None,
            new_tariff_device_limit=tariff.device_limit,
            max_device_limit=tariff.max_device_limit,
        )
        # Set squads from tariff
        if tariff.allowed_squads:
            subscription.connected_squads = tariff.allowed_squads

        # NB: changing the tariff is a *relabel*, not a purchase — we deliberately
        # do NOT flip is_trial here. Bug #629889: flipping a 1-day trial to
        # is_trial=False left a phantom "paid" subscription that, once its trial
        # day expired, got picked up by try_auto_extend_expired_after_topup (which
        # only renews is_trial=False subs) and granted a full ~30-day tariff period.
        # A trial stays a trial across a tariff change and expires normally.

        if settings.RESET_TRAFFIC_ON_TARIFF_SWITCH and managed_panel is None:
            subscription.traffic_used_gb = 0.0

        # Записываем транзакцию о смене тарифа
        from app.database.crud.transaction import create_transaction

        change_transaction = await create_transaction(
            db=db,
            user_id=user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=0,
            description=f"Смена тарифа администратором на '{tariff.name}'",
            commit=False,
        )

        if managed_panel is not None:
            await change_managed_tariff_locked(
                db,
                subscription,
                managed_panel,
                operation_key=f'admin-switch:{change_transaction.id}',
                reset_base=settings.RESET_TRAFFIC_ON_TARIFF_SWITCH,
            )

        await db.commit()
        await db.refresh(subscription)

        # Смена тарифа делает СБП-привязку Platega несогласованной: она продолжила
        # бы списывать СТАРУЮ сумму со СТАРЫМ каденсом. Отменяем привязку — юзер
        # переподключит СБП-автопродление под новый тариф (нужна новая
        # банковская авторизация, молча пересоздать нельзя).
        if tariff_changed:
            from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
            from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe
            from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

            await cancel_platega_recurring_for_subscription_safe(db, subscription.id)

            await cancel_lava_recurring_for_subscription_safe(db, subscription.id)
            await cancel_cashera_recurring_for_subscription_safe(db, subscription.id)

        # Синхронизируем с RemnaWave (discovery/create + сброс трафика по админ-настройке)
        try:
            await _sync_subscription_to_panel(
                db,
                user,
                subscription,
                reset_traffic=settings.RESET_TRAFFIC_ON_TARIFF_SWITCH and managed_panel is None,
                reset_traffic_reason='смена тарифа (cabinet admin)',
            )
        except Exception as e:
            logger.error('Failed to sync tariff switch with RemnaWave', error=e)

        logger.info('Admin changed tariff for user to', admin_id=admin.id, user_id=user_id, tariff_name=tariff.name)

        return UpdateSubscriptionResponse(
            success=True,
            message=f'Tariff changed to {tariff.name}',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'set_traffic':
        from secrets import token_hex

        from app.services.paid_traffic_reset_service import prepare_admin_tariff_accounting
        from app.services.traffic_accounting_service import lock_accounting_subscription
        from app.services.traffic_base_grant_service import stage_paid_base_grant

        subscription, _ = await lock_accounting_subscription(db, subscription.id)
        managed = subscription.traffic_accounting_mode == 'managed'
        if managed and request.traffic_used_gb is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail='Managed traffic usage is measured by the panel and cannot be edited. Use reset_traffic to renew the base allowance.',
            )
        subscription, _ = await prepare_admin_tariff_accounting(db, subscription)
        if request.traffic_limit_gb is not None:
            subscription.traffic_limit_gb = request.traffic_limit_gb
            if managed:
                await stage_paid_base_grant(
                    db, subscription, operation_key=f'admin:traffic:{token_hex(16)}', reset_base=False
                )

        if request.traffic_used_gb is not None:
            subscription.traffic_used_gb = request.traffic_used_gb

        await db.commit()
        await db.refresh(subscription)

        # Sync to Remnawave panel
        await _sync_subscription_to_panel(
            db, user, subscription, pinned_subscription_identity=request.subscription_id is not None
        )

        logger.info('Admin updated traffic for user', admin_id=admin.id, user_id=user_id)

        return UpdateSubscriptionResponse(
            success=True,
            message='Traffic settings updated',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'toggle_autopay':
        if request.autopay_enabled is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='autopay_enabled parameter is required',
            )

        subscription.autopay_enabled = request.autopay_enabled
        await db.commit()
        await db.refresh(subscription)

        if request.autopay_enabled:
            # Взаимоисключение движков продления: включение balance-autopay
            # отменяет активное СБП-автопродление Platega (иначе двойное списание).
            from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
            from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe
            from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

            await cancel_platega_recurring_for_subscription_safe(db, subscription.id)

            await cancel_lava_recurring_for_subscription_safe(db, subscription.id)
            await cancel_cashera_recurring_for_subscription_safe(db, subscription.id)
        state = 'enabled' if request.autopay_enabled else 'disabled'
        logger.info('Admin autopay for user', admin_id=admin.id, state=state, user_id=user_id)

        return UpdateSubscriptionResponse(
            success=True,
            message=f'Autopay {state}',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'cancel':
        # Подписку убивают — СБП-автопродление Platega обязано умереть вместе с
        # ней, иначе следующий коллбек продлит и воскресит её, а банк продолжит
        # списывать.
        from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
        from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe
        from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

        await cancel_platega_recurring_for_subscription_safe(db, subscription.id)

        await cancel_lava_recurring_for_subscription_safe(db, subscription.id)
        await cancel_cashera_recurring_for_subscription_safe(db, subscription.id)
        subscription.status = SubscriptionStatus.EXPIRED.value
        subscription.end_date = datetime.now(UTC)
        subscription.grace_suppressed_until = subscription.end_date
        # For daily tariffs: mark as paused to prevent auto-resume by DailySubscriptionService
        if subscription.tariff and getattr(subscription.tariff, 'is_daily', False):
            subscription.is_daily_paused = True
        await db.commit()
        await db.refresh(subscription)

        # Sync to Remnawave panel
        await _sync_subscription_to_panel(
            db, user, subscription, pinned_subscription_identity=request.subscription_id is not None
        )

        logger.info('Admin cancelled subscription for user', admin_id=admin.id, user_id=user_id)

        return UpdateSubscriptionResponse(
            success=True,
            message='Subscription cancelled',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'reset':
        # Полностью обнулить подписку «как будто пользователь её не оформлял»: снять
        # наспамленные дни, обнулить трафик/сквады, пометить DISABLED и ОТКЛЮЧИТЬ в
        # панели RemnaWave (не удаляя). Пользователь и его тикеты сохраняются —
        # дальше юзер сам покупает тариф с нуля и выбирает срок.
        if request.subscription_id is not None:
            # A selected BP-S reset is fail-closed: never substitute the
            # legacy user panel id, and preserve the selected row for an exact
            # retry when panel deactivation fails.
            from app.database.crud.subscription import reset_subscription
            from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
            from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe
            from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe
            from app.services.subscription_service import SubscriptionService

            # Обе привязки, как в reset_subscription_with_panel: иначе живой рекуррент
            # спишет деньги и воскресит только что сброшенную подписку.
            await cancel_platega_recurring_for_subscription_safe(db, subscription.id)
            await cancel_lava_recurring_for_subscription_safe(db, subscription.id)
            await cancel_cashera_recurring_for_subscription_safe(db, subscription.id)
            panel_user_id = subscription.remnawave_id
            panel_disabled = False
            if panel_user_id:
                try:
                    panel_disabled = await SubscriptionService().disable_remnawave_user(panel_user_id)
                except Exception as error:
                    logger.warning(
                        'Failed to disable selected Remnawave subscription during reset',
                        subscription_id=subscription.id,
                        error=error,
                    )
                if not panel_disabled:
                    return UpdateSubscriptionResponse(
                        success=False,
                        message='Subscription reset failed: panel deactivation was not completed',
                        subscription=await _build_subscription_info_async(db, subscription),
                    )

            await reset_subscription(db, subscription)
            expiry_extinguished = await SubscriptionService().extinguish_remnawave_expiry(
                db, user, subscription, panel_user_id
            )
            result = {'panel_disabled': panel_disabled, 'panel_expiry_extinguished': expiry_extinguished}
        else:
            from app.services.subscription_service import reset_subscription_with_panel

            result = await reset_subscription_with_panel(db, user, subscription)

        logger.info(
            'Admin reset subscription for user',
            admin_id=admin.id,
            user_id=user_id,
            subscription_id=subscription.id,
            panel_disabled=result.get('panel_disabled'),
            panel_expiry_extinguished=result.get('panel_expiry_extinguished'),
        )

        return UpdateSubscriptionResponse(
            success=True,
            message='Subscription reset',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'activate':
        from app.services.traffic_accounting_service import stage_authorized_activation

        subscription = await stage_authorized_activation(db, subscription)
        # Рядом живёт обычная подписка того же тарифа — активируемая становится копией.
        from app.database.crud.subscription import ensure_tariff_copy_key

        await ensure_tariff_copy_key(db, subscription, subscription.tariff_id)

        subscription.status = SubscriptionStatus.ACTIVE.value
        if subscription.end_date and subscription.end_date <= datetime.now(UTC):
            # Extend by 30 days if expired
            subscription.end_date = datetime.now(UTC) + timedelta(days=30)
            subscription.pending_panel_expire_at = subscription.end_date
        await db.commit()
        await db.refresh(subscription)

        # Sync to Remnawave panel
        await _sync_subscription_to_panel(
            db, user, subscription, pinned_subscription_identity=request.subscription_id is not None
        )

        logger.info('Admin activated subscription for user', admin_id=admin.id, user_id=user_id)

        return UpdateSubscriptionResponse(
            success=True,
            message='Subscription activated',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'add_traffic':
        if not request.traffic_gb:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='traffic_gb parameter is required for add_traffic action',
            )

        from app.database.crud.subscription import reactivate_subscription
        from app.external.remnawave_errors import RemnaWaveAPIError
        from app.services.cispay_recurrent_guard import require_no_cispay
        from app.services.traffic_accounting import AccountingConflict
        from app.services.traffic_purchase_service import add_subscription_traffic, prepare_traffic_purchase

        accounting_panel = None
        if subscription.traffic_limit_gb:
            # Migration runs before any lock is held in this transaction; the
            # returned subscription is locked User → grace → Subscription.
            try:
                subscription, accounting_panel = await prepare_traffic_purchase(db, subscription)
            except AccountingConflict as error:
                # Includes AccountingAccountMissing. The preflight stops before the
                # grant; an accounting migration it already committed stays in place.
                await db.rollback()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f'Traffic was not added: {error}',
                ) from error
            except (RemnaWaveAPIError, TimeoutError) as error:
                await db.rollback()
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail='Traffic was not added: panel is unavailable, try again later',
                ) from error
        try:
            # Recheck the unlocked preflight under the User lock (already held
            # after prepare_traffic_purchase) before the Subscription row lock.
            await require_no_cispay(db, user_id=user_id, subscription_id=subscription.id)
        except ValueError as error:
            await db.rollback()
            raise HTTPException(status_code=409, detail=str(error)) from None
        await add_subscription_traffic(db, subscription, request.traffic_gb, panel=accounting_panel)

        # Реактивируем подписку если она была DISABLED/EXPIRED (например, после LIMITED/EXPIRED в RemnaWave)
        await reactivate_subscription(db, subscription)

        await db.refresh(subscription)

        # Sync to Remnawave panel
        await _sync_subscription_to_panel(db, user, subscription)

        # Явно включаем пользователя на панели (PATCH может не снять LIMITED-статус)
        _enable_panel_user_id = (
            subscription.remnawave_id if settings.is_multi_tariff_enabled() else getattr(user, 'remnawave_id', None)
        )
        if _enable_panel_user_id and subscription.status == 'active':
            from app.services.subscription_service import SubscriptionService

            subscription_service = SubscriptionService()
            await subscription_service.enable_remnawave_user(_enable_panel_user_id)

        logger.info('Admin added traffic for user', admin_id=admin.id, traffic_gb=request.traffic_gb, user_id=user_id)

        return UpdateSubscriptionResponse(
            success=True,
            message=f'Added {request.traffic_gb} GB traffic (30 days)',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'remove_traffic':
        if not request.traffic_purchase_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='traffic_purchase_id parameter is required for remove_traffic action',
            )

        from app.services.paid_traffic_reset_service import prepare_admin_tariff_accounting

        subscription, accounting_panel = await prepare_admin_tariff_accounting(db, subscription)

        # Find the traffic purchase
        tp_query = select(TrafficPurchase).where(
            TrafficPurchase.id == request.traffic_purchase_id,
            TrafficPurchase.subscription_id == subscription.id,
        )
        tp_result = await db.execute(tp_query)
        traffic_purchase = tp_result.scalar_one_or_none()
        if not traffic_purchase:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Traffic purchase not found',
            )

        removed_gb = traffic_purchase.traffic_gb

        if accounting_panel is not None:
            from app.services.traffic_accounting_service import revoke_purchase_locked

            await revoke_purchase_locked(db, subscription, traffic_purchase.id, accounting_panel)

        # Decrement counters
        subscription.traffic_limit_gb = max(0, subscription.traffic_limit_gb - removed_gb)
        current_purchased = getattr(subscription, 'purchased_traffic_gb', 0) or 0
        subscription.purchased_traffic_gb = max(0, current_purchased - removed_gb)

        # Delete the purchase record
        await db.delete(traffic_purchase)

        # Recalculate traffic_reset_at from remaining active purchases
        now = datetime.now(UTC)
        remaining_query = select(TrafficPurchase).where(
            TrafficPurchase.subscription_id == subscription.id,
            TrafficPurchase.expires_at > now,
            TrafficPurchase.id != request.traffic_purchase_id,
        )
        remaining_result = await db.execute(remaining_query)
        remaining_purchases = remaining_result.scalars().all()

        if remaining_purchases:
            subscription.traffic_reset_at = min(p.expires_at for p in remaining_purchases)
        else:
            subscription.traffic_reset_at = None

        await db.commit()
        await db.refresh(subscription)

        # Sync to Remnawave panel
        await _sync_subscription_to_panel(db, user, subscription)

        logger.info(
            'Admin removed traffic purchase ( GB) for user',
            admin_id=admin.id,
            traffic_purchase_id=request.traffic_purchase_id,
            removed_gb=removed_gb,
            user_id=user_id,
        )

        return UpdateSubscriptionResponse(
            success=True,
            message=f'Removed {removed_gb} GB traffic package',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    if request.action == 'set_device_limit':
        if request.device_limit is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='device_limit parameter is required for set_device_limit action',
            )

        subscription.device_limit = request.device_limit
        await db.commit()
        await db.refresh(subscription)

        # Sync to Remnawave panel
        await _sync_subscription_to_panel(
            db, user, subscription, pinned_subscription_identity=request.subscription_id is not None
        )

        logger.info(
            'Admin set device limit to for user', admin_id=admin.id, device_limit=request.device_limit, user_id=user_id
        )

        return UpdateSubscriptionResponse(
            success=True,
            message=f'Device limit set to {request.device_limit}',
            subscription=await _build_subscription_info_async(db, subscription),
        )

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f'Unknown action: {request.action}',
    )


@router.get('/{user_id}/subscriptions/{sub_id}/cispay-recurrent')
async def get_user_cispay_recurring(
    user_id: int,
    sub_id: int,
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    from app.services.cispay_recurrent_checkout import get_cispay_agreement_state

    try:
        return await get_cispay_agreement_state(db, user_id=user_id, subscription_id=sub_id)
    except ValueError:
        raise HTTPException(status_code=404, detail='Subscription not found') from None


@router.post('/{user_id}/subscriptions/{sub_id}/cispay-recurrent/cancel')
async def cancel_user_cispay_recurring(
    user_id: int,
    sub_id: int,
    admin: User = Depends(require_permission('users:subscription')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    from app.services.cispay_recurrent_service import cancel_cispay_agreement

    try:
        result = await cancel_cispay_agreement(db, user_id=user_id, subscription_id=sub_id, reason='admin')
    except ValueError:
        raise HTTPException(status_code=404, detail='Subscription not found') from None
    logger.info(
        'Admin requested CisPay cancellation',
        admin_id=admin.id,
        user_id=user_id,
        subscription_id=sub_id,
        operation_status=result['status'],
    )
    return result


@router.get('/{user_id}/subscriptions/{sub_id}/payhot-recurring')
async def get_user_payhot_recurring(
    user_id: int,
    sub_id: int,
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    from app.services.payhot_recurrent_checkout import get_payhot_agreement_state

    from .subscription_modules.payhot_recurrent import payhot_error

    try:
        return await get_payhot_agreement_state(db, user_id=user_id, subscription_id=sub_id)
    except ValueError as error:
        raise payhot_error(error) from None


@router.post('/{user_id}/subscriptions/{sub_id}/payhot-recurring/cancel')
async def cancel_user_payhot_recurring(
    user_id: int,
    sub_id: int,
    admin: User = Depends(require_permission('users:subscription')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    from app.services.payhot_recurrent_service import cancel_payhot_agreement

    from .subscription_modules.payhot_recurrent import payhot_error

    try:
        result = await cancel_payhot_agreement(db, user_id=user_id, subscription_id=sub_id, reason='admin')
    except ValueError as error:
        await db.rollback()
        raise payhot_error(error) from None
    logger.info(
        'Admin requested HOT Pay cancellation',
        admin_id=admin.id,
        user_id=user_id,
        subscription_id=sub_id,
        operation_status=result['status'],
    )
    return result


@router.post('/{user_id}/subscriptions/{sub_id}/cancel-sbp-recurring')
async def cancel_user_sbp_recurring(
    user_id: int,
    sub_id: int,
    admin: User = Depends(require_permission('users:subscription')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Admin best-effort cancel of a user's active Platega SBP auto-renewal.

    Verifies ``sub_id`` belongs to ``user_id`` (IDOR guard, same as the
    devices/traffic endpoints) before delegating to the same best-effort
    helper the reset/delete subscription flows already use (Task 11);
    idempotent — calling it with no active record is a no-op.
    """
    from app.database.crud.subscription import get_subscription_by_id_for_user

    subscription = await get_subscription_by_id_for_user(db, sub_id, user_id)
    if not subscription:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Subscription not found')

    # Эндпоинт отменяет именно СБП-автопродление Platega — привязку Lava он
    # трогать не должен (у неё своя поверхность отмены).
    from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

    await cancel_platega_recurring_for_subscription_safe(db, sub_id)
    logger.info(
        'Admin cancelled SBP auto-renewal for subscription',
        admin_id=admin.id,
        user_id=user_id,
        subscription_id=sub_id,
    )

    return {'status': 'cancelled'}


@router.delete('/{user_id}/subscriptions/{sub_id}')
async def delete_user_subscription(
    user_id: int,
    sub_id: int,
    force: bool = Query(False, description='Allow deleting an active paid subscription'),
    admin: User = Depends(require_permission('users:subscription')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Удалить конкретную подписку пользователя из его карточки.

    В мультитарифном режиме у пользователя несколько подписок, и убрать
    лишнюю (например, отработавший триал) можно было только через
    «Массовые действия». Проверка принадлежности — та же, что у соседних
    эндпоинтов по ``sub_id`` (защита от IDOR).

    Активная платная подписка защищена от случайного удаления: чтобы
    снести именно её, нужен явный ``force`` — иначе одним промахом
    сносится оплаченный доступ.
    """
    from app.database.crud.subscription import get_subscription_by_id_for_user
    from app.services.grace_access_runtime import GraceAccessDeletionBlocked
    from app.services.subscription_deletion_service import delete_subscription_record

    subscription = await get_subscription_by_id_for_user(db, sub_id, user_id)
    if not subscription:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Subscription not found')

    if subscription.is_active and not subscription.is_trial and not force:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Subscription is active and paid; pass force=true to delete it anyway',
        )

    try:
        await delete_subscription_record(db, subscription, deleted_by=f'admin:{admin.id}')
    except GraceAccessDeletionBlocked as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Temporary renewal access is still active. Finish or restore grace access before deletion.',
        ) from error

    logger.info(
        'Admin deleted user subscription',
        admin_id=admin.id,
        user_id=user_id,
        subscription_id=sub_id,
        forced=force,
    )
    return {'status': 'deleted'}


# === Available Tariffs ===


@router.get('/{user_id}/available-tariffs', response_model=UserAvailableTariffsResponse)
async def get_user_available_tariffs(
    user_id: int,
    include_inactive: bool = Query(False, description='Include inactive tariffs'),
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get list of tariffs available for a specific user.

    Takes into account user's promo group to determine which tariffs are accessible.
    Shows all tariffs with availability flag.
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    # Get all tariffs
    from app.database.crud.tariff import get_all_tariffs

    tariffs = await get_all_tariffs(db, include_inactive=include_inactive)

    # Get current subscription tariff
    current_tariff_id = None
    current_tariff_name = None
    subs = getattr(user, 'subscriptions', None) or []
    subscription = next((s for s in subs if s.is_active), subs[0] if subs else None)
    if subscription and subscription.tariff_id:
        current_tariff_id = subscription.tariff_id
        if subscription.tariff:
            current_tariff_name = subscription.tariff.name

    # Build tariff items
    tariff_items = []
    for tariff in tariffs:
        # Check if available for user's promo group
        is_available = tariff.is_available_for_promo_group(user.promo_group_id)
        requires_promo_group = bool(tariff.allowed_promo_groups)

        # Build period prices
        period_prices = []
        if tariff.period_prices:
            for days_str, price_kopeks in sorted(tariff.period_prices.items(), key=lambda x: int(x[0])):
                days = int(days_str)
                period_prices.append(
                    PeriodPriceInfo(
                        days=days,
                        price_kopeks=price_kopeks,
                        price_rubles=price_kopeks / 100,
                    )
                )

        tariff_items.append(
            UserAvailableTariffItem(
                id=tariff.id,
                name=tariff.name,
                description=tariff.description,
                is_active=tariff.is_active,
                is_trial_available=tariff.is_trial_available,
                traffic_limit_gb=tariff.traffic_limit_gb,
                device_limit=tariff.device_limit,
                tier_level=tariff.tier_level,
                display_order=tariff.display_order,
                period_prices=period_prices,
                is_daily=tariff.is_daily,
                daily_price_kopeks=tariff.daily_price_kopeks,
                custom_days_enabled=tariff.custom_days_enabled,
                price_per_day_kopeks=tariff.price_per_day_kopeks,
                min_days=tariff.min_days,
                max_days=tariff.max_days,
                device_price_kopeks=tariff.device_price_kopeks,
                max_device_limit=tariff.max_device_limit,
                traffic_topup_enabled=tariff.traffic_topup_enabled,
                traffic_topup_packages=tariff.traffic_topup_packages or {},
                max_topup_traffic_gb=tariff.max_topup_traffic_gb,
                is_available=is_available,
                requires_promo_group=requires_promo_group,
            )
        )

    # Sort by display_order, then by tier_level
    tariff_items.sort(key=lambda t: (t.display_order, t.tier_level))

    return UserAvailableTariffsResponse(
        user_id=user.id,
        promo_group_id=user.promo_group_id,
        promo_group_name=user.promo_group.name if user.promo_group else None,
        tariffs=tariff_items,
        total=len(tariff_items),
        current_tariff_id=current_tariff_id,
        current_tariff_name=current_tariff_name,
    )


# === Status Management ===


async def _ensure_can_manage_target(db: AsyncSession, admin: User, target: User) -> None:
    """Status, block and delete actions need a target strictly below the actor.

    Owners from ADMIN_IDS/ADMIN_EMAILS are never a target, and Superadmins are a target
    only for those owners. Users without staff roles stay manageable by any role that
    holds the permission.
    """
    from app.database.crud.rbac import SUPERADMIN_LEVEL, UserRoleCRUD
    from app.services.rbac_bootstrap_service import is_user_admin_by_env

    if is_user_admin_by_env(target).is_admin:
        logger.warning('Refused staff action on an env owner account', admin_id=admin.id, user_id=target.id)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This account is listed in ADMIN_IDS/ADMIN_EMAILS and cannot be changed here',
        )

    _perms, target_roles, target_level = await UserRoleCRUD.get_user_permissions(db, target.id)
    if not target_roles:
        return

    actor_is_owner = is_user_admin_by_env(admin).is_admin
    actor_level = await PermissionService.get_management_level(db, admin)
    if (target_level >= SUPERADMIN_LEVEL and not actor_is_owner) or target_level >= actor_level:
        logger.warning(
            'Refused staff action on a user at or above own level',
            admin_id=admin.id,
            user_id=target.id,
            target_level=target_level,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Cannot change a user whose role level is at or above your own',
        )


async def _get_manageable_user(db: AsyncSession, admin: User, user_id: int) -> User:
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )
    await _ensure_can_manage_target(db, admin, user)
    return user


@router.post('/{user_id}/status', response_model=UpdateUserStatusResponse)
async def update_user_status(
    user_id: int,
    request: UpdateUserStatusRequest,
    admin: User = Depends(require_permission('users:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update user status (active, blocked, deleted)."""
    user = await _get_manageable_user(db, admin, user_id)

    old_status = user.status
    new_status = request.status.value

    if old_status == new_status:
        return UpdateUserStatusResponse(
            success=True,
            old_status=old_status,
            new_status=new_status,
            message='Status unchanged',
        )

    user.status = new_status
    user.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(user)

    action = f'{old_status} -> {new_status}'
    if request.reason:
        action += f' (reason: {request.reason})'

    logger.info('Admin changed status for user', admin_id=admin.id, user_id=user_id, action=action)

    return UpdateUserStatusResponse(
        success=True,
        old_status=old_status,
        new_status=new_status,
        message=f'Status changed from {old_status} to {new_status}',
    )


@router.post('/{user_id}/block', response_model=UpdateUserStatusResponse)
async def block_user(
    user_id: int,
    reason: str | None = None,
    admin: User = Depends(require_permission('users:block')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Block a user — sets DB status AND disables panel user in RemnaWave."""
    from app.services.user_service import UserService

    await _get_manageable_user(db, admin, user_id)

    user_service = UserService()
    success = await user_service.block_user(
        db,
        user_id,
        admin.id,
        reason=reason or 'Заблокирован администратором',
    )
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found or block failed')

    return UpdateUserStatusResponse(
        success=True,
        old_status='active',
        new_status='blocked',
        message='User blocked',
    )


@router.post('/{user_id}/unblock', response_model=UpdateUserStatusResponse)
async def unblock_user(
    user_id: int,
    admin: User = Depends(require_permission('users:block')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Unblock a user — sets DB status AND re-enables panel user in RemnaWave."""
    from app.services.user_service import UserService

    await _get_manageable_user(db, admin, user_id)

    user_service = UserService()
    success = await user_service.unblock_user(db, user_id, admin.id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found or unblock failed')

    return UpdateUserStatusResponse(
        success=True,
        old_status='blocked',
        new_status='active',
        message='User unblocked',
    )


# === Direct Message ===


@router.post('/{user_id}/send-message', response_model=SendUserMessageResponse)
async def send_user_message(
    user_id: int,
    request: SendUserMessageRequest,
    admin: User = Depends(require_permission('users:send_message')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Send a direct Telegram message to the user via the bot.

    Parity with the bot's «✉️ Отправить сообщение» action in the admin user
    card. Email-only users (no telegram_id) cannot receive Telegram messages —
    the endpoint returns 400 with a distinct code so the frontend can explain.
    """
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

    from app.bot_factory import create_bot

    target_user = await get_user_by_id(db, user_id)
    if not target_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')

    if not target_user.telegram_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'no_telegram_id',
                'message': 'User is registered by email only and cannot receive Telegram messages',
            },
        )

    if not settings.BOT_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={'code': 'bot_not_configured', 'message': 'Bot token is not configured'},
        )

    text = request.text.strip()
    if not text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={'code': 'empty_message', 'message': 'Message text is empty'},
        )

    bot = create_bot()
    try:
        await bot.send_message(target_user.telegram_id, text, parse_mode='HTML')
    except TelegramForbiddenError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'forbidden',
                'message': 'User has blocked the bot or cannot receive messages',
            },
        )
    except TelegramBadRequest as err:
        logger.error(
            'Cabinet: Telegram rejected direct message to user',
            user_id=user_id,
            telegram_id=target_user.telegram_id,
            error=str(err),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'bad_request',
                'message': 'Telegram rejected the message — check the text (HTML markup) and try again',
            },
        )
    except Exception as err:
        logger.error(
            'Cabinet: unexpected error sending direct message to user',
            user_id=user_id,
            telegram_id=target_user.telegram_id,
            error=str(err),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={'code': 'send_failed', 'message': 'Failed to send the message, try again later'},
        )
    finally:
        await bot.session.close()

    logger.info(
        'Cabinet: direct message sent to user',
        admin_id=admin.id,
        user_id=user_id,
        telegram_id=target_user.telegram_id,
        text_length=len(text),
    )
    return SendUserMessageResponse(success=True, message='Message sent')


# === Restrictions Management ===


@router.post('/{user_id}/restrictions', response_model=UpdateRestrictionsResponse)
async def update_user_restrictions(
    user_id: int,
    request: UpdateRestrictionsRequest,
    admin: User = Depends(require_permission('users:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update user restrictions (topup, subscription)."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    if request.restriction_topup is not None:
        user.restriction_topup = request.restriction_topup

    if request.restriction_subscription is not None:
        user.restriction_subscription = request.restriction_subscription

    if request.restriction_reason is not None:
        user.restriction_reason = request.restriction_reason

    user.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(user)

    logger.info(
        'Admin updated restrictions for user topup=, subscription',
        admin_id=admin.id,
        user_id=user_id,
        restriction_topup=user.restriction_topup,
        restriction_subscription=user.restriction_subscription,
    )

    return UpdateRestrictionsResponse(
        success=True,
        restriction_topup=user.restriction_topup,
        restriction_subscription=user.restriction_subscription,
        restriction_reason=user.restriction_reason,
        message='Restrictions updated',
    )


# === Promo Group Management ===


@router.post('/{user_id}/promo-group', response_model=UpdatePromoGroupResponse)
async def update_user_promo_group(
    user_id: int,
    request: UpdatePromoGroupRequest,
    admin: User = Depends(require_permission('users:promo_group')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update user promo group."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    old_promo_group_id = user.promo_group_id
    new_promo_group_id = request.promo_group_id
    promo_group_name = None

    if new_promo_group_id is not None:
        # Verify promo group exists
        result = await db.execute(select(PromoGroup).where(PromoGroup.id == new_promo_group_id))
        promo_group = result.scalar_one_or_none()
        if not promo_group:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Promo group not found',
            )
        promo_group_name = promo_group.name

    # Update M2M table (authoritative source) — not just the legacy FK column.
    # Without this, sync_user_primary_promo_group overwrites the admin change
    # on the next transaction.
    await db.execute(sa_delete(UserPromoGroup).where(UserPromoGroup.user_id == user_id))

    if new_promo_group_id is not None:
        db.add(
            UserPromoGroup(
                user_id=user_id,
                promo_group_id=new_promo_group_id,
                assigned_by='admin',
            )
        )

    await db.flush()
    await sync_user_primary_promo_group(db, user_id)
    await db.commit()
    await db.refresh(user)

    logger.info(
        'Admin changed promo group for user',
        admin_id=admin.id,
        user_id=user_id,
        old_promo_group_id=old_promo_group_id,
        new_promo_group_id=new_promo_group_id,
    )

    return UpdatePromoGroupResponse(
        success=True,
        old_promo_group_id=old_promo_group_id,
        new_promo_group_id=new_promo_group_id,
        promo_group_name=promo_group_name,
        message='Promo group updated',
    )


# === Referral Commission ===


@router.post('/{user_id}/referral-commission', response_model=UpdateReferralCommissionResponse)
async def update_user_referral_commission(
    user_id: int,
    request: UpdateReferralCommissionRequest,
    admin: User = Depends(require_permission('users:referral')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update user's individual referral commission percentage."""
    # Prevent admin from modifying their own commission
    if user_id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Admin cannot modify their own referral commission',
        )

    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    old_commission = user.referral_commission_percent
    user.referral_commission_percent = request.commission_percent
    user.updated_at = datetime.now(UTC)
    await PermissionService.log_action(
        db,
        user_id=admin.id,
        action='update_referral_commission',
        resource_type='user',
        resource_id=str(user_id),
        details={'old_commission': old_commission, 'new_commission': request.commission_percent},
    )
    await db.commit()

    logger.info(
        'Admin changed referral commission for user',
        admin_id=admin.id,
        user_id=user_id,
        old_commission=old_commission,
        commission_percent=request.commission_percent,
    )

    return UpdateReferralCommissionResponse(
        success=True,
        old_commission_percent=old_commission,
        new_commission_percent=request.commission_percent,
        message='Referral commission updated',
    )


# === Assign Referrer ===


@router.post('/{user_id}/assign-referrer', response_model=AssignReferrerResponse)
async def assign_user_referrer(
    user_id: int,
    request: AssignReferrerRequest,
    admin: User = Depends(require_permission('users:referral')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Manually assign a referrer to a user (e.g. cabinet-registered users without telegram_id).

    Bonuses are NOT triggered immediately — they will apply on the user's next topup.
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    if user_id == request.referrer_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='User cannot be their own referrer',
        )

    # Prevent admin self-enrichment
    if request.referrer_id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Admin cannot assign themselves as referrer',
        )

    referrer = await get_user_by_id(db, request.referrer_id)
    if not referrer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Referrer user not found',
        )

    # Prevent circular referral chains of any depth via recursive CTE
    if await _would_create_referral_cycle(db, user_id, request.referrer_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Circular referral: assigning this referrer would create a cycle in the referral chain',
        )

    old_referrer_id = user.referred_by_id
    user.referred_by_id = request.referrer_id
    user.updated_at = datetime.now(UTC)
    await PermissionService.log_action(
        db,
        user_id=admin.id,
        action='assign_referrer',
        resource_type='user',
        resource_id=str(user_id),
        details={'old_referrer_id': old_referrer_id, 'new_referrer_id': request.referrer_id},
    )
    await db.commit()

    logger.info(
        'Admin assigned referrer to user',
        admin_id=admin.id,
        user_id=user_id,
        old_referrer_id=old_referrer_id,
        new_referrer_id=request.referrer_id,
    )

    return AssignReferrerResponse(
        success=True,
        old_referrer_id=old_referrer_id,
        new_referrer_id=request.referrer_id,
        message='Referrer assigned successfully. Bonuses will apply on next user topup.',
    )


# === Remove Referrer ===


@router.delete('/{user_id}/referrer', response_model=RemoveReferrerResponse)
async def remove_user_referrer(
    user_id: int,
    admin: User = Depends(require_permission('users:referral')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Remove who referred this user (set referred_by_id to None)."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    if user.referred_by_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='User does not have a referrer',
        )

    old_referrer_id = user.referred_by_id
    user.referred_by_id = None
    user.updated_at = datetime.now(UTC)
    await PermissionService.log_action(
        db,
        user_id=admin.id,
        action='remove_referrer',
        resource_type='user',
        resource_id=str(user_id),
        details={'old_referrer_id': old_referrer_id},
    )
    await db.commit()

    logger.info(
        'Admin removed referrer from user',
        admin_id=admin.id,
        user_id=user_id,
        old_referrer_id=old_referrer_id,
    )

    return RemoveReferrerResponse(
        success=True,
        old_referrer_id=old_referrer_id,
        message='Referrer removed successfully',
    )


# === Remove Referral ===


@router.delete('/{user_id}/referrals/{referral_user_id}', response_model=RemoveReferralResponse)
async def remove_user_referral(
    user_id: int,
    referral_user_id: int,
    admin: User = Depends(require_permission('users:referral')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Remove a specific referral from a user (unbind referral_user from this referrer)."""
    # Verify the referrer user exists
    referrer = await get_user_by_id(db, user_id)
    if not referrer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Referrer user not found',
        )

    referral_user = await get_user_by_id(db, referral_user_id)
    if not referral_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Referral user not found',
        )

    if referral_user.referred_by_id != user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='This user is not a referral of the specified referrer',
        )

    referral_user.referred_by_id = None
    referral_user.updated_at = datetime.now(UTC)
    await PermissionService.log_action(
        db,
        user_id=admin.id,
        action='remove_referral',
        resource_type='user',
        resource_id=str(user_id),
        details={'removed_referral_user_id': referral_user_id},
    )
    await db.commit()

    logger.info(
        'Admin removed referral from user',
        admin_id=admin.id,
        referrer_user_id=user_id,
        removed_referral_user_id=referral_user_id,
    )

    return RemoveReferralResponse(
        success=True,
        removed_user_id=referral_user_id,
        message='Referral removed successfully',
    )


async def _would_create_referral_cycle(db: AsyncSession, user_id: int, referrer_id: int) -> bool:
    """Walk the referrer's ancestor chain; if user_id appears, a cycle would form."""
    max_depth = 50
    anchor = (
        select(User.id, User.referred_by_id, literal(0).label('depth'))
        .where(User.id == referrer_id)
        .cte(name='ancestors', recursive=True)
    )
    rpart = (
        select(User.id, User.referred_by_id, (anchor.c.depth + 1).label('depth'))
        .join(anchor, User.id == anchor.c.referred_by_id)
        .where(anchor.c.depth < max_depth)
    )
    ancestors_cte = anchor.union_all(rpart)
    result = await db.execute(
        select(literal(1)).where(ancestors_cte.c.id == user_id).select_from(ancestors_cte).limit(1)
    )
    return result.scalar_one_or_none() is not None


# === Devices ===


@router.get('/{user_id}/devices', response_model=UserDevicesResponse)
async def get_user_devices(
    user_id: int,
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff'),
):
    """Get user devices from Remnawave panel."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')

    # Resolve panel user id
    selected_subscription = None
    _dev_panel_user_id = None
    if subscription_id is not None:
        selected_subscription = await _get_owned_subscription_or_404(db, subscription_id, user_id)
        _dev_panel_user_id = selected_subscription.remnawave_id
    else:
        _dev_panel_user_id = user.remnawave_id

    if not _dev_panel_user_id:
        return UserDevicesResponse()

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        if not service.is_configured:
            return UserDevicesResponse()

        async with service.get_api_client() as api:
            response = await api.get_user_devices_all(_dev_panel_user_id)

            # Aliases per-(user, hwid) — единый дикт на весь список устройств.
            # Best-effort: при сбое чтения возвращаем девайсы без локальных имён,
            # чтобы alias-таблица не превращалась в SPOF для админ-листинга.
            try:
                aliases = await get_aliases_for_user(db, user_id)
            except Exception as alias_error:
                logger.warning(
                    'Failed to load device aliases, falling back to defaults',
                    user_id=user_id,
                    error=str(alias_error)[:200],
                )
                aliases = {}

            devices = []
            for d in response.get('devices', []):
                hwid = d.get('hwid') or d.get('deviceId') or d.get('id')
                if not hwid:
                    continue
                devices.append(
                    DeviceInfo(
                        hwid=hwid,
                        platform=d.get('platform') or d.get('platformType') or '',
                        device_model=d.get('deviceModel') or d.get('model') or d.get('name') or '',
                        client_app=parse_client_app(d.get('userAgent')),
                        created_at=d.get('createdAt'),
                        updated_at=d.get('updatedAt') or d.get('lastSeen'),
                        local_name=aliases.get(hwid) or None,
                    )
                )

            device_limit = 0
            subs = getattr(user, 'subscriptions', None) or []
            subscription = selected_subscription or next((s for s in subs if s.is_active), subs[0] if subs else None)
            if subscription:
                device_limit = subscription.device_limit or 0

            return UserDevicesResponse(
                devices=devices,
                total=response.get('total', len(devices)),
                device_limit=device_limit,
            )

    except Exception as e:
        logger.error('Error fetching devices for user', user_id=user_id, error=e)
        return UserDevicesResponse()


@router.delete('/{user_id}/devices/{hwid}', response_model=DeleteDeviceResponse)
async def delete_user_device(
    user_id: int,
    hwid: str,
    admin: User = Depends(require_permission('users:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff'),
):
    """Delete a single device for user."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')

    _panel_user_id = None
    if subscription_id is not None:
        _panel_user_id = (await _get_owned_subscription_or_404(db, subscription_id, user_id)).remnawave_id
    else:
        _panel_user_id = user.remnawave_id

    if not _panel_user_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='User has no panel account')

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        async with service.get_api_client() as api:
            success = await api.remove_device(_panel_user_id, hwid)

        if success:
            logger.info('Admin deleted device for user', admin_id=admin.id, hwid=hwid, user_id=user_id)
            return DeleteDeviceResponse(success=True, message='Device deleted', deleted_hwid=hwid)
        return DeleteDeviceResponse(success=False, message='Failed to delete device')

    except Exception as e:
        logger.error('Error deleting device for user', hwid=hwid, user_id=user_id, error=e)
        return DeleteDeviceResponse(success=False, message='Ошибка удаления устройства')


@router.patch('/{user_id}/devices/{hwid}/name', response_model=RenameDeviceResponse)
async def rename_user_device(
    user_id: int,
    hwid: str,
    request: RenameDeviceRequest,
    admin: User = Depends(require_permission('users:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> RenameDeviceResponse:
    """Set/clear a local alias for a user's HWID device (admin override).

    Alias scope: per-(user, hwid). Admin acts on behalf of the user; the
    same value would appear in the user's own bot/cabinet view. Empty or
    null `name` clears the alias.
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')

    hwid = (hwid or '').strip()
    if not hwid:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='hwid is required')

    # Best-effort hwid validation across ALL the user's panel accounts (multi-tariff
    # aware). Shared with the user-facing endpoint via cabinet.utils.device_ownership.
    if not await verify_hwid_belongs_to_user(user, hwid):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Device not found on user account',
        )

    normalized = normalize_alias(request.name)
    if normalized:
        saved = await set_alias(db, user_id, hwid, normalized)
        logger.info(
            'Admin renamed device for user',
            admin_id=admin.id,
            user_id=user_id,
            hwid_prefix=hwid[:8],
            alias_length=len(saved),
        )
        return RenameDeviceResponse(hwid=hwid, local_name=saved)

    await delete_alias(db, user_id, hwid)
    logger.info('Admin cleared device alias for user', admin_id=admin.id, user_id=user_id, hwid_prefix=hwid[:8])
    return RenameDeviceResponse(hwid=hwid, local_name=None)


@router.delete('/{user_id}/devices', response_model=ResetDevicesResponse)
async def reset_user_devices(
    user_id: int,
    admin: User = Depends(require_permission('users:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff'),
):
    """Reset all devices for user."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')

    _rst_panel_user_id = None
    if settings.is_multi_tariff_enabled() and subscription_id:
        from app.database.crud.subscription import get_subscription_by_id_for_user

        sub = await get_subscription_by_id_for_user(db, subscription_id, user_id)
        if sub:
            _rst_panel_user_id = sub.remnawave_id
    else:
        _rst_panel_user_id = user.remnawave_id

    if not _rst_panel_user_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='User has no panel account')

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        async with service.get_api_client() as api:
            devices_info = await api.get_user_devices_all(_rst_panel_user_id)
            devices = devices_info.get('devices', [])
            total = len(devices)

            if total == 0:
                return ResetDevicesResponse(success=True, message='No devices to reset', deleted_count=0)

            deleted = 0
            for d in devices:
                device_hwid = d.get('hwid') or d.get('deviceId') or d.get('id')
                if device_hwid:
                    # remove_device ловит ошибки панели внутри и возвращает False —
                    # `except` здесь уже недостижим, поэтому единственный признак
                    # успеха это результат. Без проверки эндпоинт рапортовал бы
                    # «Deleted 5/5 devices» при пяти отказах подряд.
                    if await api.remove_device(_rst_panel_user_id, device_hwid):
                        deleted += 1

        logger.info('Admin reset devices for user /', admin_id=admin.id, user_id=user_id, deleted=deleted, total=total)
        if deleted < total:
            logger.error('Часть устройств не удалось удалить', user_id=user_id, deleted=deleted, total=total)
        return ResetDevicesResponse(
            success=deleted == total,
            message=f'Deleted {deleted}/{total} devices',
            deleted_count=deleted,
        )

    except Exception as e:
        logger.error('Error resetting devices for user', user_id=user_id, error=e)
        return ResetDevicesResponse(success=False, message='Ошибка сброса устройств')


# === Delete User ===


@router.delete('/{user_id}', response_model=DeleteUserResponse)
async def delete_user(
    user_id: int,
    request: DeleteUserRequest = DeleteUserRequest(),
    admin: User = Depends(require_permission('users:delete')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Delete a user.

    - **soft_delete=True**: Mark user as deleted (default)
    - **soft_delete=False**: Permanently delete from database
    """
    user = await _get_manageable_user(db, admin, user_id)

    if request.soft_delete:
        await soft_delete_user(db, user)
        action = 'soft deleted'
    else:
        from app.services.grace_access_runtime import (
            GraceAccessDeletionBlocked,
            ensure_no_open_grace_for_user,
        )

        try:
            await ensure_no_open_grace_for_user(db, user.id)
        except GraceAccessDeletionBlocked as error:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail='Open grace access must be drained or restored before permanent deletion.',
            ) from error
        # Hard delete
        await db.delete(user)
        await db.commit()
        action = 'permanently deleted'

    reason_text = f' (reason: {request.reason})' if request.reason else ''
    logger.info('Admin user', admin_id=admin.id, action=action, user_id=user_id, reason_text=reason_text)

    return DeleteUserResponse(
        success=True,
        message=f'User {action} successfully',
    )


@router.delete('/{user_id}/full', response_model=FullDeleteUserResponse)
async def full_delete_user(
    user_id: int,
    request: FullDeleteUserRequest = FullDeleteUserRequest(),
    admin: User = Depends(require_permission('users:delete')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Full user deletion - removes from bot database AND Remnawave panel.

    Uses UserService.delete_user_account() which handles:
    - Deleting/disabling user in Remnawave panel
    - Removing all related records (payments, transactions, etc.)
    - Removing user from database
    """
    from app.services.user_service import UserService

    await _get_manageable_user(db, admin, user_id)

    # Pre-fetch admin.id to avoid MissingGreenlet after transaction rollback
    admin_id_val = admin.id

    # UserService.delete_user_account handles both bot DB and Remnawave panel
    user_service = UserService()
    delete_result = await user_service.delete_user_account(
        db, user_id, admin_id_val, force_panel_delete=request.delete_from_panel
    )

    if delete_result.grace_blocked:
        # Паритет с обычным delete-эндпоинтом: блокировка открытым grace — это
        # конфликт состояния, а не «успешный» ответ с success=false.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Open grace access must be drained or restored before permanent deletion.',
        )

    reason_text = f' (reason: {request.reason})' if request.reason else ''
    logger.info(
        'Admin fully deleted user',
        admin_id=admin_id_val,
        user_id=user_id,
        reason_text=reason_text,
        bot_deleted=delete_result.bot_deleted,
        panel_deleted=delete_result.panel_deleted,
        panel_error=delete_result.panel_error,
    )

    return FullDeleteUserResponse(
        success=delete_result.bot_deleted,
        message='User fully deleted from bot and panel' if delete_result.bot_deleted else 'Failed to delete user',
        deleted_from_bot=delete_result.bot_deleted,
        deleted_from_panel=delete_result.panel_deleted,
        panel_error=delete_result.panel_error,
    )


@router.post('/{user_id}/reset-trial', response_model=ResetTrialResponse)
async def reset_user_trial(
    user_id: int,
    request: ResetTrialRequest = ResetTrialRequest(),
    admin: User = Depends(require_permission('users:subscription')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Reset user trial - allows user to activate trial again.

    Actions:
    - Delete current subscription if exists
    - User can now activate a new trial
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    subscription_deleted = False

    # Delete subscriptions if any exist
    subs = getattr(user, 'subscriptions', None) or []
    if subs:
        from app.database.crud.subscription import is_active_paid_subscription

        # In multi-tariff: only delete trial subscriptions, keep paid ones
        trial_subs = [s for s in subs if s.is_trial]
        non_trial_subs = [s for s in subs if not s.is_trial]

        subs_to_delete = trial_subs if (settings.is_multi_tariff_enabled() and non_trial_subs) else subs

        if not subs_to_delete:
            logger.info('No trial subscriptions to delete', user_id=user_id)
        else:
            # Check if we'd be deleting paid subscriptions
            has_active_paid = any(is_active_paid_subscription(s) for s in subs_to_delete)
            if has_active_paid:
                logger.info(
                    '⏭️ Пропуск удаления: среди удаляемых есть активная оплаченная подписка',
                    user_id=user_id,
                )
            else:
                # Снос триала — общий код с ботовым bulk-сбросом: удаляет панель-юзера
                # ПЕРВЫМ (race-safe относительно синк-воскрешения), затем строки в БД и
                # чистит устаревший single-tariff remnawave_id.
                from app.database.crud.subscription import wipe_trial_subscriptions

                wiped = await wipe_trial_subscriptions(db, subs_to_delete)
                subscription_deleted = wiped > 0

    now = datetime.now(UTC)
    # Отметку «когда-то платил» не снимаем — по ней считаются конверсия и выручка.
    # Дата сброса перекрывает её до появления следующей подписки (User.is_trial_already_used).
    user.trial_reset_at = now
    user.updated_at = now

    await db.commit()
    await db.refresh(user, ['subscriptions'])

    reason_text = f' (reason: {request.reason})' if request.reason else ''
    logger.info('Admin reset trial for user', admin_id=admin.id, user_id=user_id, reason_text=reason_text)

    # Оставшаяся непробная подписка сама закрывает триал. Сносить её сброс триала не
    # должен, но и молчать нельзя: раньше ответ был «успешно» даже тогда, когда для
    # человека не менялось ничего, — и кнопка выглядела сломанной.
    trial_available = not user.is_trial_already_used()
    return ResetTrialResponse(
        success=trial_available,
        message=(
            'Trial reset successfully. User can now activate a new trial.'
            if trial_available
            else 'Trial is still unavailable: the user has another subscription. Remove it first.'
        ),
        subscription_deleted=subscription_deleted,
        has_used_trial_reset=True,
        trial_available=trial_available,
    )


@router.post('/{user_id}/reset-subscription', response_model=ResetSubscriptionResponse)
async def reset_user_subscription(
    user_id: int,
    request: ResetSubscriptionRequest = ResetSubscriptionRequest(),
    admin: User = Depends(require_permission('users:subscription')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Reset user subscription - removes/deactivates subscription.

    Actions:
    - Delete subscription from bot database
    - Optionally deactivate in Remnawave panel
    - User will have no active subscription
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    subscription_deleted = False
    panel_deactivated = False
    panel_error: str | None = None

    subs = getattr(user, 'subscriptions', None) or []
    if not subs:
        return ResetSubscriptionResponse(
            success=True,
            message='User has no subscription to reset',
            subscription_deleted=False,
            panel_deactivated=False,
        )

    from app.services.grace_access_runtime import (
        GraceAccessDeletionBlocked,
        ensure_no_open_grace_for_subscriptions,
    )

    try:
        await ensure_no_open_grace_for_subscriptions(db, tuple(sub.id for sub in subs))
    except GraceAccessDeletionBlocked as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Open grace access must be drained or restored before resetting subscriptions.',
        ) from error

    # Best-effort: stop Platega SBP autopay before any irreversible panel/DB
    # step. Each cancellation commits its own transaction internally, which
    # releases the grace-guard's Postgres advisory lock acquired just above.
    # It therefore runs BEFORE panel deactivation and the DB deletes, and the
    # guard is re-acquired immediately below — closing that window before
    # anything that can't be undone happens.
    from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
    from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe
    from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

    for sub in subs:
        await cancel_platega_recurring_for_subscription_safe(db, sub.id)

        await cancel_lava_recurring_for_subscription_safe(db, sub.id)
        await cancel_cashera_recurring_for_subscription_safe(db, sub.id)
    try:
        await ensure_no_open_grace_for_subscriptions(db, tuple(sub.id for sub in subs))
    except GraceAccessDeletionBlocked as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Open grace access must be drained or restored before resetting subscriptions.',
        ) from error

    # Deactivate in Remnawave panel if requested
    if request.deactivate_in_panel:
        try:
            from app.services.subscription_service import SubscriptionService

            subscription_service = SubscriptionService()
            if settings.is_multi_tariff_enabled():
                panel_targets = [sub.remnawave_id for sub in subs if sub.remnawave_id]
            else:
                panel_targets = [user.remnawave_id] if user.remnawave_id else []

            panel_results = [
                await subscription_service.disable_remnawave_user(panel_user_id, db=db)
                for panel_user_id in panel_targets
            ]
            panel_deactivated = bool(panel_targets) and all(panel_results)
            if panel_targets and not panel_deactivated:
                return ResetSubscriptionResponse(
                    success=False,
                    message='Subscription reset failed: panel deactivation was not completed',
                    subscription_deleted=False,
                    panel_deactivated=False,
                    panel_error='Не удалось отключить всех пользователей в Remnawave',
                )
            if panel_deactivated:
                logger.info('Disabled Remnawave users for subscription reset', user_id=user_id)
        except Exception as e:
            logger.warning('Failed to disable Remnawave user during subscription reset', error=e)
            return ResetSubscriptionResponse(
                success=False,
                message='Subscription reset failed: panel deactivation was not completed',
                subscription_deleted=False,
                panel_deactivated=False,
                panel_error='Ошибка обработки пользователя в Remnawave',
            )

    # Delete all subscriptions from database
    from sqlalchemy import delete

    for sub in subs:
        await db.execute(delete(SubscriptionServer).where(SubscriptionServer.subscription_id == sub.id))
    await db.execute(delete(Subscription).where(Subscription.user_id == user_id))
    subscription_deleted = True

    user.updated_at = datetime.now(UTC)
    await db.commit()

    reason_text = f' (reason: {request.reason})' if request.reason else ''
    logger.info('Admin reset subscription for user', admin_id=admin.id, user_id=user_id, reason_text=reason_text)

    return ResetSubscriptionResponse(
        success=True,
        message='Subscription reset successfully',
        subscription_deleted=subscription_deleted,
        panel_deactivated=panel_deactivated,
        panel_error=panel_error,
    )


@router.post('/{user_id}/disable', response_model=DisableUserResponse)
async def disable_user(
    user_id: int,
    request: DisableUserRequest = DisableUserRequest(),
    admin: User = Depends(require_permission('users:block')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Disable user - deactivates subscription and blocks access.

    Actions:
    - Deactivate subscription in bot database
    - Deactivate in Remnawave panel
    - Block user account
    """
    user = await _get_manageable_user(db, admin, user_id)

    from app.services.rbac_bootstrap_service import is_protected_from_blocking

    if is_protected_from_blocking(user):
        logger.warning('Refused to block an env-configured admin', admin_id=admin.id, user_id=user_id)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This account is listed in ADMIN_IDS/ADMIN_EMAILS and cannot be blocked',
        )

    subscription_deactivated = False
    panel_deactivated = False
    panel_error: str | None = None

    # Deactivate subscriptions in panel (skip if active paid subscription)
    from app.database.crud.subscription import deactivate_subscription, is_active_paid_subscription

    subs = getattr(user, 'subscriptions', None) or []
    has_active_paid = any(is_active_paid_subscription(s) for s in subs)

    if has_active_paid:
        logger.info(
            '⏭️ Пропуск отключения RemnaWave: у пользователя активная оплаченная подписка',
            user_id=user_id,
            remnawave_id=user.remnawave_id,
        )
    else:
        try:
            from app.services.subscription_service import SubscriptionService

            subscription_service = SubscriptionService()
            if settings.is_multi_tariff_enabled():
                for sub in subs:
                    if sub.remnawave_id:
                        try:
                            await subscription_service.disable_remnawave_user(sub.remnawave_id, db=db)
                        except Exception as error:
                            logger.warning(
                                'Не удалось отключить пользователя панели при деактивации',
                                remnawave_id=sub.remnawave_id,
                                error=str(error),
                            )
                panel_deactivated = True
            elif user.remnawave_id:
                panel_deactivated = await subscription_service.disable_remnawave_user(user.remnawave_id, db=db)
            if panel_deactivated:
                logger.info('Disabled Remnawave user(s)', user_id=user_id)
        except Exception as e:
            panel_error = 'Ошибка обработки пользователя в Remnawave'
            logger.warning('Failed to disable Remnawave user', error=e)

    # Deactivate all subscriptions in bot database (skip active paid ones)
    for sub in subs:
        if is_active_paid_subscription(sub):
            continue
        await deactivate_subscription(db, sub)
        # For daily: mark paused to prevent auto-resume
        if sub.tariff and getattr(sub.tariff, 'is_daily', False):
            sub.is_daily_paused = True
            await db.commit()
        subscription_deactivated = True
    if subscription_deactivated:
        logger.info('Deactivated subscriptions for user', user_id=user_id)

    # Block user account
    user.status = UserStatus.BLOCKED.value
    user.updated_at = datetime.now(UTC)
    await revoke_all_cabinet_sessions(db, user, reason='admin_disable')
    await db.commit()

    reason_text = f' (reason: {request.reason})' if request.reason else ''
    logger.info('Admin disabled user', admin_id=admin.id, user_id=user_id, reason_text=reason_text)

    return DisableUserResponse(
        success=True,
        message='User disabled successfully',
        subscription_deactivated=subscription_deactivated,
        panel_deactivated=panel_deactivated,
        user_blocked=True,
        panel_error=panel_error,
    )


# === User Referrals ===


@router.get('/{user_id}/referrals', response_model=UsersListResponse)
async def get_user_referrals(
    user_id: int,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get list of users referred by this user."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    referrals = await get_referrals(db, user.id)

    # Apply pagination manually
    total = len(referrals)
    referrals = referrals[offset : offset + limit]

    # Get spending stats
    user_ids = [r.id for r in referrals]
    spending_stats = await get_users_spending_stats(db, user_ids) if user_ids else {}

    items = [_build_user_list_item(r, spending_stats) for r in referrals]

    return UsersListResponse(
        users=items,
        total=total,
        offset=offset,
        limit=limit,
    )


# === User Transactions ===


@router.get('/{user_id}/transactions')
async def get_user_transactions(
    user_id: int,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    transaction_type: str | None = Query(None),
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get user transactions."""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    query = select(Transaction).where(Transaction.user_id == user.id)

    if transaction_type:
        query = query.where(Transaction.type == transaction_type)

    # Get total count
    count_query = select(func.count(Transaction.id)).where(Transaction.user_id == user.id)
    if transaction_type:
        count_query = count_query.where(Transaction.type == transaction_type)
    total = (await db.execute(count_query)).scalar() or 0

    # Get transactions
    query = query.order_by(Transaction.created_at.desc()).offset(offset).limit(limit)
    result = await db.execute(query)
    transactions = result.scalars().all()

    _EXPENSE_TYPES = {
        TransactionType.WITHDRAWAL.value,
        TransactionType.SUBSCRIPTION_PAYMENT.value,
        TransactionType.GIFT_PAYMENT.value,
    }

    items = [
        UserTransactionItem(
            id=t.id,
            type=t.type,
            amount_kopeks=-abs(t.amount_kopeks) if t.type in _EXPENSE_TYPES else t.amount_kopeks,
            amount_rubles=-abs(t.amount_kopeks) / 100 if t.type in _EXPENSE_TYPES else t.amount_kopeks / 100,
            description=t.description,
            payment_method=t.payment_method,
            is_completed=t.is_completed,
            created_at=t.created_at,
            disputed_at=t.disputed_at,
            dispute_reason=t.dispute_reason,
        )
        for t in transactions
    ]

    return {
        'transactions': items,
        'total': total,
        'offset': offset,
        'limit': limit,
    }


@router.post('/{user_id}/transactions/{transaction_id}/dispute', response_model=DisputeDepositResponse)
async def dispute_user_deposit(
    user_id: int,
    transaction_id: int,
    request: DisputeDepositRequest | None = None,
    admin: User = Depends(require_permission('users:balance')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Mark the user's external payment as disputed and reverse referral commissions paid from it.

    Commissions are taken from the inviter's wallet up to its current balance (never below
    zero); reversed earnings stop counting toward the withdrawable amount. The payer's own
    balance is not changed here. The body is optional: without it the reason stays empty.
    Repeating the call keeps the first dispute (``already_disputed=true``) and reverses
    commissions credited from the payment after it, if any.
    """
    from app.services.referral_commission_ledger import (
        DepositNotFoundError,
        NotADepositError,
        mark_deposit_disputed,
    )

    try:
        outcome = await mark_deposit_disputed(
            db, transaction_id, user_id=user_id, reason=request.reason if request is not None else None
        )
    except DepositNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Transaction not found')
    except NotADepositError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'code': 'not_disputable',
                'message': 'Only an external payment (top-up or direct subscription payment) can be disputed',
            },
        )

    logger.info(
        'Admin disputed user deposit',
        admin_id=admin.id,
        user_id=user_id,
        transaction_id=transaction_id,
        already_disputed=outcome.already_disputed,
        earnings_reversed=outcome.reversal.earnings_reversed,
        debited_kopeks=outcome.reversal.debited_kopeks,
        shortfall_kopeks=outcome.reversal.shortfall_kopeks,
    )

    return DisputeDepositResponse(
        transaction_id=outcome.transaction.id,
        disputed_at=outcome.transaction.disputed_at,
        already_disputed=outcome.already_disputed,
        earnings_reversed=outcome.reversal.earnings_reversed,
        reversed_kopeks=outcome.reversal.reversed_kopeks,
        debited_kopeks=outcome.reversal.debited_kopeks,
        shortfall_kopeks=outcome.reversal.shortfall_kopeks,
    )


@router.get('/{user_id}/activity', response_model=UserActivityResponse)
async def get_user_activity(
    user_id: int,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    types: str | None = Query(None, description='CSV фильтр по типам записей (см. UserActivityItem.type)'),
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Таймлайн активности пользователя в боте и кабинете.

    Fan-in по существующим таблицам: из каждого источника берутся первые
    offset+limit записей по времени, сливаются и сортируются — глубокая
    пагинация дороже, но limit ограничен и таймлайн листают сверху.
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    try:
        return await collect_user_activity(db, user.id, offset=offset, limit=limit, types=types)
    except UnknownActivityTypes as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        ) from error


# === Panel Sync ===


@router.get('/{user_id}/sync/status', response_model=PanelSyncStatusResponse)
async def get_user_sync_status(
    user_id: int,
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff sync'),
    admin: User = Depends(require_permission('users:sync')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get sync status between bot and panel for a user.

    Shows differences between bot data and panel data.
    When subscription_id is provided, checks that specific subscription instead of first-active.
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    # Bot data
    bot_sub_status = None
    bot_sub_end_date = None
    bot_traffic_limit = 0
    bot_traffic_used = 0.0
    bot_device_limit = 0
    bot_squads: list[str] = []

    subs = getattr(user, 'subscriptions', None) or []
    if subscription_id:
        active_sub = next((s for s in subs if s.id == subscription_id), None)
        if not active_sub:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Subscription not found',
            )
    else:
        active_sub = next((s for s in subs if s.is_active), subs[0] if subs else None)
    if active_sub:
        bot_sub_status = active_sub.status
        bot_sub_end_date = active_sub.end_date
        bot_traffic_limit = active_sub.traffic_limit_gb
        bot_traffic_used = active_sub.traffic_used_gb or 0.0
        bot_device_limit = active_sub.device_limit or 0
        bot_squads = active_sub.connected_squads or []

    # Пока открыт временный доступ, в панели стоит его оверлей: дата, статус, лимит
    # и сквад — грейса, а не подписки. Бот их намеренно не перенимает
    # (app/services/panel_sync/projection.py), поэтому и расхождением они не являются:
    # иначе карточка сверки кричала бы «Есть отличия» на каждом человеке в грейсе.
    grace_open = bool(active_sub and active_sub.grace_session_open)
    grace_until = active_sub.grace_overlay_expire_at if grace_open and active_sub else None

    # In multi-tariff mode, the panel identity lives on subscription, not user
    effective_panel_user_id = (
        active_sub.remnawave_id
        if settings.is_multi_tariff_enabled() and active_sub and active_sub.remnawave_id
        else user.remnawave_id
    )

    # Panel data
    panel_found = False
    panel_status = None
    panel_expire_at = None
    panel_traffic_limit = 0.0
    panel_traffic_used = 0.0
    panel_device_limit = 0
    panel_squads: list[str] = []
    differences = []
    # Панель прочитана без ошибок. Отличать «прочитали и аккаунта нет» от «не
    # смогли прочитать» обязательно: первое зовёт оператора заводить учётку,
    # второе значит лишь обрыв связи, и заводить нечего.
    panel_read_ok = False
    matched_by_unconfirmed_email = False

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        if service.is_configured:
            async with service.get_api_client() as api:
                panel_user = None

                # Try by panel id first (works for all users including OAuth)
                if effective_panel_user_id:
                    panel_user = await api.get_user_by_id(effective_panel_user_id)

                # Fallback: search by telegram_id
                if not panel_user and user.telegram_id:
                    panel_users = await api.find_users_by_telegram_id(user.telegram_id)
                    if panel_users:
                        panel_user = panel_users[0]

                # Fallback: search by email (OAuth users)
                if not panel_user and user.email:
                    panel_users_by_email = await api.find_users_by_email(user.email)
                    if panel_users_by_email:
                        panel_user = panel_users_by_email[0]
                        matched_by_unconfirmed_email = not has_proven_email(user)

                if panel_user:
                    panel_found = True
                    panel_status = panel_user.status.value if panel_user.status else None
                    panel_expire_at = panel_user.expire_at
                    panel_traffic_limit = (
                        panel_user.traffic_limit_bytes / (1024**3) if panel_user.traffic_limit_bytes else 0
                    )
                    panel_traffic_used = (
                        panel_user.used_traffic_bytes / (1024**3) if panel_user.used_traffic_bytes else 0
                    )
                    panel_device_limit = panel_user.hwid_device_limit or 0
                    # Extract squad UUIDs from active_internal_squads
                    panel_squads = [
                        s.get('uuid', '') for s in (panel_user.active_internal_squads or []) if s.get('uuid')
                    ]

                    # Check differences
                    if bot_sub_status and panel_status and not grace_open:
                        bot_active = bot_sub_status in ('active', 'trial')
                        panel_active = panel_status.upper() == 'ACTIVE'
                        if bot_active != panel_active:
                            differences.append(f'Status: bot={bot_sub_status}, panel={panel_status}')

                    if bot_sub_end_date and panel_expire_at and not grace_open:
                        bot_end_utc = bot_sub_end_date if bot_sub_end_date.tzinfo else bot_sub_end_date
                        panel_end_utc = panel_datetime_to_utc(panel_expire_at)

                        diff_seconds = abs((bot_end_utc - panel_end_utc).total_seconds())
                        # Allow for timezone offset (3 hours = MSK) and small sync delays
                        # If diff is ~3 hours (10800 sec) +/- 5 min, assume it's timezone issue
                        is_timezone_diff = abs(diff_seconds - 10800) < 300  # 3 hours +/- 5 min
                        if diff_seconds > 3600 and not is_timezone_diff:  # More than 1 hour and not timezone
                            differences.append(f'End date differs by {diff_seconds / 3600:.1f} hours')

                    if not grace_open and abs(bot_traffic_limit - panel_traffic_limit) > 1:
                        differences.append(
                            f'Traffic limit: bot={bot_traffic_limit}GB, panel={panel_traffic_limit:.1f}GB'
                        )

                    if abs(bot_traffic_used - panel_traffic_used) > 0.5:
                        differences.append(
                            f'Traffic used: bot={bot_traffic_used:.2f}GB, panel={panel_traffic_used:.2f}GB'
                        )

                    # Compare device limits
                    if bot_device_limit != panel_device_limit:
                        differences.append(f'Device limit: bot={bot_device_limit}, panel={panel_device_limit}')

                    # Compare squads
                    bot_squads_set = set(bot_squads) if bot_squads else set()
                    panel_squads_set = set(panel_squads) if panel_squads else set()
                    if not grace_open and bot_squads_set != panel_squads_set:
                        only_in_bot = bot_squads_set - panel_squads_set
                        only_in_panel = panel_squads_set - bot_squads_set
                        squad_diff_parts = []
                        if only_in_bot:
                            squad_diff_parts.append(f'only in bot: {len(only_in_bot)}')
                        if only_in_panel:
                            squad_diff_parts.append(f'only in panel: {len(only_in_panel)}')
                        differences.append(f'Squads mismatch ({", ".join(squad_diff_parts)})')

            panel_read_ok = True

    except Exception as e:
        logger.warning('Failed to get panel data for user', user_id=user_id, error=e)
        differences.append(f'Error fetching panel data: {e!s}')

    # Подписка есть, а аккаунта в панели нет — это расхождение, и самое
    # серьёзное: у человека нет доступа. Без этой строки карточка с пустой
    # панельной стороной показывалась «синхронизированной» (issue #3277).
    if active_sub is not None and panel_read_ok and not panel_found:
        differences.append('В панели аккаунт не найден')

    # Resolve tariff name for context
    sub_tariff_name: str | None = None
    if active_sub:
        try:
            await db.refresh(active_sub, ['tariff'])
            if active_sub.tariff:
                sub_tariff_name = active_sub.tariff.name
        except Exception:
            pass

    return PanelSyncStatusResponse(
        user_id=user.id,
        telegram_id=user.telegram_id,
        remnawave_id=effective_panel_user_id,
        last_sync=user.last_remnawave_sync,
        subscription_id=active_sub.id if active_sub else None,
        subscription_tariff_name=sub_tariff_name,
        bot_subscription_status=bot_sub_status,
        bot_subscription_end_date=bot_sub_end_date,
        bot_traffic_limit_gb=bot_traffic_limit,
        bot_traffic_used_gb=bot_traffic_used,
        bot_device_limit=bot_device_limit,
        bot_squads=bot_squads,
        panel_found=panel_found,
        panel_status=panel_status,
        panel_expire_at=panel_expire_at,
        panel_traffic_limit_gb=panel_traffic_limit,
        panel_traffic_used_gb=panel_traffic_used,
        panel_device_limit=panel_device_limit,
        panel_squads=panel_squads,
        grace_open=grace_open,
        grace_until=grace_until,
        matched_by_unconfirmed_email=matched_by_unconfirmed_email,
        has_differences=len(differences) > 0,
        differences=differences,
    )


def _unconfirmed_email_match_response() -> SyncFromPanelResponse:
    return SyncFromPanelResponse(
        success=False,
        message=(
            'Аккаунт в панели найден только по почте, которую пользователь не подтвердил: он может '
            'принадлежать другому человеку. Привяжите его, только если уверены, что он этого пользователя.'
        ),
        errors=['Panel account matched only by an unconfirmed email'],
        matched_by_unconfirmed_email=True,
    )


@router.post('/{user_id}/sync/from-panel', response_model=SyncFromPanelResponse)
async def sync_user_from_panel(
    user_id: int,
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff sync'),
    request: SyncFromPanelRequest = SyncFromPanelRequest(),
    admin: User = Depends(require_permission('users:sync')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Sync user data FROM panel TO bot.

    Fetches user data from Remnawave panel and updates local database.
    When subscription_id is provided, syncs that specific subscription instead of first-active.
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        if not service.is_configured:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=service.configuration_error or 'Remnawave API not configured',
            )

        changes = {}
        errors = []
        panel_info = None

        # Select the target subscription for sync
        from_subs = getattr(user, 'subscriptions', None) or []
        if subscription_id:
            selected_sub = next((s for s in from_subs if s.id == subscription_id), None)
            if not selected_sub:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail='Subscription not found',
                )
        else:
            selected_sub = None

        async with service.get_api_client() as api:
            # Find user in panel: panel id → telegram_id → email
            panel_user = None

            if settings.is_multi_tariff_enabled():
                if selected_sub and selected_sub.remnawave_id:
                    # Specific subscription requested — use its panel id directly
                    panel_user = await api.get_user_by_id(selected_sub.remnawave_id)
                elif selected_sub and not selected_sub.remnawave_id:
                    # The subscription lost its panel id (e.g. a spurious user.deleted
                    # webhook wiped it). Re-link it to its live panel user by
                    # telegram_id/email — but only UNAMBIGUOUSLY: choose a panel user that
                    # is NOT already linked to another of this user's subscriptions, so we
                    # never bind two subs to the same panel user (telegram_id is one-to-many
                    # in multi-tariff). This is what makes the panel->bot repair work after
                    # the sibling-expiry corruption.
                    linked_ids = {s.remnawave_id for s in from_subs if s.id != selected_sub.id and s.remnawave_id}
                    candidates = []
                    if user.telegram_id:
                        candidates = list(await api.find_users_by_telegram_id(user.telegram_id) or [])
                    if not candidates and user.email:
                        candidates = list(await api.find_users_by_email(user.email) or [])
                        if candidates and not has_proven_email(user):
                            if not request.allow_unconfirmed_email:
                                return _unconfirmed_email_match_response()
                            logger.warning(
                                'Admin binds a panel account found by an unconfirmed email',
                                admin_id=admin.id,
                                user_id=user.id,
                            )
                    orphans = [pu for pu in candidates if pu.id not in linked_ids]
                    if len(orphans) == 1:
                        panel_user = orphans[0]
                        changes['remnawave_id'] = {'old': None, 'new': panel_user.id}
                        selected_sub.remnawave_id = panel_user.id
                    elif len(orphans) > 1:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                'Multiple panel users match this account; cannot safely re-link '
                                'this subscription. Resolve manually.'
                            ),
                        )
                    else:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail='This subscription is not linked to the panel and no matching panel user was found.',
                        )
                else:
                    # No specific subscription — iterate all subscription panel ids
                    sub_panel_user_ids = [s.remnawave_id for s in from_subs if s.remnawave_id]
                    for _panel_user_id in sub_panel_user_ids:
                        panel_user = await api.get_user_by_id(_panel_user_id)
                        if panel_user:
                            break
            elif user.remnawave_id:
                panel_user = await api.get_user_by_id(user.remnawave_id)

            if not panel_user and user.telegram_id:
                panel_users = await api.find_users_by_telegram_id(user.telegram_id)
                if panel_users:
                    panel_user = panel_users[0]

            if not panel_user and user.email:
                panel_users_by_email = await api.find_users_by_email(user.email)
                if panel_users_by_email:
                    if not has_proven_email(user):
                        # Адрес не подтверждён: аккаунт панели с ним может быть чужим.
                        # Привязать его можно только явным решением администратора.
                        if not request.allow_unconfirmed_email:
                            return _unconfirmed_email_match_response()
                        logger.warning(
                            'Admin binds a panel account found by an unconfirmed email',
                            admin_id=admin.id,
                            user_id=user.id,
                            panel_user_id=panel_users_by_email[0].id,
                        )
                    panel_user = panel_users_by_email[0]

            if not panel_user:
                return SyncFromPanelResponse(
                    success=False,
                    message='User not found in panel',
                    errors=['No user found in Remnawave panel by panel id, telegram_id, or email'],
                )

            # По почте/Telegram находится и аккаунт второй записи того же человека
            # (#3245): перенос сюда подарил бы этой записи чужую оплату, а запись
            # users.remnawave_id упала бы на уникальности.
            owner = await find_foreign_panel_owner(
                db, user, selected_sub, panel_user.id, multi_tariff=settings.is_multi_tariff_enabled()
            )
            if owner is not None and owner.user_id != user.id:
                logger.warning(
                    'Sync from panel refused: panel account belongs to another bot user',
                    user_id=user.id,
                    panel_user_id=panel_user.id,
                    owner_user_id=owner.user_id,
                )
                message = (
                    f'Аккаунт в панели принадлежит другому пользователю бота (ID {owner.user_id}). '
                    'Похоже, у человека две записи в боте — объедините их или удалите лишнюю.'
                )
                return SyncFromPanelResponse(success=False, message=message, errors=[message])

            # Build panel info. active_internal_squads is a list[dict] (see the
            # diagnostic in get_user_sync_status / auth.py); the previous .uuid/str
            # checks matched nothing, so panel squads were never extracted and the
            # repair could not restore connected_squads. Handle dict (real), str and
            # object forms defensively.
            active_squads = []
            for squad in getattr(panel_user, 'active_internal_squads', None) or []:
                if isinstance(squad, dict):
                    squad_uuid = squad.get('uuid')
                elif isinstance(squad, str):
                    squad_uuid = squad
                else:
                    squad_uuid = getattr(squad, 'uuid', None)
                if squad_uuid:
                    active_squads.append(squad_uuid)

            panel_info = PanelUserInfo(
                id=panel_user.id,
                short_uuid=panel_user.short_uuid,
                username=panel_user.username,
                status=panel_user.status.value if panel_user.status else None,
                expire_at=panel_datetime_to_utc(panel_user.expire_at) if panel_user.expire_at else None,
                traffic_limit_gb=panel_user.traffic_limit_bytes / (1024**3) if panel_user.traffic_limit_bytes else 0,
                traffic_used_gb=panel_user.used_traffic_bytes / (1024**3) if panel_user.used_traffic_bytes else 0,
                device_limit=coerce_panel_device_limit(panel_user.hwid_device_limit),
                subscription_url=panel_user.subscription_url,
                active_squads=active_squads,
            )

            # Update remnawave_id if different
            # In multi-tariff mode the panel identity belongs to the subscription, not the user
            if not settings.is_multi_tariff_enabled() and user.remnawave_id != panel_user.id:
                changes['remnawave_id'] = {'old': user.remnawave_id, 'new': panel_user.id}
                user.remnawave_id = panel_user.id

            # Update subscription if requested
            # Use explicitly selected subscription or fall back to first-active
            sync_sub = selected_sub or next((s for s in from_subs if s.is_active), from_subs[0] if from_subs else None)
            if (request.update_subscription or request.update_traffic) and sync_sub:
                # Кнопка «из панели в бота» — единственный случай, когда панель
                # побеждает: админ осознанно приводит бота к её состоянию, включая
                # лимиты. Фоновая синхронизация так не делает.
                snapshot = read_panel_user(panel_user)
                if not request.update_subscription:
                    # Просили только трафик — остальное состояние не трогаем.
                    snapshot = replace(
                        snapshot,
                        expire_at=None,
                        traffic_limit_gb=None,
                        device_limit=None,
                        squads=(),
                    )
                before = {
                    'end_date': sync_sub.end_date,
                    'status': sync_sub.status,
                    'traffic_limit_gb': sync_sub.traffic_limit_gb,
                    'device_limit': sync_sub.device_limit,
                    'connected_squads': sync_sub.connected_squads,
                    'traffic_used_gb': sync_sub.traffic_used_gb,
                    'subscription_url': sync_sub.subscription_url,
                    'remnawave_short_uuid': sync_sub.remnawave_short_uuid,
                    'subscription_crypto_link': sync_sub.subscription_crypto_link,
                }
                if before['end_date'] and snapshot.expire_at and before['end_date'] > snapshot.expire_at:
                    # Локальная дата новее панельной: возможно, автопокупка уже
                    # продлила подписку, а админ откатывает её к панели.
                    errors.append(
                        f'Warning: local end_date ({before["end_date"].isoformat()}) is newer than '
                        f'panel expire_at ({snapshot.expire_at.isoformat()}). '
                        f'Panel value applied — check if auto-purchase extended subscription.'
                    )

                # Подписка загружена до запроса в панель: грейс мог открыться между
                # ними, а снимок — уже показывать его оверлей. Признак, прочитанный
                # после снимка, это видит (хранилище пишет его до оверлея в панели).
                await db.refresh(sync_sub, list(GRACE_MARKER_FIELDS))
                changed_fields = project_onto_subscription(
                    sync_sub,
                    snapshot,
                    policy=ADMIN_PULL if request.update_subscription else ROUTINE,
                    trust_status=request.update_subscription,
                )
                # Одиночный режим: аккаунт найден по пользователю, строка подписки могла
                # остаться без id после старого импорта. В мультитарифе привязка выше.
                if not settings.is_multi_tariff_enabled() and await link_subscription_panel_identity(
                    db, sync_sub, panel_user.id
                ):
                    changes['subscription_remnawave_id'] = {'old': None, 'new': panel_user.id}
                for field in sorted(changed_fields):
                    old_value = before[field]
                    new_value = getattr(sync_sub, field)
                    if field == 'subscription_crypto_link':
                        new_value = '***'
                    changes[field] = {
                        'old': old_value.isoformat() if hasattr(old_value, 'isoformat') else old_value,
                        'new': new_value.isoformat() if hasattr(new_value, 'isoformat') else new_value,
                    }

            # Create subscription if missing but user exists in panel
            if request.create_if_missing and not sync_sub and panel_user.expire_at:
                from app.database.crud.subscription import create_paid_subscription

                panel_traffic_limit = (
                    int(panel_user.traffic_limit_bytes / (1024**3)) if panel_user.traffic_limit_bytes else 100
                )
                panel_expire_utc = panel_datetime_to_utc(panel_user.expire_at)
                days_remaining = max(1, math.ceil((panel_expire_utc - datetime.now(UTC)).total_seconds() / 86400))

                new_sub = await create_paid_subscription(
                    db=db,
                    user_id=user.id,
                    duration_days=days_remaining,
                    traffic_limit_gb=panel_traffic_limit,
                    device_limit=coerce_panel_device_limit(panel_user.hwid_device_limit),
                    connected_squads=active_squads,
                )
                new_sub.remnawave_short_uuid = panel_user.short_uuid
                # Панельная идентичность обязана уехать в новую строку вместе с
                # short_uuid: без неё гейт «создавать или обновлять» на следующем
                # синке решит, что панельного юзера нет, и заведёт дубль.
                new_sub.remnawave_id = panel_user.id
                new_sub.subscription_url = panel_user.subscription_url
                changes['subscription_created'] = True

            # Update last sync time
            user.last_remnawave_sync = datetime.now(UTC)
            user.updated_at = datetime.now(UTC)

            await db.commit()

        logger.info(
            'Admin synced user from panel. Changes', admin_id=admin.id, user_id=user_id, value=list(changes.keys())
        )

        return SyncFromPanelResponse(
            success=True,
            message=f'Synced {len(changes)} changes from panel' if changes else 'No changes needed',
            panel_user=panel_info,
            changes=changes,
            errors=errors,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error('Error syncing user from panel', user_id=user_id, error=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'Sync error: {e!s}',
        )


@router.post('/{user_id}/sync/to-panel', response_model=SyncToPanelResponse)
async def sync_user_to_panel(
    user_id: int,
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff sync'),
    request: SyncToPanelRequest = SyncToPanelRequest(),
    admin: User = Depends(require_permission('users:sync')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Отправить данные пользователя из бота в панель.

    Флажки запроса выбирают, какие поля уедут: остальное сервис синхронизации
    в панель не отправляет. Сборка запроса, поиск аккаунта и запись связи —
    в ``app/services/panel_sync``.
    """
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    push_subs = getattr(user, 'subscriptions', None) or []
    if subscription_id:
        push_sub = next((s for s in push_subs if s.id == subscription_id), None)
        if not push_sub:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Subscription not found',
            )
    else:
        push_sub = next((s for s in push_subs if s.is_active), push_subs[0] if push_subs else None)
    if not push_sub:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='User has no subscription to sync',
        )

    try:
        from app.services.grace_access_runtime import (
            create_panel_user_grace_safe,
            update_panel_user_grace_safe,
        )
        from app.services.panel_sync import push_subscription
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        if not service.is_configured:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=service.configuration_error or 'Remnawave API not configured',
            )

        # Что именно админ разрешил отправить; поля аккаунта (описание, лимит
        # устройств, внешний сквад, тег панели) уезжают всегда — набор общий с ботом.
        only_fields = narrow_push_fields(
            status=request.update_status,
            expire_date=request.update_expire_date,
            traffic_limit=request.update_traffic_limit,
            squads=request.update_squads,
        )

        try:
            await db.refresh(push_sub, ['tariff'])
        except Exception:
            pass

        changes: dict = {}
        errors: list[str] = []
        async with service.get_api_client() as api:
            result = await push_subscription(
                api,
                user,
                push_sub,
                db=db,
                only_fields=only_fields,
                reset_devices=False,
                create_if_missing=request.create_if_missing,
                update_call=lambda **kwargs: update_panel_user_grace_safe(api, push_sub.id, **kwargs),
                create_call=lambda **kwargs: create_panel_user_grace_safe(
                    api,
                    push_sub.id,
                    adopt_short_uuid=push_sub.remnawave_short_uuid,
                    **kwargs,
                ),
            )

            action = result.action
            panel_user_id = result.panel_user_id
            changes['panel_user_id'] = panel_user_id
            if request.update_status:
                changes['status'] = 'ACTIVE' if is_subscription_live(user, push_sub) else 'DISABLED'
            if request.update_traffic_limit:
                changes['traffic_limit_gb'] = push_sub.traffic_limit_gb
            if request.update_squads and push_sub.connected_squads:
                changes['connected_squads'] = push_sub.connected_squads
            if action == 'created':
                changes['created_in_panel'] = True
                changes['short_uuid'] = getattr(result.panel_user, 'short_uuid', None)

            # Отметку времени ставим, только если связь действительно указывает
            # на тот аккаунт, в который мы писали. Иначе карточка выглядела бы
            # свежесинхронизированной поверх старой привязки (issue #3277).
            linked = panel_user_id is None or getattr(push_sub, 'remnawave_id', None) == panel_user_id
            if linked:
                user.last_remnawave_sync = datetime.now(UTC)
                user.updated_at = datetime.now(UTC)
            else:
                errors.append(
                    f'Панельный аккаунт {panel_user_id} не записан подписке {push_sub.id}: адрес занят другой подпиской'
                )
                logger.warning(
                    'Синхронизация в панель прошла, но связь не обновилась',
                    user_id=user_id,
                    subscription_id=push_sub.id,
                    panel_user_id=panel_user_id,
                    recorded_panel_user_id=getattr(push_sub, 'remnawave_id', None),
                )
            await db.commit()

        logger.info('Admin synced user to panel. Action', admin_id=admin.id, user_id=user_id, action=action)

        return SyncToPanelResponse(
            success=True,
            message=f'User {action} in panel' if action != 'no_changes' else 'No changes needed',
            action=action,
            panel_user_id=panel_user_id,
            changes=changes,
            errors=errors,
        )

    except HTTPException:
        raise
    except PanelAccountOwnedByAnotherUser as e:
        # Две записи одного человека (#3245): не сбой панели, а вопрос к админу.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f'Аккаунт в панели принадлежит другому пользователю бота (ID {e.owner_user_id}). '
                'Похоже, у человека две записи в боте — объедините их или удалите лишнюю.'
            ),
        )
    except Exception as e:
        logger.error('Error syncing user to panel', user_id=user_id, error=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'Sync error: {e!s}',
        )


# === User Gifts ===


@router.get('/{user_id}/gifts', response_model=AdminUserGiftsResponse)
async def get_user_gifts(
    user_id: int,
    admin: User = Depends(require_permission('users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> AdminUserGiftsResponse:
    """Get all gift subscriptions sent and received by user."""
    from sqlalchemy.orm import noload

    # Lightweight existence check (avoids eager-loading all User relationships)
    user_exists = await db.execute(select(User.id).where(User.id == user_id))
    if not user_exists.scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')

    # True totals via COUNT queries
    sent_total = (
        await db.execute(
            select(func.count(GuestPurchase.id)).where(
                GuestPurchase.buyer_user_id == user_id,
                GuestPurchase.is_gift.is_(True),
            )
        )
    ).scalar() or 0

    received_total = (
        await db.execute(
            select(func.count(GuestPurchase.id)).where(
                GuestPurchase.user_id == user_id,
                GuestPurchase.is_gift.is_(True),
            )
        )
    ).scalar() or 0

    # Sent gifts (user is buyer) — suppress unneeded relationships
    sent_result = await db.execute(
        select(GuestPurchase)
        .options(
            selectinload(GuestPurchase.tariff),
            selectinload(GuestPurchase.user),
            noload(GuestPurchase.buyer),
            noload(GuestPurchase.landing),
        )
        .where(
            GuestPurchase.buyer_user_id == user_id,
            GuestPurchase.is_gift.is_(True),
        )
        .order_by(GuestPurchase.created_at.desc())
        .limit(200)
    )
    sent_purchases = sent_result.scalars().all()

    # Received gifts (user is recipient) — suppress unneeded relationships
    received_result = await db.execute(
        select(GuestPurchase)
        .options(
            selectinload(GuestPurchase.tariff),
            selectinload(GuestPurchase.buyer),
            noload(GuestPurchase.user),
            noload(GuestPurchase.landing),
        )
        .where(
            GuestPurchase.user_id == user_id,
            GuestPurchase.is_gift.is_(True),
        )
        .order_by(GuestPurchase.created_at.desc())
        .limit(200)
    )
    received_purchases = received_result.scalars().all()

    sent_items = [_build_gift_item(p, receiver=p.user) for p in sent_purchases]
    received_items = [_build_gift_item(p, buyer=p.buyer) for p in received_purchases]

    return AdminUserGiftsResponse(
        sent=sent_items,
        received=received_items,
        sent_total=sent_total,
        received_total=received_total,
    )


def _build_gift_item(
    p: GuestPurchase,
    receiver: User | None = None,
    buyer: User | None = None,
) -> AdminUserGiftItem:
    """Build an admin gift item from a GuestPurchase."""
    tariff_name = p.tariff.name if p.tariff else None
    device_limit = p.tariff.device_limit if p.tariff else 1
    return AdminUserGiftItem(
        id=p.id,
        token=p.token[:12],
        status=p.status,
        tariff_name=tariff_name,
        period_days=p.period_days,
        device_limit=device_limit,
        amount_kopeks=p.amount_kopeks,
        payment_method=p.payment_method,
        gift_recipient_type=p.gift_recipient_type,
        gift_recipient_value=p.gift_recipient_value,
        gift_message=p.gift_message,
        buyer_user_id=p.buyer_user_id,
        buyer_username=buyer.username if buyer else None,
        buyer_full_name=buyer.full_name if buyer else None,
        receiver_user_id=p.user_id,
        receiver_username=receiver.username if receiver else None,
        receiver_full_name=receiver.full_name if receiver else None,
        created_at=p.created_at,
        paid_at=p.paid_at,
        delivered_at=p.delivered_at,
    )
