"""Authentication routes for cabinet."""

import asyncio
import hashlib
import hmac
from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.auth.email_auth_gate import require_email_auth_enabled
from app.cabinet.auth.registration_access import (
    evaluate_public_registration,
    is_env_admin_recovery,
    raise_for_registration_decision,
)
from app.cabinet.auth.registration_throttle import (
    enforce_email_registration_throttle,
    enforce_verification_resend_throttle,
)
from app.config import settings
from app.database.auth_methods import compute_auth_methods
from app.database.crud.rbac import UserRoleCRUD
from app.database.crud.system_setting import get_setting_value
from app.database.crud.user import (
    clear_email_change_pending,
    create_user,
    create_user_by_email,
    find_phantom_user_by_username,
    get_user_by_email_alias,
    get_user_by_id,
    get_user_by_referral_code,
    get_user_by_telegram_id,
    is_email_taken,
    set_email_change_pending,
    verify_and_apply_email_change,
)
from app.database.models import CabinetRefreshToken, User, UserStatus
from app.services import legal_consent_service
from app.services.campaign_service import AdvertisingCampaignService
from app.services.disposable_email_service import disposable_email_service
from app.services.panel_sync import (
    ADMIN_PULL,
    GRACE_MARKER_FIELDS,
    link_subscription_panel_identity,
    panel_status_for_new_subscription,
    project_onto_subscription,
    read_panel_user,
)
from app.services.rbac_bootstrap_service import (
    ensure_superadmin_role_on_login,
    has_proven_email,
    is_admin_contact_email,
    is_user_admin_by_env,
)
from app.services.referral_service import process_referral_registration
from app.services.registration_access_service import (
    RegistrationAccessDecision,
    RegistrationChannel,
)
from app.services.web_auth_service import (
    WEB_AUTH_TOKEN_TTL,
    consume_web_auth_token,
    create_web_auth_token,
    is_administrator_account,
    poll_secret_matches,
    poll_web_auth_token,
)
from app.utils.cache import RateLimitCache, TokenReplayCache
from app.utils.subscription_utils import coerce_panel_device_limit
from app.utils.validators import sanitize_telegram_name

from ..auth import (
    create_access_token,
    create_refresh_token,
    get_token_payload,
    validate_telegram_init_data,
    validate_telegram_login_widget,
    validate_telegram_oidc_token,
)
from ..auth.account_handover import (
    end_cabinet_sessions,
    hand_over_to_email_owner,
    lock_user_row,
    rotate_subscription_links,
)
from ..auth.auto_login import consume_auto_login_token
from ..auth.email_verification import (
    generate_email_change_code,
    generate_password_reset_token,
    generate_verification_token,
    get_email_change_expires_at,
    get_password_reset_expires_at,
    get_verification_expires_at,
    is_token_expired,
)
from ..auth.jwt_handler import (
    IDENTITY_AUTH_METHODS,
    current_auth_version,
    get_refresh_token_expires_at,
    token_auth_method,
    token_auth_version,
    token_matches_auth_version,
)
from ..auth.login_throttle import clear_email_login_failures, ensure_email_login_not_locked, reject_email_login
from ..auth.merge_service import (
    clear_email_merge_otp,
    create_merge_token,
    get_email_merge_otp,
    store_email_merge_otp,
)
from ..auth.password_utils import hash_password_async, verify_password_async
from ..auth.session_lifecycle import RefreshTokenRejected, revoke_all_cabinet_sessions, rotate_refresh_token
from ..auth.telegram_auth import LOGIN_INIT_DATA_MAX_AGE_SECONDS
from ..dependencies import (
    current_cabinet_auth_method,
    get_cabinet_db,
    get_current_cabinet_user,
    get_optional_cabinet_user,
)
from ..ip_utils import get_client_ip
from ..schemas.auth import (
    AuthResponse,
    AutoLoginRequest,
    CampaignBonusInfo,
    DeepLinkPollRequest,
    DeepLinkTokenResponse,
    EmailChangeRequest,
    EmailChangeResponse,
    EmailChangeVerifyRequest,
    EmailLoginRequest,
    EmailMergeVerifyRequest,
    EmailRegisterRequest,
    EmailRegisterStandaloneRequest,
    EmailVerifyRequest,
    PasswordForgotRequest,
    PasswordResetRequest,
    RefreshTokenRequest,
    RegisterResponse,
    TelegramAuthRequest,
    TelegramOIDCAuthRequest,
    TelegramWidgetAuthRequest,
    TokenResponse,
    UserAvatarResponse,
    UserResponse,
    VerificationResendRequest,
)
from ..services.email_service import email_service
from ..services.email_template_overrides import get_rendered_override


logger = structlog.get_logger(__name__)

router = APIRouter(prefix='/auth', tags=['Cabinet Auth'])


async def _create_or_claim_telegram_user(
    db: AsyncSession,
    *,
    telegram_id: int,
    username: str | None,
    first_name: str | None,
    last_name: str | None,
    language: str | None,
    referred_by_id: int | None,
    source: str,
) -> User:
    """Заводит пользователя по Telegram-входу, не плодя второй аккаунт поверх фантома.

    Покупка на лендинге по @username создаёт «фантома» — запись без telegram_id, на
    которой уже висит подписка. Бот подхватывает такого при своём /start, а кабинет
    (мини-апп, виджет, OIDC) заводил нового пользователя мимо этой проверки: клиент,
    открывший кабинет посреди регистрации в боте, получал две учётки, и подписка
    оставалась на фантоме. Порядок тот же, что в боте: сначала фантом по нику,
    и только потом новая запись.
    """
    if username:
        phantom = await find_phantom_user_by_username(db, username)
        if phantom:
            from app.services.phantom_service import claim_phantom

            claimed, user = await claim_phantom(
                db,
                phantom,
                telegram_id=telegram_id,
                username=username,
                first_name=first_name,
                last_name=last_name,
                language=language or 'ru',
                referrer_id=referred_by_id,
            )
            if claimed and user:
                logger.info(
                    'Phantom user claimed from cabinet login',
                    user_id=user.id,
                    telegram_id=telegram_id,
                    source=source,
                )
                return user
            if user:
                # Гонка с ботом: этот telegram_id уже завели, пока шёл claim. Берём ту
                # запись, фантом сольётся при ближайшем /start в боте.
                logger.warning(
                    'Phantom claim lost the race, using existing user',
                    user_id=user.id,
                    telegram_id=telegram_id,
                    source=source,
                )
                return user

    user = await create_user(
        db=db,
        telegram_id=telegram_id,
        username=username,
        first_name=first_name,
        last_name=last_name,
        language=language,
        referred_by_id=referred_by_id,
    )
    logger.info('User created successfully', user_id=user.id, telegram_id=user.telegram_id, source=source)
    return user


async def _gate_cabinet_identity(
    db: AsyncSession,
    *,
    channel: RegistrationChannel,
    user: User | None,
    telegram_id: int | None = None,
    email: str | None = None,
    email_verified: bool = False,
    verified_admin: bool = False,
) -> RegistrationAccessDecision | None:
    if user is not None and user.status == UserStatus.ACTIVE.value:
        return None
    decision = await evaluate_public_registration(
        db,
        channel=channel,
        existing_user=user,
        telegram_id=telegram_id,
        email=email,
        email_verified=email_verified,
        verified_admin=verified_admin,
    )
    raise_for_registration_decision(decision)
    return decision


async def _recover_cabinet_user_after_gate(
    db: AsyncSession,
    user: User,
    decision: RegistrationAccessDecision | None,
    *,
    source: str,
) -> None:
    """Restore the account the caller just proved they own, after the gate admitted them.

    All three Telegram arms reach this helper — initData, login widget and OIDC — and a
    DELETED account is revived on each. That is deliberate: every arm verifies a Telegram
    signature (initData and widget by HMAC over the bot token, OIDC by the provider's
    signature), so all three are the same proof of identity as a fresh ``/start``, and the
    account they revive is the caller's own. Only initData revived before invite-only; the
    widget and OIDC endpoints answered 403 and left the user with a cabinet they could log
    into but never use. BLOCKED never reaches revival — the gate denies it upstream.
    """
    if user.status == UserStatus.ACTIVE.value:
        return
    if user.status == UserStatus.DELETED.value:
        from app.services.user_revival_service import revive_deleted_user

        await revive_deleted_user(db, user, source=source)
        return
    if is_env_admin_recovery(user, decision):
        user.status = UserStatus.ACTIVE.value
        user.updated_at = datetime.now(UTC)
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='User account is not active')


def _user_to_response(user: User) -> UserResponse:
    """Convert User model to UserResponse."""
    return UserResponse(
        id=user.id,
        telegram_id=user.telegram_id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        email_verified=user.email_verified,
        email_proven=has_proven_email(user),
        balance_kopeks=user.balance_kopeks,
        balance_rubles=user.balance_rubles,
        referral_code=user.referral_code,
        language=user.language,
        created_at=user.created_at,
        auth_type=getattr(user, 'auth_type', 'telegram'),  # Поддержка старых записей
    )


async def _create_auth_response(
    user: User,
    db: AsyncSession,
    *,
    auth_method: str | None,
    auth_version: int | None = None,
) -> AuthResponse:
    """Create full auth response with tokens and RBAC permissions.

    ``auth_method`` — чем открыт вход (``AUTH_METHOD_CLAIM``). ``auth_version`` —
    версия входов на момент проверки учётных данных: если её не передать, берётся
    текущая из объекта пользователя.
    """
    version = current_auth_version(user) if auth_version is None else auth_version
    # Idempotent Superadmin re-assignment for users in ADMIN_IDS / ADMIN_EMAILS.
    # Покрывает кейс: юзер был удалён через кабинет → пересоздан через /start
    # → у нового user.id нет роли, потому что RBAC bootstrap отрабатывает только
    # на старте бота. Без этой проверки админ из ADMIN_IDS получает access_token
    # с пустыми permissions до следующего рестарта и видит 401 на /me/is-admin.
    try:
        await ensure_superadmin_role_on_login(db, user)
    except Exception as bootstrap_error:
        # IntegrityError изолирован savepoint'ом внутри ensure_superadmin_role_on_login,
        # сюда долетают только программистские/инфраструктурные сбои (DB down, attribute
        # errors). Login сам не валится — get_user_permissions ниже выдаст актуальное
        # состояние ролей, какое бы оно ни было.
        logger.error(
            'Failed to ensure Superadmin role on login',
            user_id=user.id,
            telegram_id=user.telegram_id,
            error=str(bootstrap_error),
            exc_info=True,
        )

    user_permissions, user_role_names, user_role_level = await UserRoleCRUD.get_user_permissions(db, user.id)

    access_token = create_access_token(
        user.id,
        user.telegram_id,
        permissions=user_permissions,
        roles=user_role_names,
        role_level=user_role_level,
        auth_version=version,
        auth_method=auth_method,
    )
    refresh_token = create_refresh_token(user.id, auth_version=version, auth_method=auth_method)
    expires_in = settings.get_cabinet_access_token_expire_minutes() * 60

    return AuthResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type='bearer',
        expires_in=expires_in,
        user=_user_to_response(user),
    )


