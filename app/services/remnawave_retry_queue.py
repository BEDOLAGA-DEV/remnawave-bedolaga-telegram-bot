"""Deferred retry queue for failed RemnaWave API calls.

When create_remnawave_user() fails during purchase, the subscription exists
in the bot DB but not in the panel. This queue retries the operation
periodically until it succeeds or max retries are exhausted. Unconfirmed local
expiry is also persisted on Subscription and recovered after memory retries are
exhausted or the process restarts. Other retry intents remain memory-only.
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

import structlog
from sqlalchemy import inspect, select
from sqlalchemy.exc import InvalidRequestError

from app.config import settings
from app.database.database import AsyncSessionLocal
from app.database.models import Subscription, User


logger = structlog.get_logger(__name__)
PAID_RESET_RECOVERY_BUDGET_SECONDS = 20

# Set by SubscriptionService when create/update_remnawave_user returns None on
# purpose (nothing to deliver now), as opposed to None from a panel failure.
# Cleared at the start of each such call and consumed by finish_paid_sync.
_panel_sync_skip_reason: ContextVar[str | None] = ContextVar('panel_sync_skip_reason', default=None)


def mark_panel_sync_skipped(reason: str | None) -> None:
    """Record (or clear with None) that the current panel sync deliberately did nothing."""
    _panel_sync_skip_reason.set(reason)


def take_panel_sync_skip_reason() -> str | None:
    reason = _panel_sync_skip_reason.get()
    _panel_sync_skip_reason.set(None)
    return reason


@dataclass
class RetryItem:
    subscription_id: int
    user_id: int
    action: Literal['create', 'update']
    attempts: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_error: str | None = None
    reset_traffic: bool = False
    reset_reason: str | None = None


class RemnaWaveRetryQueue:
    def __init__(self, max_retries: int = 5, interval_seconds: int = 120) -> None:
        self._queue: deque[RetryItem] = deque()
        self._processing_subscription_ids: set[int] = set()
        self._max_retries = max_retries
        self._interval = interval_seconds
        self._task: asyncio.Task | None = None
        self._expiry_cursor = 0

    def is_processing(self, subscription_id: int) -> bool:
        return subscription_id in self._processing_subscription_ids

    @property
    def pending_count(self) -> int:
        return len(self._queue)

    def enqueue(
        self,
        subscription_id: int,
        user_id: int,
        action: Literal['create', 'update'] = 'create',
        *,
        reset_traffic: bool = False,
        reset_reason: str | None = None,
        reset_attempts: bool = False,
    ) -> None:
        # Deduplicate by subscription_id
        for item in self._queue:
            if item.subscription_id == subscription_id:
                # A prior ordinary sync must not swallow a paid traffic reset.
                if reset_traffic:
                    item.reset_traffic = True
                    item.reset_reason = reset_reason
                # Only a new paid change restarts the budget; repeat enqueues from
                # webhooks/schedulers must not hide an outage from "Retry exhausted".
                if reset_attempts:
                    item.attempts = 0
                return
        self._queue.append(
            RetryItem(
                subscription_id=subscription_id,
                user_id=user_id,
                action=action,
                reset_traffic=reset_traffic,
                reset_reason=reset_reason,
            )
        )
        logger.info(
            'Enqueued RemnaWave retry',
            subscription_id=subscription_id,
            user_id=user_id,
            action=action,
            queue_size=len(self._queue),
        )

    async def _recover_pending_expiries(self) -> None:
        """Bounded, rotating scan: committed renewals survive memory queue loss."""
        query = (
            select(Subscription.id, Subscription.user_id)
            .join(User, User.id == Subscription.user_id)
            .where(
                Subscription.pending_panel_expire_at.is_not(None),
                Subscription.pending_panel_expire_at == Subscription.end_date,
                Subscription.end_date > datetime.now(UTC),
                Subscription.status.in_(('active', 'trial', 'limited')),
                Subscription.is_daily_paused.is_(False),
                Subscription.grace_session_open.is_(False),
                User.status == 'active',
            )
            .order_by(Subscription.id)
            .limit(100)
        )
        try:
            async with AsyncSessionLocal() as db:
                rows = (await db.execute(query.where(Subscription.id > self._expiry_cursor))).all()
                if not rows and self._expiry_cursor:
                    self._expiry_cursor = 0
                    rows = (await db.execute(query)).all()
            if rows:
                self._expiry_cursor = rows[-1].id
            queued = {item.subscription_id for item in self._queue}
            for subscription_id, user_id in rows:
                if subscription_id in queued:
                    continue
                # create is an upsert through panel_sync: it reuses the current
                # identity and also recovers a paid account never created yet.
                self.enqueue(subscription_id, user_id, action='create')
        except Exception:
            logger.exception('Could not recover pending panel expiries; retrying next cycle')

    async def process_pending(self) -> None:
        from app.services.paid_traffic_reset_service import process_pending_daily_resets

        try:
            async with asyncio.timeout(PAID_RESET_RECOVERY_BUDGET_SECONDS):
                await process_pending_daily_resets(AsyncSessionLocal, limit=5)
        except TimeoutError:
            logger.warning('Paid traffic reset recovery reached its time budget; continuing expiry delivery')
        except Exception:
            logger.exception('Could not recover paid daily traffic resets; retrying next cycle')
        await self._recover_pending_expiries()
        if not self._queue:
            return

        from app.database.crud.subscription import get_subscription_by_id
        from app.services.subscription_service import SubscriptionService

        batch = list(self._queue)
        self._queue.clear()

        for item in batch:
            item.attempts += 1
            self._processing_subscription_ids.add(item.subscription_id)
            try:
                async with AsyncSessionLocal() as db:
                    sub = await get_subscription_by_id(db, item.subscription_id)
                    if not sub:
                        logger.warning(
                            'Retry: subscription not found, dropping',
                            subscription_id=item.subscription_id,
                        )
                        continue

                    service = SubscriptionService()
                    if not service.is_configured:
                        self._requeue(item, 'RemnaWave not configured')
                        continue

                    if item.action == 'create':
                        result = await service.create_remnawave_user(
                            db, sub, reset_traffic=item.reset_traffic, reset_reason=item.reset_reason
                        )
                    else:
                        result = await service.update_remnawave_user(
                            db, sub, reset_traffic=item.reset_traffic, reset_reason=item.reset_reason
                        )

                    # create_remnawave_user / update_remnawave_user проглатывают
                    # RemnaWaveAPIError внутри себя и возвращают None (не
                    # пробрасывают). Без проверки результата воркер счёл бы
                    # провал успехом и выбросил бы элемент из очереди после
                    # первого тика — подписка осталась бы без юзера в панели.
                    if result is None:
                        self._requeue(item, f'{item.action}_remnawave_user returned None')
                        continue

                    logger.info(
                        'Retry succeeded',
                        subscription_id=item.subscription_id,
                        attempts=item.attempts,
                    )

            except Exception as error:
                self._requeue(item, str(error))
            finally:
                self._processing_subscription_ids.discard(item.subscription_id)

    def _requeue(self, item: RetryItem, error: str) -> None:
        item.last_error = error
        if item.attempts < self._max_retries:
            self._queue.append(item)
            logger.warning(
                'Retry failed, re-enqueued',
                subscription_id=item.subscription_id,
                attempts=item.attempts,
                max_retries=self._max_retries,
                error=error,
            )
        else:
            logger.error(
                'Retry exhausted, dropping (MANUAL INTERVENTION NEEDED)',
                subscription_id=item.subscription_id,
                user_id=item.user_id,
                attempts=item.attempts,
                error=error,
            )

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._interval)
                await self.process_pending()
        except asyncio.CancelledError:
            raise


# Global instance
remnawave_retry_queue = RemnaWaveRetryQueue()


async def refresh_expired_rows(db) -> None:
    """Откат экспирирует все строки сессии: перечитать их, пока вызывающий не прочёл устаревшую."""
    for row in list(db):
        if inspect(row).expired:
            with suppress(InvalidRequestError):  # строку успели удалить параллельно
                await db.refresh(row)


async def finish_paid_sync(db, synced, subscription, user, *, reset_traffic=False, reset_reason=None) -> None:
    """После оплаты: отказ панели (сервис вернул None) не ошибка для клиента, изменение довезёт очередь.

    Отказ откатывает сессию (при успехе это бывает, если аккаунт в панели пересоздали), и строки устаревают
    у всех, кто их держит: у обработчика, у уведомлений, у платежа, с которого началась автопокупка.
    """
    skip_reason = take_panel_sync_skip_reason()
    if synced is None:
        await db.rollback()
        await db.refresh(subscription)
        await db.refresh(user)
    if synced is None and skip_reason is not None:
        # The service chose not to deliver now (e.g. open grace without a panel
        # account); retrying would only repeat the skip until "Retry exhausted".
        logger.info(
            'Panel sync deliberately skipped after paid change', subscription_id=subscription.id, reason=skip_reason
        )
    elif synced is None:
        panel_id = subscription.remnawave_id if settings.is_multi_tariff_enabled() else user.remnawave_id
        remnawave_retry_queue.enqueue(
            subscription_id=subscription.id,
            user_id=user.id,
            action='update' if panel_id else 'create',
            reset_traffic=reset_traffic,
            reset_reason=reset_reason,
            reset_attempts=True,
        )
    await refresh_expired_rows(db)


async def deliver_paid_change(
    service,
    db,
    subscription,
    user,
    *,
    create: bool | None = None,
    sync_squads: bool = True,
    reset_traffic: bool = False,
    reset_reason: str | None = None,
    timeout: float | None = None,
):
    """Отправить в панель уже сохранённое и оплаченное изменение; сбой панели не долетает до клиента.

    Звать только после commit. Сервис сообщает о неудаче и исключением, и ``None`` с откатом сессии:
    в обоих случаях повтор забирает очередь, а строки сессии перечитываются. Возвращает ответ панели
    или ``None``, если изменение доставит очередь.
    """
    synced = None
    reset = {'reset_traffic': reset_traffic, 'reset_reason': reset_reason}
    try:
        async with asyncio.timeout(timeout):
            if create is None:
                from app.services.panel_sync import should_create_panel_account

                create = await should_create_panel_account(db, subscription, user)
            if create:
                synced = await service.create_remnawave_user(db, subscription, **reset)
            else:
                synced = await service.update_remnawave_user(db, subscription, sync_squads=sync_squads, **reset)
    except Exception as error:
        logger.error('Panel did not accept a paid change; queued for retry', error=error)
    await finish_paid_sync(db, synced, subscription, user, **reset)
    return synced
