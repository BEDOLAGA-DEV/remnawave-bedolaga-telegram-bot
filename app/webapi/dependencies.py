from __future__ import annotations

from collections.abc import AsyncGenerator

import structlog
from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.database import AsyncSessionLocal
from app.database.models import WebApiToken
from app.services.web_api_token_service import web_api_token_service


logger = structlog.get_logger(__name__)

api_key_header_scheme = APIKeyHeader(name='X-API-Key', auto_error=False)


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

    token = await web_api_token_service.authenticate(
        db,
        api_key,
        remote_ip=request.client.host if request.client else None,
    )

    if not token:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid or expired API key',
        )

    await db.commit()
    return token
