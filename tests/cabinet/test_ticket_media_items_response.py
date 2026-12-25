"""The cabinet shows every file of a Telegram album stored in a ticket.

A ticket message from Telegram keeps an album of any file type in ``media_items``,
with each part's caption (Telegram allows up to 1024 characters). The cabinet
response used to validate these items with the request model ``TicketMediaItem``
(photo/video/document only, captions up to 1000 characters): an audio album or a
long caption failed validation, ``_message_to_response`` dropped ``media_items``
and the cabinet showed only the first file. Request bodies keep the strict model.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.cabinet.routes import admin_tickets as admin_tickets_route, tickets as tickets_route
from app.cabinet.routes.admin_tickets import AdminReplyRequest
from app.cabinet.routes.media import MEDIA_DOWNLOAD_PURPOSE, _verify_media_token
from app.cabinet.schemas.tickets import TicketCreateRequest, TicketMessageCreateRequest
from app.database.models import TicketMessage


MESSAGE_TO_RESPONSE = [
    pytest.param(tickets_route._message_to_response, id='user'),
    pytest.param(admin_tickets_route._message_to_response, id='admin'),
]

# Request bodies accept only file_ids shaped like the ones media upload returns.
FILE_ID = 'A' * 32

REQUEST_MODELS = [
    pytest.param(TicketCreateRequest, {'title': 'Album'}, id='create'),
    pytest.param(TicketMessageCreateRequest, {}, id='message'),
    pytest.param(AdminReplyRequest, {}, id='admin-reply'),
]


def _ticket_message(media_items: list[dict[str, str | None]]) -> TicketMessage:
    first = media_items[0]
    return TicketMessage(
        id=1,
        ticket_id=1,
        user_id=1,
        message_text='',
        is_from_admin=False,
        has_media=True,
        media_type=first['type'],
        media_file_id=first['file_id'],
        media_caption=first.get('caption'),
        media_items=media_items,
        created_at=datetime(2026, 12, 18, tzinfo=UTC),
    )


@pytest.mark.parametrize('message_to_response', MESSAGE_TO_RESPONSE)
def test_audio_album_keeps_every_file(message_to_response) -> None:
    message = _ticket_message(
        [
            {'type': 'audio', 'file_id': 'A1', 'caption': None},
            {'type': 'audio', 'file_id': 'A2', 'caption': None},
        ]
    )

    response = message_to_response(message)

    assert response.media_items is not None
    assert [(item.type, item.file_id) for item in response.media_items] == [('audio', 'A1'), ('audio', 'A2')]
    for item in response.media_items:
        assert item.token
        assert _verify_media_token(item.file_id, item.token, purpose=MEDIA_DOWNLOAD_PURPOSE)


@pytest.mark.parametrize('message_to_response', MESSAGE_TO_RESPONSE)
def test_photo_album_with_long_caption_keeps_every_file(message_to_response) -> None:
    caption = 'x' * 1024
    message = _ticket_message(
        [
            {'type': 'photo', 'file_id': 'P1', 'caption': caption},
            {'type': 'photo', 'file_id': 'P2', 'caption': None},
        ]
    )

    response = message_to_response(message)

    assert response.media_items is not None
    assert [item.file_id for item in response.media_items] == ['P1', 'P2']
    assert response.media_items[0].caption == caption
    for item in response.media_items:
        assert item.token
        assert _verify_media_token(item.file_id, item.token, purpose=MEDIA_DOWNLOAD_PURPOSE)


@pytest.mark.parametrize(('request_model', 'extra'), REQUEST_MODELS)
def test_request_rejects_audio_media_item(request_model, extra) -> None:
    request_model(**extra, media_items=[{'type': 'photo', 'file_id': FILE_ID}])

    with pytest.raises(ValidationError) as exc_info:
        request_model(**extra, media_items=[{'type': 'audio', 'file_id': FILE_ID}])

    assert [error['loc'][:2] for error in exc_info.value.errors()] == [('media_items', 0)]


@pytest.mark.parametrize(('request_model', 'extra'), REQUEST_MODELS)
def test_request_rejects_media_item_caption_over_1000(request_model, extra) -> None:
    request_model(**extra, media_items=[{'type': 'photo', 'file_id': FILE_ID, 'caption': 'x' * 1000}])

    with pytest.raises(ValidationError) as exc_info:
        request_model(**extra, media_items=[{'type': 'photo', 'file_id': FILE_ID, 'caption': 'x' * 1001}])

    assert [error['loc'][:2] for error in exc_info.value.errors()] == [('media_items', 0)]
