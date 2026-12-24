"""Web API резервных копий не выпускает пути за пределы каталога бекапов.

Проверка префиксом строки (``startswith``) пропускала соседний каталог с тем же
началом имени: ``/app/data/backups_old`` начинается с ``/app/data/backups``.
Кроме того, скачивание сначала проверяло существование файла и только потом
принадлежность каталогу — ответ 404/403 выдавал, есть ли файл где-то снаружи.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.webapi.routes import backups as backups_routes
from app.webapi.schemas.backups import BackupRestoreRequest


@pytest.fixture
def backup_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / 'backups'
    directory.mkdir()
    monkeypatch.setattr(backups_routes.backup_service, 'backup_dir', directory)
    return directory


@pytest.fixture
def sibling_file(tmp_path: Path) -> Path:
    sibling = tmp_path / 'backups_evil'
    sibling.mkdir()
    target = sibling / 'dump.tar.gz'
    target.write_bytes(b'secret')
    return target


async def test_download_rejects_sibling_directory(backup_dir: Path, sibling_file: Path) -> None:
    with pytest.raises(HTTPException) as exc:
        await backups_routes.download_backup('../backups_evil/dump.tar.gz', None)
    assert exc.value.status_code == 403


async def test_download_does_not_reveal_existence_outside(backup_dir: Path) -> None:
    """Путь наружу отклоняется до проверки существования: ответ не зависит от файла."""
    with pytest.raises(HTTPException) as exc:
        await backups_routes.download_backup('../backups_evil/missing.tar.gz', None)
    assert exc.value.status_code == 403


async def test_download_rejects_backup_dir_itself(backup_dir: Path) -> None:
    with pytest.raises(HTTPException) as exc:
        await backups_routes.download_backup('.', None)
    assert exc.value.status_code == 403


async def test_download_serves_file_inside(backup_dir: Path) -> None:
    (backup_dir / 'backup_1.tar.gz').write_bytes(b'ok')
    response = await backups_routes.download_backup('backup_1.tar.gz', None)
    assert Path(response.path) == backup_dir / 'backup_1.tar.gz'


async def test_restore_rejects_sibling_directory(
    backup_dir: Path, sibling_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    restore = AsyncMock(return_value=(True, 'ok'))
    monkeypatch.setattr(backups_routes.backup_service, 'restore_backup', restore)

    with pytest.raises(HTTPException) as exc:
        await backups_routes.restore_backup(
            '../backups_evil/dump.tar.gz', BackupRestoreRequest(clear_existing=False), None
        )

    assert exc.value.status_code == 403
    restore.assert_not_awaited()


async def test_delete_rejects_sibling_directory(
    backup_dir: Path, sibling_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delete = AsyncMock(return_value=(True, 'ok'))
    monkeypatch.setattr(backups_routes.backup_service, 'delete_backup', delete)

    with pytest.raises(HTTPException) as exc:
        await backups_routes.delete_backup('../backups_evil/dump.tar.gz', None)

    assert exc.value.status_code == 403
    delete.assert_not_awaited()
