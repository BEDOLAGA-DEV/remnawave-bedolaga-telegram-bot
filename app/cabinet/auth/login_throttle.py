"""Блокировка входа по email после серии неверных паролей — по самому адресу.

Лимит по IP не защищает конкретный аккаунт: перебор пароля идёт с многих адресов.
Поэтому неудачи считаются и по email (хэш адреса, не сам адрес), независимо от IP.
Неизвестный адрес считается так же, как существующий: ответ и пауза одинаковые,
и по ним нельзя понять, есть ли такой аккаунт.

Пока адрес заблокирован, не проходит и верный пароль: кто знает email, может
держать вход по паролю закрытым примерно одной неудачей за паузу. Поэтому пауза
ограничена 15 минутами; вход через Telegram и OAuth от неё не зависит.
"""

from __future__ import annotations

import structlog
from fastapi import HTTPException, status

from app.cabinet.auth.password_utils import verify_password_async
from app.utils.failure_lockout import FailureLockout, subject_digest


logger = structlog.get_logger(__name__)

INVALID_CREDENTIALS_DETAIL = 'Invalid email or password'

EMAIL_LOGIN_LOCKOUT = FailureLockout(
    namespace='email_login',
    max_failures=5,
    window_seconds=15 * 60,
    base_lock_seconds=60,
    max_lock_seconds=15 * 60,
)


def _too_many(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail='Too many requests',
        headers={'Retry-After': str(max(1, retry_after))},
    )


async def ensure_email_login_not_locked(email: str) -> None:
    retry_after = await EMAIL_LOGIN_LOCKOUT.retry_after(subject_digest(email))
    if retry_after:
        raise _too_many(retry_after)


async def reject_email_login(email: str, password: str | None = None) -> HTTPException:
    """Учитывает неудачный вход и возвращает единый 401 для raise.

    ``password`` передаётся, когда пароль ещё не сверялся (аккаунта нет): тогда
    выполняется сверка с фиктивным хэшем, чтобы время ответа не отличалось.
    """
    if password is not None:
        await verify_password_async(password, None)
    lock_seconds = await EMAIL_LOGIN_LOCKOUT.record_failure(subject_digest(email))
    if lock_seconds:
        logger.warning('Email login locked after repeated failures', lock_seconds=lock_seconds)
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=INVALID_CREDENTIALS_DETAIL,
    )


async def clear_email_login_failures(email: str) -> None:
    await EMAIL_LOGIN_LOCKOUT.reset(subject_digest(email))
