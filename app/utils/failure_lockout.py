"""Счётчик неудачных попыток с блокировкой и нарастающей паузой (Redis).

Лимит «N запросов в минуту» не мешает перебору, растянутому во времени, и не
различает удачные и неудачные попытки. Здесь считаются только неудачи: после
``max_failures`` неудач за ``window_seconds`` субъект блокируется на
``base_lock_seconds``, каждая следующая неудача в том же окне удваивает паузу
до ``max_lock_seconds``. Успех сбрасывает счётчик.

Субъект — непрозрачная строка (хэш адреса, id пользователя, ключ лимита IP):
ключ оседает в Redis и его логах. Redis недоступен — блокировки нет
(fail-open): поверх стоят лимиты по IP, которые работают fail-closed.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

import structlog

from app.utils.cache import cache, cache_key


logger = structlog.get_logger(__name__)

# INCR и TTL окна одной операцией: между отдельными SET NX и INCR ключ мог истечь,
# и INCR создал бы счётчик без TTL, который уже никогда не сбросится сам.
# TTL == -1 (ключ без срока) тоже получает окно, поэтому такие ключи лечатся.
_RECORD_FAILURE_SCRIPT = """
local failures = redis.call('INCR', KEYS[1])
if redis.call('TTL', KEYS[1]) < 0 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return failures
"""


def subject_digest(value: str) -> str:
    """Ключ субъекта без исходного значения (email и т. п. не должны попадать в Redis)."""
    return hashlib.sha256(value.strip().lower().encode('utf-8')).hexdigest()[:32]


@dataclass(frozen=True)
class FailureLockout:
    namespace: str
    max_failures: int
    window_seconds: int
    base_lock_seconds: int
    max_lock_seconds: int

    def _fail_key(self, subject: str) -> str:
        return cache_key('lockout', self.namespace, 'fail', subject)

    def _lock_key(self, subject: str) -> str:
        return cache_key('lockout', self.namespace, 'lock', subject)

    def lock_seconds_for(self, failures: int) -> int:
        if failures < self.max_failures:
            return 0
        extra = min(failures - self.max_failures, 16)
        return min(self.base_lock_seconds * (2**extra), self.max_lock_seconds)

    async def retry_after(self, subject: str) -> int:
        """Сколько секунд субъект ещё заблокирован; 0 — не заблокирован."""
        client = cache.redis_client
        if not cache._connected or client is None:
            return 0
        try:
            ttl = await client.ttl(self._lock_key(subject))
        except Exception:
            logger.warning('Failure lockout check failed', namespace=self.namespace, exc_info=True)
            return 0
        try:
            ttl_value = int(ttl)
        except (TypeError, ValueError):
            return 0
        return max(0, ttl_value)

    async def record_failure(self, subject: str) -> int:
        """Учитывает неудачу; возвращает длину наложенной блокировки (0 — без блокировки)."""
        client = cache.redis_client
        if not cache._connected or client is None:
            return 0
        fail_key = self._fail_key(subject)
        try:
            # TTL ставится один раз при создании ключа: окно не продлевается каждой попыткой.
            failures = int(await client.eval(_RECORD_FAILURE_SCRIPT, 1, fail_key, self.window_seconds))
            lock_seconds = self.lock_seconds_for(failures)
            if lock_seconds:
                await client.set(self._lock_key(subject), 1, ex=lock_seconds)
                # Окно счётчика живёт не меньше блокировки, иначе пауза перестанет расти.
                await client.expire(fail_key, max(self.window_seconds, lock_seconds))
        except Exception:
            logger.warning('Failure lockout update failed', namespace=self.namespace, exc_info=True)
            return 0
        return lock_seconds

    async def reset(self, subject: str) -> None:
        client = cache.redis_client
        if not cache._connected or client is None:
            return
        try:
            await client.delete(self._fail_key(subject), self._lock_key(subject))
        except Exception:
            logger.warning('Failure lockout reset failed', namespace=self.namespace, exc_info=True)
