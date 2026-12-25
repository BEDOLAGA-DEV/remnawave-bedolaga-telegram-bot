"""Cabinet session lifecycle: refresh-token rotation and revoking every session.

A cabinet session is one ``CabinetRefreshToken`` row. A ``/refresh`` from a client
that stores the new token swaps the presented refresh token for a new one in the same row and remembers the hash of
the one it replaced. A replaced token presented again means two parties hold the
session, so every session of the user ends (reuse detection). A short grace
period covers two tabs refreshing with the same token at once.

Cabinet pages opened before an update do not store the new token and would present
the old one again a few minutes later, so for them the token stays the same.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import CabinetRefreshToken, User

from .account_handover import end_cabinet_sessions
from .jwt_handler import create_refresh_token, current_auth_version


logger = structlog.get_logger(__name__)

#: A replaced refresh token presented this soon after the swap is a concurrent
#: refresh from another tab, not a stolen copy: refused, but nothing is revoked.
REFRESH_REUSE_GRACE_SECONDS = 30


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def revoke_all_cabinet_sessions(db: AsyncSession, user: User, *, reason: str) -> int:
    """End every cabinet session of ``user``. Without commit; returns the number revoked.

    Refresh tokens and access tokens stop working at once: ``users.cabinet_auth_version``
    is increased, and every token carries the version it was issued with.
    """
    revoked = (
        await db.execute(
            select(func.count())
            .select_from(CabinetRefreshToken)
            .where(CabinetRefreshToken.user_id == user.id, CabinetRefreshToken.revoked_at.is_(None))
        )
    ).scalar_one()
    # One place ends sessions: refresh tokens, the session version carried by every
    # access token, and auto-login links of guest purchases.
    await end_cabinet_sessions(db, user)
    logger.info('Cabinet sessions revoked', user_id=user.id, reason=reason, revoked=revoked)
    return revoked


class RefreshTokenRejected(Exception):
    """The presented refresh token does not continue any live session."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class RotatedRefreshToken:
    token: str
    session_id: int


async def rotate_refresh_token(
    db: AsyncSession,
    presented: str,
    user: User,
    *,
    auth_method: str | None = None,
    replace: bool = True,
) -> RotatedRefreshToken:
    """Replace ``presented`` with a new refresh token of the same session. Without commit.

    The session keeps its absolute expiry: rotation does not extend a login.
    ``replace=False`` runs the same checks but leaves the token as it is.
    Raises ``RefreshTokenRejected``; on reuse the revocation of all sessions is
    committed before raising.
    """
    token_hash = hash_refresh_token(presented)
    record = (
        await db.execute(
            select(CabinetRefreshToken).where(CabinetRefreshToken.token_hash == token_hash).with_for_update()
        )
    ).scalar_one_or_none()

    if record is None:
        await _reject_replaced_token(db, token_hash, user)
        raise RefreshTokenRejected('Refresh token not found or revoked')

    if record.user_id != user.id or record.revoked_at is not None:
        raise RefreshTokenRejected('Refresh token not found or revoked')

    expires_at = _aware(record.expires_at)
    now = datetime.now(UTC)
    if expires_at is None or expires_at <= now:
        raise RefreshTokenRejected('Refresh token is no longer valid')

    if not replace:
        return RotatedRefreshToken(token=presented, session_id=record.id)

    # The new token keeps the session's sign-in method and the account's current
    # session version, so revocation and method-bound checks keep applying to it.
    new_token = create_refresh_token(
        user.id,
        expires_at=expires_at,
        auth_version=current_auth_version(user),
        auth_method=auth_method,
    )
    record.previous_token_hash = token_hash
    record.token_hash = hash_refresh_token(new_token)
    record.rotated_at = now
    await db.flush()
    return RotatedRefreshToken(token=new_token, session_id=record.id)


async def _reject_replaced_token(db: AsyncSession, token_hash: str, user: User) -> None:
    record = (
        await db.execute(
            select(CabinetRefreshToken).where(CabinetRefreshToken.previous_token_hash == token_hash).with_for_update()
        )
    ).scalar_one_or_none()
    if record is None or record.user_id != user.id or record.revoked_at is not None:
        return

    rotated_at = _aware(record.rotated_at)
    if rotated_at is not None and datetime.now(UTC) - rotated_at <= timedelta(seconds=REFRESH_REUSE_GRACE_SECONDS):
        raise RefreshTokenRejected('Refresh token was already rotated')

    logger.warning('Replaced cabinet refresh token reused, ending all sessions', user_id=user.id, session_id=record.id)
    await revoke_all_cabinet_sessions(db, user, reason='refresh_token_reuse')
    await db.commit()
    raise RefreshTokenRejected('Refresh token reuse detected; all sessions were signed out')
