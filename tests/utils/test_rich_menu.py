"""Тесты rich-меню (Bot API 10.1): билдер HTML, delivery-хелперы, fallback-флаг."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNotFound
from aiogram.methods import EditMessageText
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import Settings, settings
from app.localization.texts import get_texts
from app.utils import rich_menu


class DummyTexts:
    language = 'ru'

    def t(self, key, default=None):
        return get_texts('ru').t(key, default)

    @staticmethod
    def format_traffic(gb, is_limit=True):
        if not gb and is_limit:
            return '∞'
        return f'{gb:g} ГБ'


@pytest.fixture(autouse=True)
def _rich_menu_env(monkeypatch):
    """Включает rich-меню, изолирует логотип/эффект и сбрасывает флаги недоступности."""
    rich_menu._reset_rich_menu_availability()
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', '', raising=False)
    monkeypatch.setattr(settings, 'WEBHOOK_URL', None, raising=False)
    yield
    rich_menu._reset_rich_menu_availability()


def _make_subscription(now, *, status='active', days_left=12, is_trial=False, tariff_name='Стандарт'):
    return SimpleNamespace(
        id=7,
        actual_status=status,
        is_trial=is_trial,
        end_date=now + timedelta(days=days_left),
        start_date=now - timedelta(days=18),
        tariff_id=None,
        tariff=SimpleNamespace(name=tariff_name),
        traffic_used_gb=12.5,
        traffic_limit_gb=100,
        device_limit=3,
        subscription_url='https://sub.example.com/u/abc',
        subscription_crypto_link=None,
    )


def _make_user(subscription, *, trial_used=True):
    return SimpleNamespace(
        id=1,
        full_name='Егор <script>',
        language='ru',
        auth_type='telegram',
        balance_kopeks=125_000,
        subscription=subscription,
        subscriptions=[subscription] if subscription else [],
        is_trial_already_used=lambda: trial_used,
    )


def _patch_content_sources(monkeypatch, *, promo=None, test_access=None, random_message=None):
    async def fake_promo(db, user, texts, percent=None):
        return promo

    async def fake_test_access(db, user, texts):
        return test_access

    async def fake_random(db):
        return random_message

    monkeypatch.setattr(rich_menu, 'build_promo_offer_hint', fake_promo)
    monkeypatch.setattr(rich_menu, 'build_test_access_hint', fake_test_access)
    monkeypatch.setattr(rich_menu, 'get_random_active_message', fake_random)


class PremiumEmojiTexts(DummyTexts):
    """Оператор украсил тексты меню премиум-эмодзи через <tg-emoji>."""

    EMOJI_ID = '6032921981795322802'

    @classmethod
    def _emoji(cls, char: str) -> str:
        return f'<tg-emoji emoji-id="{cls.EMOJI_ID}">{char}</tg-emoji>'

    def t(self, key, default=None):
        decorated = {
            'MAIN_MENU_RICH_SUBSCRIPTION_HEADING': f'{self._emoji("📱")} Подписка',
            # многострочный шаблон со .format-плейсхолдерами — как в реальных текстах
            'SUB_STATUS_ACTIVE_LONG': f'{self._emoji("💎")} Активна\n📅 до {{end_date}} ({{days}} дн.)',
            'MAIN_MENU_RICH_DEVICES': f'{self._emoji("📱")} Устройства: {{devices}}',
            'MAIN_MENU_RICH_BALANCE': f'{self._emoji("💰")} Баланс: {{balance}}',
            'MAIN_MENU_ACTION_PROMPT': f'{self._emoji("👇")} Выберите действие:',
        }
        return decorated[key] if key in decorated else super().t(key, default)


class HostileTexts(DummyTexts):
    """Тексты из админки — доверенный, но не безграничный источник разметки."""

    def t(self, key, default=None):
        if key == 'MAIN_MENU_ACTION_PROMPT':
            return (
                '<script>alert(1)</script>'
                '<tg-emoji emoji-id="1" onload="steal()">💥</tg-emoji>'
                '<a href="javascript:alert(1)">клик</a>'
            )
        return super().t(key, default)


def test_rich_flag_default_is_enabled():
    assert Settings.model_fields['MAIN_MENU_RICH_ENABLED'].default is True


async def test_builder_keeps_premium_emoji_from_operator_texts(monkeypatch):
    """Премиум-эмодзи из текстов меню должны доезжать тегом, а не текстом.

    Регресс: rich-рендер гнал шаблоны через html.escape(), и клиент видел сырое
    «<tg-emoji emoji-id="…">» вместо эмодзи — хотя rich-сообщения этот тег
    поддерживают, и в классическом меню он работал.
    """
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    user = _make_user(_make_subscription(datetime.now(UTC)))

    html_out = await rich_menu.build_main_menu_rich_html(user, PremiumEmojiTexts(), AsyncMock())

    assert '&lt;tg-emoji' not in html_out, 'тег премиум-эмодзи ушёл клиенту экранированным'
    # заголовок, статус, устройства, баланс, футер
    assert html_out.count(f'<tg-emoji emoji-id="{PremiumEmojiTexts.EMOJI_ID}">') == 5
    for fragment in ('Подписка', 'Активна', 'Устройства:', 'Баланс:', 'Выберите действие:'):
        assert fragment in html_out
    # плейсхолдеры шаблонов по-прежнему подставляются
    assert '{balance}' not in html_out
    assert '{devices}' not in html_out
    # ...а данные пользователя остаются экранированными
    assert 'Егор &lt;script&gt;' in html_out
    assert '<script>' not in html_out


async def test_builder_strips_disallowed_markup_from_operator_texts(monkeypatch):
    """Из текстов пропускаем только подмножество sanitize_html, а не любой HTML."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    user = _make_user(_make_subscription(datetime.now(UTC)))

    html_out = await rich_menu.build_main_menu_rich_html(user, HostileTexts(), AsyncMock())

    assert '<script>' not in html_out
    assert '&lt;script&gt;' in html_out
    assert 'onload' not in html_out
    assert 'javascript:' not in html_out
    # разрешённый тег остаётся — но без постороннего атрибута
    assert '<tg-emoji emoji-id="1">💥</tg-emoji>' in html_out


async def test_unlimited_devices_shown_as_infinity_not_hidden(monkeypatch):
    """device_limit = 0 (HWID выключен) — безлимит, а не «нет устройств».

    Регресс: строка про устройства пряталась целиком (`if device_limit:`),
    поэтому у юзера с выключенным HWID её просто не было в меню.
    """
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    subscription = _make_subscription(datetime.now(UTC))
    subscription.device_limit = 0

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(subscription), DummyTexts(), AsyncMock())

    assert 'Устройства: ∞' in html_out
    assert 'Устройства: 0' not in html_out


async def test_unlimited_devices_in_multi_tariff_table(monkeypatch):
    """То же для строки расхода в таблице мультитарифа."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    subscription = _make_subscription(datetime.now(UTC))
    subscription.device_limit = 0

    async def fake_get_all(db, user_id):
        return [subscription]

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(subscription), DummyTexts(), AsyncMock())

    assert '📱 ∞' in html_out
    assert '📱 0' not in html_out


async def test_builder_single_subscription_structure(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)

    now = datetime.now(UTC)
    subscription = _make_subscription(now)
    user = _make_user(subscription)

    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    # Имя экранировано, сырых тегов пользователя нет
    assert 'Егор &lt;script&gt;' in html_out
    assert '<script>' not in html_out
    # Структура: заголовок, блок подписки, баланс, футер
    assert html_out.startswith('<h4>')
    assert '<blockquote>' in html_out
    assert '<footer>' in html_out
    # Дата окончания — через tg-time с relative-форматом и unix конца подписки
    assert f'unix="{int(subscription.end_date.timestamp())}"' in html_out
    assert 'format="r"' in html_out
    # Прогресс-бар остатка дней
    assert '<code>[' in html_out
    # Баланс из format_price
    assert '1250' in html_out


async def test_builder_links_username_used_instead_of_name(monkeypatch):
    """Без имени full_name подставляет логин — показываем его ссылкой на профиль.

    skip_entity_detection=True гасит автоопределение @упоминаний, поэтому голый
    логин в шапке был бы мёртвым текстом.
    """
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)

    user = _make_user(None)
    user.first_name = None
    user.last_name = None
    user.username = 'durov'
    user.full_name = 'durov'

    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    assert html_out.startswith('<h4>👤 <a href="https://t.me/durov">@durov</a></h4>')


async def test_builder_keeps_plain_name_when_user_has_one(monkeypatch):
    """Имя есть — шапка остаётся обычным текстом, ссылка на логин не подставляется."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)

    user = _make_user(None)
    user.first_name = 'Егор'
    user.last_name = None
    user.username = 'durov'

    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    assert html_out.startswith('<h4>👤 Егор &lt;script&gt;</h4>')
    assert 't.me/durov' not in html_out


