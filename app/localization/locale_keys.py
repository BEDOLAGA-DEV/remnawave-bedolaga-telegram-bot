"""Нормализация ключей локалей и отпечатки их текстов.

Модуль без зависимостей приложения: им пользуются и загрузчик локалей, и
scripts/generate_shipped_locale_fingerprints.py, который читает историю git и не
должен поднимать настройки бота.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def normalize_language_code(value: Any) -> str:
    if isinstance(value, str):
        return value.strip().lower()
    if value is None:
        return ''
    return str(value).strip().lower()


def normalize_key(raw_key: Any) -> str:
    key = str(raw_key).strip().replace(' ', '_')
    return key.upper()


def flatten_locale_dict(data: dict[str, Any], parent_key: str = '') -> dict[str, Any]:
    flattened: dict[str, Any] = {}
    for key, value in (data or {}).items():
        composite_key = normalize_key(key)
        if parent_key:
            composite_key = f'{parent_key}_{composite_key}'

        if isinstance(value, dict):
            flattened.update(flatten_locale_dict(value, composite_key))
        else:
            flattened[composite_key] = value
    return flattened


def normalize_locale_dict(data: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in (data or {}).items():
        if isinstance(value, dict):
            normalized.update(flatten_locale_dict(value, normalize_key(key)))
        else:
            normalized[normalize_key(key)] = value
    return normalized


def locale_text_fingerprint(language: str, key: str, value: Any) -> str:
    """Отпечаток текста локали: код языка, нормализованный ключ и значение."""
    # YAML-оверрайд даёт и не-JSON значения (дата без кавычек — datetime.date): default=str
    # не даёт им уронить загрузку локали, а отпечатки обычных строк не меняет.
    payload = json.dumps(
        [normalize_language_code(language), key, value], ensure_ascii=False, sort_keys=True, default=str
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]
