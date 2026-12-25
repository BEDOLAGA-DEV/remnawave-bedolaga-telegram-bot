from __future__ import annotations

import json
import os
import re
from functools import cache
from pathlib import Path
from typing import Any

import structlog

from app.config import settings
from app.localization.locale_keys import (
    locale_text_fingerprint,
    normalize_key as _normalize_key,  # noqa: F401 — прежнее имя, его импортирует texts.py
    normalize_language_code as _normalize_language_code,
    normalize_locale_dict as _normalize_locale_dict,
)


_logger = structlog.get_logger(__name__)

_FALLBACK_LANGUAGE = 'ru'

_BASE_DIR = Path(__file__).resolve().parent
_DEFAULT_LOCALES_DIR = _BASE_DIR / 'locales'
# Отпечатки всех текстов, которые бот поставлял, пока копировал локали в LOCALES_PATH
# (scripts/generate_shipped_locale_fingerprints.py). Список заморожен: копий бот больше не делает.
_SHIPPED_FINGERPRINTS_PATH = _BASE_DIR / 'shipped_text_fingerprints.txt'


def _resolve_user_locales_dir() -> Path:
    path = Path(settings.LOCALES_PATH).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def _locale_path(directory: Path, language: str, extension: str) -> Path | None:
    """Resolve a locale file without allowing names or symlinks to escape its directory."""
    if not isinstance(language, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', language):
        return None
    root = directory.resolve()
    candidate = os.path.realpath(root / f'{language}{extension}')
    # Include the separator so a sibling like locales-backup is never accepted.
    if not candidate.startswith(str(root).rstrip(os.sep) + os.sep):
        return None
    return Path(candidate)


def _locale_file_exists(language: str) -> bool:
    code = _normalize_language_code(language)
    if not code:
        return False

    default_candidate = _locale_path(_DEFAULT_LOCALES_DIR, code, '.json')
    if default_candidate is not None and default_candidate.exists():
        return True

    user_dir = _resolve_user_locales_dir()
    return any(
        candidate is not None and candidate.exists()
        for extension in ('.json', '.yml', '.yaml')
        for candidate in [_locale_path(user_dir, code, extension)]
    )


def _select_fallback_language(available_map: dict[str, str]) -> str:
    candidates = []
    if _FALLBACK_LANGUAGE:
        candidates.append(_FALLBACK_LANGUAGE)
    candidates.extend(available_map.values())

    seen = set()
    for candidate in candidates:
        normalized = _normalize_language_code(candidate)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)

        if normalized in available_map:
            return available_map[normalized]

        if _locale_file_exists(normalized):
            return normalized

    if _FALLBACK_LANGUAGE and _locale_file_exists(_FALLBACK_LANGUAGE):
        return _FALLBACK_LANGUAGE

    return _FALLBACK_LANGUAGE or 'ru'


def _determine_default_language() -> str:
    try:
        raw_default = settings.DEFAULT_LANGUAGE
    except AttributeError:
        raw_default = None

    configured = raw_default.strip() if isinstance(raw_default, str) else ''

    try:
        available_languages = settings.get_available_languages()
    except Exception as error:  # pragma: no cover - defensive logging
        _logger.warning('Failed to load available languages from settings', error=error)
        available_languages = []

    available_map = {
        _normalize_language_code(lang): lang.strip()
        for lang in available_languages
        if isinstance(lang, str) and lang.strip()
    }

    if configured:
        normalized_configured = _normalize_language_code(configured)

        if normalized_configured in available_map:
            return available_map[normalized_configured]

        if not available_map and _locale_file_exists(normalized_configured):
            return normalized_configured

        if _locale_file_exists(normalized_configured):
            _logger.warning(
                'Configured default language is not listed in AVAILABLE_LANGUAGES — falling back',
                configured=configured,
                FALLBACK_LANGUAGE=_FALLBACK_LANGUAGE,
            )
        else:
            _logger.warning(
                'Configured default language is not available — falling back',
                configured=configured,
                FALLBACK_LANGUAGE=_FALLBACK_LANGUAGE,
            )
    else:
        _logger.debug('DEFAULT_LANGUAGE is not set — falling back', FALLBACK_LANGUAGE=_FALLBACK_LANGUAGE)

    fallback_language = _select_fallback_language(available_map)

    if _normalize_language_code(fallback_language) != _normalize_language_code(_FALLBACK_LANGUAGE):
        _logger.warning(
            'Fallback language is not available — using a different fallback instead',
            FALLBACK_LANGUAGE=_FALLBACK_LANGUAGE,
            fallback_language=fallback_language,
        )

    return fallback_language or _FALLBACK_LANGUAGE


