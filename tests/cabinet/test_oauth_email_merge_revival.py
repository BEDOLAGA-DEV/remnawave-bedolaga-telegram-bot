"""Behavioral tests for the OAuth /callback email-merge branch.

The source-level pins in `test_oauth_revival_security.py` catch refactors
that delete the `user.email_verified` guard or compute `revived=` from
the post-mutation status. They do NOT catch a regression where the
guard is still in place but the surrounding logic stops actually firing
revival (e.g. someone changes the branch ordering or the user lookup).

This module exercises the email-merge logic at runtime by calling the
relevant branch directly with mocked I/O.

Also covers the rules for an address nobody confirmed on the local row:
Google/Discord confirm the mailbox, so an account that rests only on that
address passes to the mailbox owner (password dropped, sessions revoked);
an account with its own sign-in gets 409 `email_unverified_local`; VK and
Yandex never attach to an existing address and get 409
`email_in_use_link_in_profile`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, status

from app.cabinet.routes.oauth import oauth_callback
from app.database.models import UserStatus


def _user_info(
    *,
    provider_id: str = 'google-uid-42',
    email: str = 'alice@example.com',
    email_verified: bool = True,
) -> MagicMock:
    info = MagicMock()
    info.provider_id = provider_id
    info.email = email
    info.email_verified = email_verified
    info.first_name = 'Alice'
    info.last_name = 'Returner'
    info.username = 'alice'
    return info


def _local_user(
    *,
    user_id: int = 200,
    email: str = 'alice@example.com',
    email_verified: bool = True,
    email_verification_source: str | None = 'cabinet',
    status_value: str = UserStatus.DELETED.value,
    telegram_id: int | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        telegram_id=telegram_id,
        username=None,
        email=email,
        email_verified=email_verified,
        email_verification_source=email_verification_source,
        email_verified_at=None,
        email_verification_token='pending-link' if not email_verified else None,
        email_verification_expires=None,
        password_hash='hash-set-at-sign-up',
        password_reset_token='reset-link',
        password_reset_expires=None,
        google_id=None,
        yandex_id=None,
        discord_id=None,
        vk_id=None,
        status=status_value,
        balance_kopeks=12345,
        last_activity=datetime(2024, 6, 1, tzinfo=UTC),
        updated_at=datetime(2024, 6, 1, tzinfo=UTC),
        referral_code='ALICE-OG',
        referred_by_id=None,
        remnawave_uuid=None,
    )


def _callback_request() -> MagicMock:
    req = MagicMock()
    req.code = 'auth-code'
    req.state = 'csrf-state'
    req.device_id = None
    req.campaign_slug = None
    req.referral_code = None
    return req


@pytest.fixture
def db() -> AsyncMock:
    session = AsyncMock()
    session.commit = AsyncMock(return_value=None)
    session.refresh = AsyncMock(return_value=None)
    return session


def _common_oauth_patches(local_user_to_return: SimpleNamespace | None, user_info: MagicMock | None = None) -> list:
    """Patches shared across email-merge tests so we don't repeat 7 mocks per case."""
    return [
        patch('app.cabinet.routes.oauth.validate_oauth_state', AsyncMock(return_value={'linking': 'false'})),
        patch(
            'app.cabinet.routes.oauth.get_provider',
            return_value=MagicMock(
                exchange_code=AsyncMock(return_value={'access_token': 'tok'}),
                get_user_info=AsyncMock(return_value=user_info or _user_info()),
            ),
        ),
        # No provider_id match → falls into the email-merge branch (step 6).
        patch('app.cabinet.routes.oauth.get_user_by_oauth_provider', AsyncMock(return_value=None)),
        patch('app.cabinet.routes.oauth.get_user_by_email', AsyncMock(return_value=local_user_to_return)),
        patch('app.cabinet.routes.oauth.set_user_oauth_provider_id', AsyncMock(return_value=None)),
        patch(
            'app.cabinet.routes.oauth._finalize_oauth_login',
            AsyncMock(return_value=MagicMock(name='AuthResponse')),
        ),
        # Строка, перечитанная под блокировкой, — тот же пользователь.
        patch('app.cabinet.routes.oauth.lock_user_row', AsyncMock(return_value=local_user_to_return)),
        patch('app.cabinet.routes.oauth.rotate_subscription_links', AsyncMock()),
    ]


