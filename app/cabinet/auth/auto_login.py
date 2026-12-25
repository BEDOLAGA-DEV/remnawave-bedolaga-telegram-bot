"""Single-use auto-login after a landing purchase.

A purchase stores an auto-login token for the new account. The public purchase
page never shows that stored token: the first response that would carry it
swaps it for a short-lived token with a ``jti`` and clears the stored one.
``/cabinet/auth/login/auto`` accepts only such short-lived tokens, each once.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import structlog
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import GuestPurchase
from app.utils.cache import cache, cache_key

from .jwt_handler import JWT_ALGORITHM, get_token_payload


logger = structlog.get_logger(__name__)

#: Lifetime of the token shown on the purchase page.
AUTO_LOGIN_TOKEN_TTL_SECONDS = 15 * 60
#: Claims of the stored token that the handed-out token keeps (the auth version
#: claim of cabinet sessions, when present).
_CARRIED_CLAIMS = ('cv',)
_USED_PREFIX = 'auto_login_jti'


def create_single_use_auto_login_token(user_id: int, *, extra_claims: dict[str, Any] | None = None) -> str:
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        **(extra_claims or {}),
        'sub': str(user_id),
        'type': 'auto_login',
        'iat': now,
        'exp': now + timedelta(seconds=AUTO_LOGIN_TOKEN_TTL_SECONDS),
        'jti': secrets.token_urlsafe(16),
    }
    return jwt.encode(payload, settings.get_cabinet_jwt_secret(), algorithm=JWT_ALGORITHM)


async def hand_out_auto_login_token(db: AsyncSession, purchase: GuestPurchase) -> str | None:
    """Swap the stored token of ``purchase`` for a single-use one and clear it. Commits.

    Returns None when nothing is stored, the stored token is no longer valid, or a
    concurrent request already took it.
    """
    stored = purchase.auto_login_token
    if not stored:
        return None
    taken = await db.execute(
        update(GuestPurchase)
        .where(GuestPurchase.id == purchase.id, GuestPurchase.auto_login_token == stored)
        .values(auto_login_token=None)
    )
    await db.commit()
    purchase.auto_login_token = None
    if not taken.rowcount:
        return None

    payload = get_token_payload(stored, expected_type='auto_login')
    if not payload or not str(payload.get('sub', '')).isdigit():
        return None
    carried = {claim: payload[claim] for claim in _CARRIED_CLAIMS if claim in payload}
    return create_single_use_auto_login_token(int(payload['sub']), extra_claims=carried)


async def consume_auto_login_token(payload: dict[str, Any]) -> bool:
    """Accept a decoded auto-login token once. Fails closed without Redis."""
    jti = payload.get('jti')
    iat = payload.get('iat')
    exp = payload.get('exp')
    if not isinstance(jti, str) or not jti or not isinstance(iat, int) or not isinstance(exp, int):
        return False
    # Long-lived tokens are the stored ones (or issued before single use): never accepted here.
    if exp - iat > AUTO_LOGIN_TOKEN_TTL_SECONDS:
        return False
    if not cache._connected or cache.redis_client is None:
        logger.warning('Auto-login refused: Redis is unavailable to record single use')
        return False
    ttl = max(exp - int(datetime.now(UTC).timestamp()), 1) + 60
    try:
        first_use = await cache.redis_client.set(cache_key(_USED_PREFIX, jti), '1', ex=ttl, nx=True)
    except Exception as error:
        logger.warning('Auto-login refused: could not record single use', error=str(error))
        return False
    return bool(first_use)
