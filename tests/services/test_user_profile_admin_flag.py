"""Флаг «админ» в профиле пользователя считается так же, как доступ в админку.

Профиль сравнивал почту с ADMIN_EMAILS без проверки подтверждения и её
источника. Почта от VK/Yandex или неподтверждённая почта не делает аккаунт
админом нигде, значит и в профиле не должна.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.services import user_service as user_service_module
from app.services.user_service import UserService


def _user(**overrides):
    data = {
        'id': 3,
        'telegram_id': None,
        'email': 'owner@example.com',
        'email_verified': True,
        'email_verification_source': 'oauth_vk',
        'created_at': datetime.now(UTC),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setattr(settings, 'ADMIN_IDS', '', raising=False)
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'owner@example.com', raising=False)
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False, raising=False)
    monkeypatch.setattr(user_service_module, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    monkeypatch.setattr(user_service_module, 'get_user_transactions_count', AsyncMock(return_value=0))


@pytest.mark.asyncio
async def test_untrusted_email_match_is_not_admin(monkeypatch):
    monkeypatch.setattr(user_service_module, 'get_user_by_id', AsyncMock(return_value=_user()))
    profile = await UserService().get_user_profile(object(), 3)
    assert profile['is_admin'] is False


@pytest.mark.asyncio
async def test_trusted_email_match_is_admin(monkeypatch):
    user = _user(email_verification_source='cabinet')
    monkeypatch.setattr(user_service_module, 'get_user_by_id', AsyncMock(return_value=user))
    profile = await UserService().get_user_profile(object(), 3)
    assert profile['is_admin'] is True
