"""Синхронный флаг «есть опубликованный активный/замороженный розыгрыш» для меню бота.

Клавиатуры главного меню собираются синхронно, без БД. Флаг обновляет цикл
``RaffleService`` (раз в минуту) и чтения раздела; пока он не обновлялся
дольше ``TTL``, кнопка не показывается.
"""

from __future__ import annotations

import time

from app.config import settings


TTL_SECONDS = 180.0
_state: dict[str, float | int | None] = {'updated': 0.0, 'raffle_id': None}


def set_visible(raffle_id: int | None) -> None:
    _state['raffle_id'] = raffle_id
    _state['updated'] = time.monotonic()


def visible_raffle_id() -> int | None:
    if time.monotonic() - float(_state['updated'] or 0.0) > TTL_SECONDS:
        return None
    value = _state['raffle_id']
    return int(value) if value is not None else None


def is_visible() -> bool:
    """Кнопка «Розыгрыш» в главном меню: модуль включён и есть что показать."""
    return bool(settings.RAFFLES_ENABLED) and visible_raffle_id() is not None


async def refresh(db) -> int | None:
    from .views import has_visible_raffle

    raffle_id = await has_visible_raffle(db)
    set_visible(raffle_id)
    return raffle_id
