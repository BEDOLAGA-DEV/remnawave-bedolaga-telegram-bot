"""Бекап уходит в Telegram только зашифрованным.

Полный дамп содержит персональные данные пользователей и секреты платёжек,
введённые через интерфейс. Раньше без ``BACKUP_ARCHIVE_PASSWORD`` — и даже когда
пароль задан, но шифрование упало — в чат уходил открытый архив.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.services.backup_service import BackupService


def _file_exists(path: str) -> bool:
    return Path(path).exists()


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> BackupService:
    svc = BackupService.__new__(BackupService)
    svc.bot = AsyncMock()
    svc._send_backup_notification = AsyncMock()
    monkeypatch.setattr(settings, 'BACKUP_SEND_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'BACKUP_S3_ENABLED', False)
    monkeypatch.setattr(settings, 'BACKUP_SEND_CHAT_ID', '-100123', raising=False)
    monkeypatch.setattr(settings, 'BACKUP_SEND_TOPIC_ID', None, raising=False)
    return svc


@pytest.fixture
def backup_file(tmp_path: Path) -> Path:
    path = tmp_path / 'backup_20261218.tar.gz'
    path.write_bytes(b'dump')
    return path


async def test_without_password_nothing_is_sent(
    service: BackupService, backup_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, 'BACKUP_ARCHIVE_PASSWORD', '', raising=False)

    await service._deliver_backup(backup_file, 'Локальная копия создана')

    service.bot.send_document.assert_not_awaited()
    service._send_backup_notification.assert_awaited_once()
    assert service._send_backup_notification.await_args.args[0] == 'error'


async def test_encryption_failure_does_not_fall_back_to_plaintext(
    service: BackupService, backup_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, 'BACKUP_ARCHIVE_PASSWORD', 'long-random-password', raising=False)
    service._create_password_protected_archive = AsyncMock(return_value=None)

    await service._deliver_backup(backup_file, 'Локальная копия создана')

    service.bot.send_document.assert_not_awaited()
    service._send_backup_notification.assert_awaited_once()
    assert service._send_backup_notification.await_args.args[0] == 'error'


async def test_encrypted_archive_is_sent(
    service: BackupService, backup_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, 'BACKUP_ARCHIVE_PASSWORD', 'long-random-password', raising=False)

    await service._deliver_backup(backup_file, 'Локальная копия создана')

    service.bot.send_document.assert_awaited_once()
    sent = service.bot.send_document.await_args.kwargs['document']
    assert sent.path.endswith('.zip')
    assert sent.path != str(backup_file)
    assert not _file_exists(sent.path), 'временный архив должен удаляться после отправки'
