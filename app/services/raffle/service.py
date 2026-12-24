"""Фоновый цикл розыгрышей: сверка начислений, авто-заморозка, напоминания, рассылка.

Запускается из ``main.py`` рядом с ``referral_contest_service``. Один процесс
(uvicorn ``workers=1``): состояние цикла живёт в памяти, а claim-строки очереди
уведомлений делают отправку безопасной и при двух экземплярах.
"""

from __future__ import annotations

import asyncio
import time as _time
from datetime import UTC, datetime, timedelta

import structlog
from aiogram import Bot
from sqlalchemy import select

from app.config import settings
from app.database.models import Raffle

from .constants import RAFFLE_ACTIVE


logger = structlog.get_logger(__name__)

TICK_SECONDS = 60
BACKLOG_TICK_SECONDS = 1


class RaffleService:
    def __init__(self) -> None:
        self.bot: Bot | None = None
        self._task: asyncio.Task | None = None
        self._last_reconcile = 0.0
        self._last_pii_pass = 0.0
        self._unpublished_freeze_warned: set[int] = set()

    def set_bot(self, bot: Bot) -> None:
        self.bot = bot

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if not settings.RAFFLES_ENABLED:
            logger.info('Модуль розыгрышей выключен (RAFFLES_ENABLED=false)')
            return
        if self.is_running():
            return
        await self._load_pii_keyring()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            # Задачу отменили мы сами.
            pass
        self._task = None

    async def _loop(self) -> None:
        while True:
            backlog = False
            try:
                backlog = await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning('Цикл розыгрышей: ошибка итерации', error=str(error))
            # Очередь уведомлений не разобрана за бюджет тика — следующий тик почти сразу.
            await asyncio.sleep(BACKLOG_TICK_SECONDS if backlog else TICK_SECONDS)

    async def tick(self, *, now: datetime | None = None) -> bool:
        """Одна итерация. Каждый шаг в своей сессии: сбой одного не мешает остальным.

        Возвращает ``True``, если в очереди уведомлений остались строки.
        """
        from app.database.database import AsyncSessionLocal

        from . import menu_cache, notifications
        from .accrual import any_accruing_raffle

        now = now or datetime.now(UTC)
        async with AsyncSessionLocal() as db:
            await menu_cache.refresh(db)
            has_accruing = await any_accruing_raffle(db)

        interval = max(30, int(settings.RAFFLE_RECONCILE_INTERVAL_SECONDS))
        if has_accruing and _time.monotonic() - self._last_reconcile >= interval:
            self._last_reconcile = _time.monotonic()
            await self._reconcile_all()

        if _time.monotonic() - self._last_pii_pass >= interval:
            self._last_pii_pass = _time.monotonic()
            await self._reencrypt_profiles()

        # Повтор аннулирований по возвратам: запрос в БД, пока не выполнен.
        from .annul import process_annul_requests

        await process_annul_requests()

        await self._auto_freeze(now)

        async with AsyncSessionLocal() as db:
            await notifications.schedule_reminders(db, now=now)
        async with AsyncSessionLocal() as db:
            await notifications.requeue_failed(db)
            await notifications.requeue_stale_claims(db)
            await notifications.dispatch_pending(db, bot=self.bot)
            return await notifications.has_backlog(db)

    async def _reconcile_all(self) -> None:
        from app.database.database import AsyncSessionLocal

        from .accrual import reconcile_raffle

        async with AsyncSessionLocal() as db:
            raffle_ids = (
                (
                    await db.execute(
                        select(Raffle.id).where(Raffle.status == RAFFLE_ACTIVE, Raffle.is_published.is_(True))
                    )
                )
                .scalars()
                .all()
            )
        for raffle_id in raffle_ids:
            try:
                async with AsyncSessionLocal() as db:
                    raffle = await db.get(Raffle, raffle_id)
                    if raffle is None:
                        continue
                    created = await reconcile_raffle(db, raffle)
                    if created:
                        logger.info('Сверка розыгрыша начислила билеты', raffle_id=raffle_id, awards=created)
            except Exception as error:
                logger.warning('Сверка розыгрыша не удалась', raffle_id=raffle_id, error=str(error))

    @staticmethod
    async def _load_pii_keyring() -> None:
        """Загрузить (или создать) ключи анкет на старте; предупреждение — только при сбое."""
        from app.database.database import AsyncSessionLocal

        from .pii import encryption_ready, ensure_keyring

        try:
            async with AsyncSessionLocal() as db:
                await ensure_keyring(db)
        except Exception as error:
            logger.warning('Ключи анкет розыгрышей не загружены', error_type=type(error).__name__)
            return
        if not encryption_ready():
            logger.warning('Ключи анкет розыгрышей недоступны: анкеты не сохранятся до восстановления ключа')

    async def _warn_unpublished_freeze(self, raffle: Raffle) -> None:
        """Авто-заморозка снятого с публикации розыгрыша: предупредить админов один раз за процесс."""
        if raffle.id in self._unpublished_freeze_warned:
            return
        self._unpublished_freeze_warned.add(raffle.id)
        from app.localization.texts import get_texts

        from .i18n import pick_text
        from .side_effects import escape, notify_admin_chat

        texts = get_texts(settings.DEFAULT_LANGUAGE)
        title = pick_text(raffle.title_i18n, settings.DEFAULT_LANGUAGE) or f'#{raffle.id}'
        try:
            await notify_admin_chat(texts.t('RAFFLE_ADMIN_AUTO_FREEZE_UNPUBLISHED').format(raffle=escape(title)))
        except Exception as error:
            logger.warning('Не удалось предупредить админов об авто-заморозке', error_type=type(error).__name__)

    async def _reencrypt_profiles(self) -> None:
        """Старые открытые анкеты (до 0156) и анкеты прежним ключом — шифруются текущим ключом."""
        from app.database.database import AsyncSessionLocal

        from .pii import reencrypt_profiles

        try:
            async with AsyncSessionLocal() as db:
                await reencrypt_profiles(db)
        except Exception as error:
            logger.warning('Шифрование анкет розыгрышей не удалось', error_type=type(error).__name__)

    async def _auto_freeze(self, now: datetime) -> None:
        """Авто-заморозка за ``auto_freeze_minutes_before_draw`` до эфира (решение владельца №15)."""
        from app.database.database import AsyncSessionLocal

        from .errors import RaffleError
        from .freeze import freeze_allowed_at, freeze_raffle

        async with AsyncSessionLocal() as db:
            candidates = (
                (
                    await db.execute(
                        select(Raffle).where(
                            Raffle.status == RAFFLE_ACTIVE,
                            Raffle.auto_freeze_minutes_before_draw.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
        for raffle in candidates:
            due_at = raffle.draw_at - timedelta(minutes=int(raffle.auto_freeze_minutes_before_draw or 0))
            if now < due_at or now < freeze_allowed_at(raffle) or now >= raffle.draw_at + timedelta(hours=24):
                continue
            try:
                async with AsyncSessionLocal() as db:
                    await freeze_raffle(db, raffle.id, actor_user_id=None, auto=True)
                    await db.commit()
            except RaffleError as error:
                logger.warning('Авто-заморозка пропущена', raffle_id=raffle.id, code=error.code)
                if error.code == 'raffle_unpublished':
                    await self._warn_unpublished_freeze(raffle)
            except Exception as error:
                logger.warning('Авто-заморозка не удалась', raffle_id=raffle.id, error=str(error))


raffle_service = RaffleService()
