"""Раздел «Розыгрыш» в боте: callback_data, регистрация, анкета через FSM, кнопка меню."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message

from app.handlers import raffles as handlers
from app.keyboards import raffles as kb
from app.services.raffle import menu_cache, profile as profile_service
from app.services.raffle.constants import CONTACT_CHANNELS, PROFILE_FIELD_CODES
from app.states import RaffleProfileStates


ROOT = Path(__file__).resolve().parents[2]
MAX_ID = 2147483647
MAX_PAGE = 9999


def _all_callbacks() -> list[str]:
    callbacks = [
        kb.CB_MENU,
        kb.CB_PROFILE,
        kb.CB_PD_CONSENT,
        kb.CB_PD_CONSENT_YES,
        kb.CB_DELETE,
        kb.CB_DELETE_YES,
        kb.CB_CANCEL,
        kb.cb_view(MAX_ID),
        kb.cb_rules(MAX_ID, MAX_PAGE),
        kb.cb_tickets(MAX_ID, MAX_PAGE),
        kb.cb_accept_rules(MAX_ID),
    ]
    callbacks += [kb.cb_edit_field(code) for code in PROFILE_FIELD_CODES]
    callbacks += [kb.cb_contact(channel) for channel in CONTACT_CHANNELS]
    return callbacks


@pytest.mark.parametrize('callback_data', _all_callbacks())
def test_callback_data_fits_telegram_limit(callback_data):
    assert len(callback_data.encode('utf-8')) <= 64
    assert callback_data.startswith('rf:')


def test_raffles_registered_before_common_catch_all():
    source = (ROOT / 'app/bot.py').read_text(encoding='utf-8')
    raffles_at = source.index('register_raffle_handlers(dp)')
    common_at = source.index('common.register_handlers(dp)')
    assert raffles_at < common_at


def test_raffle_locale_lookups_have_no_fallback():
    """Ключи из locales/*.json вызываются как texts.t('KEY') без запасного текста (#3389)."""
    ru = json.loads((ROOT / 'app/localization/locales/ru.json').read_text(encoding='utf-8'))
    pattern = re.compile(r"texts\.t\(\s*'(RAFFLE_[A-Z0-9_]+)'\s*(,)?")
    for path in ('app/handlers/raffles.py', 'app/keyboards/raffles.py', 'app/keyboards/inline.py'):
        source = (ROOT / path).read_text(encoding='utf-8')
        for match in pattern.finditer(source):
            assert match.group(2) is None, f'{path}: {match.group(1)} passes a fallback'
            assert match.group(1) in ru, f'{path}: {match.group(1)} missing in locales'


def test_dynamic_locale_keys_exist_in_all_languages():
    from app.services.raffle.constants import PROFILE_FIELDS, TICKET_STATUSES

    keys = [f'RAFFLE_TICKET_STATUS_{status.upper()}' for status in TICKET_STATUSES]
    keys += [f'RAFFLE_FIELD_{field.upper()}' for field in PROFILE_FIELDS]
    keys += [f'RAFFLE_CONTACT_{channel.upper()}' for channel in CONTACT_CHANNELS]
    keys += [f'RAFFLE_STATUS_{status.upper()}' for status in ('active', 'frozen', 'completed')]
    for lang in ('ru', 'en', 'ua', 'zh', 'fa'):
        data = json.loads((ROOT / f'app/localization/locales/{lang}.json').read_text(encoding='utf-8'))
        missing = [key for key in keys if key not in data]
        assert not missing, f'{lang}: {missing}'


# --- Кнопка главного меню ---------------------------------------------------------


def _has_raffle_button(markup) -> bool:
    return any(getattr(btn, 'callback_data', None) == 'rf:m' for row in markup.inline_keyboard for btn in row)


def test_main_menu_shows_raffle_button_only_when_visible(monkeypatch):
    from app.config import settings
    from app.keyboards.inline import get_main_menu_keyboard

    monkeypatch.setattr(settings, 'RAFFLES_ENABLED', True)
    menu_cache.set_visible(None)
    assert not _has_raffle_button(get_main_menu_keyboard())
    menu_cache.set_visible(7)
    try:
        assert _has_raffle_button(get_main_menu_keyboard())
        monkeypatch.setattr(settings, 'RAFFLES_ENABLED', False)
        assert not _has_raffle_button(get_main_menu_keyboard())
    finally:
        menu_cache.set_visible(None)


def test_menu_layout_condition_follows_cache(monkeypatch):
    from app.config import settings
    from app.services.menu_layout import MenuContext
    from app.services.menu_layout.service import MenuLayoutService

    monkeypatch.setattr(settings, 'RAFFLES_ENABLED', True)
    ctx = MenuContext()
    menu_cache.set_visible(None)
    assert MenuLayoutService._evaluate_conditions({'raffles_visible': True}, ctx) is False
    menu_cache.set_visible(3)
    try:
        assert MenuLayoutService._evaluate_conditions({'raffles_visible': True}, ctx) is True
    finally:
        menu_cache.set_visible(None)


def test_menu_layout_registers_raffle_builtin():
    from app.services.menu_layout.constants import BUILTIN_BUTTONS_INFO, DEFAULT_MENU_CONFIG

    info = next(item for item in BUILTIN_BUTTONS_INFO if item['id'] == 'raffles')
    assert info['callback_data'] == 'rf:m'
    assert set(info['default_text']) == {'ru', 'en', 'ua', 'zh', 'fa'}
    assert DEFAULT_MENU_CONFIG['buttons']['raffles']['action'] == 'rf:m'
    assert any(row['buttons'] == ['raffles'] for row in DEFAULT_MENU_CONFIG['rows'])


# --- Анкета через FSM -------------------------------------------------------------


def _user():
    return SimpleNamespace(id=5, telegram_id=555, language='ru', username='tester_bot')


async def _state() -> FSMContext:
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=555, user_id=555))


def _callback(data: str):
    callback = MagicMock(spec=CallbackQuery)
    callback.data = data
    callback.from_user = SimpleNamespace(id=555)
    callback.answer = AsyncMock()
    callback.message = MagicMock(spec=Message)
    callback.message.photo = None
    callback.message.edit_text = AsyncMock()
    callback.message.answer = AsyncMock()
    callback.message.delete = AsyncMock()
    return callback


def _message(text: str):
    message = MagicMock(spec=Message)
    message.text = text
    message.from_user = SimpleNamespace(id=555)
    message.answer = AsyncMock()
    return message


@pytest.fixture
def profile_stubs(monkeypatch):
    existing = SimpleNamespace(
        last_name=None,
        first_name=None,
        middle_name=None,
        phone=None,
        telegram_username='tester_bot',
        whatsapp=None,
        preferred_contact=None,
        pd_consent_at=object(),
    )
    monkeypatch.setattr(profile_service, 'get_profile', AsyncMock(return_value=existing))
    monkeypatch.setattr(profile_service, 'visible_profile_raffles', AsyncMock(return_value=[]))
    monkeypatch.setattr(profile_service, 'get_participation', AsyncMock(return_value=None))
    save = AsyncMock(return_value=existing)
    monkeypatch.setattr(profile_service, 'save_profile', save)
    return save


async def test_profile_field_input_happy_path(profile_stubs):
    db, user, state = MagicMock(), _user(), await _state()

    callback = _callback('rf:pe:ph')
    await handlers.start_field_edit(callback, db_user=user, db=db, state=state)
    assert await state.get_state() == RaffleProfileStates.waiting_for_value.state
    assert (await state.get_data())['raffle_field'] == 'phone'

    message = _message('+79991234567')
    await handlers.receive_field_value(message, db_user=user, db=db, state=state)

    profile_stubs.assert_awaited_once()
    args, kwargs = profile_stubs.await_args
    assert args[2] == {'phone': '+79991234567'}
    assert kwargs['pd_consent'] is False and kwargs['source'] == 'bot'
    assert await state.get_state() is None
    assert 'Сохранено' in message.answer.await_args.args[0]


async def test_profile_field_validation_error_keeps_state(profile_stubs):
    db, user, state = MagicMock(), _user(), await _state()
    profile_stubs.side_effect = profile_service.ProfileValidationError('phone', 'invalid')
    await state.set_state(RaffleProfileStates.waiting_for_value)
    await state.update_data(raffle_field='phone')

    message = _message('12')
    await handlers.receive_field_value(message, db_user=user, db=db, state=state)

    assert await state.get_state() == RaffleProfileStates.waiting_for_value.state
    text = message.answer.await_args.args[0]
    assert 'Телефон' in text and '❌' in text


async def test_clearing_field_with_dash_sends_none(profile_stubs):
    db, user, state = MagicMock(), _user(), await _state()
    await state.set_state(RaffleProfileStates.waiting_for_value)
    await state.update_data(raffle_field='middle_name')

    await handlers.receive_field_value(_message(' - '), db_user=user, db=db, state=state)

    assert profile_stubs.await_args.args[2] == {'middle_name': None}


async def test_field_edit_requires_consent_first(monkeypatch):
    monkeypatch.setattr(profile_service, 'get_profile', AsyncMock(return_value=None))
    state = await _state()
    callback = _callback('rf:pe:fn')
    await handlers.start_field_edit(callback, db_user=_user(), db=MagicMock(), state=state)
    assert await state.get_state() is None
    assert callback.answer.await_args.kwargs.get('show_alert') is True


async def test_consent_creates_profile_with_pd_consent(profile_stubs):
    callback = _callback('rf:ppy')
    await handlers.accept_pd_consent(callback, db_user=_user(), db=MagicMock())
    args, kwargs = profile_stubs.await_args
    assert args[2] == {} and kwargs['pd_consent'] is True


async def test_contact_choice_saves_preferred_contact(profile_stubs):
    state = await _state()
    await handlers.choose_contact(_callback('rf:pc:telegram'), db_user=_user(), db=MagicMock(), state=state)
    assert profile_stubs.await_args.args[2] == {'preferred_contact': 'telegram'}


# --- Форматирование -------------------------------------------------------------


def test_telegram_html_keeps_only_supported_tags():
    html = '<h2>Title</h2><p>Line <strong>bold</strong> <span>x</span></p><ul><li>one</li><li>two</li></ul>'
    result = handlers.telegram_html(html)
    assert '<h2>' not in result and '<span>' not in result and '<ul>' not in result
    assert '<strong>bold</strong>' in result
    assert '• one' in result and '• two' in result


def test_paginate_html_closes_tags_and_respects_limit():
    text = '\n'.join(f'<b>line {i}</b> ' + 'x' * 50 for i in range(200))
    pages = handlers.paginate_html(text, limit=500)
    assert len(pages) > 1
    for page in pages:
        assert len(page) <= 520
        assert page.count('<b>') == page.count('</b>')


def _raffle(**overrides):
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    base = dict(
        id=3,
        status='frozen',
        timezone='Europe/Moscow',
        accrual_starts_at=now - timedelta(days=10),
        accrual_ends_at=now - timedelta(days=1),
        draw_at=now + timedelta(days=2, hours=3),
        stream_url='https://example.com/live',
        title_i18n={'ru': 'Новогодний'},
        profile_mode='before_draw',
        banner_media_path=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.parametrize('lang', ['ru', 'en', 'ua', 'zh', 'fa'])
def test_card_text_renders_in_every_language(lang):
    from app.localization.texts import get_texts

    raffle = _raffle()
    card = {
        'title': 'Новогодний <розыгрыш>',
        'description_html': '<p>Описание</p>',
        'prizes': [{'title': 'iPhone', 'description': None, 'quantity': 1}],
        'thresholds': [{'min_amount_kopeks': 50000, 'tickets': 1}, {'min_amount_kopeks': 100000, 'tickets': 5}],
        'my_tickets_summary': {'total': 6, 'active': 5, 'pending_profile': 1, 'won': 0},
        'profile': {'mode': 'before_draw', 'complete': False},
        'snapshot_hash': 'a' * 64,
        'frozen_entries_count': 42,
    }
    text = handlers.build_card_text(get_texts(lang), raffle, card, lang)
    assert '&lt;розыгрыш&gt;' in text
    assert 'a' * 64 in text and '42' in text


def test_tickets_text_shows_numbers_and_pending_codes():
    from datetime import UTC, datetime

    from app.localization.texts import get_texts

    raffle = _raffle()
    data = {
        'total': 2,
        'by_status': {'active': 1, 'pending_profile': 1},
        'page': 1,
        'items': [
            {
                'public_code': 'AB12-CD34',
                'live_number': 17,
                'issued_at': datetime.now(UTC),
                'carry_over': False,
                'status': 'active',
            },
            {
                'public_code': 'ZZ99-YY88',
                'live_number': None,
                'issued_at': datetime.now(UTC),
                'carry_over': True,
                'status': 'pending_profile',
            },
        ],
        'snapshot_hash': 'f' * 64,
    }
    text = handlers.build_tickets_text(get_texts('ru'), raffle, data, 'ru')
    assert '#17' in text and 'ZZ99-YY88' in text and 'Ожидает анкеты' in text
    assert 'f' * 64 in text


# --- Решения владельца: ключ шифрования, текст согласия, админ-меню ------------------


async def test_consent_without_encryption_key_shows_alert(profile_stubs):
    from app.services.raffle import pii

    profile_stubs.side_effect = pii.PiiKeyMissing('raffle_pii_key_missing')
    callback = _callback('rf:ppy')
    await handlers.accept_pd_consent(callback, db_user=_user(), db=MagicMock())
    assert callback.answer.await_args.kwargs.get('show_alert') is True
    assert 'нельзя сохранить' in callback.answer.await_args.args[0]


async def test_field_input_without_encryption_key_clears_state(profile_stubs):
    from app.services.raffle import pii

    db, user, state = MagicMock(), _user(), await _state()
    profile_stubs.side_effect = pii.PiiKeyMissing('raffle_pii_key_missing')
    await state.set_state(RaffleProfileStates.waiting_for_value)
    await state.update_data(raffle_field='phone')
    message = _message('+79991234567')
    await handlers.receive_field_value(message, db_user=user, db=db, state=state)
    assert await state.get_state() is None
    assert 'нельзя сохранить' in message.answer.await_args.args[0]


async def test_consent_text_comes_from_legal_page(monkeypatch):
    from app.services.raffle import consent_page

    monkeypatch.setattr(consent_page, 'consent_html', AsyncMock(return_value='<p>Текст <b>согласия</b></p>'))
    callback = _callback('rf:pp')
    await handlers.show_pd_consent(callback, db_user=_user(), db=MagicMock())
    text = callback.message.edit_text.await_args.args[0]
    assert 'Текст <b>согласия</b>' in text and '<p>' not in text


def test_admin_menu_has_raffles_button_and_short_callbacks(monkeypatch):
    from app.config import settings
    from app.handlers.admin import raffles as admin_raffles
    from app.keyboards.admin import get_admin_main_keyboard

    monkeypatch.setattr(settings, 'RAFFLES_ENABLED', True)
    buttons = [b for row in get_admin_main_keyboard('ru').inline_keyboard for b in row]
    assert any(b.callback_data == admin_raffles.CB_ADMIN_RAFFLES for b in buttons)
    assert len(admin_raffles.CB_ADMIN_RAFFLES.encode()) <= 64
    monkeypatch.setattr(settings, 'RAFFLES_ENABLED', False)
    buttons = [b for row in get_admin_main_keyboard('ru').inline_keyboard for b in row]
    assert not any(b.callback_data == admin_raffles.CB_ADMIN_RAFFLES for b in buttons)


@pytest.mark.parametrize(
    ('miniapp', 'cabinet', 'expected'),
    [
        ('https://app.example.org/', '', 'https://app.example.org/admin/raffles'),
        ('https://app.example.org/?ref=1', '', 'https://app.example.org/admin/raffles?ref=1'),
        ('', 'https://example.org/cabinet', 'https://example.org/cabinet/admin/raffles'),
        ('http://insecure.example.org', '', None),
        ('', '', None),
    ],
)
def test_cabinet_admin_url(monkeypatch, miniapp, cabinet, expected):
    from app.config import settings
    from app.handlers.admin import raffles as admin_raffles

    monkeypatch.setattr(settings, 'MINIAPP_CUSTOM_URL', miniapp)
    monkeypatch.setattr(settings, 'MINIAPP_PURCHASE_URL', '')
    monkeypatch.setattr(settings, 'CABINET_URL', cabinet)
    assert admin_raffles.cabinet_admin_url('/admin/raffles') == expected


async def test_admin_raffles_screen_lists_counts_and_webapp(monkeypatch):
    from app.config import settings
    from app.handlers.admin import raffles as admin_raffles
    from tests.cabinet._raffle_fixtures import TABLES, add_user, make_raffle, pay
    from tests.fixtures.sqlite_memory import memory_session

    monkeypatch.setattr(settings, 'MINIAPP_CUSTOM_URL', 'https://app.example.org')
    async with memory_session(monkeypatch, TABLES) as db:
        await add_user(db, 1)
        await add_user(db, 2)
        raffle = await make_raffle(db, admin_id=1, ended=False)
        raffle_id = raffle.id
        await pay(db, raffle, 2, 100000)
        text, keyboard = await admin_raffles.build_raffles_screen(db, 'ru')
        assert 'Розыгрыш' in text and 'Билетов: 5' in text and 'Участников: 1' in text
        urls = [b.web_app.url for row in keyboard.inline_keyboard for b in row if b.web_app]
        assert urls == ['https://app.example.org/admin/raffles', f'https://app.example.org/admin/raffles/{raffle_id}']
        callbacks = [b.callback_data for row in keyboard.inline_keyboard for b in row if b.callback_data]
        assert all(len(c.encode()) <= 64 for c in callbacks)


async def test_admin_raffles_requires_raffle_read(monkeypatch):
    from app.handlers.admin import raffles as admin_raffles
    from app.services.permission_service import PermissionService

    async def deny(db, user, permission, **kw):
        assert permission == 'raffle:read'
        return False, 'no'

    monkeypatch.setattr(PermissionService, 'check_permission', staticmethod(deny))
    from app.config import Settings

    monkeypatch.setattr(Settings, 'is_admin', lambda self, telegram_id: True)
    callback = _callback('admin_raffles')
    await admin_raffles.show_admin_raffles(callback, db_user=_user(), db=MagicMock())
    assert callback.answer.await_args.kwargs.get('show_alert') is True
    callback.message.edit_text.assert_not_awaited()
