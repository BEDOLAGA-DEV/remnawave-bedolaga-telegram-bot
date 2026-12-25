"""Статика /uploads отдаёт только медиа новостей, не весь каталог.

Если MEDIA_UPLOAD_DIR указывает на корень приложения, раньше /uploads/.env и
/uploads/data/backups/... отдавались без авторизации. Теперь смонтированы только
images/, videos/ и thumbnails/, и скрытые файлы не отдаются.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from app.config import settings
from app.webserver.unified_app import _mount_uploads_static


@pytest.mark.asyncio
async def test_only_media_subdirectories_are_served(tmp_path, monkeypatch):
    root = tmp_path / 'app'
    (root / 'images').mkdir(parents=True)
    (root / 'images' / 'a.jpg').write_bytes(b'\xff\xd8\xff')
    (root / 'images' / '.hidden').write_bytes(b'secret')
    (root / 'data' / 'backups').mkdir(parents=True)
    (root / 'data' / 'backups' / 'backup_20261218_030000.tar.gz').write_bytes(b'dump')
    (root / '.env').write_bytes(b'BOT_TOKEN=1:x')
    monkeypatch.setattr(settings, 'MEDIA_UPLOAD_DIR', str(root), raising=False)

    app = FastAPI()
    _mount_uploads_static(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        for prefix in ('/uploads', '/cabinet/uploads'):
            assert (await client.get(f'{prefix}/images/a.jpg')).status_code == 200
            assert (await client.get(f'{prefix}/.env')).status_code == 404
            assert (await client.get(f'{prefix}/data/backups/backup_20261218_030000.tar.gz')).status_code == 404
            assert (await client.get(f'{prefix}/images/.hidden')).status_code == 404
