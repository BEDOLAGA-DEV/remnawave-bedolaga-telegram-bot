"""Вложения тикета принимаются только от того, кто загрузил файл.

``/cabinet/media/upload`` записывает в Redis пару (пользователь, file_id).
Пользовательские create/reply и ответ админа принимают file_id, только если он
записан за отправителем: чужой или незнакомый — 400, недоступный Redis — 503,
а не молчаливое принятие. Сообщение без вложений Redis не трогает.
"""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, UploadFile, status
from starlette.datastructures import Headers

from app.cabinet.routes import admin_tickets, media, tickets
from app.cabinet.routes.admin_tickets import AdminReplyRequest
from app.cabinet.schemas.tickets import TicketCreateRequest, TicketMessageCreateRequest
from app.cabinet.services import media_upload_registry
from app.config import settings
from app.database.models import TicketMessage
from app.utils.cache import cache


USER_ID = 7
OTHER_USER_ID = 8
ADMIN_ID = 1
OTHER_ADMIN_ID = 2
OWN_FID = 'BQACAgIAAxkBAAIBY2Zown_file_1234567890'
SECOND_OWN_FID = 'BQACAgIAAxkBAAIBY2Zown_file_0987654321'
FOREIGN_FID = 'BQACAgIAAxkBAAIBY2Zforeign_file_12345678'


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttl: dict[str, int | None] = {}

    async def set(self, key, value, ex=None):
        self.values[key] = value
        self.ttl[key] = ex
        return True

    async def exists(self, *keys):
        return sum(1 for key in keys if key in self.values)


class _BrokenRedis:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def set(self, *args, **kwargs):
        raise self.error

    async def exists(self, *keys):
        raise self.error


class _Stored(Exception):
    """Остановка на commit: до него маршрут дошёл, сообщение собрано."""


@pytest.fixture
def redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(cache, '_connected', True)
    monkeypatch.setattr(cache, 'redis_client', fake)
    return fake


@pytest.fixture
def redis_down(monkeypatch):
    monkeypatch.setattr(cache, '_connected', False)
    monkeypatch.setattr(cache, 'redis_client', None)


async def _uploaded(user_id: int, *file_ids: str) -> None:
    for file_id in file_ids:
        await media_upload_registry.record_upload(user_id, file_id)


def _db() -> SimpleNamespace:
    return SimpleNamespace(
        add=MagicMock(),
        flush=AsyncMock(),
        commit=AsyncMock(side_effect=_Stored()),
        execute=AsyncMock(),
        refresh=AsyncMock(),
        rollback=AsyncMock(),
    )


def _stored_message(db) -> TicketMessage:
    messages = [call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], TicketMessage)]
    assert len(messages) == 1
    return messages[0]


@pytest.fixture
def user_routes(monkeypatch):
    monkeypatch.setattr(tickets, '_ensure_tickets_enabled', lambda: None)
    monkeypatch.setattr(tickets, '_ensure_not_blocked', AsyncMock())
    monkeypatch.setattr(tickets.TicketCRUD, 'user_has_active_ticket', AsyncMock(return_value=False))


def _gallery(*file_ids: str) -> dict:
    return {'media_items': [{'type': 'photo', 'file_id': file_id} for file_id in file_ids]}


async def _create(db, **media):
    request = TicketCreateRequest(title='Help me', message='hi', **media)
    return await tickets.create_ticket(request, user=SimpleNamespace(id=USER_ID), db=db)


async def _reply(db, **media):
    ticket = SimpleNamespace(id=5, user_id=USER_ID, status='open', is_reply_blocked=False)
    db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: ticket)
    request = TicketMessageCreateRequest(message='hi', **media)
    return await tickets.add_ticket_message(5, request, user=SimpleNamespace(id=USER_ID), db=db)


async def _admin_reply(db, admin_id: int, **media):
    request = AdminReplyRequest(message='hi', **media)
    return await admin_tickets.reply_to_ticket(5, request, admin=SimpleNamespace(id=admin_id), db=db)


@pytest.fixture
def admin_route(monkeypatch):
    ticket = SimpleNamespace(id=5, user_id=USER_ID, status='open')
    monkeypatch.setattr(admin_tickets.TicketCRUD, 'get_ticket_by_id', AsyncMock(return_value=ticket))


# --------------------------------------------------------------------------
# Загрузка
# --------------------------------------------------------------------------


def _staging_bot(file_id: str) -> SimpleNamespace:
    stored = SimpleNamespace(file_id=file_id, file_unique_id='unique')
    sent = SimpleNamespace(message_id=10, photo=[stored], video=stored, document=stored)
    return SimpleNamespace(
        send_photo=AsyncMock(return_value=sent),
        send_video=AsyncMock(return_value=sent),
        send_document=AsyncMock(return_value=sent),
        delete_message=AsyncMock(),
        session=SimpleNamespace(close=AsyncMock()),
    )


async def _upload(monkeypatch, file_id: str = OWN_FID):
    monkeypatch.setattr(type(settings), 'get_admin_notifications_chat_id', lambda _: -100123)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_TOPIC_ID', None)
    monkeypatch.setattr(media, 'create_bot', lambda: _staging_bot(file_id))
    monkeypatch.setattr(media, '_build_media_url', lambda request, fid: f'/media/{fid}')
    upload = UploadFile(filename='a.png', file=BytesIO(b'png'), headers=Headers({'content-type': 'image/png'}))
    return await media.upload_media(
        request=SimpleNamespace(), user=SimpleNamespace(id=USER_ID, telegram_id=100), file=upload, media_type='photo'
    )


