"""Account linking and merge routes for cabinet.

Router 1 (`router`): JWT-protected endpoints for linking/unlinking OAuth providers.
  Exception: `link/server-complete` uses state-token auth instead of JWT (for Mini App external browser flow).
  It does not link anything: it keeps the provider result as pending and shows a code
  in that browser; `link/server-confirm` finishes the link from the initiator's session
  with that code.
Router 2 (`merge_router`): Public endpoints for merge preview and execution.
"""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime
from typing import Literal, NotRequired, TypedDict

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.auth.email_auth_gate import is_email_auth_enabled
from app.config import settings
from app.database.crud.system_setting import get_setting_value
from app.database.crud.user import (
    OAUTH_PROVIDER_COLUMNS,
    clear_user_oauth_provider_id,
    get_user_by_email,
    get_user_by_id,
    get_user_by_oauth_provider,
    get_user_by_telegram_id,
    provider_attested_email,
    set_user_oauth_provider_id,
)
from app.database.models import User
from app.services.account_merge_service import (
    compute_auth_methods,
    execute_merge,
    flush_remnawave_deletions,
    get_merge_preview,
)
from app.services.rbac_bootstrap_service import (
    TRUSTED_EMAIL_VERIFICATION_SOURCES,
    has_proven_email,
    is_admin_contact_email,
)
from app.utils.cache import RateLimitCache, TokenReplayCache, cache, cache_key
from app.utils.validators import sanitize_telegram_name

from ..auth.jwt_handler import IDENTITY_AUTH_METHODS, current_auth_version
from ..auth.merge_service import (
    MERGE_TOKEN_TTL_SECONDS,
    consume_merge_token,
    create_merge_token,
    get_merge_token_data,
    restore_merge_token,
)
from ..auth.oauth_providers import (
    STATE_TTL_SECONDS,
    OAuthUserInfo,
    generate_oauth_state,
    get_provider,
    resolve_oauth_redirect_uri,
    validate_oauth_state,
)
from ..auth.telegram_auth import (
    LOGIN_INIT_DATA_MAX_AGE_SECONDS,
    validate_telegram_init_data,
    validate_telegram_login_widget,
    validate_telegram_oidc_token,
)
from ..dependencies import current_cabinet_auth_method, get_cabinet_db, get_current_cabinet_user
from ..ip_utils import get_client_ip
from ..schemas.auth import TokenResponse, UserResponse
from .auth import (
    _complete_email_proof,
    _create_auth_response,
    _reissue_session_after_revocation,
    _store_refresh_token,
    _user_to_response,
)


logger = structlog.get_logger(__name__)


OAuthProviderName = Literal['google', 'yandex', 'discord', 'vk']

# Ensure OAuthProviderName Literal stays in sync with OAUTH_PROVIDER_COLUMNS
_EXPECTED_PROVIDERS = {'google', 'yandex', 'discord', 'vk'}
if set(OAUTH_PROVIDER_COLUMNS.keys()) != _EXPECTED_PROVIDERS:
    raise RuntimeError(
        f'OAuthProviderName Literal is out of sync with OAUTH_PROVIDER_COLUMNS: '
        f'{set(OAUTH_PROVIDER_COLUMNS.keys())} != {_EXPECTED_PROVIDERS}'
    )


class OAuthStateData(TypedDict):
    """Typed dict for Redis-stored OAuth state data."""

    provider: str  # Always present
    linking: NotRequired[str]  # 'true' if account linking flow
    user_id: NotRequired[str]  # ID of user who initiated linking
    code_verifier: NotRequired[str]  # PKCE code verifier (VK)
    auth_version: NotRequired[str]  # users.cabinet_auth_version of the session that started linking
    auth_method: NotRequired[str]  # how that session was opened (AUTH_METHOD_CLAIM)


async def _get_active_providers(db: AsyncSession) -> list[str]:
    """Активные способы входа: email — по тому же переключателю, что UI и роуты."""
    providers: list[str] = ['telegram']
    if await is_email_auth_enabled(db):
        providers.append('email')
    providers.extend(settings.get_enabled_oauth_provider_names())
    return providers


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class LinkedProvider(BaseModel):
    provider: str
    linked: bool
    identifier: str | None = None
    #: Email, который будет забыт при отвязке: он получен от этого провайдера,
    #: а пароля для входа по почте нет. Кабинет предупреждает перед отвязкой.
    forgets_email: str | None = None


class LinkedProvidersResponse(BaseModel):
    providers: list[LinkedProvider]


class LinkInitResponse(BaseModel):
    authorize_url: str
    state: str


class LinkCallbackRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=2048, description='Authorization code from provider')
    state: str = Field(..., min_length=1, max_length=128, description='CSRF state token')
    device_id: str | None = Field(None, max_length=256, description='Device ID from VK ID callback')


class LinkCallbackResponse(BaseModel):
    success: bool
    message: str | None = None
    merge_required: bool = False
    merge_token: str | None = None


class UnlinkResponse(BaseModel):
    success: bool
    # Unlinking ends every session; the client continues with this new one.
    session: TokenResponse | None = None


