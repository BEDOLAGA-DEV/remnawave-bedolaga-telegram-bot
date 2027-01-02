"""Attach external photos, animations and videos to Telegram rich messages."""

import html
import re
from collections.abc import Iterator
from urllib.parse import urlsplit

from aiogram.types import InputMediaAnimation, InputMediaPhoto, InputMediaVideo, InputRichMessage, InputRichMessageMedia


_MEDIA_ID_RE = re.compile(r'tg://(?:photo|video|audio|document)\?id=([A-Za-z0-9_-]+)')


def rich_error_text(error: Exception) -> str:
    """Do not copy a signed media URL from a Telegram error into the log."""
    text = str(error)
    return type(error).__name__ if '://' in text else text


def is_rich_media_url(url: str) -> bool:
    if not url.lower().startswith(('http://', 'https://')) or any(char.isspace() for char in url):
        return False
    try:
        parsed = urlsplit(url)
        return bool(parsed.hostname) and parsed.port != 0
    except ValueError:
        return False


def _logo_media_type(url: str) -> type[InputMediaAnimation] | type[InputMediaVideo] | type[InputMediaPhoto]:
    path = urlsplit(url).path.lower()
    if path.endswith('.gif'):
        return InputMediaAnimation
    if path.endswith('.mp4'):
        return InputMediaVideo
    return InputMediaPhoto


def render_rich_logo(url: str) -> str:
    if not is_rich_media_url(url):
        return ''
    source = html.escape(url, quote=True)
    if _logo_media_type(url) is InputMediaPhoto:
        return f'<img src="{source}"/>'
    return f'<video src="{source}"></video>'


def _media_source_spans(markup: str) -> Iterator[tuple[str, int, int]]:
    """Scan quoted src attributes once, preserving the original markup."""
    cursor = 0
    size = len(markup)
    while cursor < size:
        opening = markup.find('<', cursor)
        if opening < 0:
            return
        cursor = opening + 1
        if markup.startswith('!--', cursor):
            closing = markup.find('-->', cursor + 3)
            if closing < 0:
                return
            cursor = closing + 3
            continue
        name_start = cursor
        while cursor < size and not markup[cursor].isspace() and markup[cursor] not in '/>':
            cursor += 1
        tag = markup[name_start:cursor].lower()
        found_source = False
        while cursor < size and markup[cursor] != '>':
            if markup[cursor].isspace() or markup[cursor] in '/=':
                cursor += 1
                continue
            attribute_start = cursor
            while cursor < size and not markup[cursor].isspace() and markup[cursor] not in '=/>':
                cursor += 1
            attribute = markup[attribute_start:cursor].lower()
            while cursor < size and markup[cursor].isspace():
                cursor += 1
            if cursor == size or markup[cursor] != '=':
                continue
            cursor += 1
            while cursor < size and markup[cursor].isspace():
                cursor += 1
            if cursor == size:
                return
            quote = markup[cursor]
            if quote not in ('"', "'"):
                while cursor < size and not markup[cursor].isspace() and markup[cursor] != '>':
                    cursor += 1
                continue
            value_start = cursor + 1
            value_end = markup.find(quote, value_start)
            if value_end < 0:
                return
            cursor = value_end + 1
            if tag in {'img', 'video'} and attribute == 'src' and not found_source:
                found_source = True
                yield tag, value_start, value_end
        cursor += 1


def prepare_rich_message(rich_html: str, *, is_rtl: bool | None = None) -> InputRichMessage:
    """Bind each distinct media type and URL once. Telegram downloads the original URLs."""
    media: list[InputRichMessageMedia] = []
    ids: dict[tuple[type, str], str] = {}
    used_ids = set(_MEDIA_ID_RE.findall(rich_html))
    parts: list[str] = []
    copied_until = 0
    index = 0
    for tag, start, end in _media_source_spans(rich_html):
        source = html.unescape(rich_html[start:end])
        if not is_rich_media_url(source):
            continue
        scheme = 'photo' if tag == 'img' else 'video'
        factory = InputMediaPhoto
        if tag == 'video':
            factory = InputMediaAnimation if _logo_media_type(source) is InputMediaAnimation else InputMediaVideo
        key = (factory, source)
        if key not in ids:
            while (media_id := f'{scheme}_{index}') in used_ids:
                index += 1
            index += 1
            used_ids.add(media_id)
            ids[key] = media_id
            media.append(InputRichMessageMedia(id=media_id, media=factory(media=source)))
        parts.append(rich_html[copied_until:start])
        parts.append(f'tg://{scheme}?id={ids[key]}')
        copied_until = end
    parts.append(rich_html[copied_until:])
    return InputRichMessage(
        html=''.join(parts),
        media=media or None,
        is_rtl=is_rtl,
        skip_entity_detection=True,
    )
