"""Админка розыгрышей: CRUD, пороги, призы, анкета, уведомления, участники,
начисления, статистика, выгрузка, заморозка, эфирная панель, победители, журнал.

Права: ``raffle:read`` / ``raffle:edit`` / ``raffle:draw`` / ``raffle:pii``.
Кабинет сам не коммитит — каждый изменяющий эндпоинт вызывает ``db.commit()``.
Ответы эфира (``/live*``) не содержат ПДн; контакты — отдельный эндпоинт с
``raffle:pii``. Каждый доступ к ПДн пишется в журнал эфира и в журнал админов.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import Raffle, User
from app.services.permission_service import PermissionService
from app.services.raffle import annul, export, freeze, lifecycle, live, queries
from app.services.raffle.audit import append_event
from app.services.raffle.constants import EV_EXPORT, EV_PARTICIPANTS_CONTACTS
from app.services.raffle.errors import RaffleError

from ..dependencies import get_cabinet_db, require_permission
from ..ip_utils import get_client_ip
from ..schemas.raffles import (
    AdminListResponse,
    AdminRaffleDetail,
    AnnulAwardRequest,
    AnnulResponse,
    CompleteRequest,
    CompleteResponse,
    DrawLogResponse,
    FreezeResponse,
    HandoverRequest,
    LiveContactsResponse,
    LiveFixWinnerRequest,
    LiveLookupRequest,
    LiveLookupResponse,
    LiveStateResponse,
    LiveWinnerResponse,
    MediaUploadResponse,
    NotificationRulesRequest,
    NotificationTestRequest,
    PrizesRequest,
    ProfileLinkResponse,
    PublishRequest,
    RaffleCreateRequest,
    RafflePatchRequest,
    RevokeWinnerRequest,
    ThresholdsRequest,
)


logger = structlog.get_logger(__name__)

router = APIRouter(prefix='/admin/raffles', tags=['Cabinet Admin Raffles'])

_BYTES_PER_MB = 1024 * 1024
# Явный null в этих полях означает «не менять» — у колонок нет NULL.
_NOT_NULLABLE = (
    'title_i18n',
    'timezone',
    'profile_mode',
    'profile_fields',
    'one_prize_per_user',
    'carry_over_mode',
    'winner_carry_over_mode',
    'excluded_payment_methods',
    'exclude_admins',
    'publish_numbers_after_draw',
    'count_recurrent_payments',
)


# --- Помощники ------------------------------------------------------------------------


def _lang(admin: User) -> str:
    return getattr(admin, 'language', None) or settings.DEFAULT_LANGUAGE


def _ip(request: Request) -> str | None:
    try:
        return get_client_ip(request)
    except HTTPException:
        return None


async def _fail(db: AsyncSession, error: RaffleError) -> HTTPException:
    """RaffleError → HTTP. ``persist`` — журнал отказа нужно сохранить до ответа."""
    details = dict(error.details)
    if details.pop('persist', False):
        await db.commit()
    else:
        await db.rollback()
    return HTTPException(status_code=error.status, detail={'code': error.code, **details})


async def _has_permission(db: AsyncSession, admin: User, permission: str) -> bool:
    allowed, _reason = await PermissionService.check_permission(db, admin, permission)
    return bool(allowed)


async def _log_pii_access(
    db: AsyncSession, request: Request, admin: User, *, action: str, raffle_id: int, details: dict[str, Any]
) -> None:
    await PermissionService.log_action(
        db,
        user_id=admin.id,
        action=action,
        resource_type='raffle',
        resource_id=str(raffle_id),
        details=details,
        ip_address=_ip(request),
        user_agent=request.headers.get('user-agent', ''),
        request_method=request.method,
        request_path=str(request.url.path),
    )


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or settings.TIMEZONE or 'UTC')
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={'code': 'invalid_timezone'}
        ) from None


def _normalize_dates(data: dict[str, Any], tz_name: str | None) -> dict[str, Any]:
    """Дата без смещения — время в TZ розыгрыша; на сервере всё переводится в UTC."""
    zone = None
    for field in ('accrual_starts_at', 'accrual_ends_at', 'draw_at'):
        value = data.get(field)
        if isinstance(value, datetime):
            if value.tzinfo is None:
                zone = zone or _zone(tz_name)
                value = value.replace(tzinfo=zone)
            data[field] = value.astimezone(UTC)
    return data


def _write_payload(model) -> dict[str, Any]:
    data = model.model_dump(exclude_unset=True, exclude={'version'})
    for field in _NOT_NULLABLE:
        if field in data and data[field] is None:
            del data[field]
    if 'profile_fields' in data and data['profile_fields'] is not None:
        data['profile_fields'] = {k: dict(v) for k, v in data['profile_fields'].items()}
    return data


async def _detail(db: AsyncSession, raffle: Raffle, admin: User) -> dict[str, Any]:
    await db.refresh(raffle)
    return await queries.raffle_detail(db, raffle, _lang(admin))


# --- Список, история, медиа (статические пути — до /{raffle_id}) ----------------------


@router.get('', response_model=AdminListResponse)
async def list_raffles(
    status_filter: str | None = Query(default=None, alias='status'),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    admin: User = Depends(require_permission('raffle:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    return await queries.list_raffles(db, lang=_lang(admin), status=status_filter, page=page, limit=limit)


@router.post('', response_model=AdminRaffleDetail, status_code=status.HTTP_201_CREATED)
async def create_raffle(
    payload: RaffleCreateRequest,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    data = _normalize_dates(_write_payload(payload), payload.timezone)
    try:
        raffle = await lifecycle.create_raffle(db, data, actor_user_id=admin.id)
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return await _detail(db, raffle, admin)


@router.get('/history', response_model=AdminListResponse)
async def raffles_history(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    admin: User = Depends(require_permission('raffle:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    return await queries.history(db, lang=_lang(admin), page=page, limit=limit)


@router.post('/media/upload', response_model=MediaUploadResponse, status_code=status.HTTP_201_CREATED)
async def upload_banner(
    request: Request,
    file: UploadFile = File(...),
    admin: User = Depends(require_permission('raffle:edit')),
):
    """Баннер розыгрыша: то же хранилище MEDIA_UPLOAD_DIR, что у новостей. Только изображения."""
    from PIL import Image as PILImage

    from app.services.news_media_service import detect_file_type, ensure_upload_dirs, is_storage_error, save_image
    from app.utils.public_url import public_url

    max_bytes = settings.MEDIA_MAX_IMAGE_SIZE_MB * _BYTES_PER_MB
    data = await file.read(max_bytes + 1)
    await file.close()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail={'code': 'empty_file'})
    if len(data) > max_bytes:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail={'code': 'file_too_large'})
    try:
        media_type, _ext = detect_file_type(data)
    except ValueError:
        media_type = None
    if media_type != 'image':
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail={'code': 'unsupported_media_type'}
        )
    upload_path = settings.get_media_upload_path()
    try:
        await asyncio.to_thread(ensure_upload_dirs, upload_path)
        saved = await save_image(
            data, upload_path, max_dim=settings.MEDIA_IMAGE_MAX_DIMENSION, quality=settings.MEDIA_JPEG_QUALITY
        )
    except (ValueError, OSError, PILImage.DecompressionBombError) as exc:
        if is_storage_error(exc):
            logger.error(
                'Нет записи в папку загрузок: проверьте права и свободное место',
                upload_path=str(upload_path),
                error=str(exc),
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail={'code': 'media_storage_unavailable'}
            ) from None
        logger.warning('Не удалось сохранить баннер розыгрыша', error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={'code': 'media_processing_failed'}
        ) from None
    logger.info('Загружен баннер розыгрыша', admin_id=admin.id, filename=saved.filename)
    url = public_url(request, request.url.replace(path=f'/uploads/{saved.relative_path}', query=''))
    return MediaUploadResponse(banner_media_path=saved.relative_path, url=url)


# --- Карточка и переходы ----------------------------------------------------------------


@router.get('/{raffle_id}', response_model=AdminRaffleDetail)
async def get_raffle(
    raffle_id: int,
    admin: User = Depends(require_permission('raffle:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        raffle = await queries.get_raffle(db, raffle_id)
    except RaffleError as error:
        raise await _fail(db, error) from None
    return await queries.raffle_detail(db, raffle, _lang(admin))


@router.patch('/{raffle_id}', response_model=AdminRaffleDetail)
async def patch_raffle(
    raffle_id: int,
    payload: RafflePatchRequest,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        current = await queries.get_raffle(db, raffle_id)
        data = _normalize_dates(_write_payload(payload), payload.timezone or current.timezone)
        raffle = await lifecycle.update_raffle(db, raffle_id, data, version=payload.version, actor_user_id=admin.id)
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return await _detail(db, raffle, admin)


async def _transition(db: AsyncSession, admin: User, coro) -> dict[str, Any]:
    try:
        raffle = await coro
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return await _detail(db, raffle, admin)


@router.post('/{raffle_id}/publish', response_model=AdminRaffleDetail)
async def publish_raffle(
    raffle_id: int,
    payload: PublishRequest | None = None,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Публикация. После выключения в период начисления — ``catch_up_missed`` (решение №17)."""
    catch_up = payload.catch_up_missed if payload is not None else None
    return await _transition(db, admin, lifecycle.set_published(db, raffle_id, True, catch_up_missed=catch_up))


