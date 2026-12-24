"""Публичный /cabinet/branding/bot-logo отдаёт только картинку из каталога приложения.

LOGO_FILE, заданный через админку, раньше мог указывать на любой файл сервера
(бэкап, лог, /proc/self/environ), а эндпоинт публичный. Теперь путь из базы
ограничен каталогом приложения, и в любом случае отдаётся только файл с
сигнатурой PNG/JPEG/WebP.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.cabinet.routes.branding import get_bot_logo
from app.config import settings
from app.services.system_settings_service import BotConfigurationService


PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32


@pytest.fixture(autouse=True)
def app_root(tmp_path, monkeypatch):
    root = tmp_path / 'app'
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(BotConfigurationService, '_overrides_raw', {})
    monkeypatch.setattr(BotConfigurationService, '_env_override_keys', set())
    monkeypatch.setattr(settings, 'LOGO_FILE', settings.LOGO_FILE, raising=False)
    return root


def _set_from_admin(monkeypatch, value: str) -> None:
    monkeypatch.setattr(settings, 'LOGO_FILE', value, raising=False)
    monkeypatch.setattr(BotConfigurationService, '_overrides_raw', {'LOGO_FILE': value})


@pytest.mark.asyncio
async def test_logo_from_admin_outside_app_dir_is_not_served(app_root, tmp_path, monkeypatch):
    outside = tmp_path / 'backup_20261218_030000.png'
    outside.write_bytes(PNG)
    _set_from_admin(monkeypatch, str(outside))
    with pytest.raises(HTTPException) as exc:
        await get_bot_logo()
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_non_image_file_is_not_served(app_root, monkeypatch):
    secret = app_root / 'logo.png'
    secret.write_bytes(b'BOT_TOKEN=123:abc\n')
    _set_from_admin(monkeypatch, 'logo.png')
    with pytest.raises(HTTPException) as exc:
        await get_bot_logo()
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_dotfile_is_not_served(app_root, monkeypatch):
    (app_root / '.env').write_bytes(PNG)
    _set_from_admin(monkeypatch, '.env')
    with pytest.raises(HTTPException) as exc:
        await get_bot_logo()
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_real_logo_is_served_with_detected_type(app_root, monkeypatch):
    (app_root / 'vpn_logo.png').write_bytes(PNG)
    monkeypatch.setattr(settings, 'LOGO_FILE', 'vpn_logo.png', raising=False)
    response = await get_bot_logo()
    assert response.media_type == 'image/png'


@pytest.mark.asyncio
async def test_logo_from_environment_may_live_elsewhere(app_root, tmp_path, monkeypatch):
    logo = tmp_path / 'branding' / 'logo.jpg'
    logo.parent.mkdir()
    logo.write_bytes(b'\xff\xd8\xff\xe0' + b'\x00' * 32)
    monkeypatch.setattr(settings, 'LOGO_FILE', str(logo), raising=False)
    response = await get_bot_logo()
    assert response.media_type == 'image/jpeg'