async def _store_refresh_token(
    db: AsyncSession,
    user_id: int,
    refresh_token: str,
    device_info: str | None = None,
) -> None:
    """Store refresh token hash in database using upsert to avoid duplicate key errors."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
    expires_at = get_refresh_token_expires_at()

    stmt = pg_insert(CabinetRefreshToken).values(
        user_id=user_id,
        token_hash=token_hash,
        device_info=device_info,
        expires_at=expires_at,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=['token_hash'],
        set_={
            'expires_at': expires_at,
            'device_info': device_info,
            'revoked_at': None,
        },
    )
    await db.execute(stmt)
    await db.commit()


async def _require_legal_consent(
    db: AsyncSession,
    *,
    accepted: list[str] | None,
    language: str,
) -> list[str]:
    """Проверить галочки «ознакомлен» ПЕРЕД созданием нового аккаунта.

    Возвращает документы, согласие с которыми надо записать после создания юзера.
    Если согласия не хватает — 428 со списком документов: экран логина по нему
    рисует чекбоксы и повторяет запрос. Пустой список = гейт выключен или показывать
    нечего, тогда регистрация идёт как раньше.
    """
    requirement = await legal_consent_service.get_requirement(db, language)
    if not requirement.required:
        return []

    missing = legal_consent_service.missing_documents(requirement.documents, accepted)
    if missing:
        raise HTTPException(
            status_code=status.HTTP_428_PRECONDITION_REQUIRED,
            detail={
                'code': 'legal_consent_required',
                'message': 'Consent to the legal documents is required to create an account',
                'documents': requirement.documents,
                'missing': missing,
                'prechecked': requirement.prechecked,
            },
        )

    return requirement.documents


async def _consume_widget_payload(widget_data: dict) -> None:
    """Погасить одноразовый payload Login Widget.

    SECURITY: one-time use. A widget payload can travel in the redirect URL
    (browser history / referrer / access logs); without a replay guard a
    captured payload would be a reusable login credential for the whole window.

    Вызывать строго ПОСЛЕ гейта согласия: на 428 кабинет рисует чекбоксы и
    повторяет запрос с тем же payload, поэтому 428 не должен его гасить.
    """
    widget_replay = hashlib.sha256(f'tg_widget:{widget_data.get("hash", "")}'.encode()).hexdigest()
    if await TokenReplayCache.is_token_replayed(widget_replay, ttl=86400):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='This Telegram authorization has already been used. Please log in again.',
        )


async def _consume_oidc_token(id_token: str, claims: dict) -> None:
    """Погасить одноразовый OIDC id_token (replay detection).

    Как и у виджета — только после гейта согласия, иначе повтор с галочками
    получит 401 «уже использован» и новый пользователь не войдёт вовсе.
    """
    token_hash = hashlib.sha256(id_token.encode()).hexdigest()
    token_ttl = max(int(claims.get('exp', 0) - datetime.now(UTC).timestamp()), 60)
    if await TokenReplayCache.is_token_replayed(token_hash, ttl=min(token_ttl, 600)):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired Telegram OIDC token',
        )


async def _process_campaign_bonus(
    db: AsyncSession,
    user: User,
    campaign_slug: str | None,
    telegram_id: int | None = None,
) -> CampaignBonusInfo | None:
    """Process campaign bonus for user during auth. Never raises.

    If ``campaign_slug`` is not provided but ``telegram_id`` is given, the
    function falls back to Redis ``pending_campaign:{telegram_id}`` -- populated
    by the bot's /start handler when a user opens an advertising campaign link
    but then completes registration via the cabinet WebApp (Telegram menu
    button) instead of the bot dialog. The Redis entry is cleared after a
    successful consumption attempt.
    """
    pending_campaign_consumed = False
    if not campaign_slug and telegram_id:
        try:
            from app.services.referral_service import get_pending_campaign

            pending = await get_pending_campaign(telegram_id)
            if pending and pending.get('campaign_slug'):
                campaign_slug = pending['campaign_slug']
                pending_campaign_consumed = True
                logger.info(
                    'Resolved campaign from Redis pending_campaign (cabinet)',
                    telegram_id=telegram_id,
                    campaign_slug=campaign_slug,
                )
        except Exception as e:
            logger.warning('Failed to check pending campaign', error=e)

    if not campaign_slug:
        return None
    try:
        # Вся логика привязки живёт в сервисе — она общая с ботовым /start и
        # с гостевой покупкой на лендинге. Сервис не бросает исключений.
        service = AdvertisingCampaignService()
        result = await service.attribute_campaign(db, user, campaign_slug)
        if result is None:
            return None

        return CampaignBonusInfo(
            campaign_name=result.campaign_name or campaign_slug,
            bonus_type=result.bonus_type or 'none',
            balance_kopeks=result.balance_kopeks,
            subscription_days=result.subscription_days,
            tariff_name=result.tariff_name,
        )
    finally:
        # Clear Redis pending_campaign whenever we consumed it. Done regardless
        # of success — if processing failed (already applied, race, exception),
        # we don't want to keep retrying on every subsequent login.
        if pending_campaign_consumed and telegram_id:
            try:
                from app.services.referral_service import clear_pending_campaign

                await clear_pending_campaign(telegram_id)
            except Exception:
                pass


async def _process_referral_code(
    db: AsyncSession,
    user: User,
    referral_code: str | None,
    *,
    is_new_user: bool = False,
) -> None:
    """Process referral for a newly created user. Never raises.

    Only applies to new users (is_new_user=True). Existing users cannot be
    assigned a referrer — same logic as the bot /start handler.

    Handles two cases:
    - referred_by_id already set by create_user() → fire registration event
    - referred_by_id not set (resolution failed earlier) → resolve, set, fire
    """
    if not referral_code or not is_new_user:
        return
    try:
        from app.bot_factory import create_bot

        # Lock user row to prevent concurrent referral application (TOCTOU race)
        await db.execute(select(User).where(User.id == user.id).with_for_update())
        await db.refresh(user)

        # Case 1: referred_by_id already set by create_user() — just fire the event
        if user.referred_by_id:
            async with create_bot() as bot:
                await process_referral_registration(db, user.id, user.referred_by_id, bot=bot)
            logger.info(
                'Referral registration processed for pre-set referrer',
                user_id=user.id,
                referrer_id=user.referred_by_id,
            )
            return

        # Case 2: referred_by_id not set — resolve referral code and set it
        referrer = await get_user_by_referral_code(db, referral_code)
        if not referrer:
            return
        if referrer.id == user.id:
            return
        if referrer.email and user.email and referrer.email.lower() == user.email.lower():
            return
        user.referred_by_id = referrer.id
        await db.flush()

        async with create_bot() as bot:
            await process_referral_registration(db, user.id, referrer.id, bot=bot)
        logger.info('Referral applied from code', user_id=user.id, referrer_id=referrer.id, referral_code=referral_code)
    except Exception as e:
        logger.error('Failed to process referral code', error=e, referral_code=referral_code)


#: Писем подтверждения в час на один аккаунт (кнопка «Отправить ещё раз» в кабинете).
_ACCOUNT_RESEND_PER_HOUR = 5

_LOGIN_REQUIRED_TO_VERIFY_DETAIL = {
    'code': 'login_required_to_verify',
    'message': (
        'This account also signs in with Telegram or a social login. '
        'Sign in to it that way, then open the confirmation link again.'
    ),
}

_EMAIL_CHANGE_LOGIN_REQUIRED_DETAIL = {
    'code': 'login_required_to_verify',
    'message': 'Sign in with Telegram or a linked social login to change the email of this account.',
}


def _has_other_login_methods(user: User) -> bool:
    """У аккаунта есть вход помимо почты: Telegram или соцсеть."""
    return bool(set(compute_auth_methods(user)) - {'email'})


def _require_identity_session_for_email_proof(user: User, session_method: object) -> None:
    """Адрес аккаунта с Telegram или соцсетью подтверждается только из входа через них.

    Вход по почте и паролю или автовход у такого аккаунта мог открыть тот, кто
    аккаунтом не владеет: пароль задаётся сбросом по ссылке из ящика.
    """
    if _has_other_login_methods(user) and session_method not in IDENTITY_AUTH_METHODS:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_EMAIL_CHANGE_LOGIN_REQUIRED_DETAIL)


def _rests_on_unproven_email(user: User) -> bool:
    """Аккаунт входит только по email, и владение адресом не подтверждено.

    Такому аккаунту не положено то, что выдаётся за регистрацию: бонус кампании и
    реферальная регистрация. Вход через Telegram или OAuth сам по себе личность, и
    аккаунты с ним под это правило не попадают.
    """
    if has_proven_email(user):
        return False
    return set(compute_auth_methods(user)) <= {'email'}


async def _complete_email_referral_registration(db: AsyncSession, user: User) -> None:
    """Реферальная регистрация email-аккаунта, отложенная до подтверждения адреса.

    Регистрация по email только записывает пригласившего в ``referred_by_id``, а
    награды за регистрацию, реферальный конкурс и уведомление пригласившему ждут
    подтверждения ящика. ``process_referral_registration`` сама не повторяется: её
    след — строка ``referral_registration_pending`` под частичным уникальным индексом,
    поэтому повторное подтверждение второй раз ничего не выдаст. Never raises.
    """
    user_id = referrer_id = None
    try:
        user_id = user.id
        referrer_id = user.referred_by_id
        # Telegram- и OAuth-аккаунт проходит реферальную регистрацию при первом входе.
        if not referrer_id or user.auth_type != 'email' or not has_proven_email(user):
            return

        from app.bot_factory import create_bot

        async with create_bot() as bot:
            await process_referral_registration(db, user_id, referrer_id, bot=bot)
        await db.commit()
        logger.info(
            'Referral registration completed after email verification', user_id=user_id, referrer_id=referrer_id
        )
    except Exception as error:
        logger.error(
            'Failed to complete referral registration after email verification',
            user_id=user_id,
            referrer_id=referrer_id,
            error=error,
        )


async def _complete_email_proof(
    db: AsyncSession,
    user: User,
    *,
    campaign_slug: str | None = None,
) -> CampaignBonusInfo | None:
    """Выдаёт то, что ждало подтверждения адреса. Общая для всех способов подтверждения.

    Подтверждением считается письмо (ссылка из /email/verify или сброс пароля) и вход
    через Google/Discord с тем же адресом. После него аккаунт получает подписку из
    панели с этим email, бонус кампании, сохранённый при регистрации, и отложенную
    реферальную регистрацию. Повторный вызов ничего не выдаёт второй раз: кампания
    засчитывается один раз на пользователя, реферальную регистрацию защищает её
    строка-маркер, а аккаунт панели, уже закреплённый за кем-то, не забирается.

    Объект пользователя после вызова снова читаем. Возвращает бонус кампании, если он
    выдан сейчас. Never raises.
    """
    user_id = None
    bonus = None
    try:
        user_id = user.id
        if not has_proven_email(user):
            return None

        await _sync_subscription_from_panel_by_email(db, user)

        pending_slug = user.pending_campaign_slug
        bonus = await _process_campaign_bonus(db, user, campaign_slug or pending_slug)
        if pending_slug:
            user.pending_campaign_slug = None
            await db.commit()

        # Последним: при гонке реферальная регистрация откатывает сессию.
        await _complete_email_referral_registration(db, user)
        await db.refresh(user)
    except Exception as error:
        logger.error('Failed to complete the steps that wait for email confirmation', user_id=user_id, error=error)
        try:
            await db.rollback()
            await db.refresh(user)
        except Exception:
            # Соединение уже потеряно: бонус не критичен для входа.
            pass
    return bonus


async def _issue_verification_email(
    db: AsyncSession,
    user: User,
    *,
    language: str,
    username: str | None,
) -> bool:
    """Выдаёт новый токен подтверждения и отправляет письмо со ссылкой.

    Токен записывается всегда — даже когда письмо отправить нечем: иначе старая
    ссылка продолжала бы работать после запроса новой. Возвращает False, если
    письмо не ушло (верификация выключена или SMTP не настроен); решать, что при
    этом ответить пользователю, — дело вызывающей ручки: одна вправе сказать
    прямо, другая обязана молчать, чтобы не выдать чужой адрес.
    """
    user.email_verification_token = generate_verification_token()
    user.email_verification_expires = get_verification_expires_at()
    await db.commit()

    if not settings.is_cabinet_email_verification_enabled() or not email_service.is_configured():
        return False

    verification_url = f'{settings.CABINET_URL}/verify-email'
    expire_hours = settings.get_cabinet_email_verification_expire_hours()
    override = await get_rendered_override(
        'email_verification',
        language,
        context={
            'username': username or '',
            'email': user.email,
            'verification_url': f'{verification_url}?token={user.email_verification_token}',
            'expire_hours': str(expire_hours),
        },
        db=db,
        required_vars=['verification_url'],
    )
    custom_subject, custom_body = override or (None, None)

    # smtplib блокирующий — уводим в поток, иначе встаёт весь event loop.
    await asyncio.to_thread(
        email_service.send_verification_email,
        to_email=user.email,
        verification_token=user.email_verification_token,
        verification_url=verification_url,
        username=username,
        language=language,
        custom_subject=custom_subject,
        custom_body_html=custom_body,
    )
    return True


async def _sync_subscription_from_panel_by_email(db: AsyncSession, user: User) -> None:
    """
    Check if user has subscription in RemnaWave panel by email and sync it.
    Called after email verification to import existing subscriptions.

    Подписку из панели привязываем только к подтверждённому email (``has_proven_email``):
    адрес, отмеченный без проверки (выключенная верификация, VK, Yandex), — не повод
    отдать аккаунт панели с тем же email.
    """
    if not user.email:
        return
    if not has_proven_email(user):
        logger.info(
            'Panel subscription lookup by email skipped: email ownership is not confirmed',
            user_id=user.id,
            email_verification_source=user.email_verification_source,
        )
        return

    user_email = user.email  # Save before try block — ORM access may fail after rollback

    try:
        from app.services.remnawave_service import RemnaWaveService

        service = RemnaWaveService()
        if not service.is_configured:
            return

        async with service.get_api_client() as api:
            # Try to find user by email in panel.
            # 3.0.0 удалил GET /api/users/by-email — поиск живёт фильтром стрима.
            panel_users = await api.find_users_by_email(user.email)

            if not panel_users:
                logger.debug('No subscription found in panel for email', email=user.email)
                return

            from app.database.crud.subscription import get_subscription_by_user_id
            from app.database.models import Subscription
            from app.services.panel_sync import find_foreign_panel_owner

            multi_tariff = settings.is_multi_tariff_enabled()
            own_subscriptions = (
                (await db.execute(select(Subscription).where(Subscription.user_id == user.id))).scalars().all()
            )
            held_panel_ids = {sub.remnawave_id for sub in own_subscriptions if sub.remnawave_id}

            if not multi_tariff and (user.remnawave_id or held_panel_ids):
                # Аккаунт панели у пользователя уже есть: по почте его не заменяем.
                logger.info(
                    'Panel subscription lookup by email skipped: the user already has a panel account',
                    user_id=user.id,
                )
                return

            candidates = []
            for panel_user in panel_users:
                if panel_user.id in held_panel_ids:
                    continue
                # Аккаунт уже закреплён за другим человеком — не забираем. Раньше в
                # одиночном режиме смотрели только users.remnawave_id и пропускали
                # аккаунт, который держит строка подписки второй записи того же
                # человека (#3245): вход по почте забирал себе чужую оплату.
                owner = await find_foreign_panel_owner(db, user, None, panel_user.id, multi_tariff=multi_tariff)
                if owner is not None and owner.user_id != user.id:
                    logger.warning(
                        'Panel user already belongs to another bot user, skipping',
                        email=user.email,
                        panel_user_id=panel_user.id,
                        existing_owner_id=owner.user_id,
                        existing_owner_subscription_id=owner.subscription_id,
                    )
                    continue
                candidates.append(panel_user)

            if not candidates:
                return

            # В мультитарифе каждый свободный аккаунт панели — отдельная подписка. В
            # одиночном режиме подписка одна: берём аккаунт с самой поздней датой
            # окончания, при равенстве — с меньшим id.
            if multi_tariff:
                panel_users_to_sync = candidates
            else:
                far_past = datetime.min.replace(tzinfo=UTC)
                panel_users_to_sync = [
                    max(
                        candidates,
                        key=lambda candidate: (read_panel_user(candidate).expire_at or far_past, -candidate.id),
                    )
                ]

            for panel_user in panel_users_to_sync:
                logger.info('Syncing panel subscription for email', email=user.email, panel_user_id=panel_user.id)

                # Link user to panel (only in single-tariff mode)
                if not multi_tariff:
                    user.remnawave_id = panel_user.id

                # В мультитарифе занятые аккаунты отсеяны выше — подписка всегда новая.
                existing_sub = None if multi_tariff else await get_subscription_by_user_id(db, user.id)

                snapshot = read_panel_user(panel_user)
                current_time = datetime.now(UTC)
                expire_at = snapshot.expire_at or current_time
                connected_squads = list(snapshot.squads)
                traffic_limit_gb = snapshot.traffic_limit_gb or 0
                traffic_used_gb = snapshot.traffic_used_gb or 0
                device_limit = coerce_panel_device_limit(panel_user.hwid_device_limit, default=0)

                if existing_sub:
                    # Признак грейса — из базы после снимка панели: объект мог
                    # прийти из сессии раньше, а грейс — открыться между ними.
                    await db.refresh(existing_sub, list(GRACE_MARKER_FIELDS))
                    # Вход по почте усыновляет уже существующий аккаунт панели:
                    # здесь панель — источник истины целиком, включая лимиты.
                    project_onto_subscription(
                        existing_sub,
                        snapshot,
                        policy=ADMIN_PULL,
                        now=current_time,
                    )
                    existing_sub.is_trial = False
                    await link_subscription_panel_identity(db, existing_sub, panel_user.id)
                    logger.info(
                        'Updated subscription for email user',
                        email=user.email,
                        panel_user_id=panel_user.id,
                    )
                else:
                    from app.database.crud.subscription import generate_unique_short_id

                    _short_id = await generate_unique_short_id(db)
                    new_sub = Subscription(
                        user_id=user.id,
                        start_date=current_time,
                        end_date=expire_at,
                        traffic_limit_gb=traffic_limit_gb,
                        traffic_used_gb=traffic_used_gb,
                        status=panel_status_for_new_subscription(snapshot, now=current_time),
                        is_trial=False,
                        remnawave_short_id=_short_id,
                        remnawave_short_uuid=panel_user.short_uuid,
                        subscription_url=panel_user.subscription_url,
                        subscription_crypto_link=panel_user.happ_crypto_link,
                        connected_squads=connected_squads,
                        device_limit=device_limit,
                    )
                    db.add(new_sub)
                    await db.flush()
                    # Аккаунт панели — у подписки в любом режиме: устройства и трафик
                    # по подписке читают строго её id.
                    await link_subscription_panel_identity(db, new_sub, panel_user.id)
                    logger.info(
                        'Created subscription for email user',
                        email=user.email,
                        panel_user_id=panel_user.id,
                    )

            await db.commit()

    except Exception as e:
        logger.warning('Failed to sync subscription from panel for', email=user_email, error=e)
        await db.rollback()
        # Refresh user after rollback — object is expired and lazy loads fail in async
        await db.refresh(user)


@router.post('/telegram', response_model=AuthResponse)
async def auth_telegram(
    request: TelegramAuthRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Authenticate using Telegram WebApp initData.

    This endpoint validates the initData from Telegram WebApp and returns
    JWT tokens for authenticated access.
    """
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'telegram_initdata', limit=10, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )
    # initData is a bearer credential here: a leaked value must not open sessions for weeks.
    user_data = validate_telegram_init_data(request.init_data, max_age_seconds=LOGIN_INIT_DATA_MAX_AGE_SECONDS)

    if not user_data:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired Telegram authentication data',
        )

    telegram_id = user_data.get('id')
    if not telegram_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Missing Telegram user ID',
        )

    user = await get_user_by_telegram_id(db, telegram_id)
    access_decision = await _gate_cabinet_identity(
        db,
        channel=RegistrationChannel.CABINET_TELEGRAM_INIT_DATA,
        user=user,
        telegram_id=telegram_id,
        verified_admin=settings.is_admin(telegram_id),
    )

    # Get user data from initData
    tg_username = user_data.get('username')
    # Sanitized like AuthMiddleware does for the bot, so the stored name never holds live markup.
    tg_first_name = sanitize_telegram_name(user_data.get('first_name'))
    tg_last_name = sanitize_telegram_name(user_data.get('last_name'))
    tg_language = user_data.get('language_code', 'ru')

    # Resolve referral code to referrer ID for new users
    referrer_id = None
    if request.referral_code and not user:
        try:
            referrer = await get_user_by_referral_code(db, request.referral_code)
            if referrer:
                # Self-referral protection by telegram_id (user doesn't exist yet, can't compare user.id)
                if referrer.telegram_id and referrer.telegram_id == telegram_id:
                    logger.warning(
                        'Self-referral attempt blocked via telegram_id',
                        telegram_id=telegram_id,
                        referral_code=request.referral_code,
                    )
                else:
                    referrer_id = referrer.id
        except Exception as e:
            logger.warning('Failed to resolve referral code', referral_code=request.referral_code, error=e)

    # Fallback: check Redis for pending referral from /start (user opened cabinet before completing bot registration)
    if not referrer_id and not user and telegram_id:
        try:
            from app.services.referral_service import get_pending_referral

            pending = await get_pending_referral(telegram_id)
            if pending and pending.get('referrer_id'):
                referrer_id = pending['referrer_id']
                logger.info(
                    'Resolved referral from Redis pending_referral (cabinet)',
                    telegram_id=telegram_id,
                    referrer_id=referrer_id,
                )
        except Exception as e:
            logger.warning('Failed to check pending referral', error=e)

    is_new_user = not user
    consent_documents: list[str] = []
    if not user:
        # Согласие проверяем ДО создания: иначе аккаунт уже есть, а галочки нет.
        consent_documents = await _require_legal_consent(
            db, accepted=request.accepted_legal_documents, language=tg_language or 'ru'
        )
        # Новый пользователь из initData — либо фантом с лендинга под этим ником
        logger.info('Creating new user from cabinet (initData): telegram_id', telegram_id=telegram_id)
        user = await _create_or_claim_telegram_user(
            db,
            telegram_id=telegram_id,
            username=tg_username,
            first_name=tg_first_name,
            last_name=tg_last_name,
            language=tg_language,
            referred_by_id=referrer_id,
            source='cabinet_telegram',
        )
        await legal_consent_service.record_consent(
            db, user, consent_documents, source='cabinet_telegram', ip_address=client_ip
        )
    else:
        # Update user info from initData (like bot middleware does)
        updated = False
        if tg_username and tg_username != user.username:
            user.username = tg_username
            updated = True
        if tg_first_name and tg_first_name != user.first_name:
            user.first_name = tg_first_name
            updated = True
        if tg_last_name and tg_last_name != user.last_name:
            user.last_name = tg_last_name
            updated = True
        if updated:
            logger.info('User profile updated from initData', user_id=user.id)

    await _recover_cabinet_user_after_gate(db, user, access_decision, source='cabinet_telegram_login')

    # Update last login
    user.cabinet_last_login = datetime.now(UTC)
    await db.commit()

    response = await _create_auth_response(user, db, auth_method='telegram')

    # Store refresh token
    await _store_refresh_token(db, user.id, response.refresh_token)

    # Process referral code (only for new users — existing users cannot be assigned a referrer)
    await _process_referral_code(db, user, request.referral_code, is_new_user=is_new_user)

    # Race-resilience: an existing user whose miniapp opened BEFORE
    # the bot's /start handler finished processing may still have
    # referred_by_id=None despite the user clicking the referral link.
    # The pending_referral Redis key the cabinet checked above was
    # not yet written at that moment. Now that /start has had a chance
    # to run, the key may exist — try the eager attach helper. It
    # idempotently no-ops when referred_by_id is already set, and
    # otherwise reads Redis pending_referral + attaches + fires the
    # registration event exactly once.
    #
    # SECURITY: do NOT pass `request.referral_code` here. The cabinet
    # request body is fully client-controlled, and accepting it for
    # the retroactive branch would let any user POST an arbitrary
    # referrer code and self-attach it to their orphan (no-referrer)
    # account — monetizing the multi-account self-referral attack.
    # The Redis pending_referral key is provably written by the bot
    # itself (only after validating the ref-link click maps to THIS
    # telegram_id), so it's the only trusted retroactive source.
    if not is_new_user:
        from app.services.referral_service import attach_referrer_if_missing

        await attach_referrer_if_missing(
            db,
            user,
            referral_code=None,
            source='cabinet_telegram_retroactive',
        )

    # Clear Redis pending referral after successful user creation with referral
    if referrer_id:
        try:
            from app.services.referral_service import clear_pending_referral

            await clear_pending_referral(telegram_id)
        except Exception:
            pass

    # Process campaign bonus.
    # Pass telegram_id so the function can fall back to Redis pending_campaign
    # if the user came via /start <campaign> in the bot but completed
    # registration in the WebApp without an explicit campaign_slug.
    response.campaign_bonus = await _process_campaign_bonus(db, user, request.campaign_slug, telegram_id=telegram_id)
    if response.campaign_bonus:
        response.user = _user_to_response(user)

    return response