class LinkTelegramRequest(BaseModel):
    """Request for linking Telegram account. Supply EITHER init_data, id_token, OR widget fields."""

    # Mini App: Telegram WebApp initData
    init_data: str | None = Field(None, max_length=4096, description='Telegram WebApp initData string')
    # OIDC: id_token from Telegram Login popup
    id_token: str | None = Field(None, max_length=4096, description='Telegram OIDC id_token (JWT)')
    # Login Widget fields
    id: int | None = Field(None, description='Telegram user ID from Login Widget')
    first_name: str | None = Field(None, max_length=256, description="User's first name")
    last_name: str | None = Field(None, max_length=256, description="User's last name")
    username: str | None = Field(None, max_length=256, description="User's username")
    photo_url: str | None = Field(None, max_length=2048, description="User's photo URL")
    auth_date: int | None = Field(None, description='Unix timestamp of authentication')
    hash: str | None = Field(None, min_length=64, max_length=64, description='Authentication hash (SHA-256 hex)')

    @model_validator(mode='after')
    def check_exclusive(self) -> 'LinkTelegramRequest':
        has_init = self.init_data is not None
        has_oidc = self.id_token is not None
        has_widget = self.id is not None or self.hash is not None or self.auth_date is not None
        modes = sum([has_init, has_oidc, has_widget])
        if modes > 1:
            raise ValueError('Provide exactly one of: init_data, id_token, or Login Widget fields')
        if modes == 0:
            raise ValueError('Provide one of: init_data, id_token, or Login Widget fields (id, auth_date, hash)')
        if has_widget and not (self.id is not None and self.auth_date is not None and self.hash is not None):
            raise ValueError('Login Widget mode requires id, auth_date, and hash fields')
        return self


class MergePreviewSubscription(BaseModel):
    status: str
    is_trial: bool
    end_date: datetime | None = None
    traffic_limit_gb: float
    traffic_used_gb: float
    device_limit: int
    tariff_name: str | None = None
    autopay_enabled: bool


class MergePreviewUser(BaseModel):
    id: int
    username: str | None = None
    first_name: str | None = None
    email: str | None = None
    auth_methods: list[str]
    balance_kopeks: int = 0
    subscription: MergePreviewSubscription | None = None
    created_at: datetime | None = None


class MergePreviewResponse(BaseModel):
    primary: MergePreviewUser
    secondary: MergePreviewUser
    expires_in_seconds: int


class MergeRequest(BaseModel):
    keep_subscription_from: int = Field(..., description='User ID whose subscription to keep')


class MergeResponse(BaseModel):
    success: bool
    access_token: str | None = None
    refresh_token: str | None = None
    user: UserResponse | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_provider_identifier(user: User, provider: str) -> str | None:
    """Return the identifier (provider_id or email) for a given provider, or None."""
    match provider:
        case 'telegram':
            return str(user.telegram_id) if user.telegram_id else None
        case 'email':
            return user.email if user.email and user.password_hash else None
        case _:
            column = OAUTH_PROVIDER_COLUMNS.get(provider)
            if not column:
                return None
            value = getattr(user, column, None)
            return str(value) if value else None


def _state_matches_auth_version(state_data: OAuthStateData, user: User) -> bool:
    """Привязку начали при текущей версии входов пользователя."""
    return str(state_data.get('auth_version', '0')) == str(current_auth_version(user))


def _count_auth_methods(user: User) -> int:
    """Count how many auth methods the user has linked."""
    return len(compute_auth_methods(user))


async def _fetch_provider_identity(
    *,
    provider: str,
    code: str,
    state: str,
    state_data: OAuthStateData,
    device_id: str | None,
    log_context: str,
) -> OAuthUserInfo:
    """Exchange the authorization code and fetch the provider account."""
    # Тот же redirect_uri, что был выбран на init: провайдер сверяет их на
    # обмене кода, а разошедшиеся значения дают invalid_grant.
    oauth_provider = get_provider(provider, redirect_uri=state_data.get('oauth_redirect_uri'))
    if not oauth_provider:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Requested OAuth provider is not available',
        )

    # Exchange code for tokens
    exchange_kwargs: dict[str, str] = {'state': state}
    code_verifier = state_data.get('code_verifier')
    if code_verifier:
        exchange_kwargs['code_verifier'] = code_verifier
    if device_id:
        exchange_kwargs['device_id'] = device_id

    try:
        token_data = await oauth_provider.exchange_code(code, **exchange_kwargs)
    except Exception as exc:
        logger.error('OAuth code exchange failed', context=log_context, provider=provider, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Failed to exchange authorization code',
        ) from exc

    # Fetch user info from provider
    try:
        user_info = await oauth_provider.get_user_info(token_data)
    except Exception as exc:
        logger.error('OAuth user info fetch failed', context=log_context, provider=provider, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Failed to fetch user information from provider',
        ) from exc
    return user_info


async def _exchange_and_link_oauth(
    *,
    db: AsyncSession,
    user: User,
    provider: str,
    code: str,
    state: str,
    state_data: OAuthStateData,
    device_id: str | None,
    log_context: str,
) -> LinkCallbackResponse:
    """Exchange the code and link the provider to ``user`` (JWT-authed callback)."""
    user_info = await _fetch_provider_identity(
        provider=provider,
        code=code,
        state=state,
        state_data=state_data,
        device_id=device_id,
        log_context=log_context,
    )
    return await _link_provider_identity(
        db=db,
        user=user,
        provider=provider,
        user_info=user_info,
        state_data=state_data,
        log_context=log_context,
    )


