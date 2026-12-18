"""Swagger UI и ReDoc на ассетах из самого бота.

Документация открывается на том же домене, что и кабинет. Скрипт со стороннего
CDN исполнялся бы в этом домене и мог бы прочитать токены кабинета из
localStorage, поэтому бандлы лежат в ``static/docs`` и отдаются ботом. Версии
ассетов (обновлять вместе с файлами, сверяя integrity из npm):

* swagger-ui-dist 5.36.0 — ``swagger-ui-bundle.js``, ``swagger-ui.css``;
* redoc 2.1.5 — ``bundles/redoc.standalone.js``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.staticfiles import StaticFiles


DOCS_STATIC_DIR = Path(__file__).resolve().parent / 'static' / 'docs'
DOCS_STATIC_URL = '/docs-static'
SWAGGER_JS_URL = f'{DOCS_STATIC_URL}/swagger-ui/swagger-ui-bundle.js'
SWAGGER_CSS_URL = f'{DOCS_STATIC_URL}/swagger-ui/swagger-ui.css'
REDOC_JS_URL = f'{DOCS_STATIC_URL}/redoc/redoc.standalone.js'
# Пустая иконка вместо картинки с fastapi.tiangolo.com: ни одного внешнего запроса.
EMPTY_FAVICON = 'data:,'


def _has_route(app: FastAPI, path: str) -> bool:
    return any(getattr(route, 'path', None) == path for route in app.router.routes)


def add_docs_endpoints(
    app: FastAPI,
    *,
    docs_url: str | None,
    redoc_url: str | None,
    openapi_url: str | None,
    title: str | None,
    swagger_ui_parameters: dict[str, Any] | None = None,
) -> None:
    """Регистрирует /docs и /redoc с локальными ассетами, если документация включена.

    Приложение создаётся с ``docs_url=None`` — встроенный обработчик FastAPI
    грузит Swagger UI с jsDelivr. После регистрации ``app.docs_url`` выставляется,
    чтобы остальной код видел, где живёт документация.
    """
    if not openapi_url or not (docs_url or redoc_url):
        return

    page_title = title or app.title

    if not _has_route(app, DOCS_STATIC_URL):
        app.mount(DOCS_STATIC_URL, StaticFiles(directory=DOCS_STATIC_DIR), name='docs-static')

    if docs_url and not _has_route(app, docs_url):

        @app.get(docs_url, include_in_schema=False)
        async def swagger_ui_html():  # pragma: no cover - template rendering
            return get_swagger_ui_html(
                openapi_url=openapi_url,
                title=f'{page_title} - Swagger UI',
                swagger_js_url=SWAGGER_JS_URL,
                swagger_css_url=SWAGGER_CSS_URL,
                swagger_favicon_url=EMPTY_FAVICON,
                swagger_ui_parameters=swagger_ui_parameters,
            )

        app.docs_url = docs_url

    if redoc_url and not _has_route(app, redoc_url):

        @app.get(redoc_url, include_in_schema=False)
        async def redoc_html():  # pragma: no cover - template rendering
            return get_redoc_html(
                openapi_url=openapi_url,
                title=f'{page_title} - ReDoc',
                redoc_js_url=REDOC_JS_URL,
                redoc_favicon_url=EMPTY_FAVICON,
                with_google_fonts=False,
            )

        app.redoc_url = redoc_url