# Поля, которые подписывает сам Telegram Login Widget. Подпись проверяем только по ним:
# свои поля запроса (campaign_slug, referral_code, accepted_legal_documents, …) в
# data-check-string ломали хэш — вход с экрана согласия падал с «Invalid or expired».
_TELEGRAM_WIDGET_SIGNED_FIELDS = frozenset(
    {'id', 'first_name', 'last_name', 'username', 'photo_url', 'auth_date', 'hash'}
)


def _telegram_widget_signed_data(request: TelegramWidgetAuthRequest) -> dict:
    return request.model_dump(include=set(_TELEGRAM_WIDGET_SIGNED_FIELDS))


@router.post('/telegram/widget', response_model=AuthResponse)
async def auth_telegram_widget(
    request: TelegramWidgetAuthRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Authenticate using Telegram Login Widget data.

    This endpoint validates data from Telegram Login Widget and returns
    JWT tokens for authenticated access.
    """
    # Rate limit
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'telegram_widget', limit=10, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )

    widget_data = _telegram_widget_signed_data(request)

    # Login Widget auth is fresh per click (24h is already very generous).
    if not validate_telegram_login_widget(widget_data, max_age_seconds=86400):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired Telegram authentication data',
        )
    # Одноразовость payload гасится ниже, после гейта согласия — см. _consume_widget_payload.

    user = await get_user_by_telegram_id(db, request.id)
    access_decision = await _gate_cabinet_identity(
        db,
        channel=RegistrationChannel.CABINET_TELEGRAM_WIDGET,
        user=user,
        telegram_id=request.id,
        verified_admin=settings.is_admin(request.id),
    )

    # Resolve referral code to referrer ID for new users.
    # Order: explicit request.referral_code, then Redis pending_referral
    # written by /start ref_XYZ. The Redis fallback used to be missing
    # from this widget endpoint (initData endpoint had it, widget didn't),
    # so users who hit /start ref_XYZ then logged in via Telegram Login
    # Widget were silently losing attribution.
    referrer_id = None
    if not user:
        if request.referral_code:
            try:
                referrer = await get_user_by_referral_code(db, request.referral_code)
                if referrer:
                    # Self-referral protection by telegram_id (user doesn't exist yet, can't compare user.id)
                    if referrer.telegram_id and referrer.telegram_id == request.id:
                        logger.warning(
                            'Self-referral attempt blocked via telegram_id',
                            telegram_id=request.id,
                            referral_code=request.referral_code,
                        )
                    else:
                        referrer_id = referrer.id
            except Exception as e:
                logger.warning('Failed to resolve referral code', referral_code=request.referral_code, error=e)

        if not referrer_id and request.id:
            try:
                from app.services.referral_service import get_pending_referral

                pending = await get_pending_referral(request.id)
                if pending and pending.get('referrer_id'):
                    referrer_id = pending['referrer_id']
                    logger.info(
                        'Resolved referral from Redis pending_referral (widget)',
                        telegram_id=request.id,
                        referrer_id=referrer_id,
                    )
            except Exception as e:
                logger.warning('Failed to check pending referral (widget)', error=e)

    is_new_user = not user
    consent_documents: list[str] = []
    if is_new_user:
        # Согласие проверяем ДО того, как погасить payload: 428 просит повторить запрос с ним же.
        consent_documents = await _require_legal_consent(db, accepted=request.accepted_legal_documents, language='ru')
    await _consume_widget_payload(widget_data)
    if is_new_user:
        # Новый пользователь из виджета — либо фантом с лендинга под этим ником
        logger.info(
            'Creating new user from cabinet: telegram_id=, username', request_id=request.id, username=request.username
        )
        user = await _create_or_claim_telegram_user(
            db,
            telegram_id=request.id,
            username=request.username,
            first_name=request.first_name,
            last_name=request.last_name,
            language='ru',
            referred_by_id=referrer_id,
            source='cabinet_telegram_widget',
        )
        await legal_consent_service.record_consent(
            db, user, consent_documents, source='cabinet_telegram_widget', ip_address=client_ip
        )

    await _recover_cabinet_user_after_gate(db, user, access_decision, source='cabinet_telegram_widget_login')

    # Update user info from widget data
    if request.username and request.username != user.username:
        user.username = request.username
    widget_first_name = sanitize_telegram_name(request.first_name)
    widget_last_name = sanitize_telegram_name(request.last_name)
    if widget_first_name and widget_first_name != user.first_name:
        user.first_name = widget_first_name
    if widget_last_name != user.last_name:
        user.last_name = widget_last_name

    user.cabinet_last_login = datetime.now(UTC)
    await db.commit()

    response = await _create_auth_response(user, db, auth_method='telegram')
    await _store_refresh_token(db, user.id, response.refresh_token)

    # Process referral code (only for new users — existing users cannot be assigned a referrer)
    await _process_referral_code(db, user, request.referral_code, is_new_user=is_new_user)

    # Race-resilience: existing users whose miniapp opened before the
    # bot's /start finished may still be missing the referrer. The
    # Redis pending_referral is the only TRUSTED source for retroactive
    # attach (request.referral_code is client-controlled — see security
    # comment in /telegram above).
    if not is_new_user:
        from app.services.referral_service import attach_referrer_if_missing

        await attach_referrer_if_missing(
            db,
            user,
            referral_code=None,
            source='cabinet_widget_retroactive',
        )

    # Clear Redis pending referral after successful registration
    if referrer_id and request.id:
        try:
            from app.services.referral_service import clear_pending_referral

            await clear_pending_referral(request.id)
        except Exception:
            pass

    # Process campaign bonus (pending_campaign Redis fallback for Telegram Login Widget)
    response.campaign_bonus = await _process_campaign_bonus(db, user, request.campaign_slug, telegram_id=request.id)
    if response.campaign_bonus:
        response.user = _user_to_response(user)

    return response


@router.post('/telegram/oidc', response_model=AuthResponse)
async def auth_telegram_oidc(
    request: TelegramOIDCAuthRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Authenticate using Telegram OIDC id_token (popup flow).

    The frontend uses Telegram.Login.init() popup which returns an id_token.
    We validate it via JWKS and create/login the user.
    """
    # Rate limit
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'telegram_oidc', limit=10, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )

    # Check OIDC enabled from DB first, fallback to env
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

    claims = await validate_telegram_oidc_token(
        request.id_token,
        oidc_client_id,
    )
    if not claims:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired Telegram OIDC token',
        )

    # Replay detection гасит id_token ниже, после гейта согласия — см. _consume_oidc_token.

    # Extract user info from OIDC claims
    try:
        telegram_id = int(claims.get('id', claims.get('sub', 0)))
    except (ValueError, TypeError) as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid user ID in OIDC claims',
        ) from e
    if not telegram_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Missing user ID in OIDC claims',
        )

    first_name = claims.get('name', claims.get('given_name', ''))
    username = claims.get('preferred_username')
    last_name = claims.get('family_name')
    language = claims.get('locale', 'ru')[:2] if claims.get('locale') else 'ru'

    user = await get_user_by_telegram_id(db, telegram_id)
    access_decision = await _gate_cabinet_identity(
        db,
        channel=RegistrationChannel.CABINET_TELEGRAM_OIDC,
        user=user,
        telegram_id=telegram_id,
        verified_admin=settings.is_admin(telegram_id),
    )

    # Resolve referral code for new users.
    # Order: explicit request.referral_code, then Redis pending_referral
    # written by /start ref_XYZ. The Redis fallback was previously
    # missing from this OIDC endpoint — users who hit /start ref_XYZ
    # then logged in via the cabinet's OIDC flow lost attribution.
    referrer_id = None
    if not user:
        if request.referral_code:
            try:
                referrer = await get_user_by_referral_code(db, request.referral_code)
                if referrer:
                    # Self-referral protection by telegram_id (user doesn't exist yet, can't compare user.id)
                    if referrer.telegram_id and referrer.telegram_id == telegram_id:
                        logger.warning(
                            'Self-referral attempt blocked via telegram_id',
                            telegram_id=telegram_id,
                            referral_code=request.referral_code,
                        )
                    else:
                        referrer_id = referrer.id
            except Exception as e:
                logger.warning('Failed to resolve referral code', referral_code=request.referral_code, error=e)

        if not referrer_id and telegram_id:
            try:
                from app.services.referral_service import get_pending_referral

                pending = await get_pending_referral(telegram_id)
                if pending and pending.get('referrer_id'):
                    referrer_id = pending['referrer_id']
                    logger.info(
                        'Resolved referral from Redis pending_referral (oidc)',
                        telegram_id=telegram_id,
                        referrer_id=referrer_id,
                    )
            except Exception as e:
                logger.warning('Failed to check pending referral (oidc)', error=e)

    is_new_user = not user
    consent_documents: list[str] = []
    if is_new_user:
        # Согласие проверяем ДО того, как погасить id_token: 428 просит повторить запрос с ним же.
        consent_documents = await _require_legal_consent(
            db, accepted=request.accepted_legal_documents, language=language or 'ru'
        )
    await _consume_oidc_token(request.id_token, claims)
    if is_new_user:
        logger.info('Creating new user from cabinet OIDC', telegram_id=telegram_id, username=username)
        user = await _create_or_claim_telegram_user(
            db,
            telegram_id=telegram_id,
            username=username,
            first_name=first_name,
            last_name=last_name,
            language=language,
            referred_by_id=referrer_id,
            source='cabinet_telegram_oidc',
        )
        await legal_consent_service.record_consent(
            db, user, consent_documents, source='cabinet_telegram_oidc', ip_address=client_ip
        )

    await _recover_cabinet_user_after_gate(db, user, access_decision, source='cabinet_telegram_oidc_login')

    # Update user info from OIDC claims
    if username and username != user.username:
        user.username = username
    # NOTE: не обновляем first_name/last_name из OIDC
    # Telegram OIDC возвращает только поле name как полное имя без разделения на first/last
    # Имя правильно заполняется через middleware при обычном использовании бота

    user.cabinet_last_login = datetime.now(UTC)
    await db.commit()

    response = await _create_auth_response(user, db, auth_method='telegram')
    await _store_refresh_token(db, user.id, response.refresh_token)

    # Process referral code (only for new users — existing users cannot be assigned a referrer)
    await _process_referral_code(db, user, request.referral_code, is_new_user=is_new_user)

    # Race-resilience: an existing user whose miniapp opened before the
    # bot's /start finished may still have referred_by_id=None. The
    # Redis pending_referral is the only TRUSTED source for retroactive
    # attach (request.referral_code is client-controlled — see security
    # comment in /telegram above).
    if not is_new_user:
        from app.services.referral_service import attach_referrer_if_missing

        await attach_referrer_if_missing(
            db,
            user,
            referral_code=None,
            source='cabinet_oidc_retroactive',
        )

    # Clear Redis pending referral after successful registration
    if referrer_id and telegram_id:
        try:
            from app.services.referral_service import clear_pending_referral

            await clear_pending_referral(telegram_id)
        except Exception:
            pass

    # Process campaign bonus (pending_campaign Redis fallback for Telegram OIDC)
    response.campaign_bonus = await _process_campaign_bonus(db, user, request.campaign_slug, telegram_id=telegram_id)
    if response.campaign_bonus:
        response.user = _user_to_response(user)

    return response