async def _link_provider_identity(
    *,
    db: AsyncSession,
    user: User,
    provider: str,
    user_info: OAuthUserInfo,
    state_data: OAuthStateData,
    log_context: str,
) -> LinkCallbackResponse:
    """Link a fetched provider account to ``user``, or offer a merge.

    The caller has already proven that ``user`` started this link and that the
    provider account belongs to the same person.
    """
    # Check if provider_id is already linked to THIS user
    column = OAUTH_PROVIDER_COLUMNS[provider]
    current_value = getattr(user, column, None)
    if current_value and str(current_value) == user_info.provider_id:
        return LinkCallbackResponse(success=True, message='already_linked')

    if current_value:
        # The user already has a DIFFERENT account of this provider linked.
        # Don't silently overwrite it (that orphans the old login with no trace
        # and quietly swaps which external identity can sign in). Require an
        # explicit unlink first.
        logger.info(
            'Account linking rejected: provider slot already occupied by a different account',
            context=log_context,
            provider=provider,
            user_id=user.id,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f'A {provider} account is already linked to your account. Unlink it first to link a different one.'
            ),
        )

    # Check if provider_id is linked to ANOTHER account.
    existing_user = await get_user_by_oauth_provider(db, provider, user_info.provider_id)
    if existing_user and existing_user.id != user.id:
        # Соцсеть уже держит другой аккаунт — обычно пустой, заведённый входом
        # «через Google» на сайте. Отказ 409 был тупиком (#3263): отвязать соцсеть
        # от того аккаунта нельзя — она там единственный способ входа, а удалить
        # его самому человеку нечем. Люди заводили дубли и платили повторно.
        #
        # Предлагаем слияние, как у Telegram: владение обоими аккаунтами доказано
        # (сессия этого + только что пройденный вход через провайдера того), а
        # само слияние не молчаливое — страница /merge показывает оба аккаунта,
        # просит выбрать подписку и подтвердить; токен одноразовый и привязан к
        # тому, кто начал. Соцсеть переносится при слиянии (execute_merge).
        logger.info(
            'Account linking conflict: provider already linked to another account, offering merge',
            context=log_context,
            provider=provider,
            current_user_id=user.id,
            existing_user_id=existing_user.id,
        )
        merge_token = await create_merge_token(
            primary_user_id=user.id,
            secondary_user_id=existing_user.id,
            provider=provider,
            provider_id=user_info.provider_id,
        )
        return LinkCallbackResponse(
            success=False,
            merge_required=True,
            merge_token=merge_token,
        )

    trusted_provider_email = bool(
        user_info.email and user_info.email_verified and f'oauth_{provider}' in TRUSTED_EMAIL_VERIFICATION_SOURCES
    )

    # Google или Discord подтвердили тот же адрес, что записан на аккаунте, — адрес
    # подтверждён. У аккаунта с Telegram или другой соцсетью — только если привязку
    # начали из входа через них (как и подтверждение ссылкой из письма).
    email_proven_now = False
    if (
        trusted_provider_email
        and user.email
        and user.email.strip().lower() == user_info.email.strip().lower()
        and not has_proven_email(user)
        and (
            not (set(compute_auth_methods(user)) - {'email'}) or state_data.get('auth_method') in IDENTITY_AUTH_METHODS
        )
    ):
        user.email_verified = True
        user.email_verified_at = datetime.now(UTC)
        user.email_verification_source = f'oauth_{provider}'
        user.email_verification_token = None
        user.email_verification_expires = None
        email_proven_now = True

    # Backfill the account email from the provider when a Telegram-first (or any
    # no-email) account links Google/Yandex and the IdP attests a verified address.
    # Without this the linked user has no email on their card and email-based
    # features (recovery, panel sync, cross-provider linking) stay unavailable.
    # Only fill an empty slot; never overwrite an existing email, and never adopt an
    # address already owned by another account (that needs the explicit merge flow) —
    # just skip the backfill so linking the social login still succeeds.
    email_backfilled = False
    if not user.email and user_info.email and user_info.email_verified:
        normalized_email = user_info.email.strip().lower()
        email_owner = await get_user_by_email(db, normalized_email)
        if is_admin_contact_email(normalized_email):
            # Адрес из ADMIN_EMAILS привязкой соцсети на аккаунт не записывается (в
            # любом написании): права администратора по адресу не выдаются привязкой.
            logger.info(
                'OAuth link: email backfill skipped for an administrator address',
                context=log_context,
                provider=provider,
                user_id=user.id,
            )
        elif email_owner is not None and email_owner.id != user.id:
            logger.info(
                'OAuth link: email backfill skipped, address already owned by another account',
                context=log_context,
                provider=provider,
                user_id=user.id,
                existing_user_id=email_owner.id,
            )
        else:
            user.email = normalized_email
            user.email_verified = True
            user.email_verified_at = datetime.now(UTC)
            user.email_verification_source = f'oauth_{provider}'
            email_backfilled = True

    # Link the provider to current user
    await set_user_oauth_provider_id(db, user, provider, user_info.provider_id)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='This provider account was just linked to another user',
        ) from exc

    logger.info(
        'OAuth provider linked to account',
        context=log_context,
        provider=provider,
        provider_id=user_info.provider_id,
        user_id=user.id,
    )
    if email_backfilled:
        # Адрес, записанный привязкой, не даёт того, что выдаётся по адресу: подписку
        # из панели с этим email, бонус кампании, реферальную регистрацию.
        logger.info('OAuth link: email filled in from the provider', context=log_context, user_id=user.id)
    elif email_proven_now:
        # Google/Discord подтвердили адрес, который уже был на аккаунте, — выдаём то,
        # что ждало подтверждения почты.
        await _complete_email_proof(db, user)
    return LinkCallbackResponse(success=True, message='linked')


