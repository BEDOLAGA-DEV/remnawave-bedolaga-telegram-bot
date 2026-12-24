"""Structlog processor for sending ERROR/CRITICAL logs to admin Telegram chat.

Intercepts all log events at ERROR level and above, deduplicates them,
and schedules async delivery to the admin Telegram chat via the existing
``send_error_to_admin_chat`` infrastructure.

Deduplication:
- Events already processed by GlobalErrorMiddleware / @error_handler
  carry ``_admin_notified=True`` and are skipped.
- Recent message hashes are kept in a TTL cache to prevent duplicate
  notifications for the same error within a short window.

Async bridge:
- structlog processors are synchronous.  We use
  ``asyncio.get_running_loop().call_soon_threadsafe()`` to schedule an
  asyncio.Task from any thread.

Deferred init:
- The Bot instance is created later in main.py.  ``set_bot()`` injects
  it after creation.  Until then, events are silently passed through.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import threading
import time
from typing import Any, Final

from aiogram import Bot

from app.logging_safety import redact_text, safe_event, safe_traceback


# Constants
RECENT_HASHES_MAX_SIZE: Final[int] = 256
RECENT_HASH_TTL_SECONDS: Final[float] = 300.0  # 5 min — matches cooldown in global_error

# Статусы доставки события об ошибке (см. system_error_log_service)
STATUS_PENDING: Final[str] = 'pending'
STATUS_SENT: Final[str] = 'sent'
STATUS_FAILED: Final[str] = 'failed'
STATUS_SUPPRESSED: Final[str] = 'suppressed'
STATUS_SKIPPED: Final[str] = 'skipped'

# Исход send_error_to_admin_chat -> статус записи в system_error_events
_OUTCOME_TO_STATUS: Final[dict[str, str]] = {
    'sent': STATUS_SENT,
    'throttled': STATUS_SUPPRESSED,
    'skipped': STATUS_SKIPPED,
    'failed': STATUS_FAILED,
}


def _record_error_event(event_dict: dict[str, Any], dedup_hash: str | None, status: str) -> str | None:
    """Записать событие об ошибке в БД.

    Никогда не бросает и никогда не логирует на уровне error — иначе вызов
    вернётся в этот же процессор и получится бесконечная рекурсия.
    """
    try:
        from app.services.system_error_log_service import system_error_log_service

        event_uid = system_error_log_service.record(event_dict, dedup_hash)
        if event_uid and status != STATUS_PENDING:
            system_error_log_service.mark(event_uid, status)
        return event_uid
    except Exception:
        return None


def _mark_error_event(event_uid: str | None, status: str, error: Any = None) -> None:
    """Уточнить статус доставки. Тоже молча проглатывает любые сбои."""
    if not event_uid:
        return
    try:
        from app.services.system_error_log_service import system_error_log_service

        system_error_log_service.mark(event_uid, status, error)
    except Exception:
        # Намеренно молча: это уточнение статуса внутри самого конвейера логов.
        # Любая жалоба отсюда (logger.error) вернулась бы в этот же процессор и
        # ушла бы в рекурсию, а потеря статуса доставки того не стоит.
        pass


# Logger name prefixes we never want notifications from
# (noisy transport-level loggers).
IGNORED_LOGGER_PREFIXES: Final[tuple[str, ...]] = (
    'aiohttp.access',
    'aiohttp.client',
    'aiohttp.internal',
    'uvicorn.access',
    'uvicorn.error',
    'uvicorn.protocols',
    'websockets',
    'asyncio',
    # Сам сервис админ-уведомлений: если он логирует error при ошибке отправки
    # в админ-чат, нельзя пересылать эту ошибку обратно в тот же чат — иначе
    # на каждом флуд-контроле получаем петлю усиления. Сервис уже использует
    # logger.warning для транзиентных ошибок, этот фильтр — belt-and-suspenders.
    'app.services.admin_notification_service',
    # Payment modules — isolated to payments.log, must not leak to Telegram
    'app.payments',
    'app.services.payment',
    'app.services.yookassa_service',
    'app.services.tribute_service',
    'app.services.mulenpay_service',
    'app.services.cloudpayments_service',
    'app.services.platega_service',
    'app.services.pal24_service',
    'app.services.wata_service',
    'app.services.kassa_ai_service',
    'app.services.freekassa_service',
    'app.external.cryptobot',
    'app.external.heleket',
    'app.external.tribute',
    'app.external.yookassa_webhook',
    'app.external.wata_webhook',
    'app.external.heleket_webhook',
    'app.external.pal24_client',
    'app.external.telegram_stars',
    'app.webserver.payments',
)


# Логгеры денежных тревог (возврат, спор, неучтённая оплата): app.cashera_alert, app.payment_refund_alert и т. п.
ALERT_LOGGER_SUFFIX: Final[str] = '_alert'

# Поля тревоги, которые можно показать в чате. Список закрытый: у события могут быть email, имя или ключ,
# и новое поле не должно попасть в чат само.
_ALERT_FIELD_LABELS: Final[dict[str, str]] = {
    'provider': 'Провайдер',
    'order_id': 'Номер заказа',
    'payment_id': 'Номер платежа',
    'invoice_id': 'Номер счёта',
    'refund_id': 'Номер возврата',
    'refund_key': 'Номер возврата',
    'transaction_id': 'Транзакция',
    'source_transaction_id': 'Исходная транзакция',
    'refund_transaction_id': 'Транзакция возврата',
    'attempt_id': 'Попытка списания',
    'subscription_id': 'Подписка',
    'user_id': 'Пользователь',
    'telegram_id': 'Telegram ID',
    'telegram_user_id': 'Telegram ID',
    'user_telegram_id': 'Telegram ID',
    'trb_user_id': 'Пользователь Tribute',
    'amount_kopeks': 'Сумма платежа',
    'refund_kopeks': 'Сумма возврата',
    'refunded_total_kopeks': 'Возвращено всего',
    'debited_kopeks': 'Списано с баланса',
    'shortfall_kopeks': 'Не хватило',
    'commission_reversed_kopeks': 'Отозвано комиссии',
    'balance_before': 'Баланс до',
    'balance_after': 'Баланс после',
    'amount': 'Сумма',
    'amount_minor': 'Сумма в минорных единицах валюты',
    'currency': 'Валюта',
    'previous_status': 'Статус до',
    'new_status': 'Статус после',
    'status': 'Статус',
    'reason': 'Причина',
    'source': 'Источник',
    'event_name': 'Событие',
    'created_at': 'Время события',
    'error_type': 'Ошибка',
}
_ALERT_BALANCE_FIELDS: Final[frozenset[str]] = frozenset({'balance_before', 'balance_after'})
_ALERT_VALUE_MAX_LENGTH: Final[int] = 200


def is_alert_event(event_dict: dict[str, Any]) -> bool:
    return str(event_dict.get('logger') or '').endswith(ALERT_LOGGER_SUFFIX)


def alert_details(event_dict: dict[str, Any]) -> list[str]:
    """Поля денежной тревоги строками «Подпись: значение» в постоянном порядке."""
    from app.services.admin_notification_service import _redact_telegram_secrets

    def render(key: str, value: Any) -> str:
        if (key.endswith('_kopeks') or key in _ALERT_BALANCE_FIELDS) and isinstance(value, int):
            return f'{value / 100:.2f} ₽'
        return _redact_telegram_secrets(redact_text(str(value)))[:_ALERT_VALUE_MAX_LENGTH]

    event = safe_event(event_dict)
    known = [key for key in _ALERT_FIELD_LABELS if key in event]
    # Номера у провайдера называются по-разному (platega_transaction_id), суммы — тоже.
    other = sorted(
        key
        for key in event
        if key not in _ALERT_FIELD_LABELS
        and (key.endswith('_payment_id') or key.endswith(('_transaction_id', '_kopeks')))
    )
    lines = [
        f'{_ALERT_FIELD_LABELS.get(key, key)}: {render(key, event[key])}'
        for key in (*known, *other)
        if event[key] is not None and not isinstance(event[key], (dict, list))
    ]
    # Только тип: текст исключения может нести данные запроса. Полный traceback — в журнале ошибок.
    error = _event_exception(event_dict)
    if error is not None and 'error_type' not in event:
        lines.append(f'{_ALERT_FIELD_LABELS["error_type"]}: {type(error).__name__}')
    return lines


def _event_exception(event_dict: dict[str, Any]) -> BaseException | None:
    """Исключение записи лога: из exc_info, из kwargs error/exc/exception или из
    позиционных аргументов stdlib-записи.

    Последнее — ради aiogram: обрыв getUpdates он пишет без exc_info, исключение
    уходит аргументом ``%s`` (``"Failed to fetch updates - %s: %s"``). К моменту
    процессора PositionalArgumentsFormatter уже вклеил его в текст, но сама запись
    (``_record.args``) аргументы хранит.
    """
    exc_info = event_dict.get('exc_info')
    if isinstance(exc_info, tuple) and len(exc_info) > 1 and isinstance(exc_info[1], BaseException):
        return exc_info[1]
    for key in ('error', 'exc', 'exception', 'e', 'err'):
        candidate = event_dict.get(key)
        if isinstance(candidate, BaseException):
            return candidate
    record = event_dict.get('_record')
    args = getattr(record, 'args', None) or event_dict.get('positional_args') or ()
    # stdlib допускает и словарь аргументов (``%(name)s``).
    candidates = args.values() if isinstance(args, dict) else args if isinstance(args, (tuple, list)) else ()
    return next((candidate for candidate in candidates if isinstance(candidate, BaseException)), None)


def _exception_chain(exc: BaseException | None):
    seen = 0
    while exc is not None and seen < 6:
        yield exc
        exc = exc.__cause__ or exc.__context__
        seen += 1


def _is_transient_remnawave_error(event_dict: dict[str, Any]) -> bool:
    """True when the log's exception is a RemnaWaveTransientError (slow / briefly
    unreachable panel). Checked by class name + cause chain so we don't import the
    RemnaWave client here (avoids a circular import). Such per-request transient
    failures must NOT be forwarded to the admin chat — a persistent panel outage
    is surfaced by the monitoring service instead.
    """
    return any(
        type(exc).__name__ == 'RemnaWaveTransientError' for exc in _exception_chain(_event_exception(event_dict))
    )


def _is_transient_telegram_error(event_dict: dict[str, Any]) -> bool:
    """True when the log's exception is a Telegram transport hiccup — a dropped
    long-poll getUpdates. aiogram retries on its own and the user never notices,
    so such events must NOT be forwarded to the admin chat (they are still
    persisted, with status ``suppressed``). A real outage shows up as the bot
    going silent, which the monitoring service surfaces instead.

    ``TelegramNetworkError`` is aiogram's own wrapper and is transient wherever
    it is raised. A bare aiohttp ``ClientOSError`` is the same drop without the
    wrapper — but any aiohttp client raises it (payment providers, the panel),
    so it only counts when logged by aiogram itself.
    """
    from_aiogram = str(event_dict.get('logger') or '').startswith('aiogram')
    for exc in _exception_chain(_event_exception(event_dict)):
        name = type(exc).__name__
        if name == 'TelegramNetworkError' or (from_aiogram and name == 'ClientOSError'):
            return True
    return False


class TelegramNotifierProcessor:
    """Structlog processor that sends ERROR/CRITICAL events to the admin Telegram chat.

    Uses the existing throttling and buffering from
    ``app.middlewares.global_error.send_error_to_admin_chat``.

    Usage::

        notifier = TelegramNotifierProcessor()
        # Add to shared_processors list in logging_config.py
        # Later, when Bot is created:
        notifier.set_bot(bot)
    """

    def __init__(self) -> None:
        self._bot: Bot | None = None
        # LRU-like cache of recent message hashes: hash -> timestamp
        self._recent_hashes: dict[str, float] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_bot(self, bot: Bot) -> None:
        """Inject the Bot instance for sending messages.

        Called from main.py after the bot is created.
        """
        self._bot = bot

    # ------------------------------------------------------------------
    # Processor interface
    # ------------------------------------------------------------------

    def __call__(
        self,
        logger: Any,
        method_name: str,
        event_dict: dict[str, Any],
    ) -> dict[str, Any]:
        """Process a log event. Passthrough — always returns event_dict."""

        # 1. Only handle error-level events
        level = event_dict.get('level', '')
        if level not in ('error', 'critical', 'exception'):
            return event_dict

        # 2. Filter noisy loggers
        logger_name = event_dict.get('logger', '')
        if any(logger_name.startswith(prefix) for prefix in IGNORED_LOGGER_PREFIXES):
            return event_dict

        # 3. Already sent via GlobalErrorMiddleware / @error_handler.
        # Запись всё равно делаем: сюда же попадает сам провал доставки
        # (`logger.error(..., _admin_notified=True)`), который раньше не
        # всплывал нигде, кроме docker-логов.
        if event_dict.get('_admin_notified'):
            _record_error_event(event_dict, None, STATUS_SKIPPED)
            return event_dict

        # 4. Resolve exc_info into actual tuple while still in except block.
        # logger.exception() sets exc_info=True (bool); we need the tuple for
        # traceback extraction. sys.exc_info() works because the processor runs
        # synchronously inside the except clause.
        #
        # If exc_info is not passed at all, auto-capture traceback from:
        #   (a) sys.exc_info() — works when logger.error is called inside except
        #   (b) error/exc/exception kwargs if they carry __traceback__
        # This avoids having to pass exc_info=True at every logger.error site.
        exc_info = event_dict.get('exc_info')
        if exc_info is True:
            event_dict['exc_info'] = sys.exc_info()
        elif not exc_info:
            current = sys.exc_info()
            if current[1] is not None:
                event_dict['exc_info'] = current
            else:
                for key in ('error', 'exc', 'exception', 'e', 'err'):
                    candidate = event_dict.get(key)
                    if isinstance(candidate, BaseException) and candidate.__traceback__ is not None:
                        event_dict['exc_info'] = (type(candidate), candidate, candidate.__traceback__)
                        break

        # 4c. Персистим событие ДО любых отсечек и до попытки отправки.
        # Дальше статус уточняется: подавлено / пропущено / отправлено / провал.
        msg_hash = self._compute_hash(event_dict)
        event_uid = _record_error_event(event_dict, msg_hash, STATUS_PENDING)

        # 4b. Skip transient RemnaWave panel failures (slow / briefly unreachable)
        # — forwarding them would spam the admin chat on every slow-panel request.
        # Same for Telegram transport drops: aiogram re-polls by itself.
        if _is_transient_remnawave_error(event_dict) or _is_transient_telegram_error(event_dict):
            _mark_error_event(event_uid, STATUS_SUPPRESSED)
            return event_dict

        # 5. Bot not initialized yet — skip
        bot = self._bot
        if bot is None:
            _mark_error_event(event_uid, STATUS_SKIPPED)
            return event_dict

        # 6. Deduplication via hash
        now = time.monotonic()

        with self._lock:
            self._evict_stale(now)
            if msg_hash in self._recent_hashes:
                # Дубликат в окне TTL: в чат не шлём, но запись уже есть —
                # на странице в админке видно реальное число повторов.
                _mark_error_event(event_uid, STATUS_SUPPRESSED)
                return event_dict
            self._recent_hashes[msg_hash] = now

        # 7. Schedule async send — со снимком словаря. Для stdlib-записи
        # ProcessorFormatter после нас рендерит этот же dict, и ConsoleRenderer
        # вынимает из него event/level/exc_info раньше, чем стартует задача
        # отправки: в чат уехал бы пустой «LogError (no traceback available)».
        self._schedule_send(bot, dict(event_dict), event_uid)

        return event_dict

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_hash(event_dict: dict[str, Any]) -> str:
        """Compute a short hash for deduplication.

        Hashes logger name + event message + exception type (if present).
        """
        logger_name = event_dict.get('logger', '')
        event_msg = event_dict.get('event', '')

        # Include exception type for better dedup granularity
        exc_type = ''
        exc_info = event_dict.get('exc_info')
        if exc_info and isinstance(exc_info, tuple) and exc_info[0] is not None:
            exc_type = exc_info[0].__name__

        raw = f'{logger_name}:{event_msg}:{exc_type}'
        if is_alert_event(event_dict):
            # Два возврата подряд — два события: текст у них один, а платежи разные.
            raw = '\n'.join((raw, *alert_details(event_dict)))
        return hashlib.md5(raw.encode('utf-8', errors='replace')).hexdigest()

    def _evict_stale(self, now: float) -> None:
        """Remove expired entries from the hash cache. Must be called under self._lock."""
        if not self._recent_hashes:
            return
        stale_keys = [k for k, ts in self._recent_hashes.items() if (now - ts) > RECENT_HASH_TTL_SECONDS]
        for k in stale_keys:
            self._recent_hashes.pop(k, None)
        # Force eviction on overflow — remove oldest entries
        if len(self._recent_hashes) > RECENT_HASHES_MAX_SIZE:
            sorted_keys = sorted(self._recent_hashes, key=lambda k: self._recent_hashes[k])
            for k in sorted_keys[: len(self._recent_hashes) - RECENT_HASHES_MAX_SIZE]:
                self._recent_hashes.pop(k, None)

    def _schedule_send(self, bot: Bot, event_dict: dict[str, Any], event_uid: str | None = None) -> None:
        """Schedule async delivery via event loop.

        Works from any thread:
        - From async context: creates Task directly.
        - From other threads: uses call_soon_threadsafe.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running loop — silently skip.
            # The structlog processor runs in sync context; if there's no loop,
            # we can't send anything.
            _mark_error_event(event_uid, STATUS_SKIPPED, 'no running event loop')
            return
        else:
            # We're in async context — create task directly
            self._create_send_task(bot, event_dict, loop, event_uid)

    def _create_send_task(
        self,
        bot: Bot,
        event_dict: dict[str, Any],
        loop: asyncio.AbstractEventLoop,
        event_uid: str | None = None,
    ) -> None:
        """Create an asyncio.Task for sending the notification."""
        loop.create_task(self._send(bot, event_dict, event_uid))

    @staticmethod
    async def _send(bot: Bot, event_dict: dict[str, Any], event_uid: str | None = None) -> None:
        """Send the log event to the admin chat via existing infrastructure."""
        try:
            # Lazy import to avoid circular dependencies at startup
            from app.middlewares.global_error import send_alert_to_admin_chat, send_error_to_admin_chat

            # Defense-in-depth: на случай, если когда-то aiogram/httpx
            # начнёт включать URL `https://api.telegram.org/bot<TOKEN>/...`
            # в str(exc) (сейчас 3.x не включает), redact на финальной точке
            # перед отправкой в админ-чат.
            from app.services.admin_notification_service import _redact_telegram_secrets

            if is_alert_event(event_dict):
                title = _redact_telegram_secrets(redact_text(str(event_dict.get('event', ''))))
                outcome = await send_alert_to_admin_chat(bot, title, alert_details(event_dict))
                _mark_error_event(event_uid, _OUTCOME_TO_STATUS.get(outcome, STATUS_FAILED))
                return

            # Build a pseudo-Exception from the event_dict
            error = _make_event_dict_error(event_dict)
            error.event_dict = safe_event(event_dict)

            # Build rich context from event_dict
            context_parts: list[str] = []
            logger_name = event_dict.get('logger', '')
            if logger_name:
                context_parts.append(f'Logger: {logger_name}')
            user_id = event_dict.get('user_id')
            username = event_dict.get('username')
            if user_id:
                user_str = f'User: {user_id}'
                if username:
                    user_str += f' (@{username})'
                context_parts.append(user_str)
            # Кому не удалось написать: сайты доставки логируют telegram_id/chat_id.
            telegram_id = event_dict.get('telegram_id') or event_dict.get('chat_id')
            if telegram_id and str(telegram_id) != str(user_id):
                tg_str = f'Telegram ID: {telegram_id}'
                if username and not user_id:
                    tg_str += f' (@{username})'
                context_parts.append(tg_str)

            context = _redact_telegram_secrets('\n'.join(context_parts))

            # Extract traceback from exc_info if present
            tb_override: str | None = None
            exc_info = event_dict.get('exc_info')
            if exc_info and isinstance(exc_info, tuple) and exc_info[2] is not None:
                tb_override = _redact_telegram_secrets(safe_traceback(exc_info))

            # Ожидаемый отказ доставки (бот заблокирован, диалога не было, аккаунт
            # удалён) — это не ошибка бота: вместо traceback пишем причину.
            from app.utils.telegram_delivery import describe_unreachable, is_user_unreachable

            exc = _event_exception(event_dict)
            if exc is not None and is_user_unreachable(exc):
                tb_override = f'Не смогли отправить сообщение пользователю: {describe_unreachable(exc)}.'

            # Также redact в самом сообщении ошибки (event string).
            if error.args:
                error.args = tuple(
                    _redact_telegram_secrets(redact_text(arg)) if isinstance(arg, str) else arg for arg in error.args
                )

            outcome = await send_error_to_admin_chat(bot, error, context, tb_override=tb_override)
            _mark_error_event(event_uid, _OUTCOME_TO_STATUS.get(outcome, STATUS_FAILED))

        except Exception as send_error:
            # Never let an exception leak — this is a logging processor,
            # recursion would kill the application.
            _mark_error_event(event_uid, STATUS_FAILED, send_error)


def _make_event_dict_error(event_dict: dict[str, Any]) -> Exception:
    """Create an Exception wrapper for a structlog event_dict.

    ``send_error_to_admin_chat`` uses ``type(error).__name__`` as error_type.
    If exc_info contains a real exception, use its type name.
    Otherwise, create a descriptive class from the log level.
    """
    # Prefer the real exception type from exc_info or error kwarg
    exc_info = event_dict.get('exc_info')
    if exc_info and isinstance(exc_info, tuple) and exc_info[1] is not None:
        real_exc = exc_info[1]
        class_name = type(real_exc).__name__
    else:
        error_kwarg = event_dict.get('error')
        if error_kwarg and isinstance(error_kwarg, BaseException):
            class_name = type(error_kwarg).__name__
        else:
            level = event_dict.get('level', 'error')
            class_name = f'Log{level.capitalize()}'

    error_cls = type(
        class_name,
        (Exception,),
        {
            '__str__': lambda self: self.args[0] if self.args else '',
        },
    )
    message = str(event_dict.get('event', ''))
    error = error_cls(message)
    error.event_dict = event_dict  # type: ignore[attr-defined]
    return error
