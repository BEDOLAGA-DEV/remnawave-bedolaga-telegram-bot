"""In-memory Redis subset for counters and locks: set/incr/expire/ttl/delete, the rate-limit and failure-lockout scripts.

Time is a manual clock (``advance``), so lock expiry is tested without sleeping.
Not a model of Redis atomicity; that needs a real server.
"""

from __future__ import annotations

from contextlib import contextmanager


class MemoryRedis:
    def __init__(self) -> None:
        self.now = 0.0
        self.values: dict[str, int] = {}
        self.expires: dict[str, float] = {}

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def _alive(self, key: str) -> bool:
        deadline = self.expires.get(key)
        if deadline is not None and deadline <= self.now:
            self.values.pop(key, None)
            self.expires.pop(key, None)
        return key in self.values

    async def set(self, key, value, ex=None, nx=False):
        if nx and self._alive(key):
            return None
        self.values[key] = int(value)
        if ex is not None:
            self.expires[key] = self.now + ex
        else:
            self.expires.pop(key, None)
        return True

    async def incr(self, key):
        if not self._alive(key):
            self.values[key] = 0
        self.values[key] += 1
        return self.values[key]

    async def expire(self, key, seconds):
        if not self._alive(key):
            return False
        self.expires[key] = self.now + seconds
        return True

    async def ttl(self, key):
        if not self._alive(key):
            return -2
        deadline = self.expires.get(key)
        if deadline is None:
            return -1
        return int(deadline - self.now + 0.999)

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            if self._alive(key):
                removed += 1
            self.values.pop(key, None)
            self.expires.pop(key, None)
        return removed

    async def eval(self, _script, _numkeys, key, window):
        # Only the failure-lockout script: INCR, then the window TTL if the key has none.
        current = await self.incr(key)
        if await self.ttl(key) < 0:
            await self.expire(key, int(window))
        return current

    async def script_load(self, _script):
        return 'rate-limit-sha'

    async def evalsha(self, _sha, _numkeys, key, window):
        current = await self.incr(key)
        if current == 1:
            await self.expire(key, int(window))
        return current


@contextmanager
def memory_redis(monkeypatch):
    """Point the shared cache at a fresh MemoryRedis for the duration of a test."""
    from app.utils import cache as cache_module

    client = MemoryRedis()
    monkeypatch.setattr(cache_module.cache, 'redis_client', client)
    monkeypatch.setattr(cache_module.cache, '_connected', True)
    monkeypatch.setattr(cache_module.RateLimitCache, '_rate_limit_sha', None)
    yield client