@router.post('/email/register')
async def register_email(
    request: EmailRegisterRequest,
    raw_request: Request,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Register/link email to existing Telegram account.

    Requires valid JWT token from Telegram authentication.
    Sends verification email to the provided address.
    If the email belongs to another active user, offers account merge.
    """
    await require_email_auth_enabled(db)
    # Rate limit
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'email_register', limit=5, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )

    # Check if user already has a verified email — block before doing anything else
    if user.email and user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='You already have a verified email',
        )

    # Check for disposable email
    if disposable_email_service.is_disposable(request.email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Disposable email addresses are not allowed',
        )

    # SECURITY: never let registration/linking bind an ADMIN_EMAILS address. Admin
    # authority is keyed off email_verified alone (config.is_admin / get_current_admin_user),
    # so with email verification disabled this would be a no-proof superadmin grant.
    # Mirrors the /email/change guard.
    email_lower = (request.email or '').strip().lower()
    if email_lower and is_admin_contact_email(email_lower):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This email address cannot be linked to your account.',
        )

    # Check if email already exists (case-insensitive, exclude deleted users)
    existing_result = await db.execute(
        select(User).where(
            func.lower(User.email) == email_lower,
            User.status != UserStatus.DELETED.value,
        )
    )
    existing_email_user = existing_result.scalar_one_or_none()
    if existing_email_user:
        if existing_email_user.id == user.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='This email is already linked to your account',
            )
        # SECURITY — account-takeover prevention. Merging absorbs the existing
        # account (its subscription, balance, email) into the caller's account
        # and issues a session for the result. The OAuth and Telegram link flows
        # only mint a merge token AFTER the caller has PROVEN control of the other
        # identity (completing the provider auth / validating signed init data).
        # The email flow has no such proof, so we require control of the existing
        # account's INBOX: mail a one-time code to it; the caller confirms it via
        # /email/merge/verify, and only then is a merge token minted. Without
        # this, anyone who merely knows a victim's email could take over their
        # account. Works for password-less (OAuth-only) accounts too.
        if not email_service.is_configured():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail='Email service is not configured; cannot verify the existing account',
            )
        merge_code = generate_email_change_code()
        await store_email_merge_otp(user.id, existing_email_user.id, email_lower, merge_code)
        lang = user.language or 'ru'
        expire_minutes = settings.get_cabinet_email_change_code_expire_minutes()
        override = await get_rendered_override(
            'email_change_code',
            lang,
            context={
                'username': user.first_name or '',
                'email': email_lower,
                'code': merge_code,
                'expire_minutes': str(expire_minutes),
            },
            db=db,
            required_vars=['code'],
        )
        custom_subject, custom_body = override or (None, None)
        await asyncio.to_thread(
            email_service.send_email_change_code,
            to_email=email_lower,
            code=merge_code,
            username=user.first_name,
            language=lang,
            custom_subject=custom_subject,
            custom_body_html=custom_body,
        )
        logger.info(
            'Email register conflict: merge confirmation code sent to existing account',
            current_user_id=user.id,
            existing_user_id=existing_email_user.id,
        )
        return {
            'message': 'A confirmation code was sent to that email address.',
            'merge_required': True,
            'merge_verification': 'email_code',
            'merge_token': None,
        }

    # Письмо с подтверждением отправить нечем — адрес остался бы неподтверждённым навсегда.
    if settings.is_cabinet_email_verification_enabled() and not email_service.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Email service is not configured',
        )

    # Update user
    user.email = request.email
    user.password_hash = await hash_password_async(request.password)
    # Новый адрес ещё ничем не подтверждён: прежний источник проверки к нему не относится.
    user.email_verification_source = None
    user.password_reset_token = None
    user.password_reset_expires = None

    if not settings.is_cabinet_email_verification_enabled():
        # Верификация отключена — помечаем email как verified, но без источника проверки:
        # входить по нему можно, а подписку из панели и бонусы адрес не даёт.
        user.email_verified = True
        user.email_verified_at = datetime.now(UTC)
        # Ссылка подтверждения, выданная для прежнего адреса, к новому не относится.
        user.email_verification_token = None
        user.email_verification_expires = None
        await db.commit()
    else:
        # Generate verification token
        verification_token = generate_verification_token()
        verification_expires = get_verification_expires_at()

        user.email_verified = False
        user.email_verification_token = verification_token
        user.email_verification_expires = verification_expires
        await db.commit()

        # Send verification email asynchronously (smtplib is blocking)
        if email_service.is_configured():
            cabinet_url = settings.CABINET_URL
            verification_url = f'{cabinet_url}/verify-email'
            lang = user.language or 'ru'
            full_url = f'{verification_url}?token={verification_token}'
            expire_hours = settings.get_cabinet_email_verification_expire_hours()

            # Check for admin template override
            override = await get_rendered_override(
                'email_verification',
                lang,
                context={
                    'username': user.first_name or '',
                    'email': request.email,
                    'verification_url': full_url,
                    'expire_hours': str(expire_hours),
                },
                db=db,
                required_vars=['verification_url'],
            )
            custom_subject, custom_body = override or (None, None)

            await asyncio.to_thread(
                email_service.send_verification_email,
                to_email=request.email,
                verification_token=verification_token,
                verification_url=verification_url,
                username=user.first_name,
                language=lang,
                custom_subject=custom_subject,
                custom_body_html=custom_body,
            )

    return {
        'message': 'Email linked successfully'
        if not settings.is_cabinet_email_verification_enabled()
        else 'Verification email sent',
        'email': request.email,
    }


@router.post('/email/merge/verify')
async def verify_email_merge(
    request: EmailMergeVerifyRequest,
    raw_request: Request,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Confirm an email account merge with the code mailed to the existing account.

    Proves the caller controls that account's inbox, then mints the merge token
    (consumed at POST /cabinet/auth/merge/{token}).
    """
    await require_email_auth_enabled(db)
    # Rate-limit like the other OTP-verify endpoints (IP + per-account); on the
    # per-account cap, burn the pending merge so a brute force can't grind the
    # live code — the caller must restart (re-emailing the existing owner).
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'email_merge_verify', limit=5, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )
    if await RateLimitCache.is_ip_rate_limited(
        f'user:{user.id}', 'email_merge_verify', limit=5, window=900, fail_closed=True
    ):
        await clear_email_merge_otp(user.id)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many invalid attempts. Please start the merge again.',
        )

    pending = await get_email_merge_otp(user.id)
    if not pending:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='No pending account merge. Please start again.',
        )
    if not hmac.compare_digest(str(pending.get('code', '')), str(request.code)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid confirmation code',
        )

    # Re-validate the target still exists and still owns that email (it could have
    # been merged/deleted/changed in the meantime).
    secondary_user_id = int(pending['secondary_user_id'])
    pending_email = str(pending.get('email', ''))
    secondary = await get_user_by_id(db, secondary_user_id)
    if not secondary or secondary.id == user.id or (secondary.email or '').strip().lower() != pending_email:
        await clear_email_merge_otp(user.id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='That account is no longer available to merge.',
        )

    await clear_email_merge_otp(user.id)
    merge_token = await create_merge_token(
        primary_user_id=user.id,
        secondary_user_id=secondary_user_id,
        provider='email',
        provider_id=pending_email,
    )
    logger.info(
        'Email merge confirmed via code, token issued',
        current_user_id=user.id,
        existing_user_id=secondary_user_id,
    )
    return {
        'message': 'Account merge confirmed',
        'merge_required': True,
        'merge_token': merge_token,
    }


