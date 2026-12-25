"""FastAPI dependencies for cabinet module."""

from datetime import UTC, datetime

import structlog
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.auth.registration_access import evaluate_public_registration
from app.config import settings
from app.database.crud.user import get_user_by_id
from app.database.database import AsyncSessionLocal
from app.database.models import User, UserStatus
from app.services.blacklist_service import blacklist_service
from app.services.maintenance_service import maintenance_service
from app.services.rbac_bootstrap_service import is_user_admin_by_env
from app.services.registration_access_service import (
    RegistrationAccessDecision,
    RegistrationAccessReason,
    RegistrationChannel,
)
from app.services.user_action_log_service import mark_user_seen, schedule_cabinet_action_log
from app.services.user_revival_service import NotDeletedError, revive_deleted_user

from .auth.jwt_handler import get_token_payload, token_auth_method, token_matches_auth_version
from .auth.telegram_auth import (
    IDENTITY_CHECK_INIT_DATA_MAX_AGE_SECONDS,
    init_data_is_fresh,
    validate_telegram_init_data,
)
from .ip_utils import get_client_ip


logger = structlog.get_logger(__name__)

security = HTTPBearer(auto_error=False)


async def get_cabinet_db() -> AsyncSession:
    """Get database session for cabinet operations."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


async def get_current_cabinet_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: AsyncSession = Depends(get_cabinet_db),
) -> User:
    """
    Get current authenticated cabinet user from JWT token.

    Args:
        request: FastAPI request object (for reading X-Telegram-Init-Data header)
        credentials: HTTP Bearer credentials
        db: Database session

    Returns:
        Authenticated User object

    Raises:
        HTTPException: If token is invalid, expired, or user not found
    """
    # Check maintenance mode first (except for admins - checked later)
    if maintenance_service.is_maintenance_active():
        # We need to check token first to see if user is admin
        pass  # Will check after getting user

    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Authentication required',
            headers={'WWW-Authenticate': 'Bearer'},
        )

    token = credentials.credentials
    payload = get_token_payload(token, expected_type='access')

    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired token',
            headers={'WWW-Authenticate': 'Bearer'},
        )

    try:
        user_id = int(payload.get('sub'))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid token payload',
            headers={'WWW-Authenticate': 'Bearer'},
        )

    user = await get_user_by_id(db, user_id)

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User not found',
        )

    # Входы, открытые до сброса пароля или перехода аккаунта к владельцу ящика,
    # больше не действуют.
    if not token_matches_auth_version(payload, user):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired token',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    request.state.cabinet_auth_method = token_auth_method(payload)

    # Validate Telegram initData first — we need its outcome both for the
    # cross-account guard (existing) and for the DELETED auto-revival
    # (new). Reading the header always; verification only when it's
    # present.
    init_data_raw = request.headers.get('X-Telegram-Init-Data')
    init_data_telegram_id: int | None = None
    init_data_matches_user = False
    if init_data_raw and user.telegram_id is not None:
        # Long window: Telegram Desktop caches initData
        # (https://github.com/telegramdesktop/tdesktop/issues/28303). Stale data
        # still exposes a different account; it only vouches for this one when fresh.
        tg_user = validate_telegram_init_data(init_data_raw, max_age_seconds=IDENTITY_CHECK_INIT_DATA_MAX_AGE_SECONDS)
        if tg_user is None:
            logger.warning(
                'Telegram initData validation failed but header was present',
                jwt_user_id=user.id,
            )
        else:
            init_data_telegram_id = tg_user.get('id')
            if init_data_telegram_id != user.telegram_id:
                # Defense in depth: cross-validate Telegram identity.
                # The frontend sends X-Telegram-Init-Data on every request.
                # This prevents cross-account token reuse when Telegram
                # WebView shares localStorage across accounts on the
                # same device.
                logger.warning(
                    'Telegram identity mismatch: JWT belongs to different user than current Telegram account',
                    jwt_user_id=user.id,
                    jwt_telegram_id=user.telegram_id,
                    init_data_telegram_id=init_data_telegram_id,
                )
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail='Session belongs to a different Telegram account. Please restart the app.',
                    headers={'WWW-Authenticate': 'Bearer'},
                )
            init_data_matches_user = init_data_is_fresh(init_data_raw)

    # Blacklist check happens BEFORE the status branching: a blacklisted
    # account must show as blacklisted regardless of whether it's also
    # DELETED. This prevents (1) auto-revival of banned users and (2)
    # leaking the existence of a DELETED-but-banned row via the friendly
    # `account_deleted` error code (security audit recommendation).
    if user.telegram_id is not None:
        is_blacklisted, blacklist_reason = await blacklist_service.is_user_blacklisted(user.telegram_id, user.username)
        if is_blacklisted:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    'code': 'blacklisted',
                    'message': blacklist_reason or 'Доступ запрещен',
                },
            )

    access_decision = None
    if user.status != UserStatus.ACTIVE.value:
        if is_user_admin_by_env(user).is_admin:
            # Same precedence as RegistrationAccessService: the env config is the root
            # of trust and outranks any status flag, whether or not invite-only is on.
            # Blocking such an account is refused at every write site, so a non-ACTIVE
            # admin here is a stale row — usually the broadcast auto-block after the
            # owner muted the bot — and must not cost them the cabinet.
            access_decision = RegistrationAccessDecision(True, RegistrationAccessReason.VERIFIED_ADMIN)
        elif not settings.INVITE_ONLY_ENABLED:
            access_decision = RegistrationAccessDecision(True, RegistrationAccessReason.INVITE_ONLY_DISABLED)
        else:
            access_decision = await evaluate_public_registration(
                db,
                channel=RegistrationChannel.CABINET_SESSION,
                existing_user=user,
                telegram_id=user.telegram_id,
                email=user.email,
                email_verified=bool(user.email_verified),
                verified_admin=False,
            )

    if user.status != UserStatus.ACTIVE.value:
        # DELETED users with a cryptographically-valid Telegram initData
        # proving the same Telegram identity may be auto-revived: the
        # signature on initData is the moral equivalent of a fresh login.
        can_auto_revive = (
            user.status == UserStatus.DELETED.value
            and user.telegram_id is not None
            and (
                init_data_matches_user
                or bool(access_decision and access_decision.reason is RegistrationAccessReason.VERIFIED_ADMIN)
            )
            and bool(access_decision and access_decision.allowed)
        )
        if can_auto_revive:
            try:
                await revive_deleted_user(db, user, source='cabinet_dependencies')
                # revive_deleted_user no longer commits — caller owns
                # the transaction. Persist before further checks (the
                # downstream `cabinet_last_login` throttle will commit
                # again on its own which is fine).
                await db.commit()
                await db.refresh(user)
            except NotDeletedError:
                # Raced — another request already revived. Treat as success.
                logger.info('Auto-revival race: user already revived by concurrent request', user_id=user.id)
        elif access_decision and access_decision.reason is RegistrationAccessReason.VERIFIED_ADMIN:
            user.status = UserStatus.ACTIVE.value
            user.updated_at = datetime.now(UTC)
            await db.commit()
            await db.refresh(user)
        elif user.status == UserStatus.DELETED.value:
            # DELETED but no proof of identity (no initData or token-only
            # request) → structured friendly error so the frontend can
            # show the "open bot" screen.
            bot_username = settings.get_bot_username()
            detail: dict[str, str | None] = {
                'code': 'account_deleted',
                'message': 'Account was deactivated for inactivity. Open the bot and press /start to restore access.',
            }
            if bot_username:
                detail['bot_username'] = bot_username
                detail['telegram_deep_link'] = f'https://t.me/{bot_username}?start=revive'
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=detail,
            )
        else:
            # BLOCKED or any other non-ACTIVE status: keep the generic
            # message — these are admin actions, not user-recoverable.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='User account is not active',
            )

    # Blacklist check was hoisted ABOVE the status-branching block (see
    # comment at the top of that section) so that DELETED-but-banned
    # users see the blacklist message instead of the friendly revival
    # screen. No duplicate check needed here.

    # Check maintenance mode (allow admins to pass)
    if maintenance_service.is_maintenance_active():
        if not is_user_admin_by_env(user).is_admin:
            status_info = maintenance_service.get_status_info()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    'code': 'maintenance',
                    'message': maintenance_service.get_maintenance_message(user.language)
                    or 'Service is under maintenance',
                    'reason': status_info.get('reason'),
                },
            )

    # Check required channel subscription - Telegram users only
    if settings.CHANNEL_IS_REQUIRED_SUB:
        # Skip for email-only users (no telegram_id)
        if user.telegram_id is not None:
            # Skip admin check
            if not is_user_admin_by_env(user).is_admin:
                from app.services.channel_subscription_service import channel_subscription_service

                channels_with_status = await channel_subscription_service.get_channels_with_status(
                    user.telegram_id, recheck_missing=True
                )
                is_subscribed = (
                    all(ch['is_subscribed'] for ch in channels_with_status) if channels_with_status else True
                )

                if not is_subscribed:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            'code': 'channel_subscription_required',
                            'message': 'Please subscribe to the required channels to continue',
                            'channels': channels_with_status,
                        },
                    )

    # Троттлинг меток (не чаще раза в пять минут): last_activity двигают все
    # поверхности — по ней карточка показывает «последнюю активность», а сторож
    # неактивных решает, кого удалять; cabinet_last_login — только кабинет.
    now = datetime.now(UTC)
    touched = mark_user_seen(user, now=now)
    if not user.cabinet_last_login or (now - user.cabinet_last_login).total_seconds() > 300:
        user.cabinet_last_login = now
        touched = True
    if touched:
        try:
            await db.commit()
        except Exception:
            pass

    # Лог действий юзера в кабинете (мутации) для таймлайна «Активность».
    # Fire-and-forget: гейты (флаг, метод, исключения путей) внутри хелпера.
    schedule_cabinet_action_log(user.id, request.method, request.url.path)

    return user


async def get_optional_cabinet_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: AsyncSession = Depends(get_cabinet_db),
) -> User | None:
    """
    Optionally get current authenticated cabinet user.

    Returns None if no valid token is provided instead of raising an exception.
    """
    if not credentials:
        return None

    token = credentials.credentials
    payload = get_token_payload(token, expected_type='access')

    if not payload:
        return None

    try:
        user_id = int(payload.get('sub'))
    except (TypeError, ValueError):
        return None

    user = await get_user_by_id(db, user_id)

    if not user or user.status != 'active' or not token_matches_auth_version(payload, user):
        return None
    request.state.cabinet_auth_method = token_auth_method(payload)

    # Cross-validate Telegram identity (same as get_current_cabinet_user)
    init_data_raw = request.headers.get('X-Telegram-Init-Data')
    if init_data_raw and user.telegram_id is not None:
        tg_user = validate_telegram_init_data(init_data_raw, max_age_seconds=IDENTITY_CHECK_INIT_DATA_MAX_AGE_SECONDS)
        if tg_user and tg_user.get('id') != user.telegram_id:
            logger.warning(
                'Telegram identity mismatch in optional auth',
                jwt_user_id=user.id,
                jwt_telegram_id=user.telegram_id,
                init_data_telegram_id=tg_user.get('id'),
            )
            return None

    return user


def current_cabinet_auth_method(request: Request) -> str | None:
    """Чем открыт вход текущего запроса (claim ``am``); None — неизвестно.

    Заполняется зависимостью ``get_current_cabinet_user`` или
    ``get_optional_cabinet_user``: в списке параметров ручки эта зависимость
    должна идти после неё.
    """
    value = getattr(request.state, 'cabinet_auth_method', None)
    return value if isinstance(value, str) else None


async def get_current_admin_user(
    request: Request,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> User:
    """
    Get current authenticated admin user.

    Checks if the user is admin by legacy config (ADMIN_IDS / ADMIN_EMAILS)
    **or** by RBAC role assignment (any role with level > 0).

    Args:
        request: FastAPI request object
        user: Authenticated User object
        db: Database session

    Returns:
        Authenticated admin User object

    Raises:
        HTTPException: If user is not an admin by either mechanism
    """
    # Legacy check: config-based admin list. Routed through is_user_admin_by_env so the
    # ADMIN_EMAILS match honours the trusted email_verification_source guard — an email
    # verified by an untrusted source (VK/Yandex OAuth, or a no-proof flow) must not grant
    # admin even though email_verified is True.
    from app.services.rbac_bootstrap_service import is_user_admin_by_env

    if is_user_admin_by_env(user).is_admin:
        return user

    # RBAC check: user has any active role with level > 0
    from app.database.crud.rbac import UserRoleCRUD

    _permissions, _role_names, max_level = await UserRoleCRUD.get_user_permissions(db, user.id)
    if max_level > 0:
        return user

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail='Admin access required',
    )


def require_permission(*permissions: str):
    """
    FastAPI dependency factory for RBAC permission checks.

    Usage::

        @router.get("/users", dependencies=[Depends(require_permission("users:read"))])
        async def list_users(...): ...

        # Or inject the user:
        @router.get("/users")
        async def list_users(user: User = Depends(require_permission("users:read"))): ...
    """
    if not permissions:
        raise ValueError('require_permission() requires at least one permission argument')

    async def dependency(
        request: Request,
        user: User = Depends(get_current_cabinet_user),
        db: AsyncSession = Depends(get_cabinet_db),
    ) -> User:
        from app.services.permission_service import PermissionService

        try:
            client_ip = get_client_ip(request)
        except HTTPException:
            logger.warning('Unable to determine client IP in require_permission')
            client_ip = 'unknown'
        user_agent = request.headers.get('user-agent', '')

        # Extract resource_type from the first permission (section before ':')
        resource_type = None
        if permissions:
            first_perm = permissions[0]
            if ':' in first_perm:
                resource_type = first_perm.split(':', maxsplit=1)[0]

        for perm in permissions:
            allowed, reason = await PermissionService.check_permission(
                db,
                user,
                perm,
                ip_address=client_ip,
            )
            if not allowed:
                await PermissionService.log_action(
                    db,
                    user_id=user.id,
                    action=perm,
                    resource_type=resource_type,
                    status='denied',
                    ip_address=client_ip,
                    user_agent=user_agent,
                    request_method=request.method,
                    request_path=str(request.url.path),
                    details={'reason': reason},
                )
                await db.commit()
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f'Permission denied: {reason}',
                )

        # Capture request details. Bodies and query strings are redacted before they
        # reach the audit log: audit_log:read holders must not see secrets (settings
        # values, provider keys, passwords) that the APIs themselves mask.
        from app.services.audit_log_redaction import redact_query_params, redact_request_body

        request_path = str(request.url.path)
        details: dict = {
            'method': request.method,
            'path': request_path,
        }
        query_params = dict(request.query_params)
        if query_params:
            details['query_params'] = redact_query_params(query_params)
        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            try:
                body = await request.body()
                if body:
                    import json

                    details['request_body'] = redact_request_body(request_path, json.loads(body))
            except Exception:
                pass

        # Log successful access with all requested permissions
        await PermissionService.log_action(
            db,
            user_id=user.id,
            action=','.join(permissions),
            resource_type=resource_type,
            status='success',
            ip_address=client_ip,
            user_agent=user_agent,
            request_method=request.method,
            request_path=str(request.url.path),
            details=details,
        )
        await db.commit()
        return user

    return dependency
