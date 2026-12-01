"""Ticket attachments of every Telegram file type: parsing, labels and delivery."""

from itertools import groupby

import structlog


logger = structlog.get_logger(__name__)


# Порядок важен: у GIF Telegram заполняет и `animation`, и `document`.
TICKET_MEDIA_TYPES = ('photo', 'video', 'animation', 'audio', 'voice', 'video_note', 'document', 'sticker')

# Кружок и стикер Telegram отправляет без подписи — текст уходит отдельным сообщением.
CAPTIONLESS_MEDIA_TYPES = frozenset({'video_note', 'sticker'})

# Альбомом Telegram отправляет фото вместе с видео; остальные типы — поштучно.
_ALBUM_MEDIA_TYPES = frozenset({'photo', 'video'})

# Пользовательская карточка тикета написана по-русски целиком, подписи — тоже.
_RU_LABELS = {
    'photo': 'фото',
    'video': 'видео',
    'animation': 'GIF',
    'audio': 'аудио',
    'voice': 'голосовое сообщение',
    'video_note': 'видеосообщение',
    'document': 'файл',
    'sticker': 'стикер',
}


def extract_ticket_media(message) -> tuple[str | None, str | None]:
    """Тип и file_id файла из сообщения Telegram; (None, None), если файла нет."""
    for media_type in TICKET_MEDIA_TYPES:
        media = getattr(message, media_type, None)
        if not media:
            continue
        if media_type == 'photo':
            return media_type, media[-1].file_id
        return media_type, media.file_id
    return None, None


def collect_ticket_input(messages) -> tuple[str, list[dict[str, str | None]]]:
    """Текст и файлы сообщения или альбома: подписи частей через пустую строку, файлы по порядку."""
    texts = [
        (getattr(message, 'text', None) or getattr(message, 'caption', None) or '').strip() for message in messages
    ]
    items = []
    for message in messages:
        media_type, file_id = extract_ticket_media(message)
        if file_id:
            items.append({'type': media_type, 'file_id': file_id, 'caption': getattr(message, 'caption', None)})
    return '\n\n'.join(text for text in texts if text), items


def primary_ticket_media(items: list[dict[str, str | None]]) -> tuple[str | None, str | None, str | None]:
    """Тип, file_id и подпись первого файла — для одиночных полей сообщения тикета."""
    if not items:
        return None, None, None
    return items[0]['type'], items[0]['file_id'], items[0].get('caption')


def ticket_media_label(media_type: str | None, texts=None) -> str:
    """Название вложения для карточки тикета; без `texts` — русское."""
    if texts is None:
        return _RU_LABELS.get(media_type, _RU_LABELS['document'])
    labels = {
        'photo': texts.t('ADMIN_TICKETS_UI_VIEW_ADMIN_TICKET_011'),
        'video': texts.t('ADMIN_TICKETS_UI_VIEW_ADMIN_TICKET_012'),
        'animation': texts.t('TICKET_MEDIA_ANIMATION'),
        'audio': texts.t('TICKET_MEDIA_AUDIO'),
        'voice': texts.t('TICKET_MEDIA_VOICE'),
        'video_note': texts.t('TICKET_MEDIA_VIDEO_NOTE'),
        'document': texts.t('ADMIN_TICKETS_UI_VIEW_ADMIN_TICKET_013'),
        'sticker': texts.t('TICKET_MEDIA_STICKER'),
    }
    return labels.get(media_type, labels['document'])


def get_ticket_media(message) -> list[dict[str, str]]:
    items = getattr(message, 'media_items', None)
    if not items:
        items = [{'type': getattr(message, 'media_type', None), 'file_id': getattr(message, 'media_file_id', None)}]
    return [
        item
        for item in items
        if isinstance(item, dict) and item.get('type') in TICKET_MEDIA_TYPES and item.get('file_id')
    ]


def ticket_media_chunks(items: list[dict[str, str]]):
    # Альбом — только фото с видео, не больше 10; остальное по одному. Порядок сохраняется.
    for in_album, group in groupby(items, key=lambda item: item['type'] in _ALBUM_MEDIA_TYPES):
        batch = list(group)
        size = 10 if in_album else 1
        for offset in range(0, len(batch), size):
            yield batch[offset : offset + size]


async def send_ticket_media(bot, chat_id: int, media_type: str, file_id: str, *, caption: str | None = None, **kwargs):
    """Отправить файл тикета методом Telegram для его типа (send_photo, send_audio, …).

    Подпись кружку и стикеру не передаётся: Telegram их не принимает.
    """
    if caption is not None and media_type not in CAPTIONLESS_MEDIA_TYPES:
        kwargs['caption'] = caption
    sender = getattr(bot, f'send_{media_type}')
    return await sender(chat_id=chat_id, **{media_type: file_id}, **kwargs)


async def deliver_ticket_attachments(bot, chat_id: int, items: list[dict[str, str]], **send_kwargs):
    """Отправить вложения тикета по порядку; вернуть последнее отправленное сообщение.

    ``send_kwargs`` уходят в каждый вызов отправки — например ``message_thread_id`` топика.
    """
    from aiogram.types import InputMediaPhoto, InputMediaVideo

    album_media = {'photo': InputMediaPhoto, 'video': InputMediaVideo}
    last_message = None
    for chunk in ticket_media_chunks(items):
        try:
            if len(chunk) == 1:
                messages = [await send_ticket_media(bot, chat_id, chunk[0]['type'], chunk[0]['file_id'], **send_kwargs)]
            else:
                media = [album_media[item['type']](media=item['file_id']) for item in chunk]
                messages = await bot.send_media_group(chat_id=chat_id, media=media, **send_kwargs)
            if messages:
                last_message = messages[-1]
        except Exception as error:
            # Остальные вложения отправляем дальше, но потеря файла не должна быть молчаливой.
            logger.warning(
                'Вложение тикета не отправлено',
                media_types=[item['type'] for item in chunk],
                error=str(error),
            )
    return last_message
