"""Request body size limits for the unified HTTP app.

FastAPI parses JSON and form bodies before it resolves route dependencies, so a
route's auth runs only after the whole body has been read. One process serves the
bot, the cabinet and every webhook, which means a single oversized body can take
all of them down. ``RequestBodyLimitMiddleware`` caps the body per path before
the route runs: a declared ``Content-Length`` over the budget gets 413 without
reading anything, and a chunked body is counted as it streams and stopped with
413 as soon as it crosses the budget.

Budgets follow the real upload limits of the routes, read at call time, so a
changed ``MEDIA_MAX_VIDEO_SIZE_MB`` applies without a restart.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import aclosing

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings


MIB = 1024 * 1024

DEFAULT_BODY_LIMIT = 1 * MIB
# Multipart framing and form fields on top of the file itself.
MULTIPART_OVERHEAD = 1 * MIB
UPLOAD_BODY_LIMIT = 12 * MIB
# Web API backup restore reads the whole file into memory.
MAX_BACKUP_UPLOAD_BYTES = 1024 * MIB

_TOO_LARGE_DETAIL = 'Request body too large'


class RequestBodyTooLarge(HTTPException):
    """Raised from ``receive`` once a streamed body crosses its budget.

    An ``HTTPException`` on purpose: FastAPI re-raises it from body parsing
    instead of turning it into a 400, and the exception middleware renders 413.
    """

    def __init__(self) -> None:
        super().__init__(status_code=413, detail=_TOO_LARGE_DETAIL)


def _video_upload_limit() -> int:
    return max(UPLOAD_BODY_LIMIT, int(settings.MEDIA_MAX_VIDEO_SIZE_MB) * MIB + MULTIPART_OVERHEAD)


def _webapi_media_upload_limit() -> int:
    from app.webapi.routes.media import max_media_upload_bytes

    return max_media_upload_bytes() + MULTIPART_OVERHEAD


def _backup_upload_limit() -> int:
    return MAX_BACKUP_UPLOAD_BYTES + MULTIPART_OVERHEAD


def _dpichecker_limit() -> int:
    from app.webserver.dpichecker_webhook import MAX_BODY_BYTES

    return MAX_BODY_BYTES


_PATH_LIMITS: dict[str, Callable[[], int]] = {
    # Cabinet: ticket media (10 MB file), branding logo (5 MB), Overpay .p12 (1 MB).
    '/cabinet/media/upload': lambda: UPLOAD_BODY_LIMIT,
    '/cabinet/branding/logo': lambda: UPLOAD_BODY_LIMIT,
    '/cabinet/admin/overpay/certificate': lambda: UPLOAD_BODY_LIMIT,
    # Cabinet: news media and the start-menu video follow MEDIA_MAX_VIDEO_SIZE_MB.
    '/cabinet/admin/news/media/upload': _video_upload_limit,
    '/cabinet/branding/bot-start-video': _video_upload_limit,
    # Web API uploads.
    '/media/upload': _webapi_media_upload_limit,
    '/backups/upload': _backup_upload_limit,
    # DPI//CHECKER sends full check results, up to a few MB.
    '/dpichecker/webhook': _dpichecker_limit,
}


def resolve_body_limit(path: str) -> int:
    """Body budget in bytes for a request path."""
    normalized = path.rstrip('/') or '/'
    resolver = _PATH_LIMITS.get(normalized)
    return resolver() if resolver is not None else DEFAULT_BODY_LIMIT


def _route_path(scope: Scope) -> str:
    path = scope.get('path') or '/'
    root_path = scope.get('root_path') or ''
    if root_path and path.startswith(root_path):
        path = path[len(root_path) :] or '/'
    return path


def _declared_length(scope: Scope) -> int | None:
    raw = Headers(scope=scope).get('content-length')
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _too_large_response() -> JSONResponse:
    return JSONResponse({'detail': _TOO_LARGE_DETAIL}, status_code=413, headers={'Connection': 'close'})


class RequestBodyLimitMiddleware:
    """Pure ASGI per-path request body limit (declared and streamed bytes)."""

    def __init__(self, app: ASGIApp, resolve_limit: Callable[[str], int] = resolve_body_limit) -> None:
        self.app = app
        self.resolve_limit = resolve_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        limit = self.resolve_limit(_route_path(scope))
        declared = _declared_length(scope)
        if declared is not None and declared > limit:
            await _too_large_response()(scope, receive, send)
            return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            if received > limit:
                raise RequestBodyTooLarge
            message = await receive()
            if message['type'] == 'http.request':
                received += len(message.get('body', b''))
                if received > limit:
                    raise RequestBodyTooLarge
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message['type'] == 'http.response.start':
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except RequestBodyTooLarge:
            if response_started:
                raise
            await _too_large_response()(scope, receive, send)


async def read_body_limited(request: Request, max_bytes: int) -> bytes | None:
    """Read the request body, or return ``None`` once it exceeds ``max_bytes``.

    A declared ``Content-Length`` over the limit is refused before reading.
    """
    declared = request.headers.get('content-length')
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                return None
        except ValueError:
            pass

    body = bytearray()
    async with aclosing(request.stream()) as stream:
        async for chunk in stream:
            body.extend(chunk)
            if len(body) > max_bytes:
                return None
    return bytes(body)
