"""Web auth deep-link token service.

Allows cabinet frontend to authenticate users via Telegram bot deep link
when oauth.telegram.org is blocked/unreachable.

Flow:
1. Frontend requests token: POST /cabinet/auth/deeplink/request. It gets the
   public ``token`` for the deep link and a ``poll_secret`` it keeps to itself.
2. User clicks t.me/bot?start=webauth_TOKEN. The bot shows who asked (IP,
   device, time) and asks to confirm.
3. Bot receives the confirmation, links token to Telegram user
4. Frontend polls: POST /cabinet/auth/deeplink/poll with token AND poll_secret
   -> gets JWT tokens. Whoever only saw the deep link cannot poll it.
"""

import hashlib
import hmac
import html
import secrets
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import User
from app.utils.cache import cache, cache_key


logger = structlog.get_logger(__name__)

WEB_AUTH_TOKEN_TTL = 300  # 5 minutes
WEB_AUTH_LINKED_TTL = 120  # seconds — poll window after token is linked
WEB_AUTH_TOKEN_MIN_LENGTH = 16
WEB_AUTH_PREFIX = 'web_auth'


WEB_AUTH_USER_AGENT_MAX_LENGTH = 200


def _hash_poll_secret(poll_secret: str) -> str:
    return hashlib.sha256(poll_secret.encode()).hexdigest()


async def create_web_auth_token(
    *, requester_ip: str | None = None, requester_user_agent: str | None = None
) -> tuple[str, str]:
    """Generate a web auth token and store it in Redis (pending state).

    Returns ``(token, poll_secret)``: the token goes into the deep link, the poll
    secret stays with the requesting browser and is needed to collect the session.
    """
    token = secrets.token_urlsafe(24)
    poll_secret = secrets.token_urlsafe(24)
    key = cache_key(WEB_AUTH_PREFIX, token)
    value: dict[str, Any] = {
        'status': 'pending',
        'created_at': datetime.now(UTC).isoformat(),
        'poll_secret_hash': _hash_poll_secret(poll_secret),
        'requester_ip': (requester_ip or '')[:64] or None,
        'requester_user_agent': (requester_user_agent or '')[:WEB_AUTH_USER_AGENT_MAX_LENGTH] or None,
    }
    stored = await cache.set(key, value, expire=WEB_AUTH_TOKEN_TTL)
    if not stored:
        logger.error('Failed to store web auth token in Redis')
        raise RuntimeError('Failed to create web auth token')

    logger.debug('Web auth token created', token_prefix=token[:8])
    return token, poll_secret


async def get_pending_web_auth_request(token: str) -> dict[str, Any] | None:
    """Requester context of a pending token, for the confirmation prompt in the bot."""
    data: Any = await cache.get(cache_key(WEB_AUTH_PREFIX, token))
    if not isinstance(data, dict) or data.get('status') != 'pending':
        return None
    return data


def poll_secret_matches(data: dict[str, Any], poll_secret: str | None) -> bool:
    """The poller holds the secret issued with the token."""
    expected = data.get('poll_secret_hash')
    if not isinstance(expected, str) or not poll_secret:
        return False
    return hmac.compare_digest(expected, _hash_poll_secret(poll_secret))


async def link_web_auth_token(token: str, telegram_id: int, user_id: int) -> bool:
    """Link a web auth token to a Telegram user (called by bot on /start).

    Atomically takes the token (GETDEL) so only one caller can win the race.
    Returns True if token was found and linked, False if expired/invalid.
    """
    key = cache_key(WEB_AUTH_PREFIX, token)
    # Atomically take the token — only one concurrent caller can succeed
    data: Any = await cache.getdel(key)

    if not data or not isinstance(data, dict):
        logger.warning('Web auth token not found or expired', token_prefix=token[:8])
        return False

    if data.get('status') != 'pending':
        logger.warning('Web auth token already used', token_prefix=token[:8])
        return False

    # Update token with user info
    data['status'] = 'linked'
    data['telegram_id'] = telegram_id
    data['user_id'] = user_id
    data['linked_at'] = datetime.now(UTC).isoformat()

    # Re-store with reduced TTL (only needs to survive the poll window)
    await cache.set(key, data, expire=WEB_AUTH_LINKED_TTL)

    logger.info('Web auth token linked', token_prefix=token[:8], telegram_id=telegram_id)
    return True


async def poll_web_auth_token(token: str) -> dict[str, Any] | None:
    """Poll for web auth token status (non-destructive).

    Returns:
        - None if token doesn't exist or is expired
        - dict with status='pending' if not yet linked
        - dict with status='linked' and user_id/telegram_id if linked
    """
    key = cache_key(WEB_AUTH_PREFIX, token)
    data: Any = await cache.get(key)

    if not data or not isinstance(data, dict):
        return None

    return data


async def consume_web_auth_token(token: str) -> dict[str, Any] | None:
    """Atomically get and delete a web auth token.

    Used after successful poll to prevent token reuse.
    Returns the token data or None.
    """
    key = cache_key(WEB_AUTH_PREFIX, token)
    data = await cache.getdel(key)
    if not data or not isinstance(data, dict):
        return None
    return data


async def is_administrator_account(db: AsyncSession, user: User) -> bool:
    """ADMIN_IDS / ADMIN_EMAILS account or any active cabinet role: no bot-link login."""
    from app.database.crud.rbac import UserRoleCRUD
    from app.services.rbac_bootstrap_service import is_user_admin_by_env

    if is_user_admin_by_env(user).is_admin:
        return True
    return bool(await UserRoleCRUD.get_user_roles(db, user.id))


def format_web_auth_request(texts: Any, data: dict[str, Any]) -> str:
    """Who asked for the login, shown under the confirmation prompt (HTML-escaped)."""
    created_raw = data.get('created_at')
    try:
        created = datetime.fromisoformat(created_raw).astimezone(UTC).strftime('%Y-%m-%d %H:%M UTC')
    except (TypeError, ValueError):
        created = '—'
    unknown = '—'
    return texts.t(
        'WEB_AUTH_REQUEST_DETAILS',
        'Запрос входа пришёл отсюда:\n🌐 IP: {ip}\n💻 Браузер: {device}\n🕒 Время: {time}\n'
        'Подтверждение откроет кабинет в этом браузере. Если это не вы — нажмите «Нет».',
    ).format(
        ip=html.escape(str(data.get('requester_ip') or unknown)),
        device=html.escape(str(data.get('requester_user_agent') or unknown)),
        time=html.escape(created),
    )
