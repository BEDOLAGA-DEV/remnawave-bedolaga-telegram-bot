"""Кнопки с присланным именем файла и длинным промокодом укладываются в 64 байта Telegram."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from app.handlers import promocode
from app.handlers.admin import backup


def _unwrap(fn):
    while hasattr(fn, '__wrapped__'):
        fn = fn.__wrapped__
    return fn


def _state() -> FSMContext:
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))


def _callbacks(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


@pytest.mark.parametrize('extension', ['.tar.gz', '.json.gz', '.json', '.tar'])
async def test_uploaded_backup_with_a_long_name_can_be_restored(monkeypatch, tmp_path, extension):
    monkeypatch.setattr(backup.backup_service, 'backup_dir', tmp_path)
    message = MagicMock()
    message.document = SimpleNamespace(
        file_name=f'backup_20261225_120000 (1) copy from the old server{extension}', file_size=10, file_id='f'
    )
    message.bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path='remote'))
    message.bot.download_file = AsyncMock()
    message.answer = AsyncMock()

    await _unwrap(backup.handle_backup_file_upload)(message, SimpleNamespace(language='ru'), MagicMock(), _state())

    saved = message.bot.download_file.await_args.args[1]
    callbacks = _callbacks(message.answer.await_args.kwargs['reply_markup'])
    assert saved.name.endswith(extension)
    assert f'backup_restore_execute_{saved.name}' in callbacks
    assert f'backup_restore_clear_{saved.name}' in callbacks
    assert all(len(data.encode()) <= 64 for data in callbacks)
    # После неудачи открывается меню этого же файла.
    menu = _callbacks(backup.get_backup_manage_keyboard(saved.name, language='ru'))
    assert all(len(data.encode()) <= 64 for data in menu)


@pytest.mark.parametrize('code', ['SHORT', 'L' * 50])
async def test_promo_code_reaches_the_chosen_subscription(monkeypatch, code):
    activate = AsyncMock(
        side_effect=[
            {
                'success': False,
                'error': 'select_subscription',
                'code': code,
                'eligible_subscriptions': [{'id': 12345, 'tariff_name': 'Base', 'days_left': 3}],
            },
            {'success': True, 'description': 'ok'},
        ]
    )
    monkeypatch.setattr(promocode, 'activate_promocode_for_registration', activate)
    user, state = SimpleNamespace(id=1, language='ru'), _state()
    message = MagicMock(text=code)
    message.from_user.id = 987001
    message.answer = AsyncMock()

    await _unwrap(promocode.process_promocode)(message, user, state, MagicMock())
    choice = _callbacks(message.answer.await_args.kwargs['reply_markup'])[0]
    assert len(choice.encode()) <= 64

    callback = MagicMock(data=choice)
    callback.from_user.id = 987001
    callback.answer = AsyncMock()
    callback.message.edit_text = AsyncMock()
    await _unwrap(promocode.handle_promo_subscription_select)(callback, user, MagicMock(), state)

    assert activate.await_args.args[2] == code
    assert activate.await_args.kwargs['subscription_id'] == 12345
