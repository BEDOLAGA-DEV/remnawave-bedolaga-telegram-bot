"""Request body size limits for the unified HTTP app.

FastAPI parses JSON and form bodies before it resolves route dependencies, so a
route's auth runs only after the whole body has been read. One process serves the
bot, the cabinet and every webhook, which means a single oversized body can take
all of them down. ``RequestBodyLimitMiddleware`` caps the body per path before
the route runs: a declared ``Content-Length`` over the budget gets 413 without
reading anything, and a chunked body is counted as it streams and stopped with
413 as soon as it crosses the budget.

Budgets follow the real upload limits of the routes, read at call time, so a
changed ``MEDIA_MAX_VIDEO_SIZE_MB`` applies without a restart. Budgets far above
the default (Web API uploads, admin videos) apply only to a request that carries
credentials; anyone else gets the default budget.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass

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
# NewsCreateRequest/NewsUpdateRequest allow 500 000 characters of content: up to
# 2 MB of UTF-8 for 4-byte characters, plus JSON escaping and the other fields.
NEWS_ARTICLE_BODY_LIMIT = 4 * MIB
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


async def _has_web_api_key(scope: Scope) -> bool:
    from app.webapi import dependencies

    return await dependencies.has_valid_api_token(Request(scope))


async def _has_cabinet_access_token(scope: Scope) -> bool:
    """A signed, unexpired cabinet access token; checked without the database."""
    authorization = Headers(scope=scope).get('authorization') or ''
    scheme, _, token = authorization.partition(' ')
    if scheme.lower() != 'bearer' or not token:
        return False
    from app.cabinet.auth.jwt_handler import get_token_payload

    return get_token_payload(token.strip(), expected_type='access') is not None


Credentials = Callable[[Scope], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class BodyBudget:
    """Body budget for a path.

    ``requires`` gates a budget above ``DEFAULT_BODY_LIMIT``: FastAPI parses
    (and spools to disk) multipart bodies before the route's auth runs, so a
    large budget applies only to a caller that already shows credentials.
    Everyone else gets the default budget.
    """

    limit: Callable[[], int]
    requires: Credentials | None = None


_DEFAULT_BUDGET = BodyBudget(lambda: DEFAULT_BODY_LIMIT)

_PATH_BUDGETS: dict[str, BodyBudget] = {
    # Cabinet: ticket media (10 MB file), branding logo (5 MB), Overpay .p12 (1 MB).
    '/cabinet/media/upload': BodyBudget(lambda: UPLOAD_BODY_LIMIT),
    '/cabinet/branding/logo': BodyBudget(lambda: UPLOAD_BODY_LIMIT),
    '/cabinet/admin/overpay/certificate': BodyBudget(lambda: UPLOAD_BODY_LIMIT),
    # Cabinet: raffle banner (image only).
    '/cabinet/admin/raffles/media/upload': BodyBudget(lambda: UPLOAD_BODY_LIMIT, _has_cabinet_access_token),
    # Cabinet: news media and the start-menu video follow MEDIA_MAX_VIDEO_SIZE_MB.
    '/cabinet/admin/news/media/upload': BodyBudget(_video_upload_limit, _has_cabinet_access_token),
    '/cabinet/branding/bot-start-video': BodyBudget(_video_upload_limit, _has_cabinet_access_token),
    # Cabinet: a news article holds up to 500 000 characters of HTML.
    '/cabinet/admin/news': BodyBudget(lambda: NEWS_ARTICLE_BODY_LIMIT),
    # Web API uploads (the media router has no prefix).
    '/upload': BodyBudget(_webapi_media_upload_limit, _has_web_api_key),
    '/backups/upload': BodyBudget(_backup_upload_limit, _has_web_api_key),
    # DPI//CHECKER sends full check results, up to a few MB.
    '/dpichecker/webhook': BodyBudget(_dpichecker_limit),
}

# Paths with an id segment: an article update (PUT /cabinet/admin/news/{article_id}).
_PATTERN_BUDGETS: tuple[tuple[re.Pattern[str], BodyBudget], ...] = (
    (re.compile(r'^/cabinet/admin/news/\d+$'), BodyBudget(lambda: NEWS_ARTICLE_BODY_LIMIT)),
)


def _normalize(path: str) -> str:
    return path.rstrip('/') or '/'


def resolve_body_budget(path: str) -> BodyBudget:
    """Body budget (and its credential gate) for a request path."""
    normalized = _normalize(path)
    budget = _PATH_BUDGETS.get(normalized)
    if budget is not None:
        return budget
    for pattern, pattern_budget in _PATTERN_BUDGETS:
        if pattern.match(normalized):
            return pattern_budget
    return _DEFAULT_BUDGET


def resolve_body_limit(path: str) -> int:
    """Largest body budget in bytes for a request path (for a caller with credentials)."""
    return resolve_body_budget(path).limit()


async def _effective_limit(budget: BodyBudget, scope: Scope, declared: int | None) -> int:
    limit = budget.limit()
    if budget.requires is None or limit <= DEFAULT_BODY_LIMIT:
        return limit
    # A body that fits the default budget needs no credential check (and no DB lookup).
    if declared is not None and declared <= DEFAULT_BODY_LIMIT:
        return limit
    if await budget.requires(scope):
        return limit
    return DEFAULT_BODY_LIMIT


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

    def __init__(self, app: ASGIApp, resolve_budget: Callable[[str], BodyBudget] = resolve_body_budget) -> None:
        self.app = app
        self.resolve_budget = resolve_budget

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        declared = _declared_length(scope)
        limit = await _effective_limit(self.resolve_budget(_route_path(scope)), scope, declared)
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
            # Неверный Content-Length: размер ограничит чтение тела ниже.
            pass

    body = bytearray()
    async with aclosing(request.stream()) as stream:
        async for chunk in stream:
            body.extend(chunk)
            if len(body) > max_bytes:
                return None
    return bytes(body)
