"""Подписку из панели по email привязываем только к подтверждённому адресу.

``has_proven_email`` — один предикат на все пути: тот же список источников,
что у проверки админа по ADMIN_EMAILS. Подтверждение кабинета (письмо со
ссылкой или кодом), Google и Discord доказывают владение ящиком; VK и Yandex
ставят ``email_verified`` по одному наличию адреса, а выключенная верификация
кабинета — вовсе без проверки.

OAuth-вход новым пользователем ищет в панели аккаунт с его email только для
доверенного провайдера. Сам пользователь создаётся настоящей
``create_user_by_oauth``: источник подтверждения проставляет она.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.cabinet.routes import auth as auth_routes
from app.database.models import PromoGroup
from app.services.rbac_bootstrap_service import TRUSTED_EMAIL_VERIFICATION_SOURCES, has_proven_email


def _user(**overrides) -> SimpleNamespace:
    base = {
        'id': 42,
        'email': 'owner@example.com',
        'email_verified': True,
        'email_verification_source': 'cabinet',
    }
    base.update(overrides)
    return SimpleNamespace(**base)


# --------------------------------------------------------------------------- предикат


@pytest.mark.parametrize('source', sorted(TRUSTED_EMAIL_VERIFICATION_SOURCES))
def test_trusted_source_proves_the_email(source: str) -> None:
    assert has_proven_email(_user(email_verification_source=source))


@pytest.mark.parametrize(
    'overrides',
    [
        {'email_verification_source': None},
        {'email_verification_source': 'oauth_vk'},
        {'email_verification_source': 'oauth_yandex'},
        {'email_verified': False},
        {'email': None},
        {'email': ''},
    ],
    ids=['no-source', 'vk', 'yandex', 'not-verified', 'no-email', 'empty-email'],
)
def test_other_states_do_not_prove_the_email(overrides) -> None:
    assert not has_proven_email(_user(**overrides))


# --------------------------------------------------------------------------- синхронизация по email


class _PanelApi:
    def __init__(self) -> None:
        self.find_users_by_email = AsyncMock(return_value=[])


def _panel_service(api: _PanelApi):
    @asynccontextmanager
    async def get_api_client():
        yield api

    return MagicMock(return_value=SimpleNamespace(is_configured=True, get_api_client=get_api_client))


@pytest.mark.asyncio
@pytest.mark.parametrize('source', [None, 'oauth_vk', 'oauth_yandex'])
async def test_panel_is_not_searched_by_an_unconfirmed_email(source) -> None:
    api = _PanelApi()
    user = _user(email_verification_source=source)

    with patch('app.services.remnawave_service.RemnaWaveService', _panel_service(api)):
        await auth_routes._sync_subscription_from_panel_by_email(AsyncMock(), user)  # type: ignore[arg-type]

    api.find_users_by_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_panel_is_searched_by_a_confirmed_email() -> None:
    api = _PanelApi()

    with patch('app.services.remnawave_service.RemnaWaveService', _panel_service(api)):
        await auth_routes._sync_subscription_from_panel_by_email(AsyncMock(), _user())  # type: ignore[arg-type]

    api.find_users_by_email.assert_awaited_once_with('owner@example.com')


# --------------------------------------------------------------------------- OAuth-вход


def _provider(provider: str) -> MagicMock:
    info = SimpleNamespace(
        provider_id='424242',
        email=f'{provider}-user@example.com',
        # Google и Discord отдают флаг провайдера, VK и Yandex — bool(email).
        email_verified=True,
        first_name='New',
        last_name='User',
        username=None,
    )
    return MagicMock(
        exchange_code=AsyncMock(return_value={'access_token': 'tok'}),
        get_user_info=AsyncMock(return_value=info),
    )


async def _oauth_sign_up(provider: str) -> _PanelApi:
    from app.cabinet.routes.oauth import OAuthCallbackRequest, oauth_callback

    api = _PanelApi()
    db = AsyncMock()
    db.add = MagicMock()
    with (
        patch('app.cabinet.routes.oauth.validate_oauth_state', AsyncMock(return_value={'linking': 'false'})),
        patch('app.cabinet.routes.oauth.get_provider', return_value=_provider(provider)),
        patch('app.cabinet.routes.oauth.get_user_by_oauth_provider', AsyncMock(return_value=None)),
        patch('app.cabinet.routes.oauth.get_user_by_email', AsyncMock(return_value=None)),
        patch('app.cabinet.routes.oauth._gate_oauth_identity', AsyncMock()),
        patch('app.cabinet.routes.oauth._finalize_oauth_login', AsyncMock(return_value=MagicMock())),
        patch('app.database.crud.user.create_unique_referral_code', AsyncMock(return_value='NEWCODE')),
        patch(
            'app.database.crud.user._get_or_create_default_promo_group',
            AsyncMock(return_value=PromoGroup(id=1, name='Default')),
        ),
        patch('app.services.remnawave_service.RemnaWaveService', _panel_service(api)),
    ):
        await oauth_callback(
            provider=provider,  # type: ignore[arg-type]
            request=OAuthCallbackRequest(code='auth-code', state='csrf-state'),
            db=db,
        )
    return api


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['vk', 'yandex'])
async def test_oauth_sign_up_without_confirmed_email_takes_no_panel_subscription(provider: str) -> None:
    api = await _oauth_sign_up(provider)

    api.find_users_by_email.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['google', 'discord'])
async def test_oauth_sign_up_with_confirmed_email_takes_the_panel_subscription(provider: str) -> None:
    api = await _oauth_sign_up(provider)

    api.find_users_by_email.assert_awaited_once_with(f'{provider}-user@example.com')
