"""Бэкап забирает LOG_FILE из базы только внутри каталога приложения.

С BACKUP_INCLUDE_LOGS бэкап копировал файл по пути LOG_FILE, а его можно было
направить на любой файл сервера. Путь из окружения по-прежнему берётся как есть.
"""

from __future__ import annotations

import pytest

from app.config import settings
from app.services.backup_service import BackupService
from app.services.system_settings_service import BotConfigurationService


@pytest.fixture(autouse=True)
def app_root(tmp_path, monkeypatch):
    root = tmp_path / 'app'
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(BotConfigurationService, '_overrides_raw', {})
    monkeypatch.setattr(settings, 'LOG_FILE', settings.LOG_FILE, raising=False)
    return root


@pytest.mark.asyncio
async def test_log_file_from_admin_outside_app_dir_is_skipped(app_root, tmp_path, monkeypatch):
    outside = tmp_path / 'environ'
    outside.write_text('BOT_TOKEN=1:x')
    monkeypatch.setattr(settings, 'LOG_FILE', str(outside), raising=False)
    monkeypatch.setattr(BotConfigurationService, '_overrides_raw', {'LOG_FILE': str(outside)})
    staging = tmp_path / 'staging'
    staging.mkdir()
    files = await BackupService()._collect_files(staging, include_logs=True)
    assert files == []
    assert not (staging / 'files' / 'environ').exists()


@pytest.mark.asyncio
async def test_log_file_inside_app_dir_is_included(app_root, tmp_path, monkeypatch):
    (app_root / 'logs').mkdir()
    (app_root / 'logs' / 'bot.log').write_text('line')
    monkeypatch.setattr(settings, 'LOG_FILE', 'logs/bot.log', raising=False)
    monkeypatch.setattr(BotConfigurationService, '_overrides_raw', {'LOG_FILE': 'logs/bot.log'})
    staging = tmp_path / 'staging'
    staging.mkdir()
    files = await BackupService()._collect_files(staging, include_logs=True)
    assert [item['relative_path'] for item in files] == ['files/bot.log']
