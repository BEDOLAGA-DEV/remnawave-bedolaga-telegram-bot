"""Telegram ticket attachments of every file type, not only photo and video.

Audio, files, voice messages, video notes, GIFs and stickers used to be rejected
with «Ответ должен содержать минимум 5 символов» without a caption, and lost
silently with one: only the caption was stored.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from app.config import Settings
from app.database.models import Ticket, TicketMessage, User
from app.handlers import tickets
from app.handlers.admin import tickets as admin_tickets
from app.services.admin_notification_service import AdminNotificationService
from app.services.event_emitter import event_emitter
from app.utils import ticket_media
from app.utils.ticket_media import ticket_media_chunks
from tests.fixtures.sqlite_memory import memory_session


# Свой список, а не импорт из app: тесты должны собираться и на коде без исправления.
ALL_KINDS = ('photo', 'video', 'animation', 'audio', 'voice', 'video_note', 'document', 'sticker')
NEW_KINDS = ('animation', 'audio', 'voice', 'video_note', 'document', 'sticker')
CAPTIONLESS_KINDS = ('video_note', 'sticker')
RU_LABELS = {
    'photo': 'фото',
    'video': 'видео',
    'animation': 'GIF',
    'audio': 'аудио',
    'voice': 'голосовое сообщение',
    'video_note': 'видеосообщение',
    'document': 'файл',
    'sticker': 'стикер',
}


def _telegram_message(kind: str | None, file_id: str, *, text=None, caption=None, **extra):
    """Message as aiogram fills it: one media field is set, the others are None."""
    fields = dict.fromkeys(ALL_KINDS)
    fields['photo'] = []
    if kind == 'photo':
        fields['photo'] = [SimpleNamespace(file_id=f'{file_id}_small'), SimpleNamespace(file_id=file_id)]
    elif kind in ALL_KINDS:
        fields[kind] = SimpleNamespace(file_id=file_id)
    if kind == 'animation':
        # Telegram дублирует GIF в поле document.
        fields['document'] = SimpleNamespace(file_id=file_id)
    return SimpleNamespace(text=text, caption=caption, **fields, **extra)


@pytest.mark.parametrize('kind', ALL_KINDS)
def test_extract_ticket_media_recognizes_every_file_type(kind):
    from app.utils.ticket_media import extract_ticket_media

    message = _telegram_message(kind, f'masked_{kind}_1234567890')

    assert extract_ticket_media(message) == (kind, f'masked_{kind}_1234567890')


def test_extract_ticket_media_without_file():
    from app.utils.ticket_media import extract_ticket_media

    message = _telegram_message(None, 'unused', text='Synthetic text', location=SimpleNamespace())

    assert extract_ticket_media(message) == (None, None)


def test_only_photo_and_video_share_an_album():
    items = [{'type': kind, 'file_id': f'f{i}'} for i, kind in enumerate(['photo', 'video', 'audio', 'audio', 'photo'])]

    assert [[item['type'] for item in chunk] for chunk in ticket_media_chunks(items)] == [
        ['photo', 'video'],
        ['audio'],
        ['audio'],
        ['photo'],
    ]


HANDLER_CASES = [(kind, None) for kind in NEW_KINDS] + [
    ('audio', 'Synthetic audio caption'),
    ('document', 'x'),
    ('animation', 'Synthetic GIF caption'),
    ('voice', 'Synthetic voice caption'),
]


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['create', 'reply', 'admin_reply'])
@pytest.mark.parametrize(('kind', 'caption'), HANDLER_CASES)
async def test_ticket_handler_stores_every_file_type(monkeypatch, entry, kind, caption):
    monkeypatch.setattr(Settings, 'is_admin', lambda self, user_id: True)
    monkeypatch.setattr(tickets.RateLimitCache, 'is_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(tickets.cache, 'get', AsyncMock(return_value=None))
    monkeypatch.setattr(tickets.cache, 'set', AsyncMock())
    monkeypatch.setattr(tickets, '_try_delete_message_later', AsyncMock())
    monkeypatch.setattr(tickets, 'notify_admins_about_new_ticket', AsyncMock())
    notify_admins = AsyncMock()
    monkeypatch.setattr(tickets, 'notify_admins_about_ticket_reply', notify_admins)
    monkeypatch.setattr(admin_tickets, 'notify_user_about_ticket_reply', AsyncMock())
    monkeypatch.setattr(event_emitter, 'emit', AsyncMock())

    async with memory_session(monkeypatch, [User.__table__, Ticket.__table__, TicketMessage.__table__]) as db:
        owner = User(id=1, telegram_id=1, language='ru')
        admin = User(id=2, telegram_id=2, language='ru')
        db.add_all([owner, admin])
        if entry != 'create':
            db.add(Ticket(id=1, user_id=1, title='Synthetic ticket'))
        await db.commit()
        actor = admin if entry == 'admin_reply' else owner
        state_value = {
            'create': tickets.TicketStates.waiting_for_message,
            'reply': tickets.TicketStates.waiting_for_reply,
            'admin_reply': admin_tickets.AdminTicketStates.waiting_for_reply,
        }[entry]
        state = SimpleNamespace(
            get_state=AsyncMock(return_value=state_value),
            get_data=AsyncMock(return_value={'title': 'Synthetic ticket', 'ticket_id': 1, 'reply_mode': True}),
            update_data=AsyncMock(),
            clear=AsyncMock(),
        )
        file_id = f'masked_{kind}_1234567890'
        message = _telegram_message(
            kind,
            file_id,
            caption=caption,
            from_user=SimpleNamespace(id=actor.telegram_id),
            chat=SimpleNamespace(id=actor.telegram_id),
            message_id=1,
            answer=AsyncMock(),
            bot=SimpleNamespace(),
        )
        handler = {
            'create': tickets.handle_ticket_message_input,
            'reply': tickets.handle_ticket_reply,
            'admin_reply': admin_tickets.handle_admin_ticket_reply,
        }[entry]
        await handler(message, state, actor, db)
        db.expire_all()
        stored = (await db.execute(select(TicketMessage))).scalar_one_or_none()
        assert stored is not None, f'{kind} was rejected instead of being stored'
        assert stored.message_text == (caption or '')
        assert stored.has_media is True
        assert stored.media_type == kind
        assert stored.media_file_id == file_id
        assert stored.media_caption == caption
        if entry == 'reply':
            assert notify_admins.await_args.kwargs == {
                'media_file_id': file_id,
                'media_type': kind,
                'media_items': None,
            }


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['reply', 'admin_reply'])
async def test_message_without_text_or_file_is_still_rejected(monkeypatch, entry):
    monkeypatch.setattr(Settings, 'is_admin', lambda self, user_id: True)
    monkeypatch.setattr(tickets.RateLimitCache, 'is_rate_limited', AsyncMock(return_value=False))

    async with memory_session(monkeypatch, [User.__table__, Ticket.__table__, TicketMessage.__table__]) as db:
        actor = User(id=1, telegram_id=1, language='ru')
        db.add(actor)
        db.add(Ticket(id=1, user_id=1, title='Synthetic ticket'))
        await db.commit()
        state_value = (
            tickets.TicketStates.waiting_for_reply
            if entry == 'reply'
            else admin_tickets.AdminTicketStates.waiting_for_reply
        )
        state = SimpleNamespace(
            get_state=AsyncMock(return_value=state_value),
            get_data=AsyncMock(return_value={'ticket_id': 1}),
            update_data=AsyncMock(),
            clear=AsyncMock(),
        )
        message = _telegram_message(
            None,
            'unused',
            from_user=SimpleNamespace(id=1),
            chat=SimpleNamespace(id=1),
            message_id=1,
            location=SimpleNamespace(latitude=0.0, longitude=0.0),
            answer=AsyncMock(),
            bot=SimpleNamespace(),
        )
        handler = tickets.handle_ticket_reply if entry == 'reply' else admin_tickets.handle_admin_ticket_reply
        await handler(message, state, actor, db)
        db.expire_all()
        assert (await db.execute(select(TicketMessage))).scalar_one_or_none() is None
        message.answer.assert_awaited_once()
        # Пользователю нужно от 5 символов, поддержке — любой непустой ответ: текст отказа
        # должен говорить ровно то, что проверяется.
        expected = 'минимум 5 символов' if entry == 'reply' else 'текст или файл'
        assert expected in message.answer.await_args.args[0]


class RecordingBot:
    def __init__(self):
        self.sent = []
        self.send_message = AsyncMock(return_value=SimpleNamespace(message_id=1))

    def __getattr__(self, name):
        if not name.startswith('send_') or name.removeprefix('send_') not in ALL_KINDS:
            raise AttributeError(name)
        kind = name.removeprefix('send_')

        async def sender(**kwargs):
            self.sent.append((kind, kwargs))
            return SimpleNamespace(message_id=len(self.sent))

        return sender

    async def send_media_group(self, *, media, **kwargs):
        assert 2 <= len(media) <= 10, 'Telegram albums require 2–10 items'
        assert {item.type for item in media} <= {'photo', 'video'}, 'Only photos and videos may share an album'
        messages = []
        for item in media:
            self.sent.append((item.type, {item.type: item.media, **kwargs}))
            messages.append(SimpleNamespace(message_id=len(self.sent)))
        return messages


def _ticket_with_media(kinds, *, from_admin=False):
    timestamp = datetime.now(UTC)
    return Ticket(
        id=1,
        user_id=1,
        title='Synthetic ticket',
        status='open',
        created_at=timestamp,
        user_reply_block_permanent=False,
        user=User(id=1, telegram_id=1, language='ru'),
        messages=[
            TicketMessage(
                id=i + 1,
                user_id=1,
                ticket_id=1,
                message_text='',
                is_from_admin=from_admin,
                has_media=True,
                media_type=kind,
                media_file_id=f'masked_{kind}_{i:016d}',
                created_at=timestamp,
            )
            for i, kind in enumerate(kinds)
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['user', 'admin'])
@pytest.mark.parametrize('kinds', [(kind,) for kind in NEW_KINDS] + [('photo', 'audio', 'video', 'voice', 'sticker')])
async def test_attachment_button_delivers_every_file_type(monkeypatch, side, kinds):
    monkeypatch.setattr(Settings, 'is_admin', lambda self, user_id: True)
    ticket = _ticket_with_media(kinds)
    monkeypatch.setattr(tickets.TicketCRUD, 'get_ticket_by_id', AsyncMock(return_value=ticket))
    bot = RecordingBot()
    prefix = 'admin_' if side == 'admin' else ''
    callback = SimpleNamespace(
        data=f'{prefix}ticket_attachments_1',
        from_user=SimpleNamespace(id=1),
        message=SimpleNamespace(bot=bot),
        answer=AsyncMock(),
    )
    if side == 'admin':
        callbacks = {}
        dispatcher = SimpleNamespace(
            callback_query=SimpleNamespace(register=lambda fn, *args: callbacks.update({fn.__name__: fn})),
            message=SimpleNamespace(register=lambda *args, **kwargs: None),
        )
        admin_tickets.register_handlers(dispatcher)
        handler = callbacks['send_admin_ticket_attachments']
    else:
        handler = tickets.send_ticket_attachments
    await handler(callback, ticket.user, AsyncMock())
    assert [(kind, kwargs[kind]) for kind, kwargs in bot.sent] == [
        (kind, f'masked_{kind}_{i:016d}') for i, kind in enumerate(kinds)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['user', 'admin'])
@pytest.mark.parametrize('kind', NEW_KINDS)
async def test_ticket_view_names_the_attachment(monkeypatch, side, kind):
    monkeypatch.setattr(Settings, 'is_admin', lambda self, user_id: True)
    ticket = _ticket_with_media([kind])
    monkeypatch.setattr(tickets.TicketCRUD, 'get_ticket_by_id', AsyncMock(return_value=ticket))
    module = tickets if side == 'user' else admin_tickets
    sent = AsyncMock()
    monkeypatch.setattr(module, 'safe_edit_or_resend', sent)
    prefix = 'admin_' if side == 'admin' else ''
    callback = SimpleNamespace(
        data=f'{prefix}view_ticket_1',
        from_user=SimpleNamespace(id=1),
        message=SimpleNamespace(),
        answer=AsyncMock(),
    )
    if side == 'admin':
        await module.view_admin_ticket(callback, ticket.user, AsyncMock(), AsyncMock())
    else:
        await module.view_ticket(callback, ticket.user, AsyncMock())
    _, text, keyboard = sent.await_args.args
    assert f'📎 Вложение: {RU_LABELS[kind]}' in text
    assert f'{prefix}ticket_attachments_1' in [
        button.callback_data for row in keyboard.inline_keyboard for button in row
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', NEW_KINDS)
async def test_user_notification_delivers_admin_attachment_of_any_type(monkeypatch, kind):
    ticket = _ticket_with_media([kind], from_admin=True)
    monkeypatch.setattr(admin_tickets.TicketMessageCRUD, 'get_last_message', AsyncMock(return_value=ticket.messages[0]))
    monkeypatch.setattr(admin_tickets.SupportSettingsService, 'get_user_ticket_notifications_enabled', lambda: True)
    bot = RecordingBot()
    await admin_tickets.notify_user_about_ticket_reply(bot, ticket, '<test> & caption', AsyncMock())
    assert len(bot.sent) == 1
    assert bot.sent[0][0] == kind
    assert bot.sent[0][1][kind] == ticket.messages[0].media_file_id
    if kind in CAPTIONLESS_KINDS:
        # Подписи у кружка и стикера нет: текст с кнопками приходит следом.
        assert 'caption' not in bot.sent[0][1]
        bot.send_message.assert_awaited_once()
        assert '&lt;test&gt; &amp; caption' in bot.send_message.await_args.kwargs['text']
        assert bot.send_message.await_args.kwargs['reply_markup'] is not None
    else:
        assert '&lt;test&gt; &amp; caption' in bot.sent[0][1]['caption']
        assert bot.sent[0][1]['reply_markup'] is not None
        bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', NEW_KINDS)
@pytest.mark.parametrize('text', ['Synthetic caption', 'x' * 1100])
async def test_admin_topic_notification_delivers_attachment_of_any_type(monkeypatch, kind, text):
    monkeypatch.setattr(AdminNotificationService, '_is_enabled', lambda self: True)
    monkeypatch.setattr(AdminNotificationService, '_resolve_topic_id', lambda self, category=None: 7)
    monkeypatch.setattr(admin_tickets.SupportSettingsService, 'get_admin_ticket_notifications_enabled', lambda: True)
    bot = RecordingBot()
    service = AdminNotificationService(bot)
    service.chat_id = 1
    monkeypatch.setattr(service, '_send_message', AsyncMock(return_value=True))
    result = await service.send_ticket_event_notification(
        text, media_type=kind, media_file_id='masked_media_1234567890'
    )
    assert result is True
    assert len(bot.sent) == 1
    assert bot.sent[0][0] == kind
    assert bot.sent[0][1][kind] == 'masked_media_1234567890'
    assert bot.sent[0][1]['message_thread_id'] == 7
    if len(text) > 1024 or kind in CAPTIONLESS_KINDS:
        assert 'caption' not in bot.sent[0][1]
        assert service._send_message.await_args.args[0] == text
    else:
        assert bot.sent[0][1]['caption'] == text
        service._send_message.assert_not_awaited()


class FailingAudioBot(RecordingBot):
    async def send_audio(self, **kwargs):
        raise RuntimeError('synthetic send failure')


@pytest.mark.asyncio
async def test_failed_attachment_is_logged_and_the_rest_still_sent(monkeypatch):
    logger = Mock()
    monkeypatch.setattr(ticket_media, 'logger', logger)
    bot = FailingAudioBot()
    items = [{'type': kind, 'file_id': f'masked_{kind}'} for kind in ('photo', 'audio', 'document')]

    last = await ticket_media.deliver_ticket_attachments(bot, 1, items)

    assert [kind for kind, _ in bot.sent] == ['photo', 'document']
    assert last is not None
    logger.warning.assert_called_once()
    assert logger.warning.call_args.kwargs['media_types'] == ['audio']