async def test_builder_survives_user_without_username_attribute(monkeypatch):
    """Шапка не должна падать на объекте без username — иначе меню молча уедет в классику.

    try_send_rich_main_menu ловит любое исключение сборки и возвращает False, так что
    AttributeError здесь стоил бы rich-меню без единой записи в логе о причине.
    """
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)

    user = _make_user(None)
    assert not hasattr(user, 'username')

    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    assert html_out.startswith('<h4>👤 Егор &lt;script&gt;</h4>')


async def test_builder_multi_tariff_table(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)

    now = datetime.now(UTC)
    active_sub = _make_subscription(now, tariff_name='Промо & Бонус')
    expired_sub = _make_subscription(now, status='expired', days_left=-3, tariff_name='Старый')

    async def fake_get_all(db, user_id):
        return [active_sub, expired_sub]

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    user = _make_user(active_sub)
    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    assert '<table bordered striped>' in html_out
    assert 'Промо &amp; Бонус' in html_out
    assert '🟢 Активна' in html_out
    assert '🔴 Истекла' in html_out
    # Даты обеих подписок — через tg-time
    assert html_out.count('<tg-time') >= 2


async def test_builder_without_subscription(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)

    user = _make_user(None)
    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    assert '❌ Отсутствует' in html_out
    assert '<footer>' in html_out


async def test_builder_hints_in_details_and_random_message_sanitized(monkeypatch):
    _patch_content_sources(
        monkeypatch,
        promo='⚡ Скидка 20%\n<code>[███░░░░░░░]</code>',
        random_message='Наш <b>канал</b> <span class="x">тут</span> <img src="logo.png"/>',
    )
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)

    user = _make_user(None)
    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    # Подсказки — в раскрытом details-блоке
    assert '<details open>' in html_out
    assert '⚡ Скидка 20%' in html_out
    # span/img вычищены из случайного сообщения, разрешённые inline-теги сохранены
    assert '<span' not in html_out
    assert '<img' not in html_out
    assert '<b>канал</b>' in html_out


async def test_builder_without_hints_has_no_details(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(None), DummyTexts(), AsyncMock())

    assert '<details' not in html_out


def test_input_rich_message_flags():
    rich = rich_menu._input_rich_message('<p>x</p>', 'fa')
    assert rich.is_rtl is True
    assert rich.skip_entity_detection is True

    assert rich_menu._input_rich_message('<p>x</p>', 'ru').is_rtl is None


async def test_try_send_disabled_by_setting(monkeypatch):
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_ENABLED', False, raising=False)
    bot = AsyncMock()

    sent = await rich_menu.try_send_rich_main_menu(bot, 1, _make_user(None), DummyTexts(), AsyncMock(), MagicMock())

    assert sent is False
    bot.send_rich_message.assert_not_awaited()


async def test_try_send_unsupported_server_marks_unavailable(monkeypatch):
    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    bot = AsyncMock()
    bot.send_rich_message.side_effect = TelegramNotFound(method=None, message='Not Found')

    sent = await rich_menu.try_send_rich_main_menu(bot, 1, _make_user(None), DummyTexts(), AsyncMock(), MagicMock())

    assert sent is False
    assert rich_menu.is_rich_menu_enabled() is False

    # Повторный вызов не трогает Bot API
    bot.send_rich_message.reset_mock()
    sent_again = await rich_menu.try_send_rich_main_menu(
        bot, 1, _make_user(None), DummyTexts(), AsyncMock(), MagicMock()
    )
    assert sent_again is False
    bot.send_rich_message.assert_not_awaited()


async def test_try_send_render_error_does_not_disable_rich(monkeypatch):
    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    bot = AsyncMock()
    bot.send_rich_message.side_effect = TelegramBadRequest(method=None, message="can't parse rich message")

    sent = await rich_menu.try_send_rich_main_menu(bot, 1, _make_user(None), DummyTexts(), AsyncMock(), MagicMock())

    assert sent is False
    # Разовая ошибка рендера не выключает rich-меню целиком
    assert rich_menu.is_rich_menu_enabled() is True


def _make_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='x', callback_data='y')]])


def _make_callback(*, text='menu', photo=None):
    message = MagicMock()
    message.text = text
    message.photo = photo
    message.rich_message = None
    message.message_id = 42
    message.chat = MagicMock(id=100)
    message.delete = AsyncMock()

    callback = MagicMock()
    callback.message = message
    callback.bot = AsyncMock()
    return callback


async def test_try_edit_text_message_uses_edit_message_text(monkeypatch):
    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    callback = _make_callback()
    keyboard = _make_keyboard()

    edited = await rich_menu.try_edit_rich_main_menu(callback, _make_user(None), DummyTexts(), AsyncMock(), keyboard)

    assert edited is True
    callback.bot.assert_awaited_once()
    method = callback.bot.await_args.args[0]
    assert isinstance(method, EditMessageText)
    assert method.chat_id == 100
    assert method.message_id == 42
    assert method.rich_message.html == '<p>menu</p>'
    assert method.reply_markup is keyboard
    callback.bot.send_rich_message.assert_not_awaited()


async def test_try_edit_photo_message_recreates_via_send(monkeypatch):
    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    callback = _make_callback(text=None, photo=[MagicMock()])

    edited = await rich_menu.try_edit_rich_main_menu(callback, _make_user(None), DummyTexts(), AsyncMock(), MagicMock())

    assert edited is True
    callback.message.delete.assert_awaited_once()
    callback.bot.send_rich_message.assert_awaited_once()
    assert callback.bot.send_rich_message.await_args.kwargs['chat_id'] == 100