@router.post('/email/register/standalone', response_model=RegisterResponse)
async def register_email_standalone(
    request: EmailRegisterStandaloneRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Register new account with email and password.

    This endpoint creates a new user WITHOUT requiring Telegram authentication.
    An email verification link will be sent to confirm the email address.

    User must verify email before they can login.

    If TEST_EMAIL is configured, test email accounts are auto-verified.
    """
    await require_email_auth_enabled(db)
    client_ip = get_client_ip(raw_request)
    await enforce_email_registration_throttle(client_ip)
    email_access = await evaluate_public_registration(
        db,
        channel=RegistrationChannel.CABINET_EMAIL,
        existing_user=None,
        email=request.email,
        email_verified=False,
        verified_admin=False,
        start_parameter=request.referral_code or request.campaign_slug,
    )
    raise_for_registration_decision(email_access)

    # Check if this is a test email registration
    is_test_email = settings.is_test_email(request.email)

    if is_test_email:
        # Validate test email password
        if not settings.validate_test_email_password(request.email, request.password):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Invalid test email password',
            )
        logger.info('Test email registration', email=request.email)

    # Верификация включена, а письмо отправить нечем: войти без подтверждения нельзя,
    # и аккаунт навсегда остался бы неподтверждённым, заняв адрес. Отказываем до создания.
    if not is_test_email and settings.is_cabinet_email_verification_enabled() and not email_service.is_configured():
        logger.warning('Email registration refused: verification is enabled but SMTP is not configured')
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Email service is not configured',
        )

    # Check for disposable email
    if disposable_email_service.is_disposable(request.email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Disposable email addresses are not allowed',
        )

    # SECURITY: never let standalone registration claim an ADMIN_EMAILS address. With
    # email verification disabled this flow sets email_verified=True with no inbox proof,
    # and admin authority is keyed off email_verified — so an unverified ADMIN_EMAILS
    # registration would grant superadmin on first login. Mirrors the /email/change guard.
    email_lower = (request.email or '').strip().lower()
    if email_lower and is_admin_contact_email(email_lower):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This email address cannot be used for registration.',
        )

    # Проверить что email не занят (без учёта регистра)
    existing = await db.execute(select(User).where(func.lower(User.email) == email_lower))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='This email is already registered',
        )

    # ...и что это не другая запись того же ящика: «user+1@gmail.com» проходит
    # проверку выше, письма при этом уходят владельцу «user@gmail.com»
    alias_owner = await get_user_by_email_alias(db, request.email)
    if alias_owner:
        logger.info(
            'Registration blocked: email alias of an existing account',
            email=request.email,
            existing_user_id=alias_owner.id,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='This email is already registered',
        )

    # Хешировать пароль
    password_hash = await hash_password_async(request.password)

    # Найти реферера по коду (если указан)
    referrer = None
    if request.referral_code:
        referrer = await get_user_by_referral_code(db, request.referral_code)
        if referrer:
            # Защита от самореферала - нельзя регистрироваться по своему же коду
            if referrer.email and referrer.email.lower() == request.email.lower():
                logger.warning(
                    'Self-referral attempt blocked: email=, code',
                    email=request.email,
                    referral_code=request.referral_code,
                )
                referrer = None
            else:
                logger.info(
                    'Found referrer for email registration: referrer_id=, code',
                    referrer_id=referrer.id,
                    referral_code=request.referral_code,
                )

    # Согласие проверяем ДО создания: иначе аккаунт уже есть, а галочки нет.
    consent_documents = await _require_legal_consent(
        db, accepted=request.accepted_legal_documents, language=request.language or 'ru'
    )

    # Создать пользователя
    user = await create_user_by_email(
        db=db,
        email=request.email,
        password_hash=password_hash,
        first_name=request.first_name,
        language=request.language,
        referred_by_id=referrer.id if referrer else None,
    )
    await legal_consent_service.record_consent(
        db, user, consent_documents, source='cabinet_email', ip_address=client_ip
    )

    # Бонус кампании выдаётся после подтверждения email (/email/verify)
    if request.campaign_slug:
        user.pending_campaign_slug = request.campaign_slug

    # Подписку из панели с тем же email, бонус кампании и реферальную регистрацию
    # получает только подтверждённый адрес — всё это делает /email/verify. Пригласивший
    # уже записан в referred_by_id: комиссии с оплат реферала идут как обычно.
    if is_test_email or not settings.is_cabinet_email_verification_enabled():
        # Вход без подтверждения адреса. Источник проверки не ставим: владение ящиком
        # не доказано, поэтому ничего из перечисленного выше аккаунт не получает.
        user.email_verified = True
        user.email_verified_at = datetime.now(UTC)
        await db.commit()
        logger.info('Email marked verified without a check', email=request.email, user_id=user.id)
    else:
        await _issue_verification_email(
            db,
            user,
            language=user.language or request.language or 'ru',
            username=user.first_name or 'User',
        )

    # Для тестового email - сразу можно логиниться (уже verified)
    # Для обычного email - требуется верификация (если включена)
    verification_required = not is_test_email and settings.is_cabinet_email_verification_enabled()
    return RegisterResponse(
        message='Verification email sent. Please check your inbox.',
        email=request.email,
        requires_verification=verification_required,
    )


@router.post('/email/verify', response_model=AuthResponse)
async def verify_email(
    request: EmailVerifyRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
    session_user: User | None = Depends(get_optional_cabinet_user),
    session_method: str | None = Depends(current_cabinet_auth_method),
):
    """Verify email with token and return auth tokens.

    У аккаунта с другим способом входа (Telegram, соцсеть) адрес подтверждается
    только изнутри него: запрос должен прийти с входом этого аккаунта через
    Telegram или соцсеть, иначе 403 ``login_required_to_verify`` и ссылка остаётся
    действительной. Аккаунт, который входит только по почте, подтверждается
    ссылкой как раньше; если до этого им уже можно было пользоваться без
    подтверждения, он переходит к владельцу ящика.
    """
    await require_email_auth_enabled(db)
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'email_verify', limit=10, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )
    # Ссылка одноразовая: токен снимается одним UPDATE, и из нескольких запросов с
    # одной ссылкой дальше проходит только тот, чей UPDATE его снял.
    claimed = (
        await db.execute(
            update(User)
            .where(User.email_verification_token == request.token)
            .values(email_verification_token=None)
            .returning(User.id, User.email_verification_expires)
            .execution_options(synchronize_session=False)
        )
    ).first()

    if claimed is None:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid verification token',
        )

    user_id, token_expires = claimed
    if is_token_expired(token_expires):
        # Просроченную ссылку не гасим: повторное открытие снова скажет «истекла».
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Verification token has expired',
        )

    user = await lock_user_row(db, user_id)
    own_session = getattr(session_user, 'id', None) == user.id
    method = session_method if isinstance(session_method, str) else None

    if _has_other_login_methods(user) and not (own_session and method in IDENTITY_AUTH_METHODS):
        # Ссылка не гаснет: после входа в аккаунт её открывают снова.
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_LOGIN_REQUIRED_TO_VERIFY_DETAIL)

    first_proof = not has_proven_email(user)
    # Аккаунтом с этим адресом уже можно было пользоваться без подтверждения
    # (покупка на лендинге, выключенная верификация). Открыл ссылку не из него —
    # значит, это владелец ящика, и прежние входы ему не принадлежат.
    hand_over = first_proof and not own_session and bool(user.email_verified)
    if hand_over:
        await hand_over_to_email_owner(db, user)

    # Mark email as verified through cabinet OTP — trusted source for admin
    # escalation (юзер реально получил code на email и ввёл его).
    user.email_verified = True
    user.email_verified_at = datetime.now(UTC)
    user.email_verification_source = 'cabinet'
    user.email_verification_token = None
    user.email_verification_expires = None
    user.cabinet_last_login = datetime.now(UTC)

    await db.commit()
    if hand_over:
        logger.info('Account handed over to the confirmed email owner', user_id=user.id, path='verify')
        await rotate_subscription_links(db, user.id)

    # Return auth tokens so user is logged in after verification
    response = await _create_auth_response(user, db, auth_method=method if own_session and method else 'email')
    await _store_refresh_token(db, user.id, response.refresh_token)
    response.password_cleared = hand_over

    # Подписка из панели, бонус кампании (из запроса или сохранённый при регистрации)
    # и отложенная реферальная регистрация — один раз, при первом подтверждении.
    if first_proof:
        response.campaign_bonus = await _complete_email_proof(db, user, campaign_slug=request.campaign_slug)
    response.user = _user_to_response(user)

    return response


@router.post('/email/resend')
async def resend_verification(
    raw_request: Request,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Resend verification email."""
    await require_email_auth_enabled(db)
    if not user.email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='No email address to verify',
        )

    # Те же окна, что у кнопки на экране «Проверьте почту», и отдельно на аккаунт.
    await enforce_verification_resend_throttle(get_client_ip(raw_request), user.email)
    if await RateLimitCache.is_subject_rate_limited(
        f'user:{user.id}', 'email_resend_account', limit=_ACCOUNT_RESEND_PER_HOUR, window=3600, fail_closed=True
    ):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '3600'},
        )

    # Адрес, отмеченный без письма (выключенная верификация, VK, Yandex, покупка на
    # лендинге), подтвердить можно и позже: до этого он не даёт того, что выдаётся
    # подтверждённой почте.
    if has_proven_email(user):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Email is already verified',
        )

    sent = await _issue_verification_email(db, user, language=user.language or 'ru', username=user.first_name)
    if not sent:
        if not settings.is_cabinet_email_verification_enabled():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Email verification is disabled',
            )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Email service is not configured',
        )

    return {'message': 'Verification email sent'}


