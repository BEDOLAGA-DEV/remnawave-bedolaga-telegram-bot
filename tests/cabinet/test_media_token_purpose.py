"""Подписи скачивания разделены по назначению, а вложения тикета — только Telegram file_id.

Одна HMAC-подпись (секрет JWT кабинета) обслуживает две разные ссылки: вложения
тикета (``/cabinet/media/{file_id}``) и CSV DPI//CHECKER
(``/cabinet/dpichecker/files/{kind}/{id}``). Подпись, выданная для одного
назначения, не должна открывать другое. Вложение тикета приходит от клиента,
поэтому строка, не похожая на Telegram file_id, отклоняется ещё на схеме запроса.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, status
from pydantic import ValidationError

from app.cabinet.routes import admin_dpichecker, tickets as tickets_route
from app.cabinet.routes.admin_tickets import AdminReplyRequest
from app.cabinet.routes.media import MEDIA_DOWNLOAD_PURPOSE, _verify_media_token, make_media_token
from app.cabinet.schemas.tickets import TicketCreateRequest, TicketMessageCreateRequest
from app.database.models import TicketMessage


FID = 'BQACAgIAAxkBAAIBY2Zabcdef_-1234567890'
NON_FILE_IDS = [
    'dpichecker:report:1',
    'https://example.com/a.png',
    'short',
    'a/b/c/d/e/f/g/h/i/j',
    f'{FID}\n',
]


@pytest.fixture
def dpichecker_service(monkeypatch):
    fake = SimpleNamespace(
        report_csv=AsyncMock(return_value=(b'a,b\n', 'text/csv')),
        noisy_csv=AsyncMock(return_value=(b'ip\n', 'text/csv')),
    )
    monkeypatch.setattr(admin_dpichecker, '_service', lambda: fake)
    return fake


def _message(file_id: str) -> TicketMessage:
    return TicketMessage(
        id=1,
        ticket_id=1,
        user_id=1,
        message_text='',
        is_from_admin=False,
        has_media=True,
        media_type='document',
        media_file_id=file_id,
        media_items=[{'type': 'document', 'file_id': file_id, 'caption': None}],
        created_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['report', 'noisy'])
@pytest.mark.parametrize('subject_template', ['dpichecker:{kind}:1', '{kind}:1'])
async def test_ticket_media_token_does_not_open_dpichecker_download(dpichecker_service, kind, subject_template) -> None:
    """Токен из ответа по тикету (даже для старой строки в БД) не годится для CSV DPI//CHECKER."""
    response = tickets_route._message_to_response(_message(subject_template.format(kind=kind)))
    tokens = [response.media_token] + [item.token for item in response.media_items or []]
    assert all(tokens)

    for token in tokens:
        with pytest.raises(HTTPException) as info:
            await admin_dpichecker.signed_download(kind, 1, token=token, db=AsyncMock())
        assert info.value.status_code == status.HTTP_404_NOT_FOUND
    dpichecker_service.report_csv.assert_not_awaited()
    dpichecker_service.noisy_csv.assert_not_awaited()


def test_tokens_are_bound_to_purpose() -> None:
    ticket_token = make_media_token(FID, purpose=MEDIA_DOWNLOAD_PURPOSE)
    assert _verify_media_token(FID, ticket_token, purpose=MEDIA_DOWNLOAD_PURPOSE)
    assert not _verify_media_token(FID, ticket_token, purpose=admin_dpichecker.DOWNLOAD_TOKEN_PURPOSE)

    dpi_token = make_media_token('report:1', purpose=admin_dpichecker.DOWNLOAD_TOKEN_PURPOSE, ttl_seconds=60)
    assert _verify_media_token('report:1', dpi_token, purpose=admin_dpichecker.DOWNLOAD_TOKEN_PURPOSE)
    assert not _verify_media_token('report:1', dpi_token, purpose=MEDIA_DOWNLOAD_PURPOSE)


@pytest.mark.asyncio
async def test_dpichecker_link_still_downloads(dpichecker_service, monkeypatch) -> None:
    from starlette.datastructures import URL, Headers

    dpichecker_service._action = AsyncMock(return_value=None)
    url = 'https://bot.example/cabinet/dpichecker/files/report/7'
    request = SimpleNamespace(url_for=lambda name, **params: URL(url), url=URL(url), headers=Headers({}))
    monkeypatch.setattr(admin_dpichecker.PermissionService, 'log_action', AsyncMock())

    link = await admin_dpichecker.download_link('report', 7, request, admin=SimpleNamespace(id=1), db=AsyncMock())
    token = link.url.partition('?token=')[2]
    response = await admin_dpichecker.signed_download('report', 7, token=token, db=AsyncMock())
    assert response.body == b'a,b\n'


def test_ticket_message_response_token_matches_media_download() -> None:
    response = tickets_route._message_to_response(_message(FID))
    assert _verify_media_token(FID, response.media_token, purpose=MEDIA_DOWNLOAD_PURPOSE)
    assert _verify_media_token(FID, response.media_items[0].token, purpose=MEDIA_DOWNLOAD_PURPOSE)


@pytest.mark.parametrize('bad', NON_FILE_IDS)
@pytest.mark.parametrize('schema', [TicketCreateRequest, TicketMessageCreateRequest, AdminReplyRequest])
def test_ticket_requests_accept_only_telegram_file_ids(schema, bad) -> None:
    extra = {'title': 'Help me'} if schema is TicketCreateRequest else {}

    with pytest.raises(ValidationError):
        schema(message='hi', media_type='document', media_file_id=bad, **extra)
    with pytest.raises(ValidationError):
        schema(message='hi', media_items=[{'type': 'document', 'file_id': bad}], **extra)

    assert schema(message='hi', media_type='photo', media_file_id=FID, **extra).media_file_id == FID
    assert schema(message='hi', media_items=[{'type': 'photo', 'file_id': FID}], **extra).media_items[0].file_id == FID


@pytest.mark.asyncio
async def test_download_refuses_file_id_with_trailing_newline(monkeypatch) -> None:
    from app.cabinet.routes import media

    bot_created = []
    monkeypatch.setattr(media, 'create_bot', lambda: bot_created.append(True))
    file_id = f'{FID}\n'
    token = make_media_token(file_id, purpose=MEDIA_DOWNLOAD_PURPOSE)

    with pytest.raises(HTTPException) as info:
        await media.download_media(file_id, token=token)

    assert info.value.status_code == status.HTTP_404_NOT_FOUND
    assert bot_created == []