async def test_try_edit_not_modified_is_success(monkeypatch):
    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    callback = _make_callback()
    callback.bot.side_effect = TelegramBadRequest(method=None, message='message is not modified')

    edited = await rich_menu.try_edit_rich_main_menu(
        callback, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert edited is True
    assert rich_menu.is_rich_menu_enabled() is True


async def test_try_edit_unsupported_on_edit_marks_unavailable(monkeypatch):
    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    callback = _make_callback()
    # Устаревший bot-api: editMessageText без text отвечает 'message text is empty'
    callback.bot.side_effect = TelegramBadRequest(method=None, message='Bad Request: message text is empty')

    edited = await rich_menu.try_edit_rich_main_menu(
        callback, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert edited is False
    assert rich_menu.is_rich_menu_enabled() is False


async def test_try_edit_build_failure_falls_back(monkeypatch):
    async def broken_build(user, texts, db):
        raise RuntimeError('boom')

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', broken_build)

    callback = _make_callback()

    edited = await rich_menu.try_edit_rich_main_menu(callback, _make_user(None), DummyTexts(), AsyncMock(), MagicMock())

    assert edited is False
    callback.bot.assert_not_awaited()


async def test_try_send_happy_path_sends_rich_message(monkeypatch):
    """Успешная отправка: реальный билдер (застабены только источники контента)."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)

    bot = AsyncMock()
    keyboard = _make_keyboard()

    sent = await rich_menu.try_send_rich_main_menu(bot, 100, _make_user(None), DummyTexts(), AsyncMock(), keyboard)

    assert sent is True
    bot.send_rich_message.assert_awaited_once()
    kwargs = bot.send_rich_message.await_args.kwargs
    assert kwargs['chat_id'] == 100
    assert kwargs['reply_markup'] is keyboard
    assert '<h4>' in kwargs['rich_message'].html
    assert '<footer>' in kwargs['rich_message'].html
    assert kwargs['rich_message'].skip_entity_detection is True


async def test_try_send_forbidden_is_handled_without_fallback(monkeypatch):
    """Бот заблокирован: True, чтобы классический рендер не долбил тот же чат."""

    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    bot = AsyncMock()
    bot.send_rich_message.side_effect = TelegramForbiddenError(method=None, message='bot was blocked by the user')

    sent = await rich_menu.try_send_rich_main_menu(bot, 1, _make_user(None), DummyTexts(), AsyncMock(), MagicMock())

    assert sent is True
    assert rich_menu.is_rich_menu_enabled() is True


async def test_try_edit_forbidden_is_handled_without_fallback(monkeypatch):
    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    callback = _make_callback()
    callback.bot.side_effect = TelegramForbiddenError(method=None, message='bot was blocked by the user')

    edited = await rich_menu.try_edit_rich_main_menu(
        callback, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert edited is True
    assert rich_menu.is_rich_menu_enabled() is True


async def test_try_edit_transient_edit_error_falls_back_without_disabling(monkeypatch):
    """'message to edit not found' — не признак старого сервера: rich остаётся включён,
    а рендер уходит классической цепочке фоллбеков."""

    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    callback = _make_callback()
    callback.bot.side_effect = TelegramBadRequest(method=None, message='Bad Request: message to edit not found')

    edited = await rich_menu.try_edit_rich_main_menu(
        callback, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert edited is False
    assert rich_menu.is_rich_menu_enabled() is True
    callback.bot.send_rich_message.assert_not_awaited()


async def test_try_edit_photo_delete_failure_falls_back_to_classic(monkeypatch):
    """deleteMessage запрещён для сообщений старше 48ч: rich не отправляется новым
    сообщением (иначе копились бы дубли меню) — классика отредактирует фото на месте."""

    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    callback = _make_callback(text=None, photo=[MagicMock()])
    callback.message.delete.side_effect = TelegramBadRequest(
        method=None, message="Bad Request: message can't be deleted"
    )

    edited = await rich_menu.try_edit_rich_main_menu(
        callback, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert edited is False
    callback.bot.send_rich_message.assert_not_awaited()
    assert rich_menu.is_rich_menu_enabled() is True


async def test_multi_tariff_table_is_fully_localized(monkeypatch):
    """Все строки таблицы идут через texts.t — маркер-стаб не должен оставить
    захардкоженной кириллицы (кроме fallback-даты в tg-time)."""

    class MarkerTexts:
        language = 'en'

        def t(self, key, default=None):
            return f'[{key}]'

        @staticmethod
        def format_traffic(gb, is_limit=True):
            return 'GB'

    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)

    now = datetime.now(UTC)
    subs = [
        _make_subscription(now, tariff_name='Plan-A'),
        SimpleNamespace(
            id=8,
            actual_status='active',
            is_trial=False,
            end_date=now + timedelta(days=5),
            start_date=now,
            tariff_id=None,
            tariff=None,  # тарифless-подписка использует локализованный fallback
            traffic_used_gb=0,
            traffic_limit_gb=0,
            device_limit=1,
        ),
    ]

    html_out = rich_menu._build_subscriptions_table(subs, MarkerTexts())

    assert '[MAIN_MENU_RICH_DAYS_LEFT]' in html_out
    assert '[MAIN_MENU_RICH_TARIFF_FALLBACK]' in html_out
    assert 'дн.' not in html_out
    assert 'Подписка' not in html_out


async def test_show_main_menu_prefers_rich_and_falls_back(monkeypatch):
    """Поведенческий тест ветвления show_main_menu: rich True — классика не зовётся,
    rich False — классика рисует меню."""
    import app.handlers.menu as menu_mod

    monkeypatch.setattr(menu_mod, 'has_subscription_checkout_draft', AsyncMock(return_value=False))
    monkeypatch.setattr(menu_mod, 'should_offer_checkout_resume', lambda *a, **k: False)
    monkeypatch.setattr(menu_mod.user_cart_service, 'has_user_cart', AsyncMock(return_value=False))
    monkeypatch.setattr(menu_mod.SupportSettingsService, 'is_moderator', lambda tid: False)
    monkeypatch.setattr(type(settings), 'is_admin', lambda self, tid: False)
    monkeypatch.setattr(type(settings), 'is_text_main_menu_mode', lambda self: True)
    keyboard = _make_keyboard()
    monkeypatch.setattr(menu_mod, 'get_main_menu_keyboard_async', AsyncMock(return_value=keyboard))
    fake_menu_text = AsyncMock(return_value='classic menu')
    monkeypatch.setattr(menu_mod, 'get_main_menu_text', fake_menu_text)
    classic_render = AsyncMock()
    monkeypatch.setattr(menu_mod, 'edit_or_answer_photo', classic_render)

    db_user = MagicMock()
    db_user.language = 'ru'
    db_user.subscriptions = []
    db_user.subscription = None
    db_user.balance_kopeks = 0
    db_user.has_had_paid_subscription = False
    db_user.telegram_id = 1

    callback = _make_callback()
    callback.answer = AsyncMock()
    db = AsyncMock()

    # rich отрисовался — классика не вызывается
    rich_render = AsyncMock(return_value=True)
    monkeypatch.setattr(menu_mod, 'try_edit_rich_main_menu', rich_render)
    await menu_mod.show_main_menu(callback, db_user, db)
    rich_render.assert_awaited_once()
    rich_args = rich_render.await_args.args
    assert rich_args[0] is callback
    assert rich_args[1] is db_user
    assert rich_args[3] is db
    assert rich_args[4] is keyboard
    classic_render.assert_not_awaited()
    fake_menu_text.assert_not_awaited()

    # rich не отрисовался — классика рисует меню
    monkeypatch.setattr(menu_mod, 'try_edit_rich_main_menu', AsyncMock(return_value=False))
    await menu_mod.show_main_menu(callback, db_user, db)
    classic_render.assert_awaited_once()
    assert classic_render.await_args.kwargs['caption'] == 'classic menu'
    assert classic_render.await_args.kwargs['keyboard'] is keyboard
    assert rich_menu.is_rich_menu_enabled() is True


@pytest.mark.parametrize('handler', ['show_main_menu', 'handle_back_to_menu'])
@pytest.mark.parametrize('scenario', ['failed_photo', 'failed_text', 'delete_denied', 'rich_disabled'])
async def test_classic_fallback_respects_original_photo(monkeypatch, tmp_path, handler, scenario):
    import app.handlers.menu as menu_mod
    from app.utils import photo_message

    url = 'https://cdn.example.org/banner.mp4'
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', url)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_ENABLED', scenario != 'rich_disabled')
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_INLINE_BUTTONS', True)
    monkeypatch.setattr(settings, 'ENABLE_LOGO_MODE', scenario != 'failed_text')
    logo = tmp_path / 'logo.png'
    logo.touch()
    monkeypatch.setattr(photo_message, 'LOGO_PATH', logo)
    monkeypatch.setattr(photo_message, 'get_logo_media', lambda: 'logo-id')
    content = rich_menu.render_rich_logo(url) + '<p>menu</p>'
    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', AsyncMock(return_value=content))
    keyboard = _make_keyboard()
    monkeypatch.setattr(menu_mod, 'build_main_menu_keyboard', AsyncMock(return_value=keyboard))
    monkeypatch.setattr(menu_mod, 'get_main_menu_text', AsyncMock(return_value='classic menu'))
    callback = _make_callback(text=None, photo=[MagicMock()])
    callback.answer = AsyncMock()
    message = callback.message
    message.caption = 'old menu'
    message.answer = AsyncMock()
    message.answer_photo = AsyncMock(return_value=None)
    message.edit_media = AsyncMock()
    message.edit_text = AsyncMock()
    if scenario == 'delete_denied':
        message.delete.side_effect = TelegramBadRequest(method=None, message="message can't be deleted")
    callback.bot.send_rich_message.side_effect = [
        TelegramBadRequest(method=None, message='VIDEO_INVALID'),
        TelegramBadRequest(method=None, message='cannot send'),
    ]

    user, db = _make_user(None), AsyncMock()
    if handler == 'show_main_menu':
        await menu_mod.show_main_menu(callback, user, db)
    else:
        await menu_mod.handle_back_to_menu(callback, AsyncMock(), user, db)

    callback.answer.assert_awaited_once_with()
    callback.bot.assert_not_awaited()
    message.edit_text.assert_not_awaited()
    assert message.delete.await_count == int(scenario != 'rich_disabled')
    if scenario in ('delete_denied', 'rich_disabled'):
        callback.bot.send_rich_message.assert_not_awaited()
        message.edit_media.assert_awaited_once()
        assert message.edit_media.await_args.kwargs['reply_markup'] is keyboard
        message.answer.assert_not_awaited()
        message.answer_photo.assert_not_awaited()
        return

    assert callback.bot.send_rich_message.await_count == 2
    message.edit_media.assert_not_awaited()
    if scenario == 'failed_photo':
        message.answer_photo.assert_awaited_once_with(
            photo='logo-id', caption='classic menu', reply_markup=keyboard, parse_mode='HTML'
        )
        message.answer.assert_not_awaited()
    else:
        message.answer.assert_awaited_once_with('classic menu', reply_markup=keyboard, parse_mode='HTML')
        message.answer_photo.assert_not_awaited()


async def test_expired_subscription_renew_link_in_cabinet_mode(monkeypatch):
    """Истёкшая подписка в cabinet-режиме получает ссылку «Продлить» в кабинет."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_cabinet_mode', lambda self: True)
    monkeypatch.setattr(
        rich_menu,
        'build_miniapp_startapp_url',
        lambda start_param: f'https://t.me/bot/cab?startapp={start_param}',
    )

    now = datetime.now(UTC)
    expired = _make_subscription(now, status='expired', days_left=-3)

    async def fake_get_all(db, user_id):
        return [expired]

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(expired), DummyTexts(), AsyncMock())

    assert '<a href="https://t.me/bot/cab?startapp=renew_7">🔄 Продлить</a>' in html_out


async def test_expired_subscription_no_renew_link_outside_cabinet_mode(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_cabinet_mode', lambda self: False)

    now = datetime.now(UTC)
    expired = _make_subscription(now, status='expired', days_left=-3)

    async def fake_get_all(db, user_id):
        return [expired]

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(expired), DummyTexts(), AsyncMock())

    assert 'startapp=renew_' not in html_out
    assert 'Продлить' not in html_out


async def test_single_mode_expired_renew_link(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_cabinet_mode', lambda self: True)
    monkeypatch.setattr(
        rich_menu,
        'build_miniapp_startapp_url',
        lambda start_param: f'https://t.me/bot/cab?startapp={start_param}',
    )

    now = datetime.now(UTC)
    expired = _make_subscription(now, status='expired', days_left=-3)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(expired), DummyTexts(), AsyncMock())

    assert 'startapp=renew_7' in html_out


async def test_usage_traffic_and_devices_displayed(monkeypatch):
    """Активная подписка показывает текущий трафик и лимит устройств."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)

    now = datetime.now(UTC)
    user = _make_user(_make_subscription(now))

    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    assert '📊 Трафик: 12.5 ГБ / 100 ГБ' in html_out
    assert '📱 Устройства: 3' in html_out


async def test_usage_row_in_multi_tariff_table(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)

    now = datetime.now(UTC)
    active = _make_subscription(now)

    async def fake_get_all(db, user_id):
        return [active]

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(active), DummyTexts(), AsyncMock())

    # Расход и кнопка подключения — в нижней colspan-строке ряда (узкая 4-я
    # колонка не влезала на мобильных: таблица уезжала за край экрана).
    assert '<td colspan="3">📊 12.5 ГБ / 100 ГБ · 📱 3 · ' in html_out
    assert '<td colspan="4"' not in html_out


async def test_send_passes_message_effect(monkeypatch):
    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_EFFECT_ID', '5046509860389126442', raising=False)

    bot = AsyncMock()
    sent = await rich_menu.try_send_rich_main_menu(
        bot, 1, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert sent is True
    assert bot.send_rich_message.await_args.kwargs['message_effect_id'] == '5046509860389126442'


async def test_rejected_effect_degrades_and_resends(monkeypatch):
    """Отклонённый эффект: повтор без него, эффект отключается до рестарта."""

    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_EFFECT_ID', '123', raising=False)

    bot = AsyncMock()

    def _reject_effect(**kwargs):
        if kwargs.get('message_effect_id'):
            raise TelegramBadRequest(method=None, message='Bad Request: wrong message effect identifier')
        return SimpleNamespace(message_id=77)

    bot.send_rich_message.side_effect = _reject_effect

    sent = await rich_menu.try_send_rich_main_menu(
        bot, 1, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert sent is True
    assert bot.send_rich_message.await_count == 2
    # Второй вызов — без эффекта; последующие отправки эффект не включают
    assert 'message_effect_id' not in bot.send_rich_message.await_args.kwargs

    bot.send_rich_message.reset_mock()
    bot.send_rich_message.side_effect = None
    await rich_menu.try_send_rich_main_menu(bot, 1, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard())
    assert bot.send_rich_message.await_args.kwargs['message_effect_id'] is None


async def test_logo_included_from_explicit_url(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', 'https://example.com/logo.png', raising=False)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(None), DummyTexts(), AsyncMock())

    assert html_out.startswith('<img src="https://example.com/logo.png"/>')


@pytest.mark.parametrize('bad_url', ['https:///lost.gif', 'https://[bad/v.mp4', 'https://a:bad/v.mp4', 'ftp://a/v.mp4'])
async def test_invalid_rich_logo_keeps_menu_and_hides_signed_url(monkeypatch, bad_url):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', bad_url + '?sig=private-query')
    log = MagicMock()
    monkeypatch.setattr(rich_menu, 'logger', log)
    assert rich_menu._resolve_rich_logo_url() == ''
    markup = await rich_menu.build_main_menu_rich_html(_make_user(None), DummyTexts(), AsyncMock())
    assert markup.startswith('<h4>')
    log.warning.assert_called_once()
    assert 'private-query' not in str(log.mock_calls)


def test_invalid_rich_logo_webhook_skips_local_file(monkeypatch, tmp_path):
    logo = tmp_path / 'logo.png'
    logo.write_bytes(b'png')
    monkeypatch.setattr(settings, 'LOGO_FILE', str(logo))
    monkeypatch.setattr(settings, 'WEBHOOK_URL', 'https://[invalid/webhook')

    assert rich_menu._resolve_rich_logo_url() == ''


async def test_logo_auto_url_from_webhook(monkeypatch, tmp_path):
    logo = tmp_path / 'logo.png'
    logo.write_bytes(b'png')
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', '', raising=False)
    monkeypatch.setattr(settings, 'WEBHOOK_URL', 'https://bot.example.com/webhook', raising=False)
    monkeypatch.setattr(settings, 'LOGO_FILE', str(logo), raising=False)

    assert rich_menu._resolve_rich_logo_url().startswith('https://bot.example.com/cabinet/branding/bot-logo?v=')

    # Файла нет — логотип не подставляется
    monkeypatch.setattr(settings, 'LOGO_FILE', str(tmp_path / 'missing.png'), raising=False)
    assert rich_menu._resolve_rich_logo_url() == ''


@pytest.mark.parametrize('flow', ['open', 'edit', 'replace'])
@pytest.mark.parametrize('inline', [True, False])
@pytest.mark.parametrize('concurrent', [False, True])
async def test_media_retry_keeps_buttons_and_does_not_delete_twice(monkeypatch, flow, inline, concurrent):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_INLINE_BUTTONS', inline)
    monkeypatch.setattr(settings, 'MAIN_MENU_LIVE_ENABLED', False)
    url = 'https://cdn.example.org/logo.mp4?sig=private-query'
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', url)
    log = MagicMock()
    monkeypatch.setattr(rich_menu, 'logger', log)
    callback = _make_callback(text=None, photo=[MagicMock()]) if flow == 'replace' else _make_callback()
    bot = callback.bot
    target = bot if flow == 'edit' else bot.send_rich_message

    def reject_first_attempt(*args, **kwargs):
        if target.await_count == 1:
            if concurrent:
                # Ответ на другой запрос уже отключил шапку, пока этот запрос был в пути.
                rich_menu._mark_logo_unavailable_once(TelegramBadRequest(method=None, message='VIDEO_INVALID'))
            raise TelegramBadRequest(method=None, message=f'Bad Request: VIDEO_INVALID {url}')
        return SimpleNamespace(message_id=77)

    target.side_effect = reject_first_attempt
    args = (_make_user(None), DummyTexts(), AsyncMock(), _make_keyboard())
    if flow == 'open':
        assert await rich_menu.try_send_rich_main_menu(bot, 100, *args)
    else:
        assert await rich_menu.try_edit_rich_main_menu(callback, *args)
    assert callback.message.delete.await_count == int(flow == 'replace')
    assert target.await_count == 2
    for attempt, call in enumerate(target.await_args_list):
        if flow == 'edit':
            method = call.args[0]
            assert method.message_id == 42
            rich, keyboard = method.rich_message, method.reply_markup
            bot.send_rich_message.assert_not_awaited()
        else:
            rich, keyboard = call.kwargs['rich_message'], call.kwargs['reply_markup']
        if attempt == 0:
            assert rich.media[0].media.media == url
        else:
            assert not rich.media and '<video' not in rich.html
        if inline:
            assert rich.html.count('data="y"') == 1
            if flow == 'edit':
                assert keyboard.inline_keyboard == []
            else:
                assert keyboard is None
        else:
            assert '<tg-button ' not in rich.html
            assert keyboard.inline_keyboard[0][0].callback_data == 'y'
    assert rich_menu.is_rich_menu_enabled()
    assert rich_menu._resolve_rich_logo_url() == ''
    log.warning.assert_called_once()
    assert 'private-query' not in str(log.mock_calls)


@pytest.mark.parametrize('flow', ['open', 'edit'])
async def test_unrelated_media_does_not_disable_menu_logo(monkeypatch, flow):
    url = 'https://cdn.example.org/logo.mp4'
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', url)
    content = '<video src="https://cdn.example.org/other.mp4"></video><h4>menu</h4>'
    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', AsyncMock(return_value=content))
    callback = _make_callback()
    target = callback.bot if flow == 'edit' else callback.bot.send_rich_message
    target.side_effect = TelegramBadRequest(method=None, message='VIDEO_INVALID')
    args = (_make_user(None), DummyTexts(), AsyncMock(), _make_keyboard())
    if flow == 'open':
        assert not await rich_menu.try_send_rich_main_menu(callback.bot, 100, *args)
    else:
        assert not await rich_menu.try_edit_rich_main_menu(callback, *args)
    target.assert_awaited_once()
    assert rich_menu._resolve_rich_logo_url() == url


@pytest.mark.parametrize('flow', ['open', 'edit', 'replace'])
@pytest.mark.parametrize('retry', [False, True])
async def test_media_retry_logs_exclude_signed_url_from_tracebacks(monkeypatch, flow, retry):
    import structlog
    from aiogram.exceptions import ClientDecodeError
    from structlog.testing import LogCapture

    from app.logging_config import _auto_capture_exc_info
    from app.logging_safety import render_safe_exception

    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    url = 'https://cdn.example.org/logo.mp4?sig=private-query'
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', url)
    capture = LogCapture()
    log = structlog.wrap_logger(MagicMock(), processors=[_auto_capture_exc_info, render_safe_exception, capture])
    monkeypatch.setattr(rich_menu, 'logger', log)
    callback = _make_callback(text=None, photo=[MagicMock()]) if flow == 'replace' else _make_callback()
    target = callback.bot if flow == 'edit' else callback.bot.send_rich_message
    args = (_make_user(None), DummyTexts(), AsyncMock(), _make_keyboard())
    if retry:
        # Ошибка повтора не должна унаследовать URL из контекста первого отказа.
        target.side_effect = [
            TelegramBadRequest(method=None, message=f'VIDEO_INVALID {url}'),
            TelegramBadRequest(method=None, message='cannot send'),
        ]
    else:
        target.side_effect = ClientDecodeError('bad response', ValueError('bad block'), {'url': url})
    if flow == 'open':
        assert not await rich_menu.try_send_rich_main_menu(callback.bot, 100, *args)
    else:
        assert not await rich_menu.try_edit_rich_main_menu(callback, *args)
    assert target.await_count == (2 if retry else 1)
    assert capture.entries
    assert 'private-query' not in str(capture.entries)


async def test_logo_fetch_failure_degrades_and_resends(monkeypatch):
    """Telegram не скачал логотип: единственный повтор без логотипа, флаг до рестарта."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', 'https://example.com/logo.png', raising=False)

    bot = AsyncMock()
    calls: list[str] = []

    def _reject_logo(**kwargs):
        calls.append(kwargs['rich_message'].html)
        if '<img' in kwargs['rich_message'].html:
            raise TelegramBadRequest(method=None, message='Bad Request: failed to get HTTP URL content')
        return SimpleNamespace(message_id=77)

    bot.send_rich_message.side_effect = _reject_logo

    sent = await rich_menu.try_send_rich_main_menu(
        bot, 1, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert sent is True
    assert len(calls) == 2
    assert '<img' in calls[0]
    assert '<img' not in calls[1]
    assert rich_menu.is_rich_menu_enabled() is True


@pytest.mark.parametrize('value', ['none', 'off', 'no', 'false', 'disabled', '-', 'NONE', ' None '])
async def test_logo_can_be_disabled_explicitly(monkeypatch, tmp_path, value):
    """Rich-меню должно работать вообще без логотипа.

    Пустая строка занята под авто-режим, поэтому при существующем LOGO_FILE
    шапку было не убрать: получаешь либо дефолтный логотип, либо ждёшь свой.
    """
    logo = tmp_path / 'logo.png'
    logo.write_bytes(b'png')
    monkeypatch.setattr(settings, 'WEBHOOK_URL', 'https://bot.example.com/webhook', raising=False)
    monkeypatch.setattr(settings, 'LOGO_FILE', str(logo), raising=False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', value, raising=False)

    assert rich_menu._resolve_rich_logo_url() == ''

    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    html_out = await rich_menu.build_main_menu_rich_html(_make_user(None), DummyTexts(), AsyncMock())

    assert '<img' not in html_out
    assert html_out.startswith('<h4>')  # меню собралось, просто без шапки


async def test_non_http_logo_value_disables_logo_instead_of_breaking_menu(monkeypatch, tmp_path):
    """«Подставлю не-картинку, чтобы не грузилась» не должно ронять rich в классику."""
    logo = tmp_path / 'logo.png'
    logo.write_bytes(b'png')
    monkeypatch.setattr(settings, 'WEBHOOK_URL', 'https://bot.example.com/webhook', raising=False)
    monkeypatch.setattr(settings, 'LOGO_FILE', str(logo), raising=False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', 'ftp://example.com/x', raising=False)

    assert rich_menu._resolve_rich_logo_url() == ''
    # к Telegram за такой картинкой даже не ходим — флаг недоступности не взводится
    assert rich_menu._logo_unavailable is False


async def test_unknown_send_error_retries_without_logo(monkeypatch):
    """Незнакомая ошибка при наличии логотипа — повтор без него, а не уход в классику.

    Список медиа-маркеров заведомо неполон (у rich-сообщений свои коды), и
    раньше любой неопознанный отказ означал «бот выглядит не-рич».
    """
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', 'https://example.com/page.html', raising=False)

    log = MagicMock()
    monkeypatch.setattr(rich_menu, 'logger', log)
    bot = AsyncMock()
    calls: list[str] = []

    def _reject_logo(**kwargs):
        calls.append(kwargs['rich_message'].html)
        if '<img' in kwargs['rich_message'].html:
            # текст, которого нет в _MEDIA_FETCH_ERROR_MARKERS
            raise TelegramBadRequest(method=None, message='Bad Request: RICH_MESSAGE_UNKNOWN_ERROR')
        return SimpleNamespace(message_id=77)

    bot.send_rich_message.side_effect = _reject_logo

    sent = await rich_menu.try_send_rich_main_menu(
        bot, 1, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert sent is True, 'меню ушло в классику вместо повтора без логотипа'
    assert len(calls) == 2
    log.warning.assert_called_once()
    assert '<img' in calls[0]
    assert '<img' not in calls[1]
    assert rich_menu.is_rich_menu_enabled() is True


async def test_unknown_send_error_without_logo_falls_back_to_classic(monkeypatch):
    """Без логотипа повторять нечем — незнакомая ошибка честно уходит в классику."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', 'none', raising=False)

    bot = AsyncMock()
    bot.send_rich_message.side_effect = TelegramBadRequest(method=None, message='Bad Request: something else')

    sent = await rich_menu.try_send_rich_main_menu(
        bot, 1, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert sent is False
    assert bot.send_rich_message.await_count == 1


async def test_connect_link_for_active_subscription_in_table(monkeypatch):
    """Активная строка таблицы получает «кнопку» подключения — ссылку на subscription_url."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)

    now = datetime.now(UTC)
    active = _make_subscription(now)

    async def fake_get_all(db, user_id):
        return [active]

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(active), DummyTexts(), AsyncMock())

    assert '<a href="https://sub.example.com/u/abc"><b>⚡ Подключить</b></a>' in html_out


async def test_connect_link_hidden_when_subscription_link_hidden(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'should_hide_subscription_link', lambda self: True)

    now = datetime.now(UTC)
    active = _make_subscription(now)

    async def fake_get_all(db, user_id):
        return [active]

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(active), DummyTexts(), AsyncMock())

    assert 'Подключить' not in html_out
    assert 'sub.example.com' not in html_out


async def test_connect_link_uses_happ_redirect_in_happ_mode(monkeypatch):
    """В happ-режиме подключение идёт через https-обёртку редиректа, не через сырую happ://."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_happ_cryptolink_mode', lambda self: True)
    monkeypatch.setattr(
        rich_menu,
        'get_happ_cryptolink_redirect_link',
        lambda link: f'https://redirect.example.com/?l={link}' if link else None,
    )

    now = datetime.now(UTC)
    sub = _make_subscription(now)
    sub.subscription_crypto_link = 'happ://crypt4/xyz'

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(sub), DummyTexts(), AsyncMock())

    assert 'https://redirect.example.com/?l=happ://crypt4/xyz' in html_out
    assert 'href="happ://' not in html_out


async def test_trial_offer_free_deeplink(monkeypatch):
    """Новый юзер без триала: ссылка t.me/<bot>?start=trial (бесплатный триал)."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_trial_paid_activation_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'get_bot_username', lambda self: 'testbot')
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 3, raising=False)
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'none', raising=False)

    user = _make_user(None, trial_used=False)
    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    assert '<a href="https://t.me/testbot?start=trial"><b>🚀 Активировать триал</b></a>' in html_out


async def test_trial_offer_paid_opens_miniapp(monkeypatch):
    """Платный триал: ссылка ведёт на оплату в миниапп (startapp=trial), не на диплинк."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_trial_paid_activation_enabled', lambda self: True)
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 3, raising=False)
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'none', raising=False)
    monkeypatch.setattr(
        rich_menu,
        'build_miniapp_startapp_url',
        lambda start_param: f'https://t.me/bot/cab?startapp={start_param}',
    )

    user = _make_user(None, trial_used=False)
    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    assert 'https://t.me/bot/cab?startapp=trial' in html_out
    assert 'start=trial' not in html_out.replace('startapp=trial', '')


async def test_trial_offer_absent_when_trial_used(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 3, raising=False)

    user = _make_user(None, trial_used=True)
    html_out = await rich_menu.build_main_menu_rich_html(user, DummyTexts(), AsyncMock())

    assert 'Активировать триал' not in html_out


async def test_multiple_subscriptions_collapse_into_details(monkeypatch):
    """При >1 подписки таблица сворачивается в details со счётчиком в summary."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)

    now = datetime.now(UTC)
    subs = [_make_subscription(now), _make_subscription(now, status='expired', days_left=-3)]

    async def fake_get_all(db, user_id):
        return subs

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(subs[0]), DummyTexts(), AsyncMock())

    assert '<details><summary><b>📱 Подписки (2)</b></summary>' in html_out
    assert '<table bordered striped>' in html_out
    # Заголовок не дублируется: summary заменяет h6
    assert '<h6>' not in html_out