@router.post('/email/register/resend')
async def resend_verification_public(
    request: VerificationResendRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Повторно отправить письмо подтверждения с экрана «Проверьте почту».

    Экран показывается сразу после регистрации, когда войти ещё нельзя, поэтому
    ручка неаутентифицированная — в отличие от `/email/resend`. Из этого следуют
    два ограничения:

    * ответ всегда одинаковый. Разная реакция на «адрес не найден», «уже
      подтверждён» и «письмо ушло» превратила бы ручку в проверялку чужих
      адресов;
    * дроссель по IP и по самому адресу — иначе кнопкой можно заваливать чужой
      ящик письмами от нашего имени.
    """
    await require_email_auth_enabled(db)
    client_ip = get_client_ip(raw_request)
    await enforce_verification_resend_throttle(client_ip, request.email)

    email_lower = (request.email or '').strip().lower()
    result = await db.execute(select(User).where(func.lower(User.email) == email_lower))
    user = result.scalar_one_or_none()

    if user and not user.email_verified:
        await _issue_verification_email(db, user, language=user.language or 'ru', username=user.first_name)

    return {'message': 'If the email is awaiting confirmation, the verification link has been sent'}


@router.post('/email/login', response_model=AuthResponse)
async def login_email(
    request: EmailLoginRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Login with email and password.

    Test email accounts (configured via TEST_EMAIL) bypass email verification.
    """
    await require_email_auth_enabled(db)
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'email_login', limit=10, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )

    # Check if this is a test email login
    is_test_email = settings.is_test_email(request.email)

    # Find user by email (case-insensitive)
    email_lower = (request.email or '').strip().lower()
    await ensure_email_login_not_locked(email_lower)
    result = await db.execute(select(User).where(func.lower(User.email) == email_lower))
    user = result.scalar_one_or_none()

    if not user:
        # For test email - auto-create user if not exists
        if is_test_email and settings.validate_test_email_password(request.email, request.password):
            access = await evaluate_public_registration(
                db,
                channel=RegistrationChannel.CABINET_EMAIL,
                existing_user=None,
                email=request.email,
                email_verified=False,
                verified_admin=False,
            )
            if not access.allowed:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail='Invalid email or password',
                )
            logger.info('Test email login creating new user', email=request.email)
            password_hash = await hash_password_async(request.password)
            user = await create_user_by_email(
                db=db,
                email=request.email,
                password_hash=password_hash,
                first_name='Test User',
                language='ru',
            )
            user.email_verified = True
            user.email_verified_at = datetime.now(UTC)
            await db.commit()
        else:
            # Неизвестный адрес отвечает как неверный пароль и с той же проверкой bcrypt:
            # ни текст, ни время ответа не говорят, есть ли аккаунт с этим адресом.
            raise await reject_email_login(email_lower, request.password)

    # Аккаунт без пароля (вход через Telegram или соцсеть) отвечает так же.
    if not await verify_password_async(request.password, user.password_hash):
        raise await reject_email_login(email_lower)
    # Вход выдаётся с версией, при которой пароль был верен. Сброс пароля и переход
    # аккаунта к владельцу ящика поднимают её под блокировкой строки: если они
    # успели завершиться после проверки пароля, вход не выдаётся.
    auth_version = current_auth_version(user)
    locked_user = await lock_user_row(db, user.id)
    if locked_user is None or current_auth_version(locked_user) != auth_version:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid email or password',
        )
    user = locked_user

    # Status check BEFORE email-verification gate:
    # 1. Security: emitting `account_deleted` here after correct
    #    password would be an enumeration oracle. A successful login
    #    that returns 403 `account_deleted` confirms BOTH email-exists
    #    AND password-correct AND row-is-deleted — strictly worse than
    #    the standard 401. Return generic invalid-credentials instead.
    # 2. Correctness: a DELETED user whose email_verified=False would
    #    otherwise hit the "Please verify your email first" branch and
    #    never see the deletion message. The non-disclosing 401 below
    #    sidesteps that ordering issue entirely.
    # BLOCKED users also fall here — same generic 401 keeps admin
    # actions opaque to attackers.
    if user.status != UserStatus.ACTIVE.value:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid email or password',
        )

    # Test email and disabled verification bypass the check
    if not user.email_verified and not is_test_email and settings.is_cabinet_email_verification_enabled():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Please verify your email first',
        )

    # Решаем сейчас, пока объект пользователя свежий: дальше коммиты и чужие откаты.
    campaign_slug = request.campaign_slug
    if campaign_slug and _rests_on_unproven_email(user):
        logger.info('Campaign bonus deferred until the email is confirmed', user_id=user.id)
        if not user.pending_campaign_slug:
            user.pending_campaign_slug = campaign_slug[:64]
        campaign_slug = None

    await clear_email_login_failures(email_lower)
    user.cabinet_last_login = datetime.now(UTC)
    await db.commit()

    response = await _create_auth_response(user, db, auth_method='email', auth_version=auth_version)
    await _store_refresh_token(db, user.id, response.refresh_token)

    # Process campaign bonus
    response.campaign_bonus = await _process_campaign_bonus(db, user, campaign_slug)
    if response.campaign_bonus:
        response.user = _user_to_response(user)

    return response