@pytest.mark.asyncio
async def test_email_merge_revives_deleted_user_when_both_verified(db: AsyncMock) -> None:
    """REGRESSION: with BOTH IdP and local row email_verified, a DELETED row gets revived.

    Pinned at source level by `test_email_merge_requires_local_user_email_verified`
    but that one doesn't actually call the endpoint. This test does, so
    a future ordering bug between the email_verified guard and the
    revive call shows up here.
    """
    deleted_user = _local_user(status_value=UserStatus.DELETED.value, email_verified=True)
    request = _callback_request()

    patches = _common_oauth_patches(local_user_to_return=deleted_user)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7]:
        await oauth_callback(provider='google', request=request, db=db)

    assert deleted_user.status == UserStatus.ACTIVE.value, (
        'DELETED row found by verified-email match must be revived in-place — '
        'otherwise the cabinet creates a duplicate account on next login'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('email_verified', [False, True], ids=['unverified', 'marked-without-a-letter'])
async def test_email_merge_blocks_409_when_unconfirmed_account_has_its_own_sign_in(
    db: AsyncMock, email_verified: bool
) -> None:
    """Адрес на аккаунте не подтверждён, а у аккаунта есть свой вход (Telegram).

    Привязка сделала бы аккаунт общим для двух людей, поэтому 409
    `email_unverified_local`: кабинет подсказывает сначала подтвердить почту.
    Это же спасает от create_user_by_oauth с дублем email (UNIQUE → 500).
    """
    unconfirmed = _local_user(
        status_value=UserStatus.ACTIVE.value,
        email_verified=email_verified,
        email_verification_source=None,
        telegram_id=700100200,
    )
    request = _callback_request()

    patches = _common_oauth_patches(local_user_to_return=unconfirmed)
    with patches[0], patches[1], patches[2], patches[3], patches[4] as link, patches[5], patches[6], patches[7]:
        with pytest.raises(HTTPException) as exc:
            await oauth_callback(provider='google', request=request, db=db)

    assert exc.value.status_code == status.HTTP_409_CONFLICT
    assert isinstance(exc.value.detail, dict)
    assert exc.value.detail['code'] == 'email_unverified_local'
    assert 'verification' not in exc.value.detail['message'].lower(), 'подтверждать почту здесь нечем'
    link.assert_not_awaited()
    assert unconfirmed.password_hash == 'hash-set-at-sign-up'
    assert unconfirmed.status == UserStatus.ACTIVE.value


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['google', 'discord'])
@pytest.mark.parametrize(
    ('email_verified', 'source'),
    [(False, None), (True, None), (True, 'guest_purchase'), (True, 'oauth_vk')],
    ids=['unverified', 'marked-without-a-letter', 'landing-purchase', 'vk-address'],
)
async def test_trusted_provider_takes_over_an_account_resting_on_an_unconfirmed_address(
    db: AsyncMock, provider: str, email_verified: bool, source: str | None
) -> None:
    """Google/Discord подтвердили ящик; аккаунт держался только на этом адресе без подтверждения.

    Аккаунт переходит к владельцу ящика: адрес отмечен подтверждённым этим
    провайдером, пароль, заданный без подтверждения, снят, refresh-токены
    отозваны, а отложенное (панель, кампания, реферальная регистрация) выдано.
    """
    local = _local_user(
        status_value=UserStatus.ACTIVE.value,
        email_verified=email_verified,
        email_verification_source=source,
    )
    request = _callback_request()
    complete = AsyncMock(return_value=None)

    patches = _common_oauth_patches(local_user_to_return=local)
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4] as link,
        patches[5],
        patches[6],
        patches[7],
        patch('app.cabinet.routes.oauth._complete_email_proof', complete),
        patch('app.cabinet.routes.oauth._user_to_response', MagicMock()),
    ):
        await oauth_callback(provider=provider, request=request, db=db)

    link.assert_awaited_once()
    assert local.email_verified is True
    assert local.email_verification_source == f'oauth_{provider}'
    assert local.password_hash is None
    assert local.password_reset_token is None
    assert local.email_verification_token is None
    revoke = [call.args[0] for call in db.execute.await_args_list]
    assert any(
        getattr(stmt, 'table', None) is not None and stmt.table.name == 'cabinet_refresh_tokens' for stmt in revoke
    )
    complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_trusted_provider_links_a_confirmed_account_without_touching_it(db: AsyncMock) -> None:
    local = _local_user(status_value=UserStatus.ACTIVE.value, email_verification_source='cabinet')
    request = _callback_request()
    complete = AsyncMock(return_value=None)

    patches = _common_oauth_patches(local_user_to_return=local)
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4] as link,
        patches[5],
        patches[6],
        patches[7],
        patch('app.cabinet.routes.oauth._complete_email_proof', complete),
    ):
        await oauth_callback(provider='google', request=request, db=db)

    link.assert_awaited_once()
    assert local.password_hash == 'hash-set-at-sign-up'
    assert local.email_verification_source == 'cabinet'
    db.execute.assert_not_awaited()
    complete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['vk', 'yandex'])