async def test_single_multi_tariff_subscription_stays_expanded(monkeypatch):
    """Одна подписка — обычный заголовок и таблица без сворачивания."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)

    now = datetime.now(UTC)
    sub = _make_subscription(now)

    async def fake_get_all(db, user_id):
        return [sub]

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(sub), DummyTexts(), AsyncMock())

    assert '<h6>📱 Подписки</h6>' in html_out
    assert '<details><summary>' not in html_out


async def test_collapsible_disabled_keeps_plain_table(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_SUBSCRIPTIONS_COLLAPSIBLE', False, raising=False)

    now = datetime.now(UTC)
    subs = [_make_subscription(now), _make_subscription(now)]

    async def fake_get_all(db, user_id):
        return subs

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(subs[0]), DummyTexts(), AsyncMock())

    assert '<h6>📱 Подписки</h6>' in html_out
    assert '<details><summary>' not in html_out


def test_collapsible_flag_default_is_enabled():
    assert Settings.model_fields['MAIN_MENU_RICH_SUBSCRIPTIONS_COLLAPSIBLE'].default is True


def test_tg_time_beyond_telegram_date_limit_falls_back_to_text():
    """Telegram принимает дату сущности только до «сейчас + 1098 дней»
    (core.telegram.org/api/entities). Дальше сервер отвечает RICH_MESSAGE_DATE_INVALID
    и роняет ВСЁ rich-сообщение, поэтому вместо тега оставляем fallback-текст.

    Даты берём относительными: абсолютные протухали бы вместе с лимитом.
    """
    now = datetime.now(UTC)

    soon = rich_menu._tg_time(now + timedelta(days=30), 'd', 'через месяц')
    assert soon.startswith('<tg-time unix="')

    near_limit = rich_menu._tg_time(now + timedelta(days=1000), 'd', 'почти предел')
    assert near_limit.startswith('<tg-time unix="')

    # Чуть больше 3 лет — уже за лимитом Telegram, хотя в 32-битный unix влезает.
    # Ровно этот случай ломал меню: старая проверка пропускала всё до 2038 года.
    beyond = rich_menu._tg_time(now + timedelta(days=1100), 'd', '01.01.2030')
    assert beyond == '01.01.2030'

    int32_max = rich_menu._tg_time(datetime.fromtimestamp(2**31 - 1, UTC), 'd', 'граница')
    assert int32_max == 'граница'

    too_early = rich_menu._tg_time(datetime(1969, 12, 31, tzinfo=UTC), 'd', '31.12.1969')
    assert too_early == '31.12.1969'

    # Fallback-текст экранируется так же, как внутри tg-time
    escaped = rich_menu._tg_time(now + timedelta(days=5000), 'd', 'a<b>&c')
    assert escaped == 'a&lt;b&gt;&amp;c'


def test_strip_tg_time_keeps_inner_text():
    """Страховка: снимаем теги дат, но текст внутри остаётся."""
    source = '<p>до <tg-time unix="123" format="d">31.12.2029</tg-time> ещё далеко</p>'

    assert rich_menu._strip_tg_time(source) == '<p>до 31.12.2029 ещё далеко</p>'
    # Несколько тегов и переносы внутри
    many = '<tg-time unix="1" format="r">a</tg-time>|<tg-time unix="2" format="d">b\nc</tg-time>'
    assert rich_menu._strip_tg_time(many) == 'a|b\nc'
    # Остальная разметка не страдает
    assert rich_menu._strip_tg_time('<b>без дат</b>') == '<b>без дат</b>'


def test_is_rich_date_error_matches_server_code():
    from aiogram.exceptions import TelegramBadRequest

    date_error = TelegramBadRequest(method=None, message='Bad Request: RICH_MESSAGE_DATE_INVALID')
    other_error = TelegramBadRequest(method=None, message='Bad Request: MESSAGE_TOO_LONG')

    assert rich_menu._is_rich_date_error(date_error) is True
    assert rich_menu._is_rich_date_error(other_error) is False


async def test_send_retries_without_tg_time_on_date_error():
    """Одна отвергнутая дата не должна ронять меню целиком в классику."""
    from aiogram.exceptions import TelegramBadRequest

    calls: list[str] = []

    async def fake_send(*, chat_id, rich_message, reply_markup=None, message_effect_id=None):
        calls.append(rich_message.html)
        if len(calls) == 1:
            raise TelegramBadRequest(method=None, message='Bad Request: RICH_MESSAGE_DATE_INVALID')

    bot = SimpleNamespace(send_rich_message=fake_send)
    rich_html = '<p><tg-time unix="99999999999" format="d">01.01.2099</tg-time></p>'

    await rich_menu._send_rich_menu(bot, 1, rich_html, None, 'ru')

    assert len(calls) == 2, 'должен быть ровно один повтор'
    assert '<tg-time' in calls[0]
    assert '<tg-time' not in calls[1]
    assert '01.01.2099' in calls[1], 'текст даты должен остаться'


@pytest.mark.parametrize('flow', ['open', 'edit', 'replace'])
@pytest.mark.parametrize('inline', [True, False])
async def test_date_then_media_retry_preserves_stripped_menu(monkeypatch, flow, inline):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_INLINE_BUTTONS', inline)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_EFFECT_ID', '123')
    remember = AsyncMock()
    monkeypatch.setattr(rich_menu, 'remember_live_menu', remember)
    # Имя файла не должно маскировать ошибку медиа под отказ эффекта.
    url = 'https://cdn.example.org/effects.mp4?sig=private-query'
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', url)
    log = MagicMock()
    monkeypatch.setattr(rich_menu, 'logger', log)
    callback = _make_callback(text=None, photo=[MagicMock()]) if flow == 'replace' else _make_callback()
    target = callback.bot if flow == 'edit' else callback.bot.send_rich_message
    target.side_effect = [
        TelegramBadRequest(method=None, message=f'RICH_MESSAGE_DATE_INVALID {url}'),
        TelegramBadRequest(method=None, message=f'VIDEO_INVALID {url}'),
        SimpleNamespace(message_id=77),
    ]
    user = _make_user(_make_subscription(datetime.now(UTC)))
    keyboard = _make_keyboard()
    texts = DummyTexts()
    args = (user, texts, AsyncMock(), keyboard)
    if flow == 'open':
        assert await rich_menu.try_send_rich_main_menu(callback.bot, 100, *args)
    else:
        assert await rich_menu.try_edit_rich_main_menu(callback, *args)
    assert callback.message.delete.await_count == int(flow == 'replace')
    remember.assert_awaited_once_with(100, 42 if flow == 'edit' else 77, user, texts)
    assert target.await_count == 3
    for attempt, call in enumerate(target.await_args_list):
        if flow == 'edit':
            method = call.args[0]
            assert method.message_id == 42
            rich, markup = method.rich_message, method.reply_markup
            callback.bot.send_rich_message.assert_not_awaited()
        else:
            rich, markup = call.kwargs['rich_message'], call.kwargs['reply_markup']
            assert call.kwargs['message_effect_id'] == '123'
        assert ('<tg-time' in rich.html) == (attempt == 0)
        assert bool(rich.media) == (attempt < 2)
        assert rich.html.count('data="y"') == int(inline)
        if not inline:
            assert markup == keyboard
        elif flow == 'edit':
            assert markup.inline_keyboard == []
        else:
            assert markup is None
    assert rich_menu._resolve_rich_logo_url() == ''
    assert rich_menu.is_rich_menu_enabled()
    assert 'private-query' not in str(log.mock_calls)


@pytest.mark.parametrize('failure', ['network', 'decode', 'date'])
async def test_edit_date_retry_failure_returns_false_and_hides_signed_url(monkeypatch, failure):
    from aiogram.exceptions import ClientDecodeError, TelegramNetworkError

    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    url = 'https://cdn.example.org/banner.mp4?sig=private-query'
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_LOGO_URL', url)
    log = MagicMock()
    monkeypatch.setattr(rich_menu, 'logger', log)
    callback = _make_callback()
    callback.bot.side_effect = [
        TelegramBadRequest(method=None, message=f'RICH_MESSAGE_DATE_INVALID {url}'),
        {
            'network': TelegramNetworkError(method=None, message=url),
            'decode': ClientDecodeError('bad response', ValueError('bad block'), {'url': url}),
            'date': TelegramBadRequest(method=None, message=f'RICH_MESSAGE_DATE_INVALID {url}'),
        }[failure],
    ]
    user = _make_user(_make_subscription(datetime.now(UTC)))
    assert not await rich_menu.try_edit_rich_main_menu(callback, user, DummyTexts(), AsyncMock(), _make_keyboard())
    assert callback.bot.await_count == 2
    assert rich_menu._resolve_rich_logo_url() == url
    assert 'private-query' not in str(log.mock_calls)


def test_tg_time_keeps_past_dates():
    """Новый лимит не должен задеть обычную истёкшую подписку."""
    past = rich_menu._tg_time(datetime.now(UTC) - timedelta(days=30), 'd', 'месяц назад')
    assert past.startswith('<tg-time unix="')


def test_tg_time_survives_extreme_datetimes():
    """datetime.max/min: timestamp() на них падает на части платформ — не роняем меню."""
    assert rich_menu._tg_time(datetime.max.replace(tzinfo=UTC), 'd', 'макс') == 'макс'
    assert rich_menu._tg_time(datetime.min.replace(tzinfo=UTC), 'd', 'мин') == 'мин'


async def test_far_future_end_date_in_table_renders_without_tg_time(monkeypatch):
    """«Вечная» подписка (например, импорт из панели с датой 2099) не роняет
    rich-меню: дата в таблице — обычным текстом без tg-time."""
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)

    now = datetime.now(UTC)
    eternal = _make_subscription(now)
    eternal.end_date = datetime(2099, 12, 31, 12, 0, tzinfo=UTC)

    async def fake_get_all(db, user_id):
        return [eternal]

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(eternal), DummyTexts(), AsyncMock())

    assert '<tg-time' not in html_out
    assert '2099' in html_out
    assert '🟢 Активна' in html_out


async def test_multi_year_subscription_renders_without_tg_time(monkeypatch):
    """Репорт из поддержки: у юзера подписка на несколько лет вперёд, и /start
    отдавал RICH_MESSAGE_DATE_INVALID — меню не отправлялось совсем.

    Дата влезает в 32-битный unix (старая проверка её пропускала), но выходит за
    лимит Telegram «сейчас + 1098 дней».
    """
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)

    now = datetime.now(UTC)
    long_sub = _make_subscription(now)
    long_sub.end_date = now + timedelta(days=4 * 365)

    async def fake_get_all(db, user_id):
        return [long_sub]

    monkeypatch.setattr(rich_menu, 'get_all_subscriptions_by_user_id', fake_get_all)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(long_sub), DummyTexts(), AsyncMock())

    assert '<tg-time' not in html_out
    assert '🟢 Активна' in html_out


async def test_far_future_end_date_in_single_block_renders_without_tg_time(monkeypatch):
    _patch_content_sources(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)

    now = datetime.now(UTC)
    eternal = _make_subscription(now)
    eternal.end_date = datetime(2099, 12, 31, 12, 0, tzinfo=UTC)

    html_out = await rich_menu.build_main_menu_rich_html(_make_user(eternal), DummyTexts(), AsyncMock())

    assert '<tg-time' not in html_out
    # Строка «истекает …» осталась — с текстом остатка дней вместо tg-time
    assert 'осталось' in html_out


async def test_try_send_decode_error_falls_back_to_classic(monkeypatch):
    """ClientDecodeError не наследуется от TelegramAPIError и пролетал мимо всех except.

    Свежий сервер может вернуть тип rich-блока, которого установленная aiogram ещё не
    знает: строгий discriminated union RichBlock отвергает его при разборе ОТВЕТА.
    Сообщение при этом уже доставлено, а хендлер падал — пользователь не видел ни
    rich-меню, ни классического фоллбека, и флаг недоступности не взводился.
    """
    from aiogram.exceptions import ClientDecodeError

    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    bot = AsyncMock()
    bot.send_rich_message.side_effect = ClientDecodeError('Failed to decode object', ValueError('unknown block'), '{}')

    sent = await rich_menu.try_send_rich_main_menu(bot, 1, _make_user(None), DummyTexts(), AsyncMock(), MagicMock())

    assert sent is False
    # Ошибка разбора ответа — не признак «сервер не умеет rich», rich остаётся включённым.
    assert rich_menu.is_rich_menu_enabled() is True


async def test_try_edit_decode_error_falls_back_to_classic(monkeypatch):
    from aiogram.exceptions import ClientDecodeError

    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)

    callback = _make_callback()
    callback.bot.side_effect = ClientDecodeError('Failed to decode object', ValueError('unknown block'), '{}')

    edited = await rich_menu.try_edit_rich_main_menu(
        callback, _make_user(None), DummyTexts(), AsyncMock(), _make_keyboard()
    )

    assert edited is False


async def test_inline_buttons_setting_moves_keyboard_into_canvas(monkeypatch):
    """Bot API 10.3: кнопки уезжают в полотно, клавиатуры под сообщением не остаётся."""

    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_INLINE_BUTTONS', True, raising=False)

    bot = AsyncMock()
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text='Подписка', callback_data='menu_subscription')]]
    )

    sent = await rich_menu.try_send_rich_main_menu(bot, 1, _make_user(None), DummyTexts(), AsyncMock(), keyboard)

    assert sent is True
    kwargs = bot.send_rich_message.await_args.kwargs
    assert '<tg-button type="callback_data" data="menu_subscription">' in kwargs['rich_message'].html
    # Дублировать кнопки незачем: либо внутри, либо под сообщением.
    assert kwargs['reply_markup'] is None


async def test_inline_buttons_setting_off_keeps_classic_keyboard(monkeypatch):
    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_INLINE_BUTTONS', False, raising=False)

    bot = AsyncMock()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='a', callback_data='a')]])

    await rich_menu.try_send_rich_main_menu(bot, 1, _make_user(None), DummyTexts(), AsyncMock(), keyboard)

    kwargs = bot.send_rich_message.await_args.kwargs
    assert '<tg-button' not in kwargs['rich_message'].html
    assert kwargs['reply_markup'] is keyboard


async def test_unmovable_button_keeps_keyboard_outside(monkeypatch):
    """Если перенести можно не всё — клавиатура остаётся под сообщением целиком."""

    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_INLINE_BUTTONS', True, raising=False)

    bot = AsyncMock()
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text='ok', callback_data='ok')],
            [InlineKeyboardButton(text='Оплатить', pay=True)],
        ]
    )

    await rich_menu.try_send_rich_main_menu(bot, 1, _make_user(None), DummyTexts(), AsyncMock(), keyboard)

    kwargs = bot.send_rich_message.await_args.kwargs
    assert '<tg-button' not in kwargs['rich_message'].html
    assert kwargs['reply_markup'] is keyboard


async def test_edit_clears_old_keyboard_when_buttons_move_inside(monkeypatch):
    """У editMessageText отсутствующий reply_markup означает «не трогать».

    Без явной пустой клавиатуры прежние кнопки остались бы висеть рядом с новыми,
    перенесёнными в полотно.
    """

    async def fake_build(user, texts, db):
        return '<p>menu</p>'

    monkeypatch.setattr(rich_menu, 'build_main_menu_rich_html', fake_build)
    monkeypatch.setattr(settings, 'MAIN_MENU_RICH_INLINE_BUTTONS', True, raising=False)

    callback = _make_callback()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='a', callback_data='a')]])

    edited = await rich_menu.try_edit_rich_main_menu(callback, _make_user(None), DummyTexts(), AsyncMock(), keyboard)

    assert edited is True
    request = callback.bot.await_args.args[0]
    assert '<tg-button' in request.rich_message.html
    assert request.reply_markup is not None
    assert request.reply_markup.inline_keyboard == []


@pytest.mark.parametrize('hidden', [False, True])
@pytest.mark.parametrize('crypto', [None, 'happ://crypt4/local-test-payload'])
def test_happ_connect_without_redirect_never_falls_back_to_raw_url(monkeypatch, hidden, crypto):
    monkeypatch.setattr(settings, 'CONNECT_BUTTON_MODE', 'happ_cryptolink')
    monkeypatch.setattr(settings, 'HIDE_SUBSCRIPTION_LINK', hidden)
    monkeypatch.setattr(settings, 'HAPP_CRYPTOLINK_REDIRECT_TEMPLATE', '')
    sub = _make_subscription(datetime.now(UTC))
    sub.subscription_crypto_link = crypto
    assert rich_menu._connect_link(sub, DummyTexts()) == ''


@pytest.mark.parametrize('hidden', [False, True])
def test_happ_connect_with_real_redirect_contains_crypto_only(monkeypatch, hidden):
    monkeypatch.setattr(settings, 'CONNECT_BUTTON_MODE', 'happ_cryptolink')
    monkeypatch.setattr(settings, 'HIDE_SUBSCRIPTION_LINK', hidden)
    monkeypatch.setattr(settings, 'HAPP_CRYPTOLINK_REDIRECT_TEMPLATE', 'https://redirect.example/?link={link}')
    sub = _make_subscription(datetime.now(UTC))
    sub.subscription_crypto_link = 'happ://crypt4/local-test-payload'
    result = rich_menu._connect_link(sub, DummyTexts())
    assert 'https://redirect.example/?link=happ%3A%2F%2Fcrypt4%2Flocal-test-payload' in result
    assert sub.subscription_url not in result