@router.post('/refresh', response_model=TokenResponse)
async def refresh_token(
    request: RefreshTokenRequest,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Refresh access token using refresh token."""
    payload = get_token_payload(request.refresh_token, expected_type='refresh')

    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired refresh token',
        )

    try:
        user_id = int(payload.get('sub'))
    except (TypeError, ValueError) as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid token payload',
        ) from e

    user = await get_user_by_id(db, user_id)

    if not user or user.status != 'active':
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='User not found or inactive',
        )

    if not token_matches_auth_version(payload, user):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Refresh token is no longer valid',
        )

    # A client that stores it gets a new refresh token; a replaced one presented again
    # ends all sessions of the user (see session_lifecycle).
    try:
        rotated = await rotate_refresh_token(
            db,
            request.refresh_token,
            user,
            auth_method=token_auth_method(payload),
            replace=request.rotate,
        )
    except RefreshTokenRejected as rejected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=rejected.detail,
        ) from None

    user_permissions, user_role_names, user_role_level = await UserRoleCRUD.get_user_permissions(db, user.id)
    access_token = create_access_token(
        user.id,
        user.telegram_id,
        permissions=user_permissions,
        roles=user_role_names,
        role_level=user_role_level,
        auth_version=current_auth_version(user),
        auth_method=token_auth_method(payload),
    )
    expires_in = settings.get_cabinet_access_token_expire_minutes() * 60
    await db.commit()

    return TokenResponse(
        access_token=access_token,
        refresh_token=rotated.token,
        token_type='bearer',
        expires_in=expires_in,
    )


@router.post('/logout')
async def logout(
    request: RefreshTokenRequest,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Logout and revoke refresh token."""
    token_hash = hashlib.sha256(request.refresh_token.encode()).hexdigest()

    result = await db.execute(
        select(CabinetRefreshToken).where(
            CabinetRefreshToken.token_hash == token_hash,
        )
    )
    token_record = result.scalar_one_or_none()

    if token_record:
        token_record.revoked_at = datetime.now(UTC)
        await db.commit()

    return {'message': 'Logged out successfully'}


@router.post('/logout/all')
async def logout_all_sessions(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Sign out every cabinet session of the current user, this one included."""
    revoked = await revoke_all_cabinet_sessions(db, user, reason='user_logout_all')
    await db.commit()
    return {'message': 'All sessions signed out', 'revoked_sessions': revoked}


async def _reissue_session_after_revocation(
    db: AsyncSession,
    user: User,
    *,
    reason: str,
    auth_method: str | None,
) -> TokenResponse:
    """End every session of ``user`` and open a new one for the current client. Commits.

    The new session keeps ``auth_method`` of the session that asked for the change
    and carries the account's new session version.
    """
    await revoke_all_cabinet_sessions(db, user, reason=reason)
    await db.commit()
    response = await _create_auth_response(user, db, auth_method=auth_method)
    await _store_refresh_token(db, user.id, response.refresh_token)
    return TokenResponse(
        access_token=response.access_token,
        refresh_token=response.refresh_token,
        token_type=response.token_type,
        expires_in=response.expires_in,
    )


@router.post('/login/auto', response_model=AuthResponse)
async def auto_login(
    request: AutoLoginRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Auto-login using a short-lived JWT from guest purchase success page."""
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'auto_login', limit=5, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )

    payload = get_token_payload(request.token, expected_type='auto_login')
    # Single use: the jti is recorded on first use, and only the short-lived tokens
    # handed out by the purchase page are accepted.
    if not payload or not await consume_auto_login_token(payload):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired auto-login token',
        )

    try:
        user_id = int(payload['sub'])
    except (KeyError, ValueError, TypeError) as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid token payload',
        ) from e

    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='User not found',
        )

    # Автовход, выданный до сброса пароля или перехода аккаунта к владельцу ящика.
    if not token_matches_auth_version(payload, user):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired auto-login token',
        )

    if user.status != UserStatus.ACTIVE.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Account is deactivated',
        )

    # SECURITY: auto-login токены создаются по результатам guest purchase, где
    # User.telegram_id выставляется из bot.get_chat('@username') без proof of
    # ownership — то есть атакер может сделать guest-purchase с username админа
    # и получить токен, ведущий к этому user. Запрещаем такой path для админов
    # из ADMIN_IDS / ADMIN_EMAILS — пусть проходят полную Telegram WebApp /
    # password аутентификацию.
    # Роль в кабинете (RBAC) — тоже административный аккаунт, даже без ADMIN_IDS/ADMIN_EMAILS.
    if is_user_admin_by_env(user).is_admin or await UserRoleCRUD.get_user_roles(db, user.id):
        logger.warning(
            'Auto-login blocked for admin account — must use full auth flow',
            user_id=user.id,
            telegram_id=user.telegram_id,
            client_ip=client_ip,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Administrator accounts cannot use auto-login. Please sign in via Telegram.',
        )

    response = await _create_auth_response(user, db, auth_method='auto_login', auth_version=token_auth_version(payload))
    await _store_refresh_token(db, user.id, response.refresh_token)
    user.cabinet_last_login = datetime.now(UTC)
    await db.commit()

    return response


@router.post('/password/forgot')
async def forgot_password(
    request: PasswordForgotRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Request password reset."""
    await require_email_auth_enabled(db)
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'password_forgot', limit=3, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )
    email_lower = (request.email or '').strip().lower()
    result = await db.execute(select(User).where(func.lower(User.email) == email_lower))
    user = result.scalar_one_or_none()

    # Always return success to prevent email enumeration
    if not user:
        return {'message': 'If the email exists, a password reset link has been sent'}

    # Письмо сброса уходит на адрес аккаунта. Неподтверждённый адрес годится, только
    # если это email-аккаунт с паролем: ящик принадлежит тому, кто его получает, и сам
    # сброс подтверждает адрес. Аккаунт с Telegram или соцсетью получает письмо только
    # на подтверждённый адрес (подтверждается он изнутри аккаунта) — иначе вход в
    # чужой аккаунт открывал бы любой, на чей ящик его записали.
    if _has_other_login_methods(user):
        mail_allowed = has_proven_email(user)
    else:
        mail_allowed = user.email_verified or (user.auth_type == 'email' and user.password_hash)
    if not mail_allowed:
        return {'message': 'If the email exists, a password reset link has been sent'}

    # Generate reset token
    reset_token = generate_password_reset_token()
    reset_expires = get_password_reset_expires_at()

    user.password_reset_token = reset_token
    user.password_reset_expires = reset_expires

    await db.commit()

    # Send reset email asynchronously (smtplib is blocking)
    if email_service.is_configured():
        cabinet_url = settings.CABINET_URL
        reset_url = f'{cabinet_url}/reset-password'
        lang = user.language or 'ru'
        full_url = f'{reset_url}?token={reset_token}'
        expire_hours = settings.get_cabinet_password_reset_expire_hours()

        override = await get_rendered_override(
            'password_reset',
            lang,
            context={
                'username': user.first_name or '',
                'email': user.email,
                'reset_url': full_url,
                'expire_hours': str(expire_hours),
            },
            db=db,
            required_vars=['reset_url'],
        )
        custom_subject, custom_body = override or (None, None)

        await asyncio.to_thread(
            email_service.send_password_reset_email,
            to_email=user.email,
            reset_token=reset_token,
            reset_url=reset_url,
            username=user.first_name,
            language=lang,
            custom_subject=custom_subject,
            custom_body_html=custom_body,
        )

    return {'message': 'If the email exists, a password reset link has been sent'}


@router.post('/password/reset')
async def reset_password(
    request: PasswordResetRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Reset password with token."""
    await require_email_auth_enabled(db)
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'password_reset', limit=5, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )
    user_id = (await db.execute(select(User.id).where(User.password_reset_token == request.token))).scalar_one_or_none()
    # Строка под блокировкой: вход по старому паролю, начатый одновременно со
    # сбросом, получит уже поднятую версию входов и будет недействителен.
    user = await lock_user_row(db, user_id) if user_id is not None else None

    if not user or user.password_reset_token != request.token:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid reset token',
        )

    if is_token_expired(user.password_reset_expires):
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Reset token has expired',
        )

    # Ссылка пришла на текущий адрес аккаунта (при смене адреса токен сбрасывается),
    # значит владение ящиком подтверждено. Подтверждением это считается только у
    # аккаунта, который входит лишь по почте: аккаунт с Telegram или соцсетью
    # подтверждает адрес изнутри себя, а сброс у него только меняет пароль.
    proves_email = not _has_other_login_methods(user)
    first_proof = proves_email and not has_proven_email(user)
    if first_proof:
        # Аккаунт переходит к владельцу ящика: прежние входы, пригласивший и
        # кампания, записанные до подтверждения, ему не принадлежат.
        await hand_over_to_email_owner(db, user, keep_password=True)
    else:
        await end_cabinet_sessions(db, user)

    user.password_hash = await hash_password_async(request.password)
    user.password_reset_token = None
    user.password_reset_expires = None
    if proves_email:
        user.email_verified = True
        user.email_verified_at = datetime.now(UTC)
        user.email_verification_source = 'cabinet'
        user.email_verification_token = None
        user.email_verification_expires = None

    await db.commit()

    if first_proof:
        logger.info('Account handed over to the confirmed email owner', user_id=user.id, path='password_reset')
        await rotate_subscription_links(db, user.id)
        await _complete_email_proof(db, user)

    return {'message': 'Password reset successfully'}


@router.get('/me', response_model=UserResponse)
async def get_current_user(
    user: User = Depends(get_current_cabinet_user),
):
    """Get current authenticated user info."""
    return _user_to_response(user)