DEFAULT_LANGUAGE = _determine_default_language()


def ensure_locale_templates() -> None:
    """Создать каталог переопределений оператора (``LOCALES_PATH``), если его нет.

    Встроенные локали сюда больше не копируются: копия замораживала все тексты на
    версии первого запуска и перекрывала каждое следующее исправление. В каталоге
    лежат только файлы оператора с теми ключами, которые он меняет.
    """
    destination = _resolve_user_locales_dir()
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except Exception as error:
        _logger.warning('Unable to create locales directory', destination=destination, error=error)


def _load_default_locale(language: str) -> dict[str, Any]:
    default_path = _locale_path(_DEFAULT_LOCALES_DIR, language, '.json')
    if default_path is None or not default_path.exists():
        return {}
    return _normalize_locale_dict(_load_locale_file(default_path))


@cache
def _shipped_text_fingerprints() -> frozenset[str]:
    try:
        return frozenset(_SHIPPED_FINGERPRINTS_PATH.read_text(encoding='utf-8').split())
    except OSError as error:
        _logger.warning(
            'Shipped locale fingerprints are unavailable', path=str(_SHIPPED_FINGERPRINTS_PATH), error=error
        )
        return frozenset()


def _drop_shipped_copies(language: str, overrides: dict[str, Any], path: Path) -> dict[str, Any]:
    """Не применять тексты, которые бот сам когда-то скопировал в каталог оператора.

    Текст, дословно совпадающий с выпущенным ботом, — не правка оператора, а
    устаревшая копия: она перекрыла бы актуальный встроенный текст.
    """
    shipped = _shipped_text_fingerprints()
    kept = {
        key: value for key, value in overrides.items() if locale_text_fingerprint(language, key, value) not in shipped
    }
    ignored = len(overrides) - len(kept)
    if ignored:
        _logger.info(
            'Ignoring old copies of built-in texts in the operator locale file',
            path=str(path),
            ignored=ignored,
            kept=len(kept),
        )
    return kept


def _load_user_locale(language: str) -> dict[str, Any]:
    user_dir = _resolve_user_locales_dir()
    for extension in ('.json', '.yml', '.yaml'):
        candidate = _locale_path(user_dir, language, extension)
        if candidate is not None and candidate.exists():
            return _drop_shipped_copies(language, _normalize_locale_dict(_load_locale_file(candidate)), candidate)
    return {}


def _load_locale_file(path: Path) -> dict[str, Any]:
    suffix = path.suffix.lower()
    try:
        if suffix == '.json':
            return json.loads(path.read_text(encoding='utf-8'))
        if suffix in {'.yml', '.yaml'}:
            try:
                import yaml  # type: ignore
            except ModuleNotFoundError as import_error:
                raise RuntimeError(
                    'PyYAML is required to load YAML locale files. Install PyYAML or provide JSON files.'
                ) from import_error
            return yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    except Exception as error:
        _logger.warning('Failed to parse locale file', path=path, error=error)
        return {}

    _logger.warning('Unsupported locale format', path=path)
    return {}


def _merge_dicts(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in overrides.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _merge_dicts(result[key], value)
        else:
            result[key] = value
    return result


@cache
def load_locale(language: str) -> dict[str, Any]:
    language = language or DEFAULT_LANGUAGE
    if _normalize_language_code(language) == 'uk' and not _locale_file_exists('uk'):
        language = 'ua'
    defaults = _load_default_locale(language)
    overrides = _load_user_locale(language)
    merged = _merge_dicts(defaults, overrides)

    if not merged and language != DEFAULT_LANGUAGE:
        _logger.warning(
            'Locale not found — falling back to default language', language=language, DEFAULT_LANGUAGE=DEFAULT_LANGUAGE
        )
        return load_locale(DEFAULT_LANGUAGE)
    return merged


def clear_locale_cache() -> None:
    load_locale.cache_clear()