# ---------------------------------------------------------------------------
# Router 1: Account linking (JWT required)
# ---------------------------------------------------------------------------

router = APIRouter(prefix='/auth/account', tags=['Cabinet Account Linking'])


@router.get('/linked-providers', response_model=LinkedProvidersResponse)
async def get_linked_providers(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> LinkedProvidersResponse:
    """Return all auth methods with their link status for the current user."""
    providers: list[LinkedProvider] = []
    for provider in await _get_active_providers(db):
        identifier = _get_provider_identifier(user, provider)
        providers.append(
            LinkedProvider(
                provider=provider,
                linked=identifier is not None,
                identifier=identifier,
                forgets_email=provider_attested_email(user, provider) if identifier else None,
            )
        )
    return LinkedProvidersResponse(providers=providers)


@router.get('/link/{provider}/init', response_model=LinkInitResponse)
async def link_provider_init(
    provider: OAuthProviderName,
    http_request: Request,
    user: User = Depends(get_current_cabinet_user),
    session_method: str | None = Depends(current_cabinet_auth_method),
) -> LinkInitResponse:
    """Start OAuth flow for linking a new provider to the current account."""

    # Check if already linked
    column = OAUTH_PROVIDER_COLUMNS[provider]
    if getattr(user, column, None):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Provider is already linked to your account',
        )

    # Привязка уходит на тот же домен, с которого пришёл запрос, — иначе
    # пользователь с зеркала возвращается на канонический и привязка срывается
    # (та же причина, что и у логина в routes/oauth.py).
    redirect_uri = resolve_oauth_redirect_uri(http_request.headers.get('origin'))
    oauth_provider = get_provider(provider, redirect_uri=redirect_uri)
    if not oauth_provider:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Requested OAuth provider is not available',
        )

    # Generate PKCE data for VK (and potentially future providers)
    auth_extra = oauth_provider.prepare_auth_state()
    extra_data: dict[str, str] = {
        'linking': 'true',
        'user_id': str(user.id),
        'oauth_redirect_uri': redirect_uri,
        # Привязка, начатая до сброса пароля или перехода аккаунта к владельцу
        # ящика, не завершается.
        'auth_version': str(current_auth_version(user)),
        'auth_method': session_method if isinstance(session_method, str) else '',
    }
    if auth_extra:
        extra_data.update(auth_extra)

    state = await generate_oauth_state(provider, extra_data=extra_data)
    # Only pass URL-safe params (prefixed with _) to authorize URL; exclude secrets like code_verifier
    url_params = {k: v for k, v in auth_extra.items() if k.startswith('_')} if auth_extra else {}
    authorize_url = oauth_provider.get_authorization_url(state, **url_params)

    return LinkInitResponse(authorize_url=authorize_url, state=state)


@router.post('/link/{provider}/callback', response_model=LinkCallbackResponse)
async def link_provider_callback(
    provider: OAuthProviderName,
    request: LinkCallbackRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> LinkCallbackResponse:
    """Handle OAuth callback for linking a provider to the current account."""
    # 1. Validate CSRF state
    state_data = await validate_oauth_state(request.state, provider)
    if not state_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid or expired OAuth state',
        )

    # 1b. Validate that this state was created for account linking (not login)
    if state_data.get('linking') != 'true' or not state_data.get('user_id'):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='OAuth state was not initiated for account linking',
        )

    # 1c. Validate that the user who initiated the link flow is the same user completing it
    state_user_id = state_data['user_id']
    if str(user.id) != state_user_id:
        logger.warning(
            'OAuth state user_id mismatch in link callback',
            state_user_id=state_user_id,
            current_user_id=user.id,
            provider=provider,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='OAuth state was initiated by a different user',
        )

    if not _state_matches_auth_version(state_data, user):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid or expired OAuth state',
        )

    # 2-7. Exchange code, fetch user info, link or merge
    return await _exchange_and_link_oauth(
        db=db,
        user=user,
        provider=provider,
        code=request.code,
        state=request.state,
        state_data=state_data,
        device_id=request.device_id,
        log_context='link-callback',
    )


