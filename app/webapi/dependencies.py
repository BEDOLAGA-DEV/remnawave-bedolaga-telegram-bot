from __future__ import annotations

from collections.abc import AsyncGenerator

import structlog
from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.ip_utils import resolve_client_ip
from app.database.database import AsyncSessionLocal
from app.database.models import WebApiToken
from app.services.web_api_token_service import web_api_token_service
from app.utils.client_ip import rate_limit_ip_key
from app.utils.failure_lockout import FailureLockout


logger = structlog.get_logger(__name__)

api_key_header_scheme = APIKeyHeader(name='X-API-Key', auto_error=False)

# Wrong API keys from one address: after 10 misses in 10 minutes the address is
# refused for 5 minutes, doubling per further miss, up to an hour.
API_KEY_FAILURE_LOCKOUT = FailureLockout(
    namespace='webapi_key',
    max_failures=10,
    window_seconds=10 * 60,
    base_lock_seconds=5 * 60,
    max_lock_seconds=60 * 60,
)


async def get_db_session() -> AsyncGenerator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


def _bearer_credentials(request: Request) -> str | None:
    authorization = request.headers.get('Authorization')
    if authorization:
        scheme, _, credentials = authorization.partition(' ')
        if scheme.lower() == 'bearer' and credentials:
            return credentials
    return None


async def has_valid_api_token(request: Request) -> bool:
    """True when the request carries a valid Web API key, never raises.

    For public endpoints that show more to an authenticated caller (health). A
    request without a key never touches the database, and a database error
    counts as "no key", so a liveness probe never depends on the database.
    """
    api_key = request.headers.get('X-API-Key') or _bearer_credentials(request)
    if not api_key:
        return False

    try:
        async with AsyncSessionLocal() as db:
            token = await web_api_token_service.authenticate(
                db,
                api_key,
                remote_ip=request.client.host if request.client else None,
            )
            if not token:
                await db.rollback()
                return False
            await db.commit()
            return True
    except Exception as error:
        logger.warning('Web API key check failed', error=str(error)[:200])
        return False


async def require_api_token(
    request: Request,
    api_key_header: str | None = Security(api_key_header_scheme),
    db: AsyncSession = Depends(get_db_session),
) -> WebApiToken:
    api_key = api_key_header or _bearer_credentials(request)

    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Missing API key',
        )

    remote_ip = resolve_client_ip(request.client.host, request.headers) if request.client else None
    lockout_subject = rate_limit_ip_key(remote_ip) if remote_ip else None
    if lockout_subject:
        retry_after = await API_KEY_FAILURE_LOCKOUT.retry_after(lockout_subject)
        if retry_after:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail='Too many failed authentication attempts',
                headers={'Retry-After': str(retry_after)},
            )

    token = await web_api_token_service.authenticate(
        db,
        api_key,
        remote_ip=remote_ip,
    )

    if not token:
        await db.rollback()
        lock_seconds = await API_KEY_FAILURE_LOCKOUT.record_failure(lockout_subject) if lockout_subject else 0
        logger.warning(
            'Web API request with an invalid or expired key',
            remote_ip=remote_ip,
            path=request.url.path,
            lock_seconds=lock_seconds,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired API key',
        )

    await db.commit()
    return token
