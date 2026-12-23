"""Веб-сервер поднимается ради вебхуков любого настроенного провайдера, а не только из списка в main.py."""

import ast
from pathlib import Path

import pytest

from app.config import settings
from app.webserver.payments import create_payment_router
from tests.services.test_payment_provider_configured import (
    PROVIDERS,
    _credential_names,
    _flag_name,
    _skip_if_unfakeable,
)


def _payment_webhooks_enabled() -> bool:
    """Выражение из main(): сам main() поднимает весь бот, целиком его в тесте не запустить."""
    tree = ast.parse((Path(__file__).parents[2] / 'main.py').read_text(encoding='utf-8'))
    main = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'main')
    value = [
        node.value
        for node in ast.walk(main)
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == 'payment_webhooks_enabled'
    ][-1]
    scope = {
        'settings': settings,
        'create_payment_router': create_payment_router,
        'bot': None,
        'payment_service': None,
    }
    return bool(eval(compile(ast.Expression(value), 'main.py', 'eval'), scope))


@pytest.mark.parametrize('provider', PROVIDERS)
def test_a_single_configured_provider_starts_the_server(monkeypatch, provider: str) -> None:
    for name in _credential_names(provider):
        monkeypatch.setattr(settings, name, 'x', raising=False)
    _skip_if_unfakeable(provider)
    monkeypatch.setattr(settings, _flag_name(provider), True, raising=False)
    assert _payment_webhooks_enabled() is True


def test_no_provider_does_not_start_the_server() -> None:
    assert _payment_webhooks_enabled() is False


def test_tribute_without_a_key_still_starts_the_server(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'TRIBUTE_ENABLED', True)
    monkeypatch.setattr(settings, 'TRIBUTE_API_KEY', None)
    assert _payment_webhooks_enabled() is True