@router.post('/unlink/{provider}', response_model=UnlinkResponse)
async def unlink_provider(
    provider: OAuthProviderName,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    session_method: str | None = Depends(current_cabinet_auth_method),
) -> UnlinkResponse:
    """Unlink an OAuth provider from the current account."""
    column = OAUTH_PROVIDER_COLUMNS[provider]
    if not getattr(user, column, None):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Provider is not linked to your account',
        )

    # Ensure at least one auth method remains
    if _count_auth_methods(user) <= 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Cannot unlink last authentication method',
        )

    await clear_user_oauth_provider_id(db, user, provider)
    await db.commit()
    # A session opened through a social login may have come from the provider just
    # unlinked, so the new session does not keep that method.
    kept_method = None if session_method == 'oauth' else session_method
    session = await _reissue_session_after_revocation(
        db,
        user,
        reason=f'unlink_{provider}',
        auth_method=kept_method,
    )
    return UnlinkResponse(success=True, session=session)


@router.post('/link/telegram', response_model=LinkCallbackResponse)
async def link_telegram(
    request: LinkTelegramRequest,
    raw_request: Request,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> LinkCallbackResponse:
    """Link Telegram account via WebApp initData, OIDC id_token, or Login Widget."""
    # Rate limit
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'link_telegram', limit=10, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )

    # 1. Already has Telegram linked?
    if user.telegram_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Telegram is already linked to your account',
        )

    # 2. Validate and extract telegram_id
    telegram_id: int | None = None
    telegram_username: str | None = None
    telegram_first_name: str | None = None
    telegram_last_name: str | None = None

    if request.init_data:
        # Mini App flow: validate initData
        # Linking pulls a Telegram account into this one: same freshness as a login.
        user_data = validate_telegram_init_data(request.init_data, max_age_seconds=LOGIN_INIT_DATA_MAX_AGE_SECONDS)
        if not user_data or not user_data.get('id'):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Invalid or expired Telegram initData',
            )
        telegram_id = int(user_data['id'])
        telegram_username = user_data.get('username')
        telegram_first_name = user_data.get('first_name')
        telegram_last_name = user_data.get('last_name')
    elif request.id_token:
        # OIDC flow: validate id_token via JWKS
        oidc_enabled_val = await get_setting_value(db, 'TELEGRAM_OIDC_ENABLED')
        oidc_client_id_val = await get_setting_value(db, 'TELEGRAM_OIDC_CLIENT_ID')
        oidc_client_id = oidc_client_id_val or settings.TELEGRAM_OIDC_CLIENT_ID
        oidc_enabled = (
            oidc_enabled_val.lower() == 'true' if oidc_enabled_val is not None else settings.TELEGRAM_OIDC_ENABLED
        ) and bool(oidc_client_id)

        if not oidc_enabled:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Telegram OIDC is not configured',
            )

        claims = await validate_telegram_oidc_token(request.id_token, oidc_client_id)
        if not claims:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail='Invalid or expired Telegram OIDC token',
            )

        # Replay detection
        token_hash = hashlib.sha256(request.id_token.encode()).hexdigest()
        token_ttl = max(int(claims.get('exp', 0) - datetime.now(UTC).timestamp()), 60)
        if await TokenReplayCache.is_token_replayed(token_hash, ttl=min(token_ttl, 600)):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail='Invalid or expired Telegram OIDC token',
            )

        try:
            telegram_id = int(claims.get('id', claims.get('sub', 0)))
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail='Invalid user ID in OIDC claims',
            ) from exc
        if not telegram_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail='Missing user ID in OIDC claims',
            )

        telegram_username = claims.get('preferred_username')
        telegram_first_name = claims.get('name', claims.get('given_name', ''))
        telegram_last_name = claims.get('family_name')
    elif request.id is not None and request.hash is not None and request.auth_date is not None:
        # Login Widget flow: validate widget hash
        widget_data = {
            'id': request.id,
            'auth_date': request.auth_date,
            'hash': request.hash,
        }
        if request.first_name is not None:
            widget_data['first_name'] = request.first_name
        if request.last_name is not None:
            widget_data['last_name'] = request.last_name
        if request.username is not None:
            widget_data['username'] = request.username
        if request.photo_url is not None:
            widget_data['photo_url'] = request.photo_url

        # Login Widget auth is fresh per click (24h is already very generous).
        if not validate_telegram_login_widget(widget_data, max_age_seconds=86400):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Invalid or expired Telegram Login Widget data',
            )
        # SECURITY: one-time use — a captured widget payload (it can travel in the
        # redirect URL) must not be replayable to link a Telegram account.
        widget_replay = hashlib.sha256(f'tg_widget:{widget_data.get("hash", "")}'.encode()).hexdigest()
        if await TokenReplayCache.is_token_replayed(widget_replay, ttl=86400):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='This Telegram authorization has already been used.',
            )
        telegram_id = request.id
        telegram_username = request.username
        telegram_first_name = request.first_name
        telegram_last_name = request.last_name
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Provide init_data (Mini App), id_token (OIDC), or Login Widget fields (id, auth_date, hash)',
        )

    # 3. Check if telegram_id is linked to ANOTHER user
    existing_user = await get_user_by_telegram_id(db, telegram_id)
    if existing_user and existing_user.id != user.id:
        logger.info(
            'Telegram linking conflict: telegram_id already linked to another user',
            telegram_id=telegram_id,
            current_user_id=user.id,
            existing_user_id=existing_user.id,
        )
        merge_token = await create_merge_token(
            primary_user_id=user.id,
            secondary_user_id=existing_user.id,
            provider='telegram',
            provider_id=str(telegram_id),
        )
        return LinkCallbackResponse(
            success=False,
            merge_required=True,
            merge_token=merge_token,
        )

    # 4. Link Telegram to current user
    user.telegram_id = telegram_id
    if telegram_username and not user.username:
        user.username = telegram_username
    if telegram_first_name and not user.first_name:
        user.first_name = sanitize_telegram_name(telegram_first_name)
    if telegram_last_name and not user.last_name:
        user.last_name = sanitize_telegram_name(telegram_last_name)
    user.updated_at = datetime.now(UTC)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='This Telegram account was just linked to another user',
        ) from exc

    logger.info(
        'Telegram linked to account',
        telegram_id=telegram_id,
        user_id=user.id,
    )
    # BUG-1 fix: Sync all subscriptions with RemnaWave panel so it knows the new telegram_id
    try:
        from app.services.remnawave_resync_service import resync_user_subscriptions_with_panel

        resync_result = await resync_user_subscriptions_with_panel(db, user)
        logger.info(
            'Post-TG-link resync completed',
            user_id=user.id,
            telegram_id=telegram_id,
            synced=resync_result['synced'],
            failed=resync_result['failed'],
        )
    except Exception as resync_error:
        logger.error(
            'Post-TG-link resync failed (non-fatal)',
            user_id=user.id,
            error=resync_error,
        )
    return LinkCallbackResponse(success=True, message='linked')


