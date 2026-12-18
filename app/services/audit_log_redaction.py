"""Очистка тел запросов перед записью в журнал действий админов.

Журнал читают роли с ``audit_log:read`` и выгружают в CSV. Тело запроса туда
попадает целиком, поэтому секреты из него нужно убрать до записи:

* запись настроек и авторизация — сохраняем только имена полей: значение
  настройки может быть ключом провайдера, паролем SMTP или ключом панели;
* остальные тела — маскируем поля, чьё имя похоже на секрет.

Те же функции чистят уже накопленные строки (``scripts/redact_admin_audit_log.py``).
"""

from __future__ import annotations

import re
from typing import Any


REDACTED = '[REDACTED]'

_SENSITIVE_FIELD_RE = re.compile(
    r'(password|passwd|secret|token|key|passphrase|credential|authorization|cookie|init_?data|otp|signature)',
    re.IGNORECASE,
)

# Пути, тела которых сохраняются только именами полей.
_FIELD_NAMES_ONLY_MARKERS: tuple[str, ...] = ('/admin/settings', '/auth/')


def _field_names_only(path: str | None) -> bool:
    return bool(path) and any(marker in path for marker in _FIELD_NAMES_ONLY_MARKERS)


def _mask(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: REDACTED if isinstance(key, str) and _SENSITIVE_FIELD_RE.search(key) else _mask(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask(item) for item in value]
    return value


def redact_request_body(path: str | None, body: Any) -> Any:
    """Тело запроса в том виде, в котором его можно хранить в журнале."""
    if _field_names_only(path):
        if isinstance(body, dict):
            if set(body) == {'fields'} and isinstance(body['fields'], list):
                return body  # уже очищено
            return {'fields': sorted(str(key) for key in body)}
        return {'fields': []}
    return _mask(body)


def redact_query_params(params: dict[str, Any]) -> dict[str, Any]:
    return _mask(params)


def redact_audit_details(details: dict[str, Any] | None, *, request_path: str | None = None) -> dict[str, Any] | None:
    """Очистить ``details`` строки журнала (новой или уже сохранённой)."""
    if not isinstance(details, dict):
        return details
    path = request_path or details.get('path')
    cleaned = dict(details)
    if 'request_body' in cleaned:
        cleaned['request_body'] = redact_request_body(path, cleaned['request_body'])
    if isinstance(cleaned.get('query_params'), dict):
        cleaned['query_params'] = redact_query_params(cleaned['query_params'])
    return cleaned
