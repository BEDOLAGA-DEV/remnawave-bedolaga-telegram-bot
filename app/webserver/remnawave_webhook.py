"""
FastAPI router for receiving incoming webhooks from RemnaWave backend.

Handles HMAC-SHA256 signature verification, payload parsing, and
event dispatch to RemnaWaveWebhookService.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime

import structlog
from aiogram import Bot
from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from app.config import settings
from app.database.database import AsyncSessionLocal
from app.services.remnawave_webhook_service import RemnaWaveWebhookService
from app.webserver.body_limit import read_body_limited


logger = structlog.get_logger(__name__)

# Max accepted webhook payload size (64 KB) to prevent memory exhaustion DoS
_MAX_BODY_SIZE = 64 * 1024


def _verify_signature(raw_body: bytes, received_signature: str, secret: str) -> bool:
    """Verify HMAC-SHA256 signature from RemnaWave backend."""
    expected = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, received_signature)


# Подпись покрывает только тело, без метки времени и nonce: перехваченное
# подписанное событие (user.disabled, user.expired…) можно переиграть. Повтор
# того же тела в пределах окна отсекается по хэшу в Redis, событие старше окна —
# по его timestamp.
_REPLAY_WINDOW_SECONDS = 24 * 60 * 60
_REPLAY_KEY_PREFIX = 'remnawave_webhook:seen:'


def _replay_key(raw_body: bytes) -> str:
    return _REPLAY_KEY_PREFIX + hashlib.sha256(raw_body).hexdigest()


def _is_stale_event(payload: dict) -> bool:
    raw = payload.get('timestamp')
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        sent_at = datetime.fromisoformat(raw.strip().replace('Z', '+00:00'))
    except ValueError:
        return False
    if sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=UTC)
    return (datetime.now(UTC) - sent_at).total_seconds() > _REPLAY_WINDOW_SECONDS


async def _mark_seen(raw_body: bytes) -> bool:
    """True — тело встречается впервые. Без Redis не блокируем: синхронизация с панелью важнее."""
    from app.utils.cache import cache

    if not cache._connected or cache.redis_client is None:
        return True
    try:
        return bool(await cache.redis_client.set(_replay_key(raw_body), '1', ex=_REPLAY_WINDOW_SECONDS, nx=True))
    except Exception as error:
        logger.warning('RemnaWave webhook: Redis недоступен для дедупликации', error=error)
        return True


async def _forget_seen(raw_body: bytes) -> None:
    """Событие не обработано по инфраструктурной причине — повтор панели должен пройти."""
    from app.utils.cache import cache

    if not cache._connected or cache.redis_client is None:
        return
    try:
        await cache.redis_client.delete(_replay_key(raw_body))
    except Exception as error:
        logger.warning('RemnaWave webhook: не удалось снять отметку дедупликации', error=error)


def create_remnawave_webhook_router(bot: Bot, webhook_service: RemnaWaveWebhookService | None = None) -> APIRouter:
    """Build the FastAPI router for RemnaWave webhooks.

    Service is injectable so the caller (`unified_app.create_unified_app`) can
    own the service lifecycle (startup/shutdown hooks), keeping it consistent
    with the way `TelegramWebhookProcessor` is wired up next to it. When the
    service isn't passed in (e.g. legacy callers, tests), a fresh one is
    instantiated — but in that case the in-flight node-event coalescing
    buffer won't be drained on shutdown.
    """
    router = APIRouter()
    if webhook_service is None:
        webhook_service = RemnaWaveWebhookService(bot)
    webhook_path = settings.REMNAWAVE_WEBHOOK_PATH

    @router.get(webhook_path)
    async def remnawave_webhook_health() -> JSONResponse:
        return JSONResponse(
            {
                'status': 'ok',
                'service': 'remnawave_webhook',
                'enabled': settings.is_remnawave_webhook_enabled(),
            }
        )

    @router.post(webhook_path)
    async def remnawave_webhook(request: Request) -> JSONResponse:
        raw_body = await read_body_limited(request, _MAX_BODY_SIZE)
        if raw_body is None:
            logger.warning('RemnaWave webhook: payload too large', content_length=request.headers.get('content-length'))
            return JSONResponse(
                {'status': 'error', 'reason': 'payload_too_large'},
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        if not raw_body:
            return JSONResponse(
                {'status': 'error', 'reason': 'empty_body'},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        # Verify HMAC-SHA256 signature (always required)
        secret = settings.REMNAWAVE_WEBHOOK_SECRET
        if not secret:
            logger.error('RemnaWave webhook: secret not configured, rejecting request')
            return JSONResponse(
                {'status': 'error', 'reason': 'webhook_not_configured'},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        signature = request.headers.get('X-Remnawave-Signature') or ''
        if not signature:
            logger.warning('RemnaWave webhook: missing signature header')
            return JSONResponse(
                {'status': 'error', 'reason': 'missing_signature'},
                status_code=status.HTTP_401_UNAUTHORIZED,
            )

        if not _verify_signature(raw_body, signature, secret):
            logger.warning('RemnaWave webhook: invalid signature')
            return JSONResponse(
                {'status': 'error', 'reason': 'invalid_signature'},
                status_code=status.HTTP_401_UNAUTHORIZED,
            )

        # Parse JSON payload
        try:
            payload = json.loads(raw_body.decode('utf-8'))
        except json.JSONDecodeError:
            return JSONResponse(
                {'status': 'error', 'reason': 'invalid_json'},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        # Extract and validate event info. Recent RemnaWave payloads send only
        # the fully-qualified event name (for example "user.modified") without
        # a separate top-level scope field.
        event = str(payload.get('event', '') or '').strip()
        scope = str(payload.get('scope', '') or '').strip()
        data = payload.get('data')

        if not event:
            logger.warning('RemnaWave webhook: missing event')
            return JSONResponse(
                {'status': 'error', 'reason': 'missing_event'},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        if not scope and '.' in event:
            scope = event.split('.', 1)[0]

        if _is_stale_event(payload):
            logger.warning('RemnaWave webhook: событие старше окна повтора, пропускаем', event_name=event)
            return JSONResponse({'status': 'ok', 'processed': False, 'reason': 'stale'})

        if not await _mark_seen(raw_body):
            logger.warning('RemnaWave webhook: повтор уже обработанного события, пропускаем', event_name=event)
            return JSONResponse({'status': 'ok', 'processed': False, 'reason': 'duplicate'})

        if not isinstance(data, dict):
            data = {}

        # Inject meta into data so handlers can access it via data.get('_meta')
        meta = payload.get('meta')
        if isinstance(meta, dict):
            data['_meta'] = meta

        # RemnaWave sends event as full qualified name (e.g. "user.modified"),
        # so we use event directly instead of concatenating scope + event.
        event_name = event
        logger.info('RemnaWave webhook received', scope=scope, event_name=event_name)

        # Process event — return 200 to prevent retries for application-level errors.
        # Only return non-200 for infrastructure failures (DB unavailable).
        # Admin-only events (node/service/crm) don't need a DB session.
        # Dual events (admin + user, e.g. torrent_blocker.report) need DB for user handler.
        if webhook_service.is_admin_event(event_name) and not webhook_service.needs_db_session(event_name):
            try:
                processed = await webhook_service.process_event(None, event_name, data)
                return JSONResponse({'status': 'ok', 'processed': processed})
            except Exception:
                logger.exception('RemnaWave webhook processing error', event_name=event_name)
                return JSONResponse({'status': 'ok', 'processed': False})

        # User events and dual events require a DB session
        try:
            async with AsyncSessionLocal() as db:
                try:
                    processed = await webhook_service.process_event(db, event_name, data)
                    await db.commit()
                    return JSONResponse({'status': 'ok', 'processed': processed})
                except Exception:
                    await db.rollback()
                    logger.exception('RemnaWave webhook processing error', event_name=event_name)
                    return JSONResponse({'status': 'ok', 'processed': False})
        except Exception:
            logger.error('RemnaWave webhook: failed to get database session')
            await _forget_seen(raw_body)
            return JSONResponse(
                {'status': 'error', 'reason': 'database_unavailable'},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    return router
