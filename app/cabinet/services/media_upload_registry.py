"""Кто из пользователей кабинета загрузил файл через ``/cabinet/media/upload``.

Вложение тикета — это Telegram file_id, а по самому file_id не видно, кто его
загрузил. Поэтому загрузка записывает в Redis пару (пользователь, file_id), а
маршруты тикетов принимают только file_id, записанные за отправителем.

Запись живёт столько же, сколько ссылка на скачивание из ответа загрузки.
Ключ строится из пары, а не из одного file_id: если Telegram вернёт тот же
file_id другому пользователю, записи не перетрут друг друга.
"""

from __future__ import annotations

from collections.abc import Iterable

from redis.exceptions import RedisError

from app.utils.cache import cache, cache_key


UPLOAD_RECORD_TTL_SECONDS = 24 * 60 * 60
_KEY_PREFIX = 'cabinet_media_upload'


class UploadRegistryUnavailable(RuntimeError):
    """Redis недоступен: проверить, кто загрузил файл, нельзя."""


def _key(user_id: int, file_id: str) -> str:
    return cache_key(_KEY_PREFIX, user_id, file_id)


def _client():
    # Не флаг ``cache._connected``: он выставляется один раз при старте и не
    # обновляется. Клиент redis-py сам переподключается, поэтому доступность
    # определяет ошибка конкретной команды.
    client = cache.redis_client
    if client is None:
        raise UploadRegistryUnavailable('Redis client is not configured')
    return client


async def record_upload(user_id: int, file_id: str) -> None:
    """Запомнить, что ``user_id`` загрузил ``file_id``."""
    client = _client()
    try:
        await client.set(_key(user_id, file_id), '1', ex=UPLOAD_RECORD_TTL_SECONDS)
    except (RedisError, OSError) as error:
        raise UploadRegistryUnavailable(str(error)) from error


async def uploaded_by(user_id: int, file_ids: Iterable[str]) -> bool:
    """True, если каждый из ``file_ids`` загружал именно ``user_id``."""
    keys = {_key(user_id, file_id) for file_id in file_ids}
    if not keys:
        return True
    client = _client()
    try:
        found = await client.exists(*keys)
    except (RedisError, OSError) as error:
        raise UploadRegistryUnavailable(str(error)) from error
    return int(found) == len(keys)
