"""Поиск панельного аккаунта: один порядок ключей на все точки записи.

До консолидации полный порядок был только в сервисе подписок; массовая
синхронизация и кабинет искали короче и в тех же ситуациях заводили в панели
дубль рядом с живым оплаченным аккаунтом.

Порядок — по убыванию точности: числовой id → shortUuid → telegram → email.
Неточные ключи отдают список, из которого без дополнительной проверки берётся
первый попавшийся, поэтому точные обязаны идти раньше.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.external.remnawave_api import RemnaWaveInvalidUserIdError, RemnaWaveTransientError
from app.services.panel_sync import resolve_panel_identity


def _api(**overrides):
    api = AsyncMock()
    api.get_user_by_id.return_value = None
    api.get_user_by_short_uuid.return_value = None
    api.find_users_by_telegram_id.return_value = []
    api.find_users_by_email.return_value = []
    for key, value in overrides.items():
        getattr(api, key).return_value = value
    return api


def _user(**kw):
    base = dict(
        id=1,
        telegram_id=555,
        email='u@example.com',
        email_verified=True,
        email_verification_source='cabinet',
        remnawave_id=None,
        status='active',
        full_name='U',
        username=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _sub(**kw):
    base = dict(id=101, remnawave_id=None, remnawave_short_uuid='abc123', remnawave_short_id='ab12cd')
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_exact_subscription_id_wins_in_multi_tariff():
    api = _api(get_user_by_id=SimpleNamespace(id=42, username='u_ab12cd'))

    identity = await resolve_panel_identity(api, _user(), _sub(remnawave_id=42), multi_tariff=True)

    assert identity.user_id == 42
    assert identity.source == 'subscription'
    api.find_users_by_telegram_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_tariff_uses_the_user_level_id():
    api = _api(get_user_by_id=SimpleNamespace(id=7, username='u'))

    identity = await resolve_panel_identity(api, _user(remnawave_id=7), _sub(), multi_tariff=False)

    assert identity.user_id == 7
    assert identity.source == 'user'


@pytest.mark.asyncio
async def test_stale_id_is_not_trusted_and_search_continues():
    """Панель ответила 404 на записанный id — связь протухла, ищем дальше."""
    api = _api(get_user_by_short_uuid=SimpleNamespace(id=55, username='u_ab12cd'))

    identity = await resolve_panel_identity(api, _user(), _sub(remnawave_id=42), multi_tariff=True)

    assert identity.user_id == 55
    assert identity.source == 'short_uuid'


@pytest.mark.asyncio
async def test_short_uuid_is_checked_before_telegram():
    """У человека может быть несколько аккаунтов — неточный ключ берёт первый попавшийся."""
    api = _api(
        get_user_by_short_uuid=SimpleNamespace(id=77, username='u_ab12cd'),
        find_users_by_telegram_id=[SimpleNamespace(id=99, username='u_other')],
    )

    identity = await resolve_panel_identity(api, _user(), _sub(), multi_tariff=False)

    assert identity.user_id == 77


@pytest.mark.asyncio
async def test_email_is_the_last_resort():
    api = _api(find_users_by_email=[SimpleNamespace(id=13, username='u')])

    identity = await resolve_panel_identity(api, _user(), _sub(), multi_tariff=False)

    assert identity.user_id == 13
    assert identity.source == 'email'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('email_verified', 'source'),
    [
        (True, None),  # регистрация при выключенной верификации, гостевая покупка
        (True, 'oauth_vk'),
        (True, 'oauth_yandex'),
        (False, None),  # письмо отправлено, но не подтверждено
        (False, 'cabinet'),
    ],
)
async def test_unconfirmed_email_does_not_pick_a_panel_account(email_verified, source):
    """Аккаунт панели с этой почтой достаётся только тому, кто подтвердил адрес."""
    api = _api(find_users_by_email=[SimpleNamespace(id=13, username='u')])
    user = _user(telegram_id=None, email_verified=email_verified, email_verification_source=source)

    identity = await resolve_panel_identity(api, user, _sub(remnawave_short_uuid=None), multi_tariff=False)

    assert identity.panel_user is None
    assert identity.user_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize('source', [None, 'guest_purchase', 'oauth_vk'])
async def test_unconfirmed_email_still_finds_the_account_the_bot_created_for_this_user(source):
    """Ответ панели на создание потерялся: свой аккаунт опознаётся по имени, которое даёт ему бот.

    Имя детерминировано (в нём id пользователя бота), поэтому чужой аккаунт с той же
    почтой ему не соответствует.
    """
    own = SimpleNamespace(id=31, username='user_email_u_1')
    stranger = SimpleNamespace(id=13, username='someone_else')
    api = _api(find_users_by_email=[stranger, own])
    user = _user(telegram_id=None, email_verification_source=source)

    identity = await resolve_panel_identity(api, user, _sub(remnawave_short_uuid=None), multi_tariff=False)

    assert identity.user_id == 31
    assert identity.source == 'email'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('template', 'user_kw', 'panel_username', 'found'),
    [
        ('{full_name}', {'full_name': 'Ivan Petrov'}, 'Ivan_Petrov', False),
        ('{username_clean}', {'telegram_id': 777000, 'username': 'ivanov_vpn'}, 'ivanov_vpn', False),
        ('vpn_{email}', {}, 'vpn_u', False),
        ('{full_name}{user_id}', {'id': 5, 'full_name': 'alice1'}, 'alice15', False),
        ('user_{telegram_id}', {'telegram_id': 777000}, 'user_777000', True),
        ('{username_clean}_{identifier}', {'telegram_id': 777000, 'username': 'ivan'}, 'ivan_777000', True),
        ('{full_name}_{user_id}', {'id': 5, 'full_name': 'alice'}, 'alice_5', True),
    ],
    ids=['full-name', 'telegram-username', 'email', 'id-glued-to-name', 'default', 'identifier', 'separated-id'],
)
async def test_unconfirmed_email_trusts_the_account_name_only_with_a_bot_issued_id(
    monkeypatch, template, user_kw, panel_username, found
):
    """Имя, собранное из того, что задаёт сам пользователь, своего аккаунта не доказывает."""
    monkeypatch.setattr(settings, 'REMNAWAVE_USER_USERNAME_TEMPLATE', template, raising=False)
    api = _api(find_users_by_email=[SimpleNamespace(id=13, username=panel_username)])
    user = _user(**{'telegram_id': None, 'email_verification_source': None, **user_kw})

    identity = await resolve_panel_identity(api, user, _sub(remnawave_short_uuid=None), multi_tariff=False)

    assert (identity.user_id == 13) is found


@pytest.mark.asyncio
async def test_unconfirmed_email_in_multi_tariff_picks_only_by_subscription_suffix():
    """В мультитарифе аккаунт выбирается по суффиксу подписки в имени — это и есть свой аккаунт."""
    stranger = SimpleNamespace(id=13, username='victim')
    own = SimpleNamespace(id=31, username='user_email_u_1_ab12cd')
    user = _user(telegram_id=None, email_verification_source=None)

    no_match = await resolve_panel_identity(
        _api(find_users_by_email=[stranger]), user, _sub(remnawave_short_uuid=None), multi_tariff=True
    )
    found = await resolve_panel_identity(
        _api(find_users_by_email=[stranger, own]), user, _sub(remnawave_short_uuid=None), multi_tariff=True
    )

    assert no_match.panel_user is None
    assert found.user_id == 31


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['cabinet', 'oauth_google', 'oauth_discord', 'admin_override'])
async def test_confirmed_email_still_finds_the_panel_account(source):
    api = _api(find_users_by_email=[SimpleNamespace(id=13, username='u')])
    user = _user(telegram_id=None, email_verification_source=source)

    identity = await resolve_panel_identity(api, user, _sub(remnawave_short_uuid=None), multi_tariff=False)

    assert identity.user_id == 13
    assert identity.source == 'email'


@pytest.mark.asyncio
async def test_transient_error_on_short_uuid_forbids_guessing():
    """Точный ключ остался непроверенным: создавать нового нельзя, честно падаем."""
    api = _api()
    api.get_user_by_short_uuid.side_effect = RemnaWaveTransientError('panel is down')

    with pytest.raises(RemnaWaveTransientError):
        await resolve_panel_identity(api, _user(), _sub(), multi_tariff=False)


@pytest.mark.asyncio
async def test_transient_error_on_short_uuid_is_forgiven_when_another_key_identifies():
    """Если опознали по telegram — падать не из-за чего."""
    api = _api(find_users_by_telegram_id=[SimpleNamespace(id=21, username='u')])
    api.get_user_by_short_uuid.side_effect = RemnaWaveTransientError('panel is down')

    identity = await resolve_panel_identity(api, _user(), _sub(), multi_tariff=False)

    assert identity.user_id == 21


@pytest.mark.asyncio
async def test_invalid_local_id_is_a_data_bug_and_is_raised():
    """Непригодный идентификатор бота — не «аккаунта нет»; уход в создание плодил бы дубли."""
    api = _api()
    api.get_user_by_id.side_effect = RemnaWaveInvalidUserIdError('bad id')

    with pytest.raises(RemnaWaveInvalidUserIdError):
        await resolve_panel_identity(api, _user(), _sub(remnawave_id='мусор'), multi_tariff=True)


@pytest.mark.asyncio
async def test_multi_tariff_filters_inexact_matches_by_subscription_suffix():
    api = _api(
        find_users_by_telegram_id=[
            SimpleNamespace(id=1, username='u_other'),
            SimpleNamespace(id=2, username='u_ab12cd'),
        ]
    )

    identity = await resolve_panel_identity(api, _user(), _sub(), multi_tariff=True)

    assert identity.user_id == 2


@pytest.mark.asyncio
async def test_multi_tariff_without_short_id_does_not_guess():
    """Без суффикса неточный ключ выбрал бы чужую подписку того же человека."""
    api = _api(find_users_by_telegram_id=[SimpleNamespace(id=1, username='u_other')])

    identity = await resolve_panel_identity(api, _user(), _sub(remnawave_short_id=''), multi_tariff=True)

    assert identity.panel_user is None
    assert identity.source is None


@pytest.mark.asyncio
async def test_pinned_identity_never_falls_back_to_the_user_account():
    """Подменять личность выбранной подписки пользовательским id нельзя."""
    api = _api(get_user_by_id=SimpleNamespace(id=7, username='u'))

    identity = await resolve_panel_identity(api, _user(remnawave_id=7), _sub(), multi_tariff=False, pinned=True)

    assert identity.panel_user is None


@pytest.mark.asyncio
async def test_nothing_found_returns_an_empty_identity():
    identity = await resolve_panel_identity(_api(), _user(), _sub(), multi_tariff=False)

    assert identity.panel_user is None
    assert identity.user_id is None
    assert identity.source is None
