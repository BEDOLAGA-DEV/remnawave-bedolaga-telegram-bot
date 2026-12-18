"""Единая точка создания клиента Redis.

redis-py ≥ 8 по умолчанию (``maint_notifications_config.enabled="auto"``) на каждом
новом соединении шлёт ``CLIENT MAINT_NOTIFICATIONS`` — уведомления о плановых
работах Redis Enterprise. Обычный Redis команду не знает, и библиотека на каждое
соединение пишет в лог «Failed to enable maintenance notifications». Бот с Redis
Enterprise не работает, поэтому механизм выключен явно.

Аргумент принимает только асинхронное соединение redis-py ≥ 8.1.0 — отсюда
нижняя граница в pyproject. На 7.1.1–8.0.1 ``from_url`` его молча складывает в
параметры пула, а падает уже первое создание соединения, то есть Redis у бота
не работает вообще.

Пул — ожидающий (``BlockingConnectionPool``): у обычного пула redis-py 8 предел 100
соединений, и при его исчерпании команда сразу падала с «MaxConnectionsError: Too
many connections» — так терялись апдейты при всплеске (FSM aiogram читает состояние
на каждый апдейт). Теперь размер задаёт ``REDIS_MAX_CONNECTIONS``, а при занятом пуле
команда ждёт свободное соединение до ``REDIS_POOL_TIMEOUT`` секунд.

Повторы подключения задаются здесь же: по умолчанию у redis-py их ноль
(``Retry(NoBackoff(), 0)``), и разовая заминка на старте контейнера — гонка за
резолвером имён, пока поднимается всё остальное — сразу становится ошибкой в
логе и пропущенным тактом фоновых сервисов. Повтор охватывает только
установку соединения (``AbstractConnection.connect``), уже отправленные
команды заново не выполняются.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import redis.asyncio as redis

# Именно асинхронный Retry: у redis-py их два, и синхронный здесь не срабатывает —
# ``AbstractConnection.connect`` ждёт корутину, повтор молча не происходит.
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialWithJitterBackoff

from app.config import settings


try:
    from redis.maint_notifications import MaintNotificationsConfig
except ImportError:  # redis-py < 6.x: механизма нет, выключать нечего
    MaintNotificationsConfig = None  # type: ignore[assignment,misc]


# Три попытки с быстрым нарастанием: заминка на старте занимает доли секунды,
# а недоступный Redis не должен задерживать вызывающего надолго.
_CONNECT_RETRY = Retry(ExponentialWithJitterBackoff(base=0.05, cap=1.0), retries=3)


def create_redis(url: str | None = None, **kwargs: Any) -> redis.Redis:
    """Клиент с пулом соединений к ``url`` (по умолчанию ``settings.REDIS_URL``)."""
    if MaintNotificationsConfig is not None:
        kwargs.setdefault('maint_notifications_config', MaintNotificationsConfig(enabled=False))
    kwargs.setdefault('retry', _CONNECT_RETRY)
    kwargs.setdefault('max_connections', settings.REDIS_MAX_CONNECTIONS)
    kwargs.setdefault('timeout', settings.REDIS_POOL_TIMEOUT)
    target_url = url or settings.REDIS_URL
    # Пароль отдельным аргументом, а не в URL: спецсимволы не нужно экранировать.
    # Пароль, указанный в самом URL, главнее.
    password = (settings.REDIS_PASSWORD or '').strip()
    if password and not urlsplit(target_url).password:
        kwargs.setdefault('password', password)
    # redis.from_url всегда строит обычный ConnectionPool — ожидающий собираем сами.
    pool = redis.BlockingConnectionPool.from_url(target_url, **kwargs)
    client = redis.Redis(connection_pool=pool)
    # Как у from_url: aclose() клиента закрывает и его собственный пул.
    client.auto_close_connection_pool = True
    return client
