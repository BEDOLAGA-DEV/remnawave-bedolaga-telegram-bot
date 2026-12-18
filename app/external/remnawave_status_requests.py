"""Какие аккаунты бот сам недавно просил панель отключить.

Webhook ``user.disabled`` приходит и на отключения, которые сделал сам бот
(выход из канала, блокировка, истёкший срок), и на отключения в самой панели
(лимитер устройств, админ в панели). По событию их не различить, а по статусу
подписки в боте — тоже: бот нередко отправляет отключение в панель раньше, чем
записывает его у себя (мониторинг коммитит пачку после вызова панели,
блокировка сначала отключает в панели), и эхо успевает прийти к ещё живой
подписке.

Поэтому клиент панели отмечает здесь каждую свою просьбу отключить аккаунт — до
запроса, потому что эхо может опередить ответ, — а успешная просьба включить
отметку снимает. Хранится в памяти процесса, как и реестр намеренных удалений
вебхук-сервиса: событие о собственном действии приходит за секунды.
"""

from __future__ import annotations

import time


#: Сколько помнить просьбу отключить. Эхо приходит за секунды; запас — на очередь вебхуков панели.
_TTL_SECONDS = 600
#: Потолок памяти: при переполнении забываются самые старые просьбы.
_MAX_ENTRIES = 100_000

_disable_requested_at: dict[int, float] = {}


def _prune(now: float) -> None:
    expired = [panel_user_id for panel_user_id, at in _disable_requested_at.items() if now - at >= _TTL_SECONDS]
    for panel_user_id in expired:
        del _disable_requested_at[panel_user_id]
    while len(_disable_requested_at) > _MAX_ENTRIES:
        del _disable_requested_at[next(iter(_disable_requested_at))]


def note_disable_requested(panel_user_id: int) -> None:
    """Бот просит панель отключить аккаунт."""
    now = time.monotonic()
    _disable_requested_at.pop(panel_user_id, None)  # свежая просьба — в конец очереди на вытеснение
    _disable_requested_at[panel_user_id] = now
    _prune(now)


def note_enable_done(panel_user_id: int) -> None:
    """Бот включил аккаунт: прежняя просьба отключить больше не объясняет новое отключение."""
    _disable_requested_at.pop(panel_user_id, None)


def disable_was_requested(panel_user_id: int) -> bool:
    """Просил ли бот отключить аккаунт и не включал ли его с тех пор."""
    at = _disable_requested_at.get(panel_user_id)
    if at is None:
        return False
    if time.monotonic() - at >= _TTL_SECONDS:
        del _disable_requested_at[panel_user_id]
        return False
    return True


def clear() -> None:
    """Для тестов."""
    _disable_requested_at.clear()