# ---------------------------------------------------------------------------
# Server-side OAuth linking callback (NO JWT required — auth via state token)
# Used by Telegram Mini App where OAuth must open in external browser.
# ---------------------------------------------------------------------------


class ServerCompleteRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=2048, description='Authorization code from provider')
    state: str = Field(..., min_length=1, max_length=128, description='CSRF state token')
    provider: OAuthProviderName | None = Field(None, description='OAuth provider name (resolved from state if omitted)')
    device_id: str | None = Field(None, max_length=256, description='Device ID from VK ID callback')


class ServerCompleteResponse(LinkCallbackResponse):
    provider: str
    # Привязка ждёт подтверждения из сессии того, кто её начал: этот браузер
    # показывает код, который вводят там.
    confirmation_required: bool = False
    confirmation_code: str | None = None
    provider_email: str | None = None


class ServerConfirmRequest(BaseModel):
    state: str = Field(..., min_length=1, max_length=128, description='State returned by link init')
    code: str = Field(
        ..., min_length=1, max_length=32, description='Code shown in the browser that finished the sign-in'
    )


class ServerConfirmResponse(LinkCallbackResponse):
    provider: str
    provider_email: str | None = None


#: Сколько ждёт привязка, начатая во внешнем браузере, ввода кода в сессии инициатора.
PENDING_LINK_TTL_SECONDS = STATE_TTL_SECONDS
#: Код без похожих символов (0/O, 1/I/L): его переписывают руками.
_CONFIRMATION_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
_CONFIRMATION_LENGTH = 8
_INVALID_CONFIRMATION = 'Invalid or expired link confirmation'


def _pending_link_key(state: str) -> str:
    return cache_key('oauth_link_pending', hashlib.sha256(state.encode()).hexdigest())


def _normalize_confirmation_code(code: str) -> str:
    return ''.join(ch for ch in code.upper() if ch.isalnum())


def _confirmation_digest(code: str) -> str:
    return hashlib.sha256(_normalize_confirmation_code(code).encode()).hexdigest()


def _new_confirmation_code() -> str:
    raw = ''.join(secrets.choice(_CONFIRMATION_ALPHABET) for _ in range(_CONFIRMATION_LENGTH))
    return f'{raw[:4]}-{raw[4:]}'