@router.post('/{raffle_id}/unpublish', response_model=AdminRaffleDetail)
async def unpublish_raffle(
    raffle_id: int,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    return await _transition(db, admin, lifecycle.set_published(db, raffle_id, False))


@router.post('/{raffle_id}/activate', response_model=AdminRaffleDetail)
async def activate_raffle(
    raffle_id: int,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    return await _transition(db, admin, lifecycle.activate(db, raffle_id))


@router.post('/{raffle_id}/cancel', response_model=AdminRaffleDetail)
async def cancel_raffle(
    raffle_id: int,
    request: Request,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    return await _transition(db, admin, lifecycle.cancel(db, raffle_id, actor_user_id=admin.id, ip=_ip(request)))


@router.post('/{raffle_id}/complete', response_model=CompleteResponse)
async def complete_raffle(
    raffle_id: int,
    request: Request,
    payload: CompleteRequest | None = None,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        result = await lifecycle.complete(
            db,
            raffle_id,
            actor_user_id=admin.id,
            carry_over_target_id=payload.carry_over_target_id if payload else None,
            ip=_ip(request),
        )
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return CompleteResponse(raffle_id=raffle_id, status='completed', **result)


# --- Пороги, призы, уведомления -------------------------------------------------------


@router.put('/{raffle_id}/thresholds', response_model=AdminRaffleDetail)
async def put_thresholds(
    raffle_id: int,
    payload: ThresholdsRequest,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        await lifecycle.replace_thresholds(db, raffle_id, [item.model_dump() for item in payload.items])
        raffle = await queries.get_raffle(db, raffle_id)
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return await _detail(db, raffle, admin)


@router.put('/{raffle_id}/prizes', response_model=AdminRaffleDetail)
async def put_prizes(
    raffle_id: int,
    payload: PrizesRequest,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        await lifecycle.replace_prizes(db, raffle_id, [item.model_dump() for item in payload.items])
        raffle = await queries.get_raffle(db, raffle_id)
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return await _detail(db, raffle, admin)


@router.put('/{raffle_id}/notifications', response_model=AdminRaffleDetail)
async def put_notifications(
    raffle_id: int,
    payload: NotificationRulesRequest,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        await lifecycle.replace_notification_rules(db, raffle_id, [item.model_dump() for item in payload.items])
        raffle = await queries.get_raffle(db, raffle_id)
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return await _detail(db, raffle, admin)


@router.post('/{raffle_id}/notifications/test')
async def send_notification_test(
    raffle_id: int,
    payload: NotificationTestRequest,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, str]:
    """Отправить себе выбранное правило (оба канала, если у админа есть Telegram/почта)."""
    from app.services.raffle.notifications import send_test_notification

    try:
        result = await send_test_notification(
            db, raffle_id, event_key=payload.event_key, offset_days=payload.offset_days, user=admin
        )
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return result


# --- Участники, начисления, статистика, выгрузка ----------------------------------------


@router.get('/{raffle_id}/participants')
async def list_participants(
    raffle_id: int,
    request: Request,
    q: str | None = Query(default=None, max_length=64),
    status_filter: str | None = Query(default=None, alias='status'),
    has_profile: bool | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    admin: User = Depends(require_permission('raffle:read')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    """Без ``raffle:pii`` поля анкеты не приходят вовсе (только id и маска ника)."""
    include_pii = await _has_permission(db, admin, 'raffle:pii')
    try:
        result = await queries.participants(
            db,
            raffle_id,
            include_pii=include_pii,
            q=q,
            status=status_filter,
            has_profile=has_profile,
            page=page,
            limit=limit,
        )
    except RaffleError as error:
        raise await _fail(db, error) from None
    if include_pii and result['items']:
        details = {'page': page, 'count': len(result['items'])}
        await append_event(
            db, raffle_id, EV_PARTICIPANTS_CONTACTS, actor_user_id=admin.id, ip=_ip(request), details=details
        )
        await _log_pii_access(db, request, admin, action='raffle:pii', raffle_id=raffle_id, details=details)
        await db.commit()
    return result


@router.get('/{raffle_id}/accruals', response_model=AdminListResponse)
async def list_accruals(
    raffle_id: int,
    status_filter: str | None = Query(default=None, alias='status'),
    user_id: int | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    admin: User = Depends(require_permission('raffle:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        return await queries.accruals(db, raffle_id, status=status_filter, user_id=user_id, page=page, limit=limit)
    except RaffleError as error:
        raise await _fail(db, error) from None


@router.post('/{raffle_id}/accruals/{award_id}/annul', response_model=AnnulResponse)
async def annul_accrual(
    raffle_id: int,
    award_id: int,
    payload: AnnulAwardRequest,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Ручное аннулирование билетов платежа (провайдеры без автоматических возвратов)."""
    result = await annul.annul_award_by_admin(db, raffle_id, award_id, actor_user_id=admin.id, reason=payload.reason)
    if result is None:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={'code': 'award_not_found'})
    await db.commit()
    return AnnulResponse(
        awards_annulled=result.awards_annulled,
        tickets_annulled=result.tickets_annulled,
        winners_revoked=result.winners_revoked,
    )


@router.get('/{raffle_id}/stats')
async def raffle_stats(
    raffle_id: int,
    admin: User = Depends(require_permission('raffle:read')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    try:
        return await queries.stats(db, raffle_id)
    except RaffleError as error:
        raise await _fail(db, error) from None


@router.get('/{raffle_id}/export')
async def export_raffle(
    raffle_id: int,
    request: Request,
    kind: str = Query(default='participants'),
    fmt: str = Query(default='csv', alias='format'),
    admin: User = Depends(require_permission('raffle:pii')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Выгрузка с ПДн — право ``raffle:pii``. Форматы: ``csv`` и ``xlsx``."""
    try:
        content, rows = await export.export_file(db, raffle_id, kind, fmt=fmt, lang=_lang(admin))
    except RaffleError as error:
        raise await _fail(db, error) from None
    details = {'kind': kind, 'format': fmt, 'rows': rows}
    await append_event(db, raffle_id, EV_EXPORT, actor_user_id=admin.id, ip=_ip(request), details=details)
    await _log_pii_access(db, request, admin, action='raffle:pii', raffle_id=raffle_id, details=details)
    await db.commit()
    timestamp = datetime.now(UTC).strftime('%Y%m%d_%H%M%S')
    filename = f'raffle_{raffle_id}_{kind}_{timestamp}.{fmt}'
    logger.info('Выгрузка розыгрыша', admin_id=admin.id, raffle_id=raffle_id, kind=kind, fmt=fmt, rows=rows)
    return StreamingResponse(
        iter([content]),
        media_type=export.EXPORT_MEDIA_TYPES[fmt],
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


# --- Заморозка ------------------------------------------------------------------------


@router.post('/{raffle_id}/freeze', response_model=FreezeResponse)
async def freeze_raffle(
    raffle_id: int,
    request: Request,
    admin: User = Depends(require_permission('raffle:draw')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        result = await freeze.freeze_raffle(db, raffle_id, actor_user_id=admin.id, ip=_ip(request))
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return FreezeResponse(
        raffle_id=result.raffle_id,
        entries_count=result.entries_count,
        snapshot_hash=result.snapshot_hash,
        excluded_users=result.excluded_users,
        reconciled=result.reconciled,
    )


@router.post('/{raffle_id}/unfreeze', response_model=AdminRaffleDetail)
async def unfreeze_raffle(
    raffle_id: int,
    request: Request,
    admin: User = Depends(require_permission('raffle:draw')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    return await _transition(db, admin, freeze.unfreeze_raffle(db, raffle_id, actor_user_id=admin.id, ip=_ip(request)))


# --- Эфирная панель (без ПДн) ---------------------------------------------------------


@router.get('/{raffle_id}/live', response_model=LiveStateResponse)
async def live_state(
    raffle_id: int,
    admin: User = Depends(require_permission('raffle:draw')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        return LiveStateResponse(**await live.live_state(db, raffle_id, _lang(admin)))
    except RaffleError as error:
        raise await _fail(db, error) from None


@router.post('/{raffle_id}/live/lookup', response_model=LiveLookupResponse)
async def live_lookup(
    raffle_id: int,
    payload: LiveLookupRequest,
    request: Request,
    admin: User = Depends(require_permission('raffle:draw')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        result = await live.lookup(db, raffle_id, actor_user_id=admin.id, input_raw=payload.input, ip=_ip(request))
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return LiveLookupResponse(**result)


@router.post('/{raffle_id}/live/lookups/{lookup_id}/contacts', response_model=LiveContactsResponse)
async def live_contacts(
    raffle_id: int,
    lookup_id: int,
    request: Request,
    admin: User = Depends(require_permission('raffle:draw', 'raffle:pii')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Окно ведущего. Только для последнего поиска этого админа (иначе 409 lookup_superseded)."""
    try:
        result = await live.lookup_contacts(db, raffle_id, lookup_id, actor_user_id=admin.id, ip=_ip(request))
    except RaffleError as error:
        raise await _fail(db, error) from None
    await _log_pii_access(
        db, request, admin, action='raffle:pii', raffle_id=raffle_id, details={'lookup_id': lookup_id}
    )
    await db.commit()
    return LiveContactsResponse(**result)


@router.get('/{raffle_id}/live/lookups/{lookup_id}/profile-link', response_model=ProfileLinkResponse)
async def live_profile_link(
    raffle_id: int,
    lookup_id: int,
    request: Request,
    admin: User = Depends(require_permission('raffle:pii', 'users:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        result = await live.lookup_profile_link(db, raffle_id, lookup_id, actor_user_id=admin.id, ip=_ip(request))
    except RaffleError as error:
        raise await _fail(db, error) from None
    await db.commit()
    return ProfileLinkResponse(**result)


@router.post('/{raffle_id}/live/winners', response_model=LiveWinnerResponse)
async def live_fix_winner(
    raffle_id: int,
    payload: LiveFixWinnerRequest,
    request: Request,
    admin: User = Depends(require_permission('raffle:draw')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        winner = await live.fix_winner(
            db,
            raffle_id,
            actor_user_id=admin.id,
            lookup_id=payload.lookup_id,
            prize_id=payload.prize_id,
            slot_no=payload.slot_no,
            ip=_ip(request),
        )
        response = LiveWinnerResponse(
            winner_id=winner.id, prize_id=winner.prize_id, slot_no=winner.slot_no, live_number=winner.live_number
        )
        await db.commit()
    except RaffleError as error:
        raise await _fail(db, error) from None
    except IntegrityError:
        # Частичные UNIQUE среди confirmed — последняя линия защиты при гонке вкладок.
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={'code': 'winner_conflict'}) from None
    return response


@router.post('/{raffle_id}/live/winners/{winner_id}/revoke', response_model=LiveWinnerResponse)
async def live_revoke_winner(
    raffle_id: int,
    winner_id: int,
    request: Request,
    payload: RevokeWinnerRequest | None = None,
    admin: User = Depends(require_permission('raffle:draw')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        winner = await live.revoke_winner(
            db,
            raffle_id,
            winner_id,
            actor_user_id=admin.id,
            reason=payload.reason if payload else None,
            ip=_ip(request),
        )
    except RaffleError as error:
        raise await _fail(db, error) from None
    response = LiveWinnerResponse(
        winner_id=winner.id, prize_id=winner.prize_id, slot_no=winner.slot_no, live_number=winner.live_number
    )
    await db.commit()
    return response


# --- Победители и журнал --------------------------------------------------------------


@router.get('/{raffle_id}/winners')
async def list_winners(
    raffle_id: int,
    request: Request,
    admin: User = Depends(require_permission('raffle:read')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    include_pii = await _has_permission(db, admin, 'raffle:pii')
    try:
        result = await queries.winners(db, raffle_id, include_pii=include_pii, lang=_lang(admin))
    except RaffleError as error:
        raise await _fail(db, error) from None
    if include_pii and result['items']:
        details = {'winners': len(result['items'])}
        await append_event(
            db, raffle_id, EV_PARTICIPANTS_CONTACTS, actor_user_id=admin.id, ip=_ip(request), details=details
        )
        await _log_pii_access(db, request, admin, action='raffle:pii', raffle_id=raffle_id, details=details)
        await db.commit()
    return result


@router.patch('/{raffle_id}/winners/{winner_id}/handover')
async def patch_handover(
    raffle_id: int,
    winner_id: int,
    payload: HandoverRequest,
    request: Request,
    admin: User = Depends(require_permission('raffle:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    try:
        winner = await live.update_handover(
            db,
            raffle_id,
            winner_id,
            actor_user_id=admin.id,
            handover_status=payload.handover_status,
            note=payload.note,
            ip=_ip(request),
        )
    except RaffleError as error:
        raise await _fail(db, error) from None
    response = {
        'winner_id': winner.id,
        'handover_status': winner.handover_status,
        'handover_note': winner.handover_note,
        'handed_over_at': winner.handed_over_at,
    }
    await db.commit()
    return response


@router.get('/{raffle_id}/draw-log', response_model=DrawLogResponse)
async def draw_log(
    raffle_id: int,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=100, ge=1, le=500),
    admin: User = Depends(require_permission('raffle:read')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    try:
        return await queries.draw_log(db, raffle_id, page=page, limit=limit)
    except RaffleError as error:
        raise await _fail(db, error) from None