@pytest.mark.asyncio
async def test_upload_records_the_uploader(monkeypatch, redis):
    result = await _upload(monkeypatch)

    assert result.file_id == OWN_FID
    assert await media_upload_registry.uploaded_by(USER_ID, [OWN_FID]) is True
    assert await media_upload_registry.uploaded_by(OTHER_USER_ID, [OWN_FID]) is False
    assert set(redis.ttl.values()) == {media_upload_registry.UPLOAD_RECORD_TTL_SECONDS}


@pytest.mark.asyncio
async def test_upload_still_works_without_redis(monkeypatch, redis_down):
    """Загрузку используют и рассылки, и закреплённые сообщения: им Redis не нужен."""
    result = await _upload(monkeypatch)

    assert result.file_id == OWN_FID


@pytest.mark.asyncio
async def test_registry_works_when_startup_connect_flag_is_stale(monkeypatch, user_routes):
    """Флаг подключения ставится один раз при старте; живой клиент важнее него."""
    monkeypatch.setattr(cache, '_connected', False)
    monkeypatch.setattr(cache, 'redis_client', _FakeRedis())

    await _upload(monkeypatch)
    assert await media_upload_registry.uploaded_by(USER_ID, [OWN_FID]) is True

    db = _db()
    with pytest.raises(_Stored):
        await _reply(db, media_type='photo', media_file_id=OWN_FID)
    assert _stored_message(db).media_file_id == OWN_FID


# --------------------------------------------------------------------------
# Пользователь: создание тикета и ответ
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize('send', [_create, _reply])
@pytest.mark.parametrize(
    'media_fields',
    [
        {'media_type': 'photo', 'media_file_id': FOREIGN_FID},
        _gallery(FOREIGN_FID),
        _gallery(OWN_FID, FOREIGN_FID),
    ],
)
async def test_user_cannot_attach_a_file_they_did_not_upload(redis, user_routes, send, media_fields):
    await _uploaded(USER_ID, OWN_FID)
    await _uploaded(OTHER_USER_ID, FOREIGN_FID)
    db = _db()

    with pytest.raises(HTTPException) as caught:
        await send(db, **media_fields)

    assert caught.value.status_code == status.HTTP_400_BAD_REQUEST
    assert caught.value.detail == 'Attachment not found, upload it again'
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('send', [_create, _reply])
async def test_user_cannot_attach_an_unknown_file(redis, user_routes, send):
    with pytest.raises(HTTPException) as caught:
        await send(_db(), media_type='document', media_file_id=OWN_FID)

    assert caught.value.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.asyncio
@pytest.mark.parametrize('send', [_create, _reply])
async def test_user_attaches_own_uploads(redis, user_routes, send):
    await _uploaded(USER_ID, OWN_FID, SECOND_OWN_FID)
    db = _db()

    with pytest.raises(_Stored):
        await send(db, **_gallery(OWN_FID, SECOND_OWN_FID))

    message = _stored_message(db)
    assert message.media_file_id == OWN_FID
    assert [item['file_id'] for item in message.media_items] == [OWN_FID, SECOND_OWN_FID]


@pytest.mark.asyncio
@pytest.mark.parametrize('send', [_create, _reply])
async def test_user_attachment_without_redis_is_unavailable(redis_down, user_routes, send):
    db = _db()

    with pytest.raises(HTTPException) as caught:
        await send(db, media_type='photo', media_file_id=OWN_FID)

    assert caught.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    db.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [ConnectionRefusedError(), 'redis_error'])
async def test_redis_failure_while_checking_is_unavailable(monkeypatch, user_routes, error):
    if error == 'redis_error':
        error = media_upload_registry.RedisError('down')
    monkeypatch.setattr(cache, '_connected', True)
    monkeypatch.setattr(cache, 'redis_client', _BrokenRedis(error))

    with pytest.raises(HTTPException) as caught:
        await _reply(_db(), media_type='photo', media_file_id=OWN_FID)

    assert caught.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.asyncio
@pytest.mark.parametrize('send', [_create, _reply])
async def test_text_only_message_does_not_need_redis(redis_down, user_routes, send):
    db = _db()

    with pytest.raises(_Stored):
        await send(db)

    assert _stored_message(db).has_media is False


# --------------------------------------------------------------------------
# Ответ админа
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize('uploader', [USER_ID, OTHER_ADMIN_ID])
async def test_admin_cannot_attach_a_file_someone_else_uploaded(redis, admin_route, uploader):
    await _uploaded(uploader, FOREIGN_FID)
    db = _db()

    with pytest.raises(HTTPException) as caught:
        await _admin_reply(db, ADMIN_ID, media_type='photo', media_file_id=FOREIGN_FID)

    assert caught.value.status_code == status.HTTP_400_BAD_REQUEST
    assert caught.value.detail == 'Attachment not found, upload it again'
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_admin_attaches_own_upload(redis, admin_route):
    await _uploaded(ADMIN_ID, OWN_FID)
    db = _db()

    with pytest.raises(_Stored):
        await _admin_reply(db, ADMIN_ID, **_gallery(OWN_FID))

    message = _stored_message(db)
    assert message.media_file_id == OWN_FID
    assert message.user_id == ADMIN_ID


@pytest.mark.asyncio
async def test_admin_attachment_without_redis_is_unavailable(redis_down, admin_route):
    with pytest.raises(HTTPException) as caught:
        await _admin_reply(_db(), ADMIN_ID, media_type='photo', media_file_id=OWN_FID)

    assert caught.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