@router.post('/link/server-complete', response_model=ServerCompleteResponse)
async def link_server_complete(
    request: ServerCompleteRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
) -> ServerCompleteResponse:
    """Finish the provider sign-in of a link started in the Mini App, without JWT.

    Called by the external browser that went through the provider. The state only
    says who STARTED the link, not which browser finishes it: a provider link handed
    to someone else would otherwise attach their account to the initiator. So nothing
    is linked here. The provider account is kept as pending and this browser gets a
    code; the initiator finishes the link with ``/link/server-confirm`` from their
    own session using that code.
    """
    # Rate limit by IP (unauthenticated endpoint)
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'server_complete', limit=10, window=60, fail_closed=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    # 1. Validate and consume state from Redis (one-time use).
    #    Provider may be None — validate_oauth_state will skip provider check,
    #    and we'll resolve it from state_data['provider'].
    state_data = await validate_oauth_state(request.state, request.provider)
    if not state_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid or expired OAuth state',
        )

    # Resolve provider from state data (canonical source)
    state_provider: str = state_data.get('provider', '')
    if not state_provider or state_provider not in OAUTH_PROVIDER_COLUMNS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Could not determine OAuth provider',
        )

    # If request explicitly provides a provider, ensure it matches the state
    if request.provider and request.provider != state_provider:
        logger.warning(
            'Provider mismatch in server-complete',
            request_provider=request.provider,
            state_provider=state_provider,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Provider does not match OAuth state',
        )

    provider_name: str = state_provider

    # 2. Must be a linking state (not login)
    if state_data.get('linking') != 'true' or not state_data.get('user_id'):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='OAuth state was not initiated for account linking',
        )

    # 3. Parse and validate user_id from state
    try:
        user_id = int(state_data['user_id'])
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid user_id in OAuth state',
        ) from exc

    # 4. Load user from DB
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='User not found',
        )
    if not _state_matches_auth_version(state_data, user):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid or expired OAuth state',
        )

    # 5. Exchange the code now (it is single-use and short-lived) and keep the result.
    user_info = await _fetch_provider_identity(
        provider=provider_name,
        code=request.code,
        state=request.state,
        state_data=state_data,
        device_id=request.device_id,
        log_context='server-complete',
    )

    confirmation_code = _new_confirmation_code()
    pending = {
        'user_id': str(user.id),
        'provider': provider_name,
        'provider_id': user_info.provider_id,
        'email': user_info.email,
        'email_verified': bool(user_info.email_verified),
        'auth_version': str(state_data.get('auth_version', '0')),
        'auth_method': str(state_data.get('auth_method') or ''),
        'code_digest': _confirmation_digest(confirmation_code),
    }
    if not await cache.set(_pending_link_key(request.state), pending, expire=PENDING_LINK_TTL_SECONDS):
        logger.error('Failed to store pending account link', provider=provider_name)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Linking is temporarily unavailable',
        )

    logger.info('Account link waits for confirmation by its initiator', provider=provider_name, user_id=user.id)
    return ServerCompleteResponse(
        success=False,
        message='confirmation_required',
        provider=provider_name,
        confirmation_required=True,
        confirmation_code=confirmation_code,
        provider_email=user_info.email,
    )


@router.post('/link/server-confirm', response_model=ServerConfirmResponse)
async def link_server_confirm(
    request: ServerConfirmRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> ServerConfirmResponse:
    """Finish a link from the session that started it, with the code from the browser.

    The pending result belongs to the user who started the link, and the code is
    known only to the browser that went through the provider. Both are required:
    the initiator alone cannot attach someone else's provider account, and the code
    alone is useless without the initiator's session.
    """
    if await RateLimitCache.is_rate_limited(user.id, 'link_server_confirm', limit=10, window=600, fail_closed=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    key = _pending_link_key(request.state)
    pending = await cache.get(key)
    if (
        not isinstance(pending, dict)
        or str(pending.get('user_id')) != str(user.id)
        or not hmac.compare_digest(str(pending.get('code_digest', '')), _confirmation_digest(request.code))
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_INVALID_CONFIRMATION)

    # Одноразово: из одновременных подтверждений дальше проходит одно.
    if await cache.getdel(key) is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_INVALID_CONFIRMATION)

    provider_name = str(pending.get('provider') or '')
    if provider_name not in OAUTH_PROVIDER_COLUMNS or not pending.get('provider_id'):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_INVALID_CONFIRMATION)

    state_data: OAuthStateData = {
        'provider': provider_name,
        'auth_version': str(pending.get('auth_version', '0')),
        'auth_method': str(pending.get('auth_method') or ''),
    }
    # Привязка, начатая до сброса пароля или передачи аккаунта, не завершается.
    if not _state_matches_auth_version(state_data, user):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_INVALID_CONFIRMATION)

    user_info = OAuthUserInfo(
        provider=provider_name,
        provider_id=str(pending['provider_id']),
        email=pending.get('email'),
        email_verified=bool(pending.get('email_verified')),
    )
    result = await _link_provider_identity(
        db=db,
        user=user,
        provider=provider_name,
        user_info=user_info,
        state_data=state_data,
        log_context='server-confirm',
    )
    return ServerConfirmResponse(
        success=result.success,
        message=result.message,
        merge_required=result.merge_required,
        merge_token=result.merge_token,
        provider=provider_name,
        provider_email=user_info.email,
    )


# ---------------------------------------------------------------------------
# Router 2: Merge (JWT required — bound to the authenticated initiator)
# ---------------------------------------------------------------------------

merge_router = APIRouter(prefix='/auth/merge', tags=['Cabinet Account Merge'])


@merge_router.get('/{merge_token}', response_model=MergePreviewResponse)
async def get_merge_preview_endpoint(
    raw_request: Request,
    merge_token: str = Path(..., min_length=32, max_length=64),
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> MergePreviewResponse:
    """Preview the result of merging two accounts before confirming."""
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'merge_preview', limit=15, window=60, fail_closed=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    token_data = await get_merge_token_data(merge_token)
    if not token_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Merge token is invalid or expired',
        )

    primary_user_id: int = token_data['primary_user_id']
    secondary_user_id: int = token_data['secondary_user_id']

    # SECURITY: bind to the authenticated initiator — a leaked token alone must
    # not let a third party preview the two accounts or run the merge.
    if user.id != primary_user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This merge can only be completed by the account that started it.',
        )

    try:
        preview = await get_merge_preview(db, primary_user_id, secondary_user_id)
    except ValueError as exc:
        logger.error('Merge preview failed', error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='One or both users not found',
        ) from exc

    # Calculate remaining TTL
    created_at_str: str = token_data.get('created_at', '')
    try:
        created_at = datetime.fromisoformat(created_at_str)
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        elapsed = (datetime.now(UTC) - created_at).total_seconds()
        expires_in_seconds = max(0, int(MERGE_TOKEN_TTL_SECONDS - elapsed))
    except (ValueError, TypeError):
        expires_in_seconds = 0

    return MergePreviewResponse(
        primary=MergePreviewUser(**preview['primary']),
        secondary=MergePreviewUser(**preview['secondary']),
        expires_in_seconds=expires_in_seconds,
    )