@router.get('/me/avatar', response_model=UserAvatarResponse)
async def get_my_avatar(
    request: Request,
    user: User = Depends(get_current_cabinet_user),
) -> UserAvatarResponse:
    """Фото профиля Telegram для шапки кабинета.

    initData Mini App несёт photo_url не всегда, а при входе с сайта его нет
    вовсе, поэтому спрашиваем Telegram сами. Ссылка подписана и живёт сутки,
    как у вложений тикетов: сырой file_id наружу не уходит.
    """
    if not user.telegram_id:
        return UserAvatarResponse(photo_url=None)

    from app.bot_factory import create_bot
    from app.services.user_avatar_service import get_avatar_file_id

    from .media import _build_media_url

    async with create_bot() as bot:
        file_id = await get_avatar_file_id(bot, user.telegram_id)
    if not file_id:
        return UserAvatarResponse(photo_url=None)
    return UserAvatarResponse(photo_url=_build_media_url(request, file_id))


@router.get('/me/permissions')
async def get_my_permissions(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get current user's RBAC permissions, roles, and level."""
    from app.services.permission_service import PermissionService

    return await PermissionService.get_user_permissions(db, user.id, user=user)


@router.get('/me/is-admin')
async def check_is_admin(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Check if current user is an admin (legacy config or RBAC)."""
    # Legacy check: config-based admin list
    is_admin = is_user_admin_by_env(user).is_admin

    if not is_admin:
        # RBAC check: user has any active role with level > 0
        _permissions, _role_names, max_level = await UserRoleCRUD.get_user_permissions(db, user.id)
        if max_level > 0:
            is_admin = True

    return {'is_admin': is_admin}


@router.post('/email/change', response_model=EmailChangeResponse)
async def request_email_change(
    request: EmailChangeRequest,
    raw_request: Request,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    session_method: str | None = Depends(current_cabinet_auth_method),
):
    """
    Request email change.

    For verified emails: sends a 6-digit verification code to the new email.
    For unverified emails: replaces the email directly and sends verification to the new address.
    """
    # Rate-limit: each request mails an OTP to an arbitrary address, so throttle
    # by IP and by account to prevent code-flooding and brute-force restarts.
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(
        client_ip, 'email_change_request', limit=5, window=300, fail_closed=True
    ) or await RateLimitCache.is_ip_rate_limited(
        f'user:{user.id}', 'email_change_request', limit=5, window=3600, fail_closed=True
    ):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '300'},
        )

    if not user.email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='No email address to change',
        )

    _require_identity_session_for_email_proof(user, session_method)

    # Check if new email is the same as current
    if request.new_email.lower() == user.email.lower():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='New email is the same as current email',
        )

    # SECURITY: never let the change flow bind an ADMIN_EMAILS address the user
    # does not already own. Verifying it sets email_verification_source='cabinet'
    # (a trusted source) and would auto-grant superadmin on next login.
    new_email_lower = request.new_email.strip().lower()
    if is_admin_contact_email(new_email_lower):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This email address cannot be linked to your account.',
        )

    # Check for disposable email
    if disposable_email_service.is_disposable(request.new_email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Disposable email addresses are not allowed',
        )

    # Check if new email is already taken
    if await is_email_taken(db, request.new_email, exclude_user_id=user.id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='This email is already registered',
        )

    # Unverified email: replace directly and send verification to new address
    if not user.email_verified:
        # Письмо с подтверждением отправить нечем — новый адрес остался бы неподтверждённым.
        if settings.is_cabinet_email_verification_enabled() and not email_service.is_configured():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail='Email service is not configured',
            )
        old_email = user.email
        user.email = request.new_email.lower()
        user.email_verified = False
        user.email_verification_source = None
        user.password_reset_token = None
        user.password_reset_expires = None

        verification_token = generate_verification_token()
        verification_expires = get_verification_expires_at()
        user.email_verification_token = verification_token
        user.email_verification_expires = verification_expires

        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='This email is already registered',
            )

        if settings.is_cabinet_email_verification_enabled() and email_service.is_configured():
            cabinet_url = settings.CABINET_URL
            verification_url = f'{cabinet_url}/verify-email'
            lang = user.language or 'ru'
            full_url = f'{verification_url}?token={verification_token}'
            expire_hours = settings.get_cabinet_email_verification_expire_hours()

            override = await get_rendered_override(
                'email_verification',
                lang,
                context={
                    'username': user.first_name or '',
                    'email': request.new_email,
                    'verification_url': full_url,
                    'expire_hours': str(expire_hours),
                },
                db=db,
                required_vars=['verification_url'],
            )
            custom_subject, custom_body = override or (None, None)

            try:
                await asyncio.to_thread(
                    email_service.send_verification_email,
                    to_email=request.new_email,
                    verification_token=verification_token,
                    verification_url=verification_url,
                    username=user.first_name,
                    language=lang,
                    custom_subject=custom_subject,
                    custom_body_html=custom_body,
                )
            except Exception as e:
                logger.error(
                    'Failed to send verification email to for user',
                    new_email=request.new_email,
                    user_id=user.id,
                    error=e,
                )

        logger.info(
            'Unverified email replaced for user', user_id=user.id, old_email=old_email, new_email=request.new_email
        )

        return EmailChangeResponse(
            message='Email replaced, verification sent to new address',
            new_email=request.new_email,
            expires_in_minutes=0,
        )

    # Verified email: send code to new address for confirmation
    # Generate verification code
    code = generate_email_change_code()
    expires_at = get_email_change_expires_at()
    expire_minutes = settings.get_cabinet_email_change_code_expire_minutes()

    # Save pending email change
    await set_email_change_pending(db, user, request.new_email, code, expires_at)

    # Send verification email to new address
    if email_service.is_configured():
        lang = user.language or 'ru'

        # Check for admin template override
        override = await get_rendered_override(
            'email_change_code',
            lang,
            context={
                'username': user.first_name or '',
                'email': request.new_email,
                'code': code,
                'expire_minutes': str(expire_minutes),
            },
            db=db,
            required_vars=['code'],
        )
        custom_subject, custom_body = override or (None, None)

        await asyncio.to_thread(
            email_service.send_email_change_code,
            to_email=request.new_email,
            code=code,
            username=user.first_name,
            language=lang,
            custom_subject=custom_subject,
            custom_body_html=custom_body,
        )
    else:
        # Clear pending change if email service is not configured
        await clear_email_change_pending(db, user)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Email service is not configured',
        )

    logger.info('Email change requested for user', user_id=user.id, email=user.email, new_email=request.new_email)

    return EmailChangeResponse(
        message='Verification code sent to new email',
        new_email=request.new_email,
        expires_in_minutes=expire_minutes,
    )


@router.post('/email/change/verify')
async def verify_email_change(
    request: EmailChangeVerifyRequest,
    raw_request: Request,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    session_method: str | None = Depends(current_cabinet_auth_method),
):
    """
    Verify email change with code.

    Completes the email change process if the code is valid.
    """
    # SECURITY: the change code is a 6-digit OTP mailed to the NEW address (the
    # attacker never sees it). Without a hard cap it is brute-forceable within
    # its TTL. Rate-limit by IP AND by account; once the per-account cap is hit,
    # burn the pending change so the attacker must restart (re-emailing the
    # victim, who would notice) instead of grinding the same live code.
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'email_change_verify', limit=5, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )
    if await RateLimitCache.is_ip_rate_limited(
        f'user:{user.id}', 'email_change_verify', limit=5, window=900, fail_closed=True
    ):
        await clear_email_change_pending(db, user)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many invalid attempts. Please request a new code.',
        )

    _require_identity_session_for_email_proof(user, session_method)

    success, message = await verify_and_apply_email_change(db, user, request.code)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message,
        )

    # Код с нового адреса подтверждает его: подписка из панели, бонус кампании и
    # отложенная реферальная регистрация, как при любом другом подтверждении.
    await _complete_email_proof(db, user)
    # Sessions opened under the old address end; this client gets a new one.
    session = await _reissue_session_after_revocation(
        db,
        user,
        reason='email_change',
        auth_method=session_method if isinstance(session_method, str) else None,
    )

    return {
        'message': message,
        'new_email': user.email,
        'session': session,
    }


@router.post('/email/change/cancel')
async def cancel_email_change(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Cancel pending email change.
    """
    if not user.email_change_new:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='No pending email change',
        )

    await clear_email_change_pending(db, user)

    return {'message': 'Email change cancelled'}


@router.get('/email/change/status')
async def get_email_change_status(
    user: User = Depends(get_current_cabinet_user),
):
    """
    Get pending email change status.
    """
    if not user.email_change_new:
        return {
            'pending': False,
            'new_email': None,
            'expires_at': None,
        }

    return {
        'pending': True,
        'new_email': user.email_change_new,
        'expires_at': user.email_change_expires.isoformat() if user.email_change_expires else None,
    }


# --- Deep link auth (fallback when oauth.telegram.org is blocked) ---


@router.post('/deeplink/request', response_model=DeepLinkTokenResponse)
async def request_deep_link_token(
    raw_request: Request,
):
    """Generate a one-time deep link auth token.

    Frontend shows t.me/{bot}?start=webauth_{token} to the user.
    No auth required (user is not logged in yet).
    """
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'deeplink_request', limit=10, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )

    try:
        token, poll_secret = await create_web_auth_token(
            requester_ip=client_ip,
            requester_user_agent=raw_request.headers.get('user-agent'),
        )
    except RuntimeError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Service temporarily unavailable',
        )

    bot_username = settings.get_bot_username()
    if not bot_username:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Bot not configured',
        )

    return DeepLinkTokenResponse(
        token=token,
        poll_secret=poll_secret,
        bot_username=bot_username,
        expires_in=WEB_AUTH_TOKEN_TTL,
    )


@router.post('/deeplink/poll', response_model=AuthResponse)
async def poll_deep_link_token(
    request: DeepLinkPollRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Poll for deep link auth completion.

    Returns 202 if still pending, AuthResponse if completed, 410 if expired.
    """
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'deeplink_poll', limit=60, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests',
            headers={'Retry-After': '60'},
        )

    data = await poll_web_auth_token(request.token)

    # Only the browser that requested the link may collect the session.
    if data is None or not poll_secret_matches(data, request.poll_secret):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail='Token expired or not found',
        )

    if data.get('status') == 'pending':
        raise HTTPException(
            status_code=status.HTTP_202_ACCEPTED,
            detail='Waiting for confirmation',
        )

    if data.get('status') != 'linked':
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail='Invalid token state',
        )

    # Token is linked - consume it atomically
    consumed = await consume_web_auth_token(request.token)
    if not consumed:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail='Token already consumed',
        )

    user_id = consumed.get('user_id')
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Invalid token data',
        )

    user = await get_user_by_id(db, int(user_id))
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='User not found',
        )

    if user.status != UserStatus.ACTIVE.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Account is deactivated',
        )

    # Same rule as auto-login: a confirmation pressed in the bot must not hand an
    # administrator session to whoever opened the link.
    if await is_administrator_account(db, user):
        logger.warning('Deep link auth refused for administrator account', user_id=user.id, client_ip=client_ip)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Administrator accounts cannot sign in via a bot link. Please sign in via Telegram.',
        )

    user.cabinet_last_login = datetime.now(UTC)
    await db.commit()

    response = await _create_auth_response(user, db, auth_method='telegram')
    await _store_refresh_token(db, user.id, response.refresh_token, device_info='deep_link')

    # Deep link auth is always for existing users — referral code not applicable
    # (kept for campaign bonus processing only)

    # Process campaign bonus
    response.campaign_bonus = await _process_campaign_bonus(db, user, request.campaign_slug)
    if response.campaign_bonus:
        response.user = _user_to_response(user)

    logger.info('Deep link auth successful', user_id=user.id, telegram_id=user.telegram_id)

    return response
