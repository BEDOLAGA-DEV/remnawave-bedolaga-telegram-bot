"""JWT token handling for cabinet authentication."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import structlog

from app.config import settings


logger = structlog.get_logger(__name__)


def _token_fingerprint(token: str | None) -> str:
    """Стабильный короткий хэш токена для корреляции в логах без раскрытия содержимого.

    Раньше логировался `token[:20]` — JWT header (`eyJhbGciOiJIUzI1NiIs...`) одинаков
    для всех токенов с одним алгоритмом и не несёт информации, а первые 5-6 символов
    payload-сегмента могут утечь идентифицирующую информацию при сопоставлении с
    тайминговыми атаками. SHA-256 hex prefix даёт ту же useful-корреляцию без leak'а.
    """
    if not token:
        return ''
    return hashlib.sha256(token.encode('utf-8')).hexdigest()[:16]


JWT_ALGORITHM = 'HS256'

#: Версия входов (``users.cabinet_auth_version``), с которой выдан токен. Токен годен,
#: пока она совпадает с текущей: сброс пароля и переход аккаунта к владельцу ящика
#: увеличивают версию, и всё выданное раньше перестаёт действовать. У токенов,
#: выданных до появления версии, её нет — они считаются выданными с нулевой.
AUTH_VERSION_CLAIM = 'cv'

#: Чем открыт вход: 'telegram', 'oauth', 'email', 'auto_login', 'merge'.
AUTH_METHOD_CLAIM = 'am'

#: Входы, открытые не почтой: Telegram и соцсеть, привязанная к аккаунту.
IDENTITY_AUTH_METHODS: frozenset[str] = frozenset({'telegram', 'oauth'})


def token_auth_version(payload: dict[str, Any] | None) -> int:
    value = (payload or {}).get(AUTH_VERSION_CLAIM, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else -1


def current_auth_version(user: object) -> int:
    value = getattr(user, 'cabinet_auth_version', 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def token_matches_auth_version(payload: dict[str, Any] | None, user: object) -> bool:
    """Токен выдан с текущей версией входов пользователя."""
    return token_auth_version(payload) == current_auth_version(user)


def token_auth_method(payload: dict[str, Any] | None) -> str | None:
    value = (payload or {}).get(AUTH_METHOD_CLAIM)
    return value if isinstance(value, str) else None


def create_access_token(
    user_id: int,
    telegram_id: int | None = None,
    *,
    permissions: list[str] | None = None,
    roles: list[str] | None = None,
    role_level: int = 0,
    auth_version: int = 0,
    auth_method: str | None = None,
) -> str:
    """
    Create a short-lived access token.

    Args:
        user_id: Database user ID
        telegram_id: Telegram user ID (optional for email-only users)
        permissions: RBAC permission strings to embed in token
        roles: Role names to embed in token
        role_level: Maximum role level (0 = no special level)
        auth_version: ``users.cabinet_auth_version`` at issue time
        auth_method: How the session was opened (see ``AUTH_METHOD_CLAIM``)

    Returns:
        Encoded JWT access token
    """
    expire_minutes = settings.get_cabinet_access_token_expire_minutes()
    expires = datetime.now(UTC) + timedelta(minutes=expire_minutes)

    payload = {
        'sub': str(user_id),
        'type': 'access',
        'exp': expires,
        'iat': datetime.now(UTC),
        AUTH_VERSION_CLAIM: auth_version,
    }
    if auth_method:
        payload[AUTH_METHOD_CLAIM] = auth_method

    # Добавляем telegram_id только если он есть
    if telegram_id is not None:
        payload['telegram_id'] = telegram_id

    # RBAC data — only include when provided to keep token compact
    if permissions is not None:
        payload['permissions'] = permissions
    if roles is not None:
        payload['roles'] = roles
    if role_level > 0:
        payload['role_level'] = role_level

    secret = settings.get_cabinet_jwt_secret()
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def create_refresh_token(
    user_id: int,
    *,
    auth_version: int = 0,
    auth_method: str | None = None,
    expires_at: datetime | None = None,
) -> str:
    """
    Create a long-lived refresh token.

    Args:
        user_id: Database user ID
        auth_version: ``users.cabinet_auth_version`` at issue time
        auth_method: How the session was opened; access tokens minted from this
            refresh token carry it on
        expires_at: Absolute expiry; rotation passes the session's own so that
            refreshing never extends a login

    Returns:
        Encoded JWT refresh token
    """
    if expires_at is None:
        expires_at = datetime.now(UTC) + timedelta(days=settings.get_cabinet_refresh_token_expire_days())

    payload = {
        'sub': str(user_id),
        'type': 'refresh',
        'exp': expires_at,
        'iat': datetime.now(UTC),
        AUTH_VERSION_CLAIM: auth_version,
        # Unique per token: two rotations in the same second must not collide.
        'jti': secrets.token_urlsafe(16),
    }
    if auth_method:
        payload[AUTH_METHOD_CLAIM] = auth_method

    secret = settings.get_cabinet_jwt_secret()
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> dict[str, Any] | None:
    """
    Decode and validate a JWT token.

    Args:
        token: JWT token string

    Returns:
        Decoded payload dict or None if invalid/expired
    """
    try:
        secret = settings.get_cabinet_jwt_secret()
        return jwt.decode(token, secret, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        # Логирование причины помогает дебажить 401 на стороне юзера
        # (раньше тихо возвращали None — было невозможно понять, истёк токен
        # или подпись не сходится).
        logger.debug('JWT decode: token expired', token_fp=_token_fingerprint(token))
        return None
    except jwt.InvalidTokenError as err:
        logger.debug('JWT decode: invalid token', token_fp=_token_fingerprint(token), error=str(err))
        return None


def get_token_payload(token: str, expected_type: str = 'access') -> dict[str, Any] | None:
    """
    Decode token and verify its type.

    Args:
        token: JWT token string
        expected_type: Expected token type ("access" or "refresh")

    Returns:
        Decoded payload dict or None if invalid/expired/wrong type
    """
    payload = decode_token(token)

    if not payload:
        return None

    actual_type = payload.get('type')
    if actual_type != expected_type:
        logger.debug(
            'JWT type mismatch',
            expected=expected_type,
            actual=actual_type,
            user_id=payload.get('sub'),
        )
        return None

    return payload


def create_auto_login_token(user_id: int, ttl_hours: int = 72, *, auth_version: int = 0) -> str:
    """Short-lived JWT for auto-login from guest purchase success page."""
    expires = datetime.now(UTC) + timedelta(hours=ttl_hours)
    payload = {
        'sub': str(user_id),
        'type': 'auto_login',
        'exp': expires,
        'iat': datetime.now(UTC),
        AUTH_VERSION_CLAIM: auth_version,
    }
    return jwt.encode(payload, settings.get_cabinet_jwt_secret(), algorithm=JWT_ALGORITHM)


def get_refresh_token_expires_at() -> datetime:
    """Get the expiration datetime for a new refresh token."""
    expire_days = settings.get_cabinet_refresh_token_expire_days()
    return datetime.now(UTC) + timedelta(days=expire_days)
