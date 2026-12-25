"""Ограничение попыток активации промокода в кабинете и Mini App.

Дневной лимит в PromoCodeService считает только успешные активации, поэтому
подбор кодов им не ограничен. Здесь два слоя, по пользователю и по IP:

- частота запросов (окно в минуту);
- неудачные попытки «такого кода нет / истёк / исчерпан» с блокировкой и
  нарастающей паузой.

Ответы «не найден», «истёк», «неактивен», «ещё не действует» и «исчерпан»
сводятся к одному коду ``not_found``: иначе по ним видно, что код существует.
"""

from __future__ import annotations

import structlog

from app.utils.cache import RateLimitCache
from app.utils.client_ip import rate_limit_ip_key
from app.utils.failure_lockout import FailureLockout


logger = structlog.get_logger(__name__)

# Ошибки, по которым перебором узнают о существовании кода.
LOOKUP_ERRORS = frozenset({'not_found', 'expired', 'inactive', 'not_yet_valid', 'used'})
GENERIC_LOOKUP_ERROR = 'not_found'

USER_REQUESTS_PER_MINUTE = 10
IP_REQUESTS_PER_MINUTE = 30

USER_LOCKOUT = FailureLockout(
    namespace='promo_user',
    max_failures=5,
    window_seconds=15 * 60,
    base_lock_seconds=5 * 60,
    max_lock_seconds=60 * 60,
)
IP_LOCKOUT = FailureLockout(
    namespace='promo_ip',
    max_failures=20,
    window_seconds=15 * 60,
    base_lock_seconds=5 * 60,
    max_lock_seconds=60 * 60,
)


def public_promocode_error(error_code: str) -> str:
    """Код ошибки для клиента: ошибки поиска кода неразличимы между собой."""
    return GENERIC_LOOKUP_ERROR if error_code in LOOKUP_ERRORS else error_code


async def promocode_retry_after(user_id: int, client_ip: str | None) -> int:
    """Секунды до следующей разрешённой попытки; 0 — можно пробовать."""
    retry_after = await USER_LOCKOUT.retry_after(str(user_id))
    if retry_after:
        return retry_after
    ip_key = rate_limit_ip_key(client_ip) if client_ip else None
    if ip_key:
        retry_after = await IP_LOCKOUT.retry_after(ip_key)
        if retry_after:
            return retry_after

    if await RateLimitCache.is_rate_limited(user_id, 'promocode_activate', USER_REQUESTS_PER_MINUTE, 60):
        return 60
    if client_ip and await RateLimitCache.is_ip_rate_limited(
        client_ip, 'promocode_activate', IP_REQUESTS_PER_MINUTE, 60
    ):
        return 60
    return 0


async def record_promocode_result(user_id: int, client_ip: str | None, error_code: str | None) -> None:
    """Учитывает результат активации: неудачный поиск кода копится до блокировки.

    Успех счётчик не сбрасывает: иначе перебор чередовали бы с известным кодом.
    """
    if error_code not in LOOKUP_ERRORS:
        return

    lock_seconds = await USER_LOCKOUT.record_failure(str(user_id))
    if client_ip:
        lock_seconds = max(lock_seconds, await IP_LOCKOUT.record_failure(rate_limit_ip_key(client_ip)))
    if lock_seconds:
        logger.warning('Promo code activation locked after repeated misses', user_id=user_id, lock_seconds=lock_seconds)
