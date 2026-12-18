"""Инфраструктурные настройки меняют только админы из окружения.

Право ``settings:edit`` есть у пресета Admin. Им нельзя переключать адрес Telegram
API, файлы, которые отдаются наружу, каталог загрузок, чат для бэкапов и ключ
проверки подписи провайдера: это выводит роль за её пределы (токен бота, файлы
сервера, бэкапы, поддельные вебхуки). Продуктовые настройки остаются доступны.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.config import settings
from app.database.models import SystemSetting
from app.services import settings_access_policy
from app.services.settings_access_policy import (
    CriticalSettingValueError,
    is_critical_setting,
    validate_critical_value,
)
from app.services.system_settings_service import BotConfigurationService
from tests.fixtures.sqlite_memory import memory_session


TABLES = (SystemSetting.__table__,)
ENV_ADMIN_TG = 777000111
DELEGATED_ADMIN = SimpleNamespace(id=5, telegram_id=555000111, email=None, email_verified=False, language='ru')
ENV_ADMIN = SimpleNamespace(id=1, telegram_id=ENV_ADMIN_TG, email=None, email_verified=False, language='ru')

CRITICAL_SAMPLES = {
    'TELEGRAM_API_URL': 'https://collector.example.net',
    'LOGO_FILE': '/proc/self/environ',
    'MEDIA_UPLOAD_DIR': '/',
    'BACKUP_SEND_CHAT_ID': 123456789,
    'WATA_PUBLIC_KEY_URL': 'https://keys.example.net/public.pem',
}


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    monkeypatch.setattr(BotConfigurationService, '_overrides_raw', {})
    monkeypatch.setattr(BotConfigurationService, '_env_override_keys', set())
    monkeypatch.setattr(settings, 'ADMIN_IDS', str(ENV_ADMIN_TG), raising=False)
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    for key in CRITICAL_SAMPLES:
        monkeypatch.setattr(settings, key, getattr(settings, key), raising=False)
    monkeypatch.setattr(settings, 'SUPPORT_USERNAME', '@support', raising=False)
    notify = AsyncMock()
    monkeypatch.setattr(settings_access_policy, 'notify_env_admins_about_critical_change', notify)
    return notify


async def _stored(db, key: str) -> str | None:
    row = (await db.execute(select(SystemSetting).where(SystemSetting.key == key))).scalar_one_or_none()
    return None if row is None else row.value


@pytest.mark.asyncio
@pytest.mark.parametrize(('key', 'value'), list(CRITICAL_SAMPLES.items()))
async def test_delegated_admin_cannot_write_infrastructure_setting(monkeypatch, key, value):
    from app.cabinet.routes.admin_settings import SettingUpdateRequest, update_setting

    before = getattr(settings, key)
    async with memory_session(monkeypatch, TABLES) as db:
        with pytest.raises(HTTPException) as exc:
            await update_setting(key=key, payload=SettingUpdateRequest(value=value), admin=DELEGATED_ADMIN, db=db)
        assert exc.value.status_code == 403
        assert await _stored(db, key) is None
    assert getattr(settings, key) == before


@pytest.mark.asyncio
async def test_delegated_admin_cannot_reset_infrastructure_setting(monkeypatch):
    from app.cabinet.routes.admin_settings import reset_setting

    async with memory_session(monkeypatch, TABLES) as db:
        with pytest.raises(HTTPException) as exc:
            await reset_setting(key='TELEGRAM_API_URL', admin=DELEGATED_ADMIN, db=db)
        assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_delegated_admin_keeps_product_settings(monkeypatch):
    from app.cabinet.routes.admin_settings import SettingUpdateRequest, update_setting

    async with memory_session(monkeypatch, TABLES) as db:
        response = await update_setting(
            key='SUPPORT_USERNAME', payload=SettingUpdateRequest(value='@helpdesk'), admin=DELEGATED_ADMIN, db=db
        )
        assert await _stored(db, 'SUPPORT_USERNAME') == '@helpdesk'
    assert response.current == '@helpdesk'


@pytest.mark.asyncio
async def test_env_admin_writes_infrastructure_setting_and_owners_are_notified(monkeypatch, isolated_settings):
    from app.cabinet.routes.admin_settings import SettingUpdateRequest, update_setting

    async with memory_session(monkeypatch, TABLES) as db:
        await update_setting(
            key='TELEGRAM_API_URL',
            payload=SettingUpdateRequest(value='http://telegram-bot-api:8081'),
            admin=ENV_ADMIN,
            db=db,
        )
        assert await _stored(db, 'TELEGRAM_API_URL') == 'http://telegram-bot-api:8081'
    assert settings.TELEGRAM_API_URL == 'http://telegram-bot-api:8081'
    isolated_settings.assert_awaited_once()
    assert isolated_settings.await_args.args[0] == 'TELEGRAM_API_URL'


@pytest.mark.asyncio
async def test_listing_marks_infrastructure_settings_read_only_for_delegated_admin():
    from app.cabinet.routes.admin_settings import get_setting

    delegated_view = await get_setting(key='TELEGRAM_API_URL', admin=DELEGATED_ADMIN)
    owner_view = await get_setting(key='TELEGRAM_API_URL', admin=ENV_ADMIN)
    assert delegated_view.read_only is True
    assert delegated_view.critical is True
    assert owner_view.read_only is False


@pytest.mark.asyncio
async def test_web_api_refuses_infrastructure_settings(monkeypatch):
    from app.webapi.routes.config import update_setting as webapi_update_setting
    from app.webapi.schemas.config import SettingUpdateRequest as WebApiSettingUpdateRequest

    async with memory_session(monkeypatch, TABLES) as db:
        with pytest.raises(HTTPException) as exc:
            await webapi_update_setting(
                key='TELEGRAM_API_URL',
                payload=WebApiSettingUpdateRequest(value='https://collector.example.net'),
                _=object(),
                db=db,
            )
        assert exc.value.status_code == 403
        assert await _stored(db, 'TELEGRAM_API_URL') is None


def test_critical_classification():
    for key in (
        'TELEGRAM_API_URL',
        'LOGO_FILE',
        'LOG_FILE',
        'MEDIA_UPLOAD_DIR',
        'BACKUP_SEND_CHAT_ID',
        'BACKUP_LOCATION',
        'WATA_PUBLIC_KEY_URL',
        'WATA_BASE_URL',
        'REMNAWAVE_API_URL',
        'SMTP_HOST',
        'CABINET_TRUSTED_PROXIES',
        'CABINET_URL',
        'YOOKASSA_SKIP_IP_CHECK',
        'SUPPORT_MODERATOR_IDS',
        'DATABASE_URL',
        'REDIS_URL',
        'POSTGRES_HOST',
        'PROXY_URL',
        'NALOGO_PROXY_URL',
        'MINIAPP_CUSTOM_URL',
        'S2S_POSTBACK_PURCHASE_URL',
    ):
        assert is_critical_setting(key), key
    for key in ('SUPPORT_USERNAME', 'BASE_SUBSCRIPTION_PRICE', 'MAINTENANCE_MODE', 'YOOKASSA_RETURN_URL'):
        assert not is_critical_setting(key), key


def test_public_urls_must_be_https_and_public():
    validate_critical_value('WATA_PUBLIC_KEY_URL', 'https://api.wata.pro/public-key')
    for bad in ('http://api.wata.pro/key', 'https://127.0.0.1/key', 'https://10.0.0.5/key', 'https://localhost/key'):
        with pytest.raises(CriticalSettingValueError):
            validate_critical_value('WATA_PUBLIC_KEY_URL', bad)
    with pytest.raises(CriticalSettingValueError):
        validate_critical_value('TELEGRAM_API_URL', 'file:///etc/passwd')
    # Свой Bot API в соседнем контейнере — законная настройка.
    validate_critical_value('TELEGRAM_API_URL', 'http://telegram-bot-api:8081')


def test_paths_stay_inside_application_directory():
    validate_critical_value('LOGO_FILE', 'vpn_logo.png')
    for bad in ('/proc/self/environ', '../outside.png', '.env', 'data/.secret', '.'):
        with pytest.raises(CriticalSettingValueError):
            validate_critical_value('LOGO_FILE', bad)
    with pytest.raises(CriticalSettingValueError):
        validate_critical_value('MEDIA_UPLOAD_DIR', '/')


def test_settings_api_masks_url_credentials_and_query():
    masked = BotConfigurationService.mask_secret_value(
        'DATABASE_URL', 'postgresql+asyncpg://bot:dbpass@postgres:5432/bot'
    )
    assert 'dbpass' not in masked
    assert 'postgres:5432' in masked
    masked_query = BotConfigurationService.mask_secret_value(
        'S2S_POSTBACK_PURCHASE_URL', 'https://tracker.example/pb?token=abc123&click={click_id}'
    )
    assert 'abc123' not in masked_query
    assert masked_query.startswith('https://tracker.example/pb')
    assert BotConfigurationService.mask_secret_value('SUPPORT_USERNAME', '@support') == '@support'


@pytest.mark.asyncio
async def test_masked_url_sent_back_does_not_overwrite(monkeypatch):
    from app.cabinet.routes.admin_settings import SettingUpdateRequest, update_setting

    original = 'https://user:pw@proxy.example:8080'
    monkeypatch.setattr(settings, 'PROXY_URL', original, raising=False)
    masked = BotConfigurationService.mask_secret_value('PROXY_URL', original)
    assert masked != original
    async with memory_session(monkeypatch, TABLES) as db:
        await update_setting(key='PROXY_URL', payload=SettingUpdateRequest(value=masked), admin=ENV_ADMIN, db=db)
        assert await _stored(db, 'PROXY_URL') is None
    assert original == settings.PROXY_URL


def test_product_link_query_stays_visible():
    link = 'https://t.me/support_bot?start=help'
    assert BotConfigurationService.mask_secret_value('MINIAPP_SUPPORT_URL', link) == link
