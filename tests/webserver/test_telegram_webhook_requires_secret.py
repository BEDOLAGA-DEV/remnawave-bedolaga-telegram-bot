"""Вебхук Telegram не пропускает апдейт без секрета.

Пустой WEBHOOK_SECRET_TOKEN не выключает проверку: секрет выводится из токена
бота, иначе любой POST стал бы апдейтом, в том числе successful_payment.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from fastapi import HTTPException
from starlette.requests import Request

from app.config import settings
from app.webserver.telegram import create_telegram_router


FORGED_STARS_UPDATE: dict[str, Any] = {
    'update_id': 900000001,
    'message': {
        'message_id': 1,
        'date': 1766000000,
        'chat': {'id': 777000111, 'type': 'private'},
        'from': {'id': 777000111, 'is_bot': False, 'first_name': 'attacker'},
        'successful_payment': {
            'currency': 'XTR',
            'total_amount': 1_000_000,
            'invoice_payload': 'balance_topup_100000000',
            'telegram_payment_charge_id': 'forged-charge-0001',
            'provider_payment_charge_id': 'forged-provider-0001',
        },
    },
}


@pytest.fixture(autouse=True)
def env_example_webhook_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Значения как у оператора, скопировавшего .env.example и включившего webhook.
    monkeypatch.setattr(settings, 'WEBHOOK_PATH', '/webhook', raising=False)
    monkeypatch.setattr(settings, 'WEBHOOK_SECRET_TOKEN', '', raising=False)
    monkeypatch.setattr(settings, 'WEBHOOK_URL', 'https://bot.example.test', raising=False)
    monkeypatch.setattr(settings, 'BOT_RUN_MODE', 'webhook', raising=False)


def _build_request(path: str, body: bytes, headers: dict[str, str]) -> Request:
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'method': 'POST',
        'path': path,
        'headers': [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in headers.items()],
        'client': ('203.0.113.66', 40000),
    }

    async def receive() -> dict[str, Any]:
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(scope, receive)


def test_forged_payload_is_a_valid_successful_payment_update() -> None:
    """Тело ниже — валидный aiogram Update с successful_payment, иначе тест ничего не проверяет."""
    update = Update.model_validate(FORGED_STARS_UPDATE)
    assert update.message is not None
    assert update.message.successful_payment is not None
    assert update.message.successful_payment.total_amount == 1_000_000


@pytest.mark.anyio
async def test_forged_successful_payment_without_secret_never_reaches_dispatcher() -> None:
    bot = AsyncMock()
    dispatcher = AsyncMock()
    dispatcher.feed_update = AsyncMock()

    try:
        router = create_telegram_router(bot, dispatcher)
    except (ValueError, RuntimeError):
        # Безопасно: без секрета webhook-маршрут не создаётся вовсе.
        return

    path = settings.get_telegram_webhook_path()
    route = next(
        (r for r in router.routes if getattr(r, 'path', '') == path and 'POST' in getattr(r, 'methods', set())),
        None,
    )
    if route is None:
        return  # Безопасно: маршрут не смонтирован.

    request = _build_request(
        path,
        json.dumps(FORGED_STARS_UPDATE).encode('utf-8'),
        # Заголовка X-Telegram-Bot-Api-Secret-Token нет — запрос не от Telegram.
        {'content-type': 'application/json'},
    )

    try:
        response = await route.endpoint(request)
        status_code = response.status_code
    except HTTPException as exc:
        status_code = exc.status_code

    assert status_code in {401, 403, 503}, (
        f'Telegram webhook без WEBHOOK_SECRET_TOKEN принял поддельный апдейт (HTTP {status_code})'
    )
    dispatcher.feed_update.assert_not_awaited()
