"""«Назад» из карточки пользователя возвращает на ту страницу списка, с которой её открыли."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup

import app.handlers.admin.users as mod


ADMIN = SimpleNamespace(id=1, language='ru')


def _unwrap(fn):
    while hasattr(fn, '__wrapped__'):
        fn = fn.__wrapped__
    return fn


def _state() -> FSMContext:
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))


def _callback(data: str):
    callback = MagicMock()
    callback.data = data
    callback.message = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    return callback


def _listed_user(user_id: int):
    return SimpleNamespace(
        id=user_id,
        status='active',
        subscriptions=[],
        full_name=f'User {user_id}',
        balance_kopeks=0,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _page(page: int, total_pages: int = 5) -> dict:
    return {'users': [_listed_user(page * 10 + i) for i in range(2)], 'current_page': page, 'total_pages': total_pages}


@pytest.fixture
def card_back(monkeypatch) -> list[str]:
    """Открывает карточку и запоминает, куда ведёт её кнопка «Назад»."""
    backs: list[str] = []
    profile_user = SimpleNamespace(
        id=42,
        status='active',
        full_name='Masked User',
        username=None,
        telegram_id=1000,
        language='ru',
        balance_kopeks=0,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        last_activity=None,
        user_promo_groups=[],
        get_primary_promo_group=lambda: None,
    )
    monkeypatch.setattr(
        mod.UserService,
        'get_user_profile',
        AsyncMock(
            return_value={
                'user': profile_user,
                'subscription': None,
                'transactions_count': 0,
                'registration_days': 1,
            }
        ),
    )

    def keyboard(user_id, status, language, back_callback):
        backs.append(back_callback)
        return InlineKeyboardMarkup(inline_keyboard=[])

    monkeypatch.setattr(mod, 'get_user_management_keyboard', keyboard)
    monkeypatch.setattr(mod, 'safe_edit_or_resend', AsyncMock())
    return backs


async def _open_card(state: FSMContext) -> None:
    await _unwrap(mod.show_user_management)(_callback('admin_user_manage_42'), ADMIN, MagicMock(), state)


async def test_back_from_user_card_returns_to_the_list_page_it_was_opened_from(monkeypatch, card_back):
    monkeypatch.setattr(mod.UserService, 'get_users_page', AsyncMock(return_value=_page(3)))
    state = _state()

    await _unwrap(mod.show_users_list)(_callback('admin_users_list_page_3'), ADMIN, MagicMock(), state, 3)
    await _open_card(state)

    assert card_back == ['admin_users_list_page_3']


async def test_back_from_user_card_opened_on_first_page_keeps_plain_list(monkeypatch, card_back):
    monkeypatch.setattr(mod.UserService, 'get_users_page', AsyncMock(return_value=_page(1)))
    state = _state()

    await _unwrap(mod.show_users_list)(_callback('admin_users_list'), ADMIN, MagicMock(), state)
    await _open_card(state)

    assert card_back == ['admin_users_list']


async def test_filtered_list_page_is_restored_only_for_its_own_list(monkeypatch, card_back):
    pages = {1: _page(1), 2: _page(2), 3: _page(3)}
    monkeypatch.setattr(
        mod.UserService, 'get_users_page', AsyncMock(side_effect=lambda db, page, **kwargs: pages[page])
    )
    state = _state()

    # Главный список, страница 3, затем список по балансу, страница 2.
    await _unwrap(mod.show_users_list)(_callback('admin_users_list_page_3'), ADMIN, MagicMock(), state, 3)
    await _unwrap(mod.show_users_list_by_balance)(
        _callback('admin_users_balance_list_page_2'), ADMIN, MagicMock(), state, 2
    )
    await _open_card(state)

    assert card_back == ['admin_users_balance_list_page_2']


def _shrunk_list(calls: list[int]):
    """Список сократился до одной страницы: вторая теперь пуста."""

    def fetch(db, page, **kwargs):
        calls.append(page)
        if page == 1:
            first = _page(1, total_pages=1)
            for user in first['users']:
                user.subscription = None
            return first
        return {'users': [], 'current_page': page, 'total_pages': 1}

    return AsyncMock(side_effect=fetch)


def _rendered_text(callback) -> str:
    call = callback.message.edit_text.await_args
    return call.args[0] if call.args else call.kwargs['text']


async def test_remembered_page_past_the_end_renders_the_last_page(monkeypatch, card_back):
    calls: list[int] = []
    monkeypatch.setattr(mod.UserService, 'get_users_page', _shrunk_list(calls))
    state = _state()
    await mod._remember_users_list_page(state, 'admin_users_list', 2)

    callback = _callback('admin_users_list_page_2')
    await _unwrap(mod.show_users_list)(callback, ADMIN, MagicMock(), state, 2)

    assert calls == [2, 1]
    assert '(стр. 1/1)' in _rendered_text(callback)
    await _open_card(state)
    assert card_back == ['admin_users_list']


async def test_filtered_list_page_past_the_end_renders_the_last_page(monkeypatch, card_back):
    calls: list[int] = []
    monkeypatch.setattr(mod.UserService, 'get_users_ready_to_renew', _shrunk_list(calls))
    state = _state()

    callback = _callback('admin_users_ready_to_renew_list_page_2')
    await _unwrap(mod.show_users_ready_to_renew)(callback, ADMIN, MagicMock(), state, 2)

    assert calls == [2, 1]
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert [row[0].callback_data for row in markup.inline_keyboard][:2] == [
        'admin_user_manage_10',
        'admin_user_manage_11',
    ]
    await _open_card(state)
    assert card_back == ['admin_users_ready_to_renew_filter']


async def _open_balance_list(monkeypatch, state: FSMContext) -> None:
    monkeypatch.setattr(mod.UserService, 'get_users_page', AsyncMock(return_value=_page(2)))
    await _unwrap(mod.show_users_list_by_balance)(
        _callback('admin_users_balance_list_page_2'), ADMIN, MagicMock(), state, 2
    )


async def test_back_keeps_list_and_page_after_a_balance_change(monkeypatch, card_back):
    monkeypatch.setattr(mod.UserService, 'update_user_balance', AsyncMock(return_value=True))
    state = _state()
    await _open_balance_list(monkeypatch, state)
    await _unwrap(mod.start_balance_edit)(_callback('admin_user_balance_42'), ADMIN, state)
    message = MagicMock(text='100')
    message.answer = AsyncMock()

    await _unwrap(mod.process_balance_edit)(message, SimpleNamespace(**vars(ADMIN), full_name='A'), state, MagicMock())
    await _open_card(state)

    assert card_back == ['admin_users_balance_list_page_2']


async def test_cancelled_balance_change_keeps_the_list_and_stops_waiting_for_a_number(monkeypatch, card_back):
    state = _state()
    await _open_balance_list(monkeypatch, state)
    await _unwrap(mod.start_balance_edit)(_callback('admin_user_balance_42'), ADMIN, state)

    await _open_card(state)

    assert card_back == ['admin_users_balance_list_page_2']
    assert await state.get_state() != mod.AdminStates.editing_user_balance.state


@pytest.mark.parametrize(
    'waiting', ['extending_subscription', 'adding_traffic', 'granting_subscription', 'editing_user_devices']
)
async def test_leaving_a_subscription_prompt_stops_waiting_for_a_number(monkeypatch, waiting):
    monkeypatch.setattr(mod, '_render_user_subscription_overview', AsyncMock(return_value=True))
    for handler, data in (
        (mod.show_user_subscription, 'admin_user_subscription_42'),
        (mod.admin_select_user_subscription, 'admin_user_sub_select_42_7'),
    ):
        state = _state()
        await state.set_state(getattr(mod.AdminStates, waiting))
        await _unwrap(handler)(_callback(data), ADMIN, MagicMock(), state=state)
        assert await state.get_state() is None


@pytest.mark.parametrize(
    ('handler', 'worker', 'data', 'waiting'),
    [
        (
            'process_subscription_extension_days',
            '_extend_subscription_by_days',
            'extend_42_30',
            'extending_subscription',
        ),
        ('process_traffic_addition_button', '_add_subscription_traffic', 'add_42_50', 'adding_traffic'),
        ('process_subscription_grant_days', '_grant_paid_subscription', 'grant_42_30', 'granting_subscription'),
        ('set_user_devices_button', '_update_user_devices', 'set_42_3', 'editing_user_devices'),
        ('set_user_traffic_button', '_update_user_traffic', 'set_42_50', 'editing_user_traffic'),
    ],
)
async def test_a_preset_button_stops_waiting_for_a_number(monkeypatch, handler, worker, data, waiting):
    monkeypatch.setattr(mod, worker, AsyncMock(return_value=True))
    state = _state()
    await state.set_state(getattr(mod.AdminStates, waiting))

    admin = SimpleNamespace(**{**vars(ADMIN), 'telegram_id': 1})
    await _unwrap(getattr(mod, handler))(_callback(data), admin, MagicMock(), state=state)

    assert await state.get_state() is None
