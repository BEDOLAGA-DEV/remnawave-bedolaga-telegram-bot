"""Побочные эффекты розыгрыша, которые выполняются только после commit.

Аннулирование идёт внутри чужих транзакций (возврат Apple, Tribute, Cashera,
пометка «оспорено»), и править каждое место ради «после commit» хрупко. Поэтому
эффекты регистрируются на событие ``after_commit`` сессии: при commit они
уходят фоновой задачей, при rollback — отбрасываются (при откате SAVEPOINT —
только поставленные внутри него). Ошибки только логируются.
"""

from __future__ import annotations

import asyncio
import html
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession


logger = structlog.get_logger(__name__)

_INFO_KEY = 'raffle_after_commit'
_background: set[asyncio.Task] = set()

Effect = Callable[[], Awaitable[Any]]


def run_detached(effects: list[Effect]) -> None:
    async def runner() -> None:
        for effect in effects:
            try:
                await effect()
            except Exception as error:
                logger.warning('Побочный эффект розыгрыша не выполнен', error=str(error))

    try:
        task = asyncio.get_running_loop().create_task(runner())
    except RuntimeError:
        return
    _background.add(task)
    task.add_done_callback(_background.discard)


def _after_commit(session) -> None:
    # ``after_commit`` срабатывает и на RELEASE SAVEPOINT: тогда это ещё не commit,
    # и эффекты остаются ждать корневого.
    if session.get_nested_transaction() is not None:
        return
    entries = session.info.pop(_INFO_KEY, None)
    if entries:
        run_detached([effect for _, effect in entries])


def _within(owner, rolled_back) -> bool:
    while owner is not None:
        if owner is rolled_back:
            return True
        owner = owner.parent
    return False


def _after_rollback_soft(session, previous_transaction) -> None:
    """Корневой rollback отбрасывает всё; откат SAVEPOINT — только эффекты, поставленные внутри него."""
    if previous_transaction.parent is None:
        session.info.pop(_INFO_KEY, None)
        return
    entries = session.info.get(_INFO_KEY)
    if entries:
        entries[:] = [entry for entry in entries if not _within(entry[0], previous_transaction)]


def on_commit(db: AsyncSession, effect: Effect) -> None:
    """Выполнить ``effect`` после ближайшего успешного commit сессии ``db``.

    Эффект привязан к текущему SAVEPOINT: если тот откатится, эффект отбрасывается.
    Никогда не бросает: без настоящей сессии (заглушки) эффект просто пропускается.
    """
    try:
        _register(db, effect)
    except Exception as error:
        logger.warning('Побочный эффект розыгрыша не зарегистрирован', error=str(error))


def _register(db: AsyncSession, effect: Effect) -> None:
    sync_session = db.sync_session
    owner = sync_session.get_nested_transaction() or sync_session.get_transaction()
    entries = sync_session.info.get(_INFO_KEY)
    if entries is None:
        entries = sync_session.info[_INFO_KEY] = []
        if not event.contains(sync_session, 'after_commit', _after_commit):
            event.listen(sync_session, 'after_commit', _after_commit)
            event.listen(sync_session, 'after_soft_rollback', _after_rollback_soft)
    entries.append((owner, effect))


# --- Конкретные эффекты -----------------------------------------------------------


async def ws_to_admins(message: dict[str, Any]) -> None:
    """Событие эфирной панели. Только номера и id призов, без ПДн."""
    from app.cabinet.ws_manager import cabinet_ws_manager

    await cabinet_ws_manager.send_to_admins(message)


async def notify_admin_chat(text: str) -> None:
    """Служебное сообщение в админ-чат, категория RAFFLES."""
    from app.services.admin_notification_service import AdminNotificationService, NotificationCategory
    from app.services.raffle.service import raffle_service

    bot = raffle_service.bot
    if bot is None:
        return
    await AdminNotificationService(bot).send_admin_notification(text, category=NotificationCategory.RAFFLES)


def escape(value: Any) -> str:
    return html.escape(str(value if value is not None else ''))