@pytest.mark.parametrize(
    'local',
    [
        _local_user(status_value=UserStatus.ACTIVE.value),
        _local_user(status_value=UserStatus.DELETED.value),
        _local_user(status_value=UserStatus.ACTIVE.value, email_verified=False, email_verification_source=None),
    ],
    ids=['confirmed', 'deleted', 'unverified'],
)
async def test_vk_and_yandex_never_attach_to_an_existing_address(
    db: AsyncMock, provider: str, local: SimpleNamespace
) -> None:
    """Адрес от VK/Yandex не подтверждён: вход по нему не привязывается ни к живому, ни к удалённому аккаунту."""
    local = SimpleNamespace(**vars(local))
    status_before = local.status
    request = _callback_request()

    patches = _common_oauth_patches(local_user_to_return=local)
    with patches[0], patches[1], patches[2], patches[3], patches[4] as link, patches[5] as finalize:
        with pytest.raises(HTTPException) as exc:
            await oauth_callback(provider=provider, request=request, db=db)

    assert exc.value.status_code == status.HTTP_409_CONFLICT
    assert exc.value.detail['code'] == 'email_in_use_link_in_profile'
    link.assert_not_awaited()
    finalize.assert_not_awaited()
    assert local.status == status_before
    assert local.password_hash == 'hash-set-at-sign-up'


@pytest.mark.asyncio
async def test_email_merge_active_user_links_without_revive(db: AsyncMock) -> None:
    """An ACTIVE local user found by email gets the provider linked, NOT revived.

    The `revived=` log field must reflect this (False), since the user
    was never DELETED. This pin protects the audit-log invariant that
    grepping for `revived=True` counts actual revivals.
    """
    active_user = _local_user(status_value=UserStatus.ACTIVE.value, email_verified=True)
    request = _callback_request()

    captured_logs: list[dict] = []

    def _log_capture(message: str, **kwargs: object) -> None:
        if message == 'OAuth provider linked to existing email user':
            captured_logs.append(dict(kwargs))

    patches = _common_oauth_patches(local_user_to_return=active_user)
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patches[6],
        patches[7],
        patch('app.cabinet.routes.oauth.logger.info', side_effect=_log_capture),
    ):
        await oauth_callback(provider='google', request=request, db=db)

    assert active_user.status == UserStatus.ACTIVE.value
    assert captured_logs, 'logger.info for the email-merge branch must fire'
    assert captured_logs[0].get('revived') is False, (
        'revived= must be False for ACTIVE users — audit log grep depends on this'
    )
