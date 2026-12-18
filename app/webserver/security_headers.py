"""Базовые заголовки безопасности для всех HTTP-ответов единого сервера.

Бэкенд отдаёт не только JSON: страницу отписки, документацию API, статику
мини-приложения и загруженные файлы. Без заголовков их можно встроить во фрейм
чужого сайта (clickjacking), а файл из ``/uploads`` браузер может принять за
HTML. Заголовок, который маршрут выставил сам (например, строгий CSP медиа),
не перетирается — добавляются только отсутствующие.

CSP здесь ограничен ``frame-ancestors``: полноценную политику скриптов задаёт
каждая страница или прокси кабинета, иначе сломались бы встроенные скрипты
документации и страницы отписки.
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


# Telegram Web (web.telegram.org/a и /k) открывает мини-приложение во фрейме.
MINIAPP_PATH_PREFIX = '/miniapp/'
MINIAPP_FRAME_ANCESTORS = "frame-ancestors 'self' https://web.telegram.org"
DEFAULT_FRAME_ANCESTORS = "frame-ancestors 'none'"

# Без includeSubDomains: на соседних поддоменах оператора может жить что угодно.
# По HTTP браузер HSTS игнорирует, поэтому заголовок безопасен и за прокси.
HSTS_VALUE = 'max-age=31536000'

_COMMON_HEADERS: tuple[tuple[str, str], ...] = (
    ('X-Content-Type-Options', 'nosniff'),
    ('Referrer-Policy', 'no-referrer'),
    ('Strict-Transport-Security', HSTS_VALUE),
)


class SecurityHeadersMiddleware:
    """Чистый ASGI: не буферизует тело и пропускает WebSocket как есть."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        frameable_by_telegram = scope.get('path', '').startswith(MINIAPP_PATH_PREFIX)

        async def send_with_headers(message: Message) -> None:
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                for name, value in _COMMON_HEADERS:
                    headers.setdefault(name, value)
                if frameable_by_telegram:
                    headers.setdefault('Content-Security-Policy', MINIAPP_FRAME_ANCESTORS)
                else:
                    headers.setdefault('Content-Security-Policy', DEFAULT_FRAME_ANCESTORS)
                    headers.setdefault('X-Frame-Options', 'DENY')
            await send(message)

        await self.app(scope, receive, send_with_headers)
