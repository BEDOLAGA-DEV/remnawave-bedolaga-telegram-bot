"""Границы доступа к настройкам из админки: критичный слой и проверка значений.

Право ``settings:edit`` есть у пресета Admin и у любой роли, которой его выдали.
Большинство настроек — продуктовые (цены, тексты, переключатели), их делегированный
админ менять может. Но часть ключей управляет инфраструктурой и доверием: куда бот
ходит с секретами (API провайдеров, панель, Telegram API, прокси), куда уходят бэкапы
и логи, какие файлы отдаются наружу, каким прокси верить и кому открывать WebApp
с подписанным initData. Запись в такой ключ превращает ограниченного админа во
владельца сервера, поэтому её разрешаем только админам из окружения
(ADMIN_IDS/ADMIN_EMAILS) и сообщаем о ней всем ADMIN_IDS.
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog

from app.config import settings


if TYPE_CHECKING:
    from app.database.models import User


logger = structlog.get_logger(__name__)


# Ключи с явным именем: инфраструктура, доверие и адреса WebApp.
_CRITICAL_EXACT_KEYS: frozenset[str] = frozenset(
    {
        'TELEGRAM_API_URL',
        'PROXY_URL',
        'WEBHOOK_URL',
        'CABINET_URL',
        'CABINET_TRUSTED_PROXIES',
        'CABINET_ALLOWED_ORIGINS',
        'WEB_API_ALLOWED_ORIGINS',
        'MINIAPP_CUSTOM_URL',
        'MINIAPP_PURCHASE_URL',
        'MENU_BUTTON_WEBAPP_URL',
        'YOOKASSA_SKIP_IP_CHECK',
        'YOOKASSA_TRUSTED_PROXY_NETWORKS',
        'SUPPORT_MODERATOR_IDS',
        'REMNAWAVE_API_URL',
        'REMNAWAVE_API_KEY',
        'REMNAWAVE_SECRET_KEY',
        'REMNAWAVE_AUTH_TYPE',
        'REMNAWAVE_USERNAME',
        'REMNAWAVE_PASSWORD',
        'REMNAWAVE_CADDY_TOKEN',
        'REMNAWAVE_WEBHOOK_SECRET',
        'SERVER_STATUS_METRICS_URL',
        'SERVER_STATUS_EXTERNAL_URL',
        'BLACKLIST_GITHUB_URL',
    }
)

# Семейства ключей: бэкапы, почта, БД, Redis, логи, серверные постбэки.
_CRITICAL_PREFIXES: tuple[str, ...] = (
    'BACKUP_',
    'SMTP_',
    'POSTGRES_',
    'REDIS_',
    'DATABASE_',
    'SQLITE_',
    'LOG_',
    'S2S_POSTBACK_',
)

# Исходящие адреса с ключами в заголовках и пути файловой системы.
_CRITICAL_SUFFIXES: tuple[str, ...] = (
    '_BASE_URL',
    '_API_URL',
    '_PUBLIC_KEY_URL',
    '_PROXY_URL',
    '_PATH',
    '_PATHS',
    '_DIR',
    '_FILE',
)

# Адреса, которые бот вызывает во внешний мир или открывает пользователю как WebApp:
# только https и только публичный хост. Внутренние адреса (панель, свой Bot API,
# прокси, метрики) сюда не входят — они законно бывают http и в частной сети.
_PUBLIC_HTTPS_URL_KEYS: frozenset[str] = frozenset(
    {
        'WEBHOOK_URL',
        'CABINET_URL',
        'MINIAPP_CUSTOM_URL',
        'MINIAPP_PURCHASE_URL',
        'MENU_BUTTON_WEBAPP_URL',
        'BLACKLIST_GITHUB_URL',
    }
)
_PUBLIC_HTTPS_URL_SUFFIXES: tuple[str, ...] = ('_BASE_URL', '_PUBLIC_KEY_URL')
_PUBLIC_HTTPS_URL_PREFIXES: tuple[str, ...] = ('S2S_POSTBACK_',)

# Адреса с особой схемой: строка подключения или прокси.
_NON_HTTP_URL_KEYS: frozenset[str] = frozenset({'DATABASE_URL', 'REDIS_URL'})
_PROXY_URL_SCHEMES: frozenset[str] = frozenset({'http', 'https', 'socks4', 'socks5', 'socks5h'})
_HTTP_SCHEMES: frozenset[str] = frozenset({'http', 'https'})


class CriticalSettingValueError(ValueError):
    """Значение критичной настройки не прошло проверку."""


def is_critical_setting(key: str) -> bool:
    """Ключ управляет инфраструктурой или доверием и доступен только админам из окружения."""
    upper = key.upper()
    if upper in _CRITICAL_EXACT_KEYS:
        return True
    if upper.startswith(_CRITICAL_PREFIXES):
        return True
    return upper.endswith(_CRITICAL_SUFFIXES)


def is_env_admin(user: User | Any) -> bool:
    """Пользователь назван в ADMIN_IDS/ADMIN_EMAILS (с проверкой источника почты)."""
    from app.services.rbac_bootstrap_service import is_user_admin_by_env

    try:
        return is_user_admin_by_env(user).is_admin
    except Exception:
        return False


def can_edit_setting(user: User | Any, key: str) -> bool:
    """Может ли пользователь с ``settings:edit`` менять этот ключ."""
    if not is_critical_setting(key):
        return True
    return is_env_admin(user)


# ---------------------------------------------------------------------------
# Проверка значений
# ---------------------------------------------------------------------------


def _has_control_chars(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def _is_public_host(host: str) -> bool:
    """Хост не указывает на сам сервер или частную сеть (по литералу, без DNS)."""
    normalized = host.strip('[]').rstrip('.').lower()
    if not normalized:
        return False
    if normalized == 'localhost' or normalized.endswith('.localhost'):
        return False
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        # Доменное имя: без DNS проверить нельзя, литерал проходит.
        return True
    return address.is_global


def _requires_public_https(key: str) -> bool:
    upper = key.upper()
    return (
        upper in _PUBLIC_HTTPS_URL_KEYS
        or upper.endswith(_PUBLIC_HTTPS_URL_SUFFIXES)
        or upper.startswith(_PUBLIC_HTTPS_URL_PREFIXES)
    )


def _validate_url(key: str, value: str) -> None:
    if _has_control_chars(value) or any(char.isspace() for char in value):
        raise CriticalSettingValueError(f'{key}: URL must not contain spaces or control characters')
    try:
        parts = urlsplit(value)
        hostname = parts.hostname or ''
    except ValueError as error:
        raise CriticalSettingValueError(f'{key}: invalid URL') from error

    scheme = parts.scheme.lower()
    upper = key.upper()
    allowed = _PROXY_URL_SCHEMES if upper.endswith('PROXY_URL') else _HTTP_SCHEMES
    if scheme not in allowed:
        raise CriticalSettingValueError(f'{key}: URL scheme must be one of {", ".join(sorted(allowed))}')
    if not hostname:
        raise CriticalSettingValueError(f'{key}: URL must include a host')

    if _requires_public_https(key):
        if scheme != 'https':
            raise CriticalSettingValueError(f'{key}: URL must use https')
        if not _is_public_host(hostname):
            raise CriticalSettingValueError(f'{key}: URL must not point at a loopback or private address')


def _app_root() -> Path:
    return Path.cwd().resolve()


def confine_path(raw: str | Path, *, root: Path | None = None) -> Path | None:
    """Путь внутри корня приложения, без скрытых компонентов; иначе ``None``.

    Относительный путь считается от рабочего каталога (так его читает и сам бот).
    Корень целиком тоже не годится: отдать или забрать «весь каталог приложения»
    значит отдать .env и данные.
    """
    text = str(raw)
    if not text or '\x00' in text:
        return None
    base = (root or _app_root()).resolve()
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return None
    if resolved == base or not resolved.is_relative_to(base):
        return None
    if any(part.startswith('.') for part in resolved.relative_to(base).parts):
        return None
    return resolved


def _is_filesystem_key(key: str) -> bool:
    upper = key.upper()
    if upper.endswith('_WEBHOOK_PATH') or upper == 'WEBHOOK_PATH':
        return False
    return upper.endswith(('_PATH', '_PATHS', '_DIR', '_FILE')) or upper == 'BACKUP_LOCATION'


def _validate_webhook_path(key: str, value: str) -> None:
    if not value.startswith('/') or '..' in value or _has_control_chars(value) or '//' in value:
        raise CriticalSettingValueError(f'{key}: webhook path must be an absolute URL path')


def _validate_filesystem_path(key: str, value: str) -> None:
    entries = [item.strip() for item in value.split(',')] if key.upper().endswith('_PATHS') else [value]
    for entry in entries:
        if not entry:
            continue
        if confine_path(entry) is None:
            raise CriticalSettingValueError(
                f'{key}: path must stay inside the application directory and must not use hidden files'
            )


def validate_critical_value(key: str, value: Any, *, original: Any = None) -> None:
    """Проверить значение критичной настройки перед записью из админки.

    Исходное значение (из окружения или по умолчанию) принимается всегда, пустое —
    тоже: это «выключить» или «вернуть как было».
    """
    if not is_critical_setting(key) or not isinstance(value, str):
        return
    stripped = value.strip()
    if not stripped or value == original:
        return

    upper = key.upper()
    if upper in _NON_HTTP_URL_KEYS:
        return
    if upper.endswith('_WEBHOOK_PATH') or upper == 'WEBHOOK_PATH':
        _validate_webhook_path(key, stripped)
        return
    if _is_filesystem_key(key):
        _validate_filesystem_path(key, stripped)
        return
    if upper.endswith('_URL'):
        _validate_url(key, stripped)


# ---------------------------------------------------------------------------
# Уведомление владельцев
# ---------------------------------------------------------------------------


def _actor_label(actor: User | Any) -> str:
    parts = [f'id={getattr(actor, "id", "?")}']
    telegram_id = getattr(actor, 'telegram_id', None)
    if telegram_id:
        parts.append(f'tg={telegram_id}')
    return ', '.join(parts)


async def notify_env_admins_about_critical_change(key: str, actor: User | Any, *, action: str) -> None:
    """Сообщить всем ADMIN_IDS о смене критичной настройки (значение не раскрывается)."""
    admin_ids = [admin_id for admin_id in (settings.get_admin_ids() or []) if admin_id > 0]
    if not admin_ids or not getattr(settings, 'BOT_TOKEN', None):
        return

    import html

    from app.bot_factory import create_bot
    from app.localization.texts import get_texts

    texts = get_texts(getattr(settings, 'DEFAULT_LANGUAGE', 'ru'))
    template_key = 'ADMIN_CRITICAL_SETTING_RESET' if action == 'reset' else 'ADMIN_CRITICAL_SETTING_CHANGED'
    fallback = (
        '⚠️ <b>Критичная настройка сброшена</b>\n\nКлюч: <code>{key}</code>\nКем: {actor}'
        if action == 'reset'
        else '⚠️ <b>Критичная настройка изменена</b>\n\nКлюч: <code>{key}</code>\nКем: {actor}'
    )
    text = texts.t(template_key, fallback).format(key=html.escape(key), actor=html.escape(_actor_label(actor)))

    try:
        bot = create_bot()
    except Exception as error:
        logger.warning('Не удалось создать бота для уведомления о критичной настройке', key=key, error=str(error))
        return
    try:
        for admin_id in admin_ids:
            try:
                await bot.send_message(admin_id, text, parse_mode='HTML')
            except Exception as error:
                logger.warning(
                    'Не удалось уведомить админа о критичной настройке', key=key, admin_id=admin_id, error=str(error)
                )
    finally:
        try:
            await bot.session.close()
        except Exception as error:
            logger.debug('Не удалось закрыть сессию бота после уведомления', error=str(error))
