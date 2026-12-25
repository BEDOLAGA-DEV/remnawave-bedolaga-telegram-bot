"""Подтверждение оплаты Stars доходит до зачисления, что бы ни делал пользователь.

Счёт Telegram можно оплатить когда угодно: пока бот ждёт сумму, промокод или
текст тикета, сразу после нажатия кнопки, во время техработ. Звёзды к этому
моменту уже списаны, а принятое ботом сообщение Telegram не повторяет —
потерянное подтверждение означает потерянные деньги.
"""

import importlib
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Chat, Message, SuccessfulPayment, User

from app import states
from app.config import settings
from app.handlers import stars_payments
from app.middlewares import channel_checker, maintenance
from app.middlewares.channel_checker import ChannelCheckerMiddleware
from app.middlewares.display_name_restriction import DisplayNameRestrictionMiddleware
from app.middlewares.maintenance import MaintenanceMiddleware
from app.middlewares.throttling import ThrottlingMiddleware
from app.services.remnawave_retry_queue import remnawave_retry_queue
from app.states import BalanceStates, TicketStates


USER_ID = 42


def _bot() -> Bot:
    bot = Bot('123456:masked-test-token')
    bot.session = AsyncMock()
    return bot


def _message(bot: Bot, *, paid: bool, first_name: str = 'User') -> Message:
    payment = SuccessfulPayment(
        currency='XTR',
        total_amount=225,
        invoice_payload='balance_1_22500',
        telegram_payment_charge_id='charge-000001',
        provider_payment_charge_id='',
    )
    return Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=USER_ID, type='private'),
        from_user=User(id=USER_ID, is_bot=False, first_name=first_name),
        text=None if paid else '225',
        successful_payment=payment if paid else None,
    ).as_(bot)


def _state(storage: MemoryStorage) -> FSMContext:
    return FSMContext(storage=storage, key=StorageKey(bot_id=123456, chat_id=USER_ID, user_id=USER_ID))


def _all_states() -> list[str | None]:
    groups = [
        group
        for group in vars(states).values()
        if isinstance(group, type) and issubclass(group, StatesGroup) and group is not StatesGroup
    ]
    return [None, *(state.state for group in groups for state in group.__all_states__)]


async def _real_dispatcher(monkeypatch) -> Dispatcher:
    """Диспетчер из настоящего ``setup_bot`` — порядок обработчиков как в работающем боте."""

    def no_redis():
        raise ConnectionError('no redis in tests')

    # app.bot нигде больше в тестах не импортируется: заглушка redis из conftest
    # не покрывает хранилище aiogram, а импорт подменяет методы Message глобально.
    monkeypatch.setitem(sys.modules, 'aiogram.fsm.storage.redis', SimpleNamespace(RedisStorage=MemoryStorage))
    monkeypatch.setattr('app.utils.message_patch.patch_message_methods', lambda: None)
    bot_module = importlib.import_module('app.bot')
    monkeypatch.setattr(bot_module.cache, 'connect', AsyncMock())
    monkeypatch.setattr(bot_module, 'create_redis', no_redis)
    monkeypatch.setattr('app.bot_factory.create_bot', _bot)
    monkeypatch.setattr('app.utils.bot_identity.sync_bot_username', AsyncMock())
    monkeypatch.setattr(bot_module.maintenance_service, 'set_bot', MagicMock())
    monkeypatch.setattr(bot_module.maintenance_service, 'start_monitoring', AsyncMock())
    monkeypatch.setattr(remnawave_retry_queue, 'start', AsyncMock())
    _, dp = await bot_module.setup_bot()
    return dp


async def test_confirmation_reaches_payment_handler_in_every_state(monkeypatch):
    dispatcher = await _real_dispatcher(monkeypatch)
    bot = _bot()
    message = _message(bot, paid=True)
    context = _state(MemoryStorage())
    taken_by: dict[str | None, str] = {}

    for state in _all_states():
        await context.set_state(state)
        for handler in dispatcher.message.handlers:
            matched, _ = await handler.check(message, bot=bot, state=context, raw_state=state)
            if matched:
                if handler.callback is not stars_payments.handle_successful_payment:
                    taken_by[state] = handler.callback.__name__
                break
        else:
            taken_by[state] = 'никто'

    assert taken_by == {}


def _throttled(monkeypatch) -> ThrottlingMiddleware:
    middleware = ThrottlingMiddleware(rate_limit=60)
    middleware.user_buckets[USER_ID] = float('inf')
    return middleware


def _under_maintenance(monkeypatch) -> MaintenanceMiddleware:
    monkeypatch.setattr(maintenance.maintenance_service, 'is_maintenance_active', lambda: True)
    return MaintenanceMiddleware()


def _left_required_channel(monkeypatch) -> ChannelCheckerMiddleware:
    channel = {
        'channel_link': '@vpn_news',
        'title': 'VPN News',
        'is_subscribed': False,
        'disable_trial_on_leave': False,
        'disable_paid_on_leave': False,
    }
    monkeypatch.setattr(settings, 'CHANNEL_IS_REQUIRED_SUB', True)
    monkeypatch.setattr(
        channel_checker.channel_subscription_service, 'get_channels_with_status', AsyncMock(return_value=[channel])
    )
    return ChannelCheckerMiddleware()


def _suspicious_name(monkeypatch) -> DisplayNameRestrictionMiddleware:
    monkeypatch.setattr(settings, 'DISPLAY_NAME_RESTRICTION_ENABLED', True)
    return DisplayNameRestrictionMiddleware()


@pytest.mark.parametrize('make', [_throttled, _under_maintenance, _left_required_channel, _suspicious_name])
async def test_filters_drop_messages_but_not_payment_confirmation(monkeypatch, make):
    middleware = make(monkeypatch)
    bot = _bot()
    data = {'bot': bot, 'state': _state(MemoryStorage())}
    handler = AsyncMock()

    await middleware(handler, _message(bot, paid=False, first_name='https://t.me/x'), data)
    handler.assert_not_awaited()

    confirmation = _message(bot, paid=True, first_name='https://t.me/x')
    await middleware(handler, confirmation, data)
    handler.assert_awaited_once_with(confirmation, data)


@pytest.mark.parametrize(
    ('before', 'after'),
    [
        (BalanceStates.waiting_for_amount, None),
        (TicketStates.waiting_for_message, TicketStates.waiting_for_message.state),
    ],
)
async def test_topup_is_credited_and_only_amount_prompt_is_closed(monkeypatch, before, after):
    credit = AsyncMock(return_value=True)
    service = SimpleNamespace(process_stars_payment=credit, build_topup_success_keyboard=AsyncMock(return_value=None))
    monkeypatch.setattr(stars_payments, 'PaymentService', lambda bot: service)
    monkeypatch.setattr(
        stars_payments, 'get_user_by_telegram_id', AsyncMock(return_value=SimpleNamespace(id=1, language='ru'))
    )
    context = _state(MemoryStorage())
    await context.set_state(before)
    await context.update_data(stars_prompt_message_id=7, draft='text')

    await stars_payments.handle_successful_payment(_message(_bot(), paid=True), db=AsyncMock(), state=context)

    credit.assert_awaited_once()
    assert credit.await_args.kwargs['stars_amount'] == 225
    assert credit.await_args.kwargs['payload'] == 'balance_1_22500'
    assert await context.get_state() == after
    assert (await context.get_data())['draft'] == 'text'
