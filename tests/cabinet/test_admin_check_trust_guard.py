"""Админ по ADMIN_EMAILS в кабинете — только через is_user_admin_by_env.

`settings.is_admin(email=...)` смотрит лишь на флаг email_verified. VK и Yandex
ставят его ради удобства входа, но их подтверждение email не доверенное:
`is_user_admin_by_env` такие источники отсекает (trust guard). Пять мест
кабинета проверяли админа в обход: WS регистрировал такого пользователя
админом и рассылал ему чужие тикеты, /me/is-admin показывал админ-оболочку,
а техработы и обязательная подписка на канал его пропускали.
"""

from __future__ import annotations

import ast
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.cabinet.routes import websocket as ws_module
from app.config import settings


CABINET_DIR = Path(__file__).resolve().parents[2] / 'app' / 'cabinet'


def test_cabinet_never_checks_admin_by_email_through_settings() -> None:
    offenders = []
    for path in sorted(CABINET_DIR.rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr != 'is_admin' or not isinstance(node.func.value, ast.Name):
                continue
            if node.func.value.id != 'settings':
                continue
            if any(keyword.arg == 'email' for keyword in node.keywords):
                offenders.append(f'{path.relative_to(CABINET_DIR.parents[1])}:{node.lineno}')
    assert offenders == [], f'проверка админа по email в обход trust guard: {offenders}'


def _user(**overrides) -> SimpleNamespace:
    base = {
        'id': 42,
        'telegram_id': None,
        'email': 'boss@example.com',
        'email_verified': True,
        'email_verification_source': 'oauth_vk',
        'status': 'active',
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture
def admin_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'boss@example.com', raising=False)
    monkeypatch.setattr(settings, 'ADMIN_IDS', '', raising=False)


def _patch_ws_lookup(monkeypatch: pytest.MonkeyPatch, user: SimpleNamespace) -> None:
    @asynccontextmanager
    async def fake_session():
        yield SimpleNamespace()

    monkeypatch.setattr(ws_module, 'AsyncSessionLocal', fake_session)
    monkeypatch.setattr(ws_module, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(ws_module, 'get_token_payload', lambda *_a, **_k: {'sub': str(user.id)})


@pytest.mark.anyio
async def test_ws_does_not_make_untrusted_email_an_admin(monkeypatch: pytest.MonkeyPatch, admin_email) -> None:
    _patch_ws_lookup(monkeypatch, _user(email_verification_source='oauth_vk'))

    user_id, is_admin = await ws_module.verify_cabinet_ws_token('token')

    assert user_id == 42
    assert is_admin is False


@pytest.mark.anyio
async def test_ws_keeps_trusted_email_admin(monkeypatch: pytest.MonkeyPatch, admin_email) -> None:
    _patch_ws_lookup(monkeypatch, _user(email_verification_source='cabinet'))

    _user_id, is_admin = await ws_module.verify_cabinet_ws_token('token')

    assert is_admin is True
