"""Розыгрыши в кабинете пользователя: раздел, «Мои билеты», анкета и согласия.

Кабинет сам не коммитит: каждый изменяющий эндпоинт вызывает ``db.commit()``.
"""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import User
from app.services.raffle import menu_cache, pii, profile as profile_service, views
from app.services.raffle.errors import RaffleError
from app.services.raffle.i18n import pick_text
from app.services.raffle.profile import ProfileValidationError

from ..dependencies import get_cabinet_db, get_current_cabinet_user
from ..ip_utils import get_client_ip
from ..schemas.raffles import (
    AcceptRulesResponse,
    PublicNumbersResponse,
    PublishedNumbersResponse,
    RaffleCardResponse,
    RaffleListItem,
    RaffleSummaryResponse,
    UserProfileResponse,
    UserProfileUpdateRequest,
    UserTicketsResponse,
)


logger = structlog.get_logger(__name__)

router = APIRouter(prefix='/raffles', tags=['Cabinet Raffles'])

_CONSENT_SOURCE = 'cabinet'


def _lang(user: User) -> str:
    return getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE


def _ip(request: Request) -> str | None:
    try:
        return get_client_ip(request)
    except HTTPException:
        return None


def _disabled() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={'code': 'raffles_disabled'})


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={'code': 'raffle_not_found'})


def _ensure_enabled() -> None:
    if not settings.RAFFLES_ENABLED:
        raise _disabled()


def _profile_error(error: ProfileValidationError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={'code': 'invalid_field', 'field': error.field, 'reason': error.code},
    )


async def _raffle_error(db: AsyncSession, error: RaffleError) -> HTTPException:
    details = dict(error.details)
    if details.pop('persist', False):
        await db.commit()
    else:
        await db.rollback()
    return HTTPException(status_code=error.status, detail={'code': error.code, **details})


@router.get('/summary', response_model=RaffleSummaryResponse)
async def raffles_summary(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Флаг навигации кабинета: есть ли опубликованный активный/замороженный розыгрыш."""
    if not settings.RAFFLES_ENABLED:
        return RaffleSummaryResponse(enabled=False, has_visible=False, active_id=None)
    active_id = await views.has_visible_raffle(db)
    menu_cache.set_visible(active_id)
    banner = await views.dashboard_banner(db, active_id, user, _lang(user))
    return RaffleSummaryResponse(enabled=True, has_visible=active_id is not None, active_id=active_id, banner=banner)


@router.get('', response_model=list[RaffleListItem])
async def list_raffles(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _ensure_enabled()
    return await views.raffle_list(db, user, _lang(user))


@router.get('/public/{raffle_id}/numbers', response_model=PublicNumbersResponse)
async def get_public_numbers(
    raffle_id: int,
    request: Request,
    lang: str | None = Query(default=None, max_length=8),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Публичная страница «эфирный номер → публичный код» без входа (решение владельца №13).

    Только после эфира (``completed``) и если админ включил ``publish_numbers_after_draw``.
    Без ПДн: номер, код и пометка «исключён».
    """
    _ensure_enabled()
    from app.utils.cache import RateLimitCache

    ip = _ip(request)
    if ip and await RateLimitCache.is_ip_rate_limited(ip, 'raffle_public_numbers', limit=30, window=60):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail={'code': 'rate_limited'})
    raffle = await views.public_numbers_raffle(db, raffle_id)
    if raffle is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={'code': 'numbers_not_published'})
    items = await views.published_numbers(db, raffle) or []
    return PublicNumbersResponse(
        raffle_id=raffle.id,
        title=pick_text(raffle.title_i18n, lang or settings.DEFAULT_LANGUAGE),
        draw_at=raffle.draw_at,
        completed_at=raffle.completed_at,
        snapshot_hash=raffle.snapshot_hash,
        total=len(items),
        items=items,
    )


@router.get('/profile', response_model=UserProfileResponse)
async def get_profile(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _ensure_enabled()
    return await views.profile_view(db, user, _lang(user))


@router.put('/profile', response_model=UserProfileResponse)
async def update_profile(
    payload: UserProfileUpdateRequest,
    request: Request,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Сохранить анкету. Пересчитывает «ожидает анкеты» ↔ «активен» в незамороженных розыгрышах."""
    _ensure_enabled()
    try:
        await profile_service.save_profile(
            db,
            user,
            payload.values,
            pd_consent=payload.pd_consent,
            source=_CONSENT_SOURCE,
            ip_address=_ip(request),
        )
    except ProfileValidationError as error:
        await db.rollback()
        raise _profile_error(error) from None
    except pii.PiiKeyMissing:
        # Ключ шифрования анкет не настроен: открытый текст ПДн не сохраняем.
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail={'code': 'profile_storage_unavailable'}
        ) from None
    await db.commit()
    return await views.profile_view(db, user, _lang(user))


@router.delete('/profile', status_code=status.HTTP_204_NO_CONTENT)
async def delete_profile(
    request: Request,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Удалить анкету и отозвать согласие на ПДн (§7.4)."""
    _ensure_enabled()
    await profile_service.delete_profile(db, user, source=_CONSENT_SOURCE, ip_address=_ip(request))
    await db.commit()


@router.get('/{raffle_id}', response_model=RaffleCardResponse)
async def get_raffle(
    raffle_id: int,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _ensure_enabled()
    raffle = await views.get_visible_raffle(db, raffle_id)
    if raffle is None:
        raise _not_found()
    return await views.raffle_card(db, raffle, user, _lang(user))


@router.get('/{raffle_id}/tickets', response_model=UserTicketsResponse)
async def get_my_tickets(
    raffle_id: int,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _ensure_enabled()
    raffle = await views.get_visible_raffle(db, raffle_id)
    if raffle is None:
        raise _not_found()
    return await views.user_tickets(db, raffle, user.id, page=page, limit=limit)


@router.get('/{raffle_id}/numbers', response_model=PublishedNumbersResponse)
async def get_published_numbers(
    raffle_id: int,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Список «эфирный номер → публичный код» после эфира (если админ включил публикацию)."""
    _ensure_enabled()
    raffle = await views.get_visible_raffle(db, raffle_id)
    if raffle is None:
        raise _not_found()
    items = await views.published_numbers(db, raffle)
    if items is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={'code': 'numbers_not_published'})
    return PublishedNumbersResponse(raffle_id=raffle.id, snapshot_hash=raffle.snapshot_hash, items=items)


@router.post('/{raffle_id}/accept-rules', response_model=AcceptRulesResponse)
async def accept_rules(
    raffle_id: int,
    request: Request,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _ensure_enabled()
    raffle = await views.get_visible_raffle(db, raffle_id)
    if raffle is None:
        raise _not_found()
    try:
        participation = await profile_service.accept_rules(
            db, user, raffle, source=_CONSENT_SOURCE, ip_address=_ip(request)
        )
    except RaffleError as error:
        raise await _raffle_error(db, error) from None
    accepted_at = participation.rules_accepted_at
    await db.commit()
    return AcceptRulesResponse(accepted_at=accepted_at)