@merge_router.post('/{merge_token}', response_model=MergeResponse)
async def execute_merge_endpoint(
    request: MergeRequest,
    raw_request: Request,
    merge_token: str = Path(..., min_length=32, max_length=64),
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> MergeResponse:
    """Execute account merge. Consumes the merge token (one-time use)."""
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'merge_execute', limit=5, window=60, fail_closed=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    # 1. Consume token atomically first (GETDEL — one-time use, no TOCTOU)
    consumed = await consume_merge_token(merge_token)
    if not consumed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Merge token is invalid, expired, or already consumed',
        )

    primary_user_id: int = consumed['primary_user_id']
    secondary_user_id: int = consumed['secondary_user_id']
    provider: str = consumed.get('provider', '')
    provider_id: str = consumed.get('provider_id', '')

    # SECURITY: bind execution to the authenticated initiator (the primary). A
    # leaked token alone (e.g. from a URL in logs/history) must not let a third
    # party run the merge. Restore the token so the real initiator can retry.
    if user.id != primary_user_id:
        await restore_merge_token(merge_token, consumed)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This merge can only be completed by the account that started it.',
        )

    # 2. Validate keep_subscription_from — restore token if invalid
    if request.keep_subscription_from not in (primary_user_id, secondary_user_id):
        await restore_merge_token(merge_token, consumed)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='keep_subscription_from must be one of the two user IDs being merged',
        )

    # Convert user_id to 'primary'/'secondary' string for execute_merge()
    keep_from: Literal['primary', 'secondary'] = (
        'primary' if request.keep_subscription_from == primary_user_id else 'secondary'
    )

    # 3. Execute merge.
    # RemnaWave user deletions are DEFERRED until after commit: an external delete
    # can't be rolled back with the DB, so deleting before commit would (on a
    # failed merge) leave a deleted panel user while the DB merge is rolled back.
    deferred_deletions: list[int] = []
    from app.services.grace_access_runtime import GraceAccessDeletionBlocked

    try:
        merged_user = await execute_merge(
            db=db,
            primary_user_id=primary_user_id,
            secondary_user_id=secondary_user_id,
            keep_subscription_from=keep_from,
            provider=provider,
            provider_id=provider_id,
            deferred_remnawave_deletions=deferred_deletions,
        )
        await db.commit()
    except GraceAccessDeletionBlocked as exc:
        await db.rollback()
        await restore_merge_token(merge_token, consumed)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Account merge is temporarily blocked until grace access is finished.',
        ) from exc
    except ValueError as exc:
        await db.rollback()
        await restore_merge_token(merge_token, consumed)
        logger.error('Merge execution failed (ValueError)', error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Account merge cannot be completed. The accounts may have already been merged or deleted.',
        ) from exc
    except Exception as exc:
        await db.rollback()
        await restore_merge_token(merge_token, consumed)
        logger.exception('Merge execution failed')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Account merge failed due to an internal error',
        ) from exc

    # Commit succeeded — only now drop the discarded subscription's panel user.
    await flush_remnawave_deletions(deferred_deletions)

    # 4. Re-fetch merged user with full relationships for auth response
    merged_user = await get_user_by_id(db, primary_user_id)
    if not merged_user:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to load merged user',
        )

    # BUG-7 fix: Resync merged user's subscriptions with RemnaWave panel
    try:
        from app.services.remnawave_resync_service import resync_user_subscriptions_with_panel

        resync_result = await resync_user_subscriptions_with_panel(db, merged_user)
        logger.info(
            'Post-merge resync completed',
            primary_user_id=primary_user_id,
            secondary_user_id=secondary_user_id,
            synced=resync_result['synced'],
            failed=resync_result['failed'],
        )
    except Exception as resync_error:
        logger.error(
            'Post-merge resync failed (non-fatal)',
            primary_user_id=primary_user_id,
            error=resync_error,
        )

    # 5. Create auth tokens for the merged user
    try:
        auth_response = await _create_auth_response(merged_user, db, auth_method='merge')
        await _store_refresh_token(db, merged_user.id, auth_response.refresh_token, device_info='merge')
    except Exception as exc:
        logger.exception('Failed to create auth tokens after merge')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Merge succeeded but failed to create new session',
        ) from exc

    logger.info(
        'Account merge completed successfully',
        primary_user_id=primary_user_id,
        secondary_user_id=secondary_user_id,
        provider=provider,
    )

    return MergeResponse(
        success=True,
        access_token=auth_response.access_token,
        refresh_token=auth_response.refresh_token,
        user=_user_to_response(merged_user),
    )
