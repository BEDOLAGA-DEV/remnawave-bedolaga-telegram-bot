"""A Telegram album sent into a ticket arrives as one ticket message with every file.

Telegram delivers an album as separate messages sharing ``media_group_id`` within a
fraction of a second. The 0.5 s throttling and the ticket anti-spam used to keep the
first part only; the other files vanished without a word.
"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message, User as TgUser
from sqlalchemy import select

from app.config import Settings
from app.database.models import Ticket, TicketMessage, User
from app.handlers import tickets
from app.handlers.admin import tickets as admin_tickets
from app.localization.texts import get_texts
from app.middlewares.throttling import ThrottlingMiddleware
from app.services.admin_notification_service import AdminNotificationService
from app.services.event_emitter import event_emitter
from tests.fixtures.sqlite_memory import memory_session
from tests.handlers.test_telegram_ticket_attachments import RecordingBot, _telegram_message


# Флаг обработчиков тикетов, принимающих альбом целиком (TicketAlbumMiddleware).
TICKET_ALBUM_FLAG = 'ticket_album'


def _tg_message(message_id: int, group_id: str | None = 'album-1', user_id: int = 1) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(UTC),
        chat=Chat(id=user_id, type='private'),
        from_user=TgUser(id=user_id, is_bot=False, first_name='Synthetic'),
        media_group_id=group_id,
    )


def _data(flagged: bool = True) -> dict:
    return {'handler': SimpleNamespace(flags={TICKET_ALBUM_FLAG: True} if flagged else {})}


@pytest.mark.asyncio
async def test_album_parts_reach_the_handler_once_in_order():
    from app.middlewares.ticket_album import TicketAlbumMiddleware

    middleware = TicketAlbumMiddleware(latency=0.05)
    calls = []

    async def handler(event, data):
        calls.append([part.message_id for part in data['album']])

    # Части приходят одновременно и не по порядку.
    await asyncio.gather(*(middleware(handler, _tg_message(i), _data()) for i in (3, 1, 2)))

    assert calls == [[1, 2, 3]]


@pytest.mark.asyncio
@pytest.mark.parametrize(('group_id', 'flagged'), [(None, True), ('album-1', False)])
async def test_other_messages_pass_through_untouched(group_id, flagged):
    from app.middlewares.ticket_album import TicketAlbumMiddleware

    middleware = TicketAlbumMiddleware(latency=0.05)
    handler = AsyncMock()
    data = _data(flagged)

    await middleware(handler, _tg_message(1, group_id), data)

    handler.assert_awaited_once()
    assert 'album' not in data


@pytest.mark.asyncio
async def test_late_album_part_is_announced_once_and_not_processed(monkeypatch):
    from app.middlewares.ticket_album import TicketAlbumMiddleware

    answer = AsyncMock()
    monkeypatch.setattr(Message, 'answer', answer)
    middleware = TicketAlbumMiddleware(latency=0.01)
    handler = AsyncMock()

    await middleware(handler, _tg_message(1), _data())
    late = {'handler': SimpleNamespace(flags={TICKET_ALBUM_FLAG: True}), 'db_user': SimpleNamespace(language='ru')}
    await middleware(handler, _tg_message(2), late)
    await middleware(handler, _tg_message(3), late)

    handler.assert_awaited_once()
    answer.assert_awaited_once_with(get_texts('ru').t('TICKET_ALBUM_LATE_PART'))


@pytest.mark.asyncio
async def test_throttling_lets_album_parts_of_a_ticket_through():
    middleware = ThrottlingMiddleware()
    handler = AsyncMock()

    for message_id in (1, 2, 3):
        await middleware(handler, _tg_message(message_id), _data())

    assert handler.await_count == 3


ALBUM = [('photo', 'Synthetic first caption'), ('video', None), ('document', 'Synthetic third caption')]


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['create', 'reply', 'admin_reply'])
async def test_album_becomes_one_ticket_message_with_every_file(monkeypatch, entry):
    monkeypatch.setattr(Settings, 'is_admin', lambda self, user_id: True)
    monkeypatch.setattr(tickets.RateLimitCache, 'is_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(tickets.cache, 'get', AsyncMock(return_value=None))
    monkeypatch.setattr(tickets.cache, 'set', AsyncMock())
    monkeypatch.setattr(tickets, '_try_delete_message_later', AsyncMock())
    notify_new = AsyncMock()
    notify_reply = AsyncMock()
    monkeypatch.setattr(tickets, 'notify_admins_about_new_ticket', notify_new)
    monkeypatch.setattr(tickets, 'notify_admins_about_ticket_reply', notify_reply)
    monkeypatch.setattr(admin_tickets, 'notify_user_about_ticket_reply', AsyncMock())
    monkeypatch.setattr(event_emitter, 'emit', AsyncMock())

    async with memory_session(monkeypatch, [User.__table__, Ticket.__table__, TicketMessage.__table__]) as db:
        db.add_all([User(id=1, telegram_id=1, language='ru'), User(id=2, telegram_id=2, language='ru')])
        if entry != 'create':
            db.add(Ticket(id=1, user_id=1, title='Synthetic ticket'))
        await db.commit()
        actor = await db.get(User, 2 if entry == 'admin_reply' else 1)
        state = SimpleNamespace(
            get_state=AsyncMock(
                return_value={
                    'create': tickets.TicketStates.waiting_for_message,
                    'reply': tickets.TicketStates.waiting_for_reply,
                    'admin_reply': admin_tickets.AdminTicketStates.waiting_for_reply,
                }[entry]
            ),
            get_data=AsyncMock(return_value={'title': 'Synthetic ticket', 'ticket_id': 1, 'reply_mode': True}),
            update_data=AsyncMock(),
            clear=AsyncMock(),
        )
        album = [
            _telegram_message(
                kind,
                f'masked_{kind}_{index}',
                caption=caption,
                from_user=SimpleNamespace(id=actor.telegram_id),
                chat=SimpleNamespace(id=actor.telegram_id),
                message_id=index,
                answer=AsyncMock(),
                bot=SimpleNamespace(),
            )
            for index, (kind, caption) in enumerate(ALBUM, start=1)
        ]
        handler = {
            'create': tickets.handle_ticket_message_input,
            'reply': tickets.handle_ticket_reply,
            'admin_reply': admin_tickets.handle_admin_ticket_reply,
        }[entry]

        await handler(album[0], state, actor, db, album=album)

        db.expire_all()
        stored = (await db.execute(select(TicketMessage))).scalars().all()
        assert len(stored) == 1, 'one album must become one ticket message'
        message = stored[0]
        assert message.message_text == 'Synthetic first caption\n\nSynthetic third caption'
        assert [(item['type'], item['file_id']) for item in message.media_items] == [
            (kind, f'masked_{kind}_{index}') for index, (kind, _) in enumerate(ALBUM, start=1)
        ]
        assert (message.media_type, message.media_file_id) == ('photo', 'masked_photo_1')
        if entry == 'reply':
            assert len(notify_reply.await_args.kwargs['media_items']) == 3
        if entry == 'create':
            assert len((await db.execute(select(Ticket))).scalars().all()) == 1


GALLERY = [{'type': kind, 'file_id': f'masked_{kind}_{index}'} for index, (kind, _) in enumerate(ALBUM, start=1)]


@pytest.mark.asyncio
async def test_topic_notification_carries_every_file(monkeypatch):
    monkeypatch.setattr(AdminNotificationService, '_is_enabled', lambda self: True)
    monkeypatch.setattr(AdminNotificationService, '_resolve_topic_id', lambda self, category=None: 7)
    monkeypatch.setattr(admin_tickets.SupportSettingsService, 'get_admin_ticket_notifications_enabled', lambda: True)
    bot = RecordingBot()
    service = AdminNotificationService(bot)
    service.chat_id = 1
    monkeypatch.setattr(service, '_send_message', AsyncMock(return_value=True))

    result = await service.send_ticket_event_notification(
        'Synthetic text', media_type='photo', media_file_id='masked_photo_1', media_items=GALLERY
    )

    assert result is True
    assert service._send_message.await_args.args[0] == 'Synthetic text'
    assert [(kind, kwargs[kind]) for kind, kwargs in bot.sent] == [(i['type'], i['file_id']) for i in GALLERY]
    assert all(kwargs['message_thread_id'] == 7 for _, kwargs in bot.sent)


@pytest.mark.asyncio
async def test_user_notification_carries_every_file_of_the_reply(monkeypatch):
    last = SimpleNamespace(
        is_from_admin=True,
        has_media=True,
        media_type='photo',
        media_file_id='masked_photo_1',
        media_items=GALLERY,
    )
    monkeypatch.setattr(admin_tickets.TicketMessageCRUD, 'get_last_message', AsyncMock(return_value=last))
    monkeypatch.setattr(admin_tickets.SupportSettingsService, 'get_user_ticket_notifications_enabled', lambda: True)
    ticket = SimpleNamespace(id=1, user=SimpleNamespace(telegram_id=1, language='ru'))
    bot = RecordingBot()

    await admin_tickets.notify_user_about_ticket_reply(bot, ticket, 'Synthetic reply', AsyncMock())

    bot.send_message.assert_awaited_once()
    assert 'Synthetic reply' in bot.send_message.await_args.kwargs['text']
    assert [(kind, kwargs[kind]) for kind, kwargs in bot.sent] == [(i['type'], i['file_id']) for i in GALLERY]
