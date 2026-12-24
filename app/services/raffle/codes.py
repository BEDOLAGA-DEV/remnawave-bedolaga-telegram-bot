"""Публичные коды билетов, хэш снимка нумерации и каноническая сериализация."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterable
from datetime import UTC, date, datetime, time
from typing import Any


# Crockford base32 без I, L, O, U — их легко спутать при чтении вслух в эфире.
CROCKFORD_ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'


def generate_public_code() -> str:
    """Код билета вида ``K7QM-2XAB``: 8 символов Crockford base32 (40 бит)."""
    raw = ''.join(secrets.choice(CROCKFORD_ALPHABET) for _ in range(8))
    return f'{raw[:4]}-{raw[4:]}'


def snapshot_hash(entries: Iterable[tuple[int, str]]) -> str:
    """sha256 от строк ``{live_number}:{public_code}``, соединённых ``\\n``, по возрастанию номера.

    Тот же расчёт может повторить любой участник по опубликованному списку.
    """
    ordered = sorted(entries, key=lambda item: item[0])
    payload = '\n'.join(f'{number}:{code}' for number, code in ordered)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _canonical_default(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date | time):
        return value.isoformat()
    raise TypeError(f'not serializable: {type(value).__name__}')


def canonical_json(data: dict[str, Any]) -> str:
    """JSON с сортировкой ключей и без пробелов — основа цепочки хэшей журнала."""
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=_canonical_default)


def chain_hash(prev_hash: str | None, row: dict[str, Any]) -> str:
    """``sha256(prev_hash ‖ canonical_json(row))``."""
    return hashlib.sha256(((prev_hash or '') + canonical_json(row)).encode('utf-8')).hexdigest()


def normalize_lookup_input(raw: str | None) -> int | None:
    """Число, введённое ведущим: пробелы и разделители тысяч убираются, ведущие нули допустимы.

    Возвращает ``None``, если после очистки это не 1–9 цифр.
    """
    if raw is None:
        return None
    cleaned = raw.strip()
    for separator in (' ', '\u00a0', '\u202f', ',', '.', "'", '_', '\t'):
        cleaned = cleaned.replace(separator, '')
    if not cleaned or len(cleaned) > 9 or not cleaned.isascii() or not cleaned.isdigit():
        return None
    return int(cleaned)
