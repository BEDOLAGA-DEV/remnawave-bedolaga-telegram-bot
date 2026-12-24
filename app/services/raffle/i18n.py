"""Тексты, которые вводит админ (``{lang: text}``), с запасным языком."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def pick_text(values: Mapping[str, Any] | None, lang: str | None, *, default_lang: str | None = None) -> str:
    """Текст на языке ``lang``, иначе на языке по умолчанию, иначе первый непустой."""
    if not isinstance(values, Mapping) or not values:
        return ''
    if default_lang is None:
        from app.config import settings

        default_lang = settings.DEFAULT_LANGUAGE
    for candidate in (lang, default_lang):
        if candidate and isinstance(values.get(candidate), str) and values[candidate].strip():
            return values[candidate]
    for value in values.values():
        if isinstance(value, str) and value.strip():
            return value
    return ''


def clean_i18n(values: Any, *, max_length: int, html: bool = False) -> dict[str, str]:
    """Нормализует словарь ``{lang: text}`` из запроса админа. HTML санитизируется."""
    if values is None:
        return {}
    if not isinstance(values, Mapping):
        raise ValueError('i18n')
    result: dict[str, str] = {}
    for lang, text in values.items():
        if not isinstance(lang, str) or not 2 <= len(lang) <= 8:
            raise ValueError('i18n_lang')
        if text is None:
            continue
        if not isinstance(text, str):
            raise ValueError('i18n_text')
        value = text.strip()
        if html:
            value = sanitize_html(value)
        if len(value) > max_length:
            raise ValueError('i18n_too_long')
        if value:
            result[lang] = value
    return result


_RICH_TAGS = {
    'p',
    'br',
    'b',
    'strong',
    'i',
    'em',
    'u',
    's',
    'a',
    'ul',
    'ol',
    'li',
    'h2',
    'h3',
    'h4',
    'blockquote',
    'code',
    'pre',
    'span',
    'hr',
}


def sanitize_html(value: str) -> str:
    """Правила и описание розыгрыша — HTML от админа, санитизируется на входе (nh3)."""
    import nh3

    return nh3.clean(
        value,
        tags=_RICH_TAGS,
        attributes={'a': {'href'}},
        url_schemes={'http', 'https', 'mailto', 'tel'},
        link_rel='noopener noreferrer',
    )
