"""Albums sent into a ticket reach its handler once, with every part."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from aiogram import BaseMiddleware
from aiogram.dispatcher.flags import get_flag
from aiogram.types import Message, TelegramObject

from app.localization.texts import get_texts


logger = structlog.get_logger(__name__)

# Флаг обработчика, который принимает альбом целиком (аргумент ``album``).
TICKET_ALBUM_FLAG = 'ticket_album'


def is_ticket_album_part(event: TelegramObject, data: dict[str, Any]) -> bool:
    return isinstance(event, Message) and bool(event.media_group_id) and bool(get_flag(data, TICKET_ALBUM_FLAG))


class TicketAlbumMiddleware(BaseMiddleware):
    """Собирает части альбома в один вызов обработчика тикета.

    Telegram присылает альбом отдельными сообщениями с общим ``media_group_id``
    за доли секунды. Первая пришедшая часть ждёт, пока части перестанут
    приходить (``latency`` без новых частей), и вызывает обработчик один раз,
    передав все части по порядку в ``album``; остальные части обработчик не
    вызывают. Часть, пришедшая уже после обработки альбома (например, при
    единственном воркере webhook), в тикет не попадает — отправитель получает
    об этом сообщение, а не тишину.

    Как и ``ThrottlingMiddleware``, рассчитан на один процесс с одним циклом событий.
    """

    def __init__(self, latency: float = 1.0, done_ttl: float = 60.0) -> None:
        self.latency = latency
        self.done_ttl = done_ttl
        self._albums: dict[tuple[int, str], list[Message]] = {}
        self._done: dict[tuple[int, str], float] = {}
        self._late_notified: set[tuple[int, str]] = set()

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not is_ticket_album_part(event, data):
            return await handler(event, data)

        key = (event.chat.id, event.media_group_id)
        self._forget_done(time.monotonic())
        if key in self._done:
            await self._notify_late_part(event, data, key)
            return None

        parts = self._albums.get(key)
        if parts is not None:
            parts.append(event)
            return None

        parts = self._albums[key] = [event]
        try:
            seen = 0
            while seen != len(parts):
                seen = len(parts)
                await asyncio.sleep(self.latency)
        finally:
            self._albums.pop(key, None)
            self._done[key] = time.monotonic()

        data['album'] = sorted(parts, key=lambda part: part.message_id)
        return await handler(event, data)

    def _forget_done(self, now: float) -> None:
        for key in [key for key, done_at in self._done.items() if now - done_at > self.done_ttl]:
            del self._done[key]
            self._late_notified.discard(key)

    async def _notify_late_part(self, event: Message, data: dict[str, Any], key: tuple[int, str]) -> None:
        if key in self._late_notified:
            return
        self._late_notified.add(key)
        db_user = data.get('db_user')
        try:
            await event.answer(get_texts(getattr(db_user, 'language', None)).t('TICKET_ALBUM_LATE_PART'))
        except Exception as error:
            logger.warning('Не удалось сообщить об опоздавшей части альбома', error=str(error))
