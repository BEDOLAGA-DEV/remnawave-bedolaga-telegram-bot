"""Как адрес становится подтверждённым и что после этого выдаётся.

Подтверждённой почта считается, когда её владелец показал доступ к ящику:
ссылка из письма (/email/verify), ссылка сброса пароля (/password/reset) или
вход через Google/Discord с тем же адресом. После любого из них одна и та же
функция выдаёт то, что ждало подтверждения: подписку из панели с этим email,
бонус кампании и реферальную регистрацию.

Адрес, отмеченный без письма (выключенная верификация, VK, Yandex, покупка на
лендинге), подтвердить можно и позже: /email/resend это разрешает, а кабинет
видит в /auth/me поле ``email_proven``.

/password/forgot больше не отмечает адрес сам: письмо сброса получает и
неподтверждённый email-аккаунт с паролем, но отметку даёт только переход по
ссылке. Ссылка сброса действует лишь для текущего адреса: при смене email она
сбрасывается.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.cabinet.routes import auth as auth_routes
from app.cabinet.schemas.auth import (
    AutoLoginRequest,
    EmailChangeRequest,
    PasswordForgotRequest,
    PasswordResetRequest,
)
from app.config import settings
from app.database.crud import user as user_crud
from app.database.models import CabinetRefreshToken, GuestPurchase, ReferralEarning, Subscription, User
from app.services.rbac_bootstrap_service import has_proven_email
from tests.fixtures.sqlite_memory import memory_session


TABLES = [
    User.__table__,
    CabinetRefreshToken.__table__,
    GuestPurchase.__table__,
    ReferralEarning.__table__,
    Subscription.__table__,
]
NEW_PASSWORD = 'brand-new-pass-1'
GENERIC_FORGOT_REPLY = {'message': 'If the email exists, a password reset link has been sent'}


def _raw_request() -> SimpleNamespace:
    return SimpleNamespace(client=SimpleNamespace(host='203.0.113.21'), headers={})


@pytest.fixture
def open_gates(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.21'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_subject_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes, 'enforce_verification_resend_throttle', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_rendered_override', AsyncMock(return_value=None))
    monkeypatch.setattr(auth_routes, 'rotate_subscription_links', AsyncMock())


@pytest.fixture
def mailbox(monkeypatch: pytest.MonkeyPatch):
    sent = SimpleNamespace(reset=MagicMock(return_value=True), verification=MagicMock(return_value=True))
    monkeypatch.setattr(auth_routes.email_service, 'is_configured', MagicMock(return_value=True))
    monkeypatch.setattr(auth_routes.email_service, 'send_password_reset_email', sent.reset)
    monkeypatch.setattr(auth_routes.email_service, 'send_verification_email', sent.verification)
    return sent


# --------------------------------------------------------------------------- /auth/me


@pytest.mark.parametrize(
    ('email_verified', 'source', 'proven'),
    [
        (True, 'cabinet', True),
        (True, 'oauth_google', True),
        (True, None, False),
        (True, 'guest_purchase', False),
        (True, 'oauth_vk', False),
        (False, None, False),
    ],
)
def test_me_tells_the_cabinet_whether_the_address_is_confirmed(email_verified, source, proven) -> None:
    user = User(
        id=5,
        email='me@example.com',
        email_verified=email_verified,
        email_verification_source=source,
        balance_kopeks=0,
        language='ru',
        created_at=datetime.now(UTC),
        auth_type='email',
    )

    response = auth_routes._user_to_response(user)

    assert response.email_proven is proven
    assert response.email_verified is email_verified


# --------------------------------------------------------------------------- /email/resend


@pytest.mark.asyncio
@pytest.mark.parametrize('source', [None, 'guest_purchase', 'oauth_vk', 'oauth_yandex'])
async def test_address_marked_without_a_letter_can_still_be_confirmed(monkeypatch, open_gates, source) -> None:
    issue = AsyncMock(return_value=True)
    monkeypatch.setattr(auth_routes, '_issue_verification_email', issue)
    user = SimpleNamespace(
        id=3,
        email='me@example.com',
        email_verified=True,
        email_verification_source=source,
        language='ru',
        first_name='M',
    )

    reply = await auth_routes.resend_verification(raw_request=_raw_request(), user=user, db=AsyncMock())  # type: ignore[arg-type]

    assert reply == {'message': 'Verification email sent'}
    issue.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['cabinet', 'oauth_google', 'oauth_discord'])
async def test_confirmed_address_needs_no_new_letter(monkeypatch, open_gates, source) -> None:
    issue = AsyncMock(return_value=True)
    monkeypatch.setattr(auth_routes, '_issue_verification_email', issue)
    user = SimpleNamespace(id=3, email='me@example.com', email_verified=True, email_verification_source=source)

    with pytest.raises(HTTPException) as refused:
        await auth_routes.resend_verification(raw_request=_raw_request(), user=user, db=AsyncMock())  # type: ignore[arg-type]

    assert refused.value.detail == 'Email is already verified'
    issue.assert_not_awaited()


# --------------------------------------------------------------------------- /password/forgot


async def _forgot(db, email: str):
    return await auth_routes.forgot_password(
        request=PasswordForgotRequest(email=email),
        raw_request=_raw_request(),  # type: ignore[arg-type]
        db=db,
    )


@pytest.mark.asyncio
async def test_forgot_sends_the_link_to_an_unconfirmed_email_account_without_marking_it(
    monkeypatch, open_gates, mailbox
) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = User(auth_type='email', email='pending@example.com', email_verified=False, password_hash='hash')
        db.add(user)
        await db.commit()

        reply = await _forgot(db, 'pending@example.com')

        await db.refresh(user)
        assert reply == GENERIC_FORGOT_REPLY
        assert user.email_verified is False, 'отметку даёт только переход по ссылке из письма'
        assert user.password_reset_token
        mailbox.reset.assert_called_once()
        assert mailbox.reset.call_args.kwargs['to_email'] == 'pending@example.com'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('email_verified', 'source', 'extra'),
    [
        (False, None, {'telegram_id': 700100500}),
        (True, None, {'telegram_id': 700100500}),
        (True, 'oauth_vk', {'vk_id': 4242}),
    ],
    ids=['telegram-not-verified', 'telegram-marked-without-letter', 'vk-address'],
)
async def test_forgot_does_not_mail_an_unconfirmed_address_of_a_telegram_account(
    monkeypatch, open_gates, mailbox, email_verified, source, extra
) -> None:
    """Адрес, который аккаунт с Telegram или соцсетью записал без подтверждения, не открывает вход в него."""
    async with memory_session(monkeypatch, TABLES) as db:
        user = User(
            auth_type='telegram',
            email='typed@example.com',
            email_verified=email_verified,
            email_verification_source=source,
            password_hash='hash',
            **extra,
        )
        db.add(user)
        await db.commit()

        reply = await _forgot(db, 'typed@example.com')

        await db.refresh(user)
        assert reply == GENERIC_FORGOT_REPLY
        assert user.password_reset_token is None
        assert user.email_verified is email_verified
        mailbox.reset.assert_not_called()


@pytest.mark.asyncio
async def test_forgot_mails_a_confirmed_address_of_a_telegram_account(monkeypatch, open_gates, mailbox) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = User(
            auth_type='telegram',
            telegram_id=700100501,
            email='mine@example.com',
            email_verified=True,
            email_verification_source='cabinet',
        )
        db.add(user)
        await db.commit()

        await _forgot(db, 'mine@example.com')

        await db.refresh(user)
        assert user.password_reset_token
        mailbox.reset.assert_called_once()


@pytest.mark.asyncio
async def test_forgot_reply_is_the_same_for_an_unknown_address(monkeypatch, open_gates, mailbox) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        assert await _forgot(db, 'nobody@example.com') == GENERIC_FORGOT_REPLY
    mailbox.reset.assert_not_called()


# --------------------------------------------------------------------------- /password/reset


async def _reset(db, token: str):
    return await auth_routes.reset_password(
        request=PasswordResetRequest(token=token, password=NEW_PASSWORD),
        raw_request=_raw_request(),  # type: ignore[arg-type]
        db=db,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(('email_verified', 'source'), [(False, None), (True, None), (True, 'guest_purchase')])
async def test_reset_confirms_the_address_and_closes_old_sessions(
    monkeypatch, open_gates, email_verified, source
) -> None:
    panel_sync = AsyncMock()
    monkeypatch.setattr(auth_routes, '_sync_subscription_from_panel_by_email', panel_sync)
    monkeypatch.setattr(auth_routes, 'hash_password_async', AsyncMock(return_value='new-hash'))
    async with memory_session(monkeypatch, TABLES) as db:
        user = User(
            auth_type='email',
            email='owner@example.com',
            email_verified=email_verified,
            email_verification_source=source,
            email_verification_token='stale-verification-link',
            password_hash='set-by-someone-else',
            password_reset_token='reset-1',
            password_reset_expires=datetime.now(UTC) + timedelta(hours=1),
        )
        db.add(user)
        await db.flush()
        db.add_all(
            [
                CabinetRefreshToken(
                    user_id=user.id, token_hash=f'h{i}', expires_at=datetime.now(UTC) + timedelta(days=7)
                )
                for i in range(2)
            ]
        )
        await db.commit()

        await _reset(db, 'reset-1')

        await db.refresh(user)
        assert user.cabinet_auth_version == 1, 'входы, выданные до сброса, недействительны'
        assert user.password_hash == 'new-hash'
        assert user.email_verified is True
        assert user.email_verification_source == 'cabinet'
        assert has_proven_email(user)
        assert user.password_reset_token is None
        assert user.email_verification_token is None
        tokens = (await db.execute(select(CabinetRefreshToken))).scalars().all()
        assert tokens and all(token.revoked_at is not None for token in tokens)
        panel_sync.assert_awaited_once()


@pytest.mark.asyncio
async def test_reset_hands_out_what_waited_for_confirmation(monkeypatch, open_gates) -> None:
    monkeypatch.setattr(auth_routes, 'hash_password_async', AsyncMock(return_value='new-hash'))
    complete = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_routes, '_complete_email_proof', complete)
    async with memory_session(monkeypatch, TABLES) as db:
        user = User(
            auth_type='email',
            email='owner@example.com',
            email_verified=True,
            password_reset_token='reset-2',
            password_reset_expires=datetime.now(UTC) + timedelta(hours=1),
            pending_campaign_slug='spring',
        )
        db.add(user)
        await db.commit()

        await _reset(db, 'reset-2')

    complete.assert_awaited_once()
    assert complete.await_args.args[1] is user


# --------------------------------------------------------------------------- shared completion


@pytest.mark.asyncio
@pytest.mark.parametrize('source', [None, 'oauth_vk', 'guest_purchase'])
async def test_completion_gives_nothing_to_an_unconfirmed_address(monkeypatch, source) -> None:
    panel_sync = AsyncMock()
    campaign = AsyncMock()
    monkeypatch.setattr(auth_routes, '_sync_subscription_from_panel_by_email', panel_sync)
    monkeypatch.setattr(auth_routes, '_process_campaign_bonus', campaign)
    user = SimpleNamespace(id=1, email='a@example.com', email_verified=True, email_verification_source=source)

    assert await auth_routes._complete_email_proof(AsyncMock(), user) is None  # type: ignore[arg-type]

    panel_sync.assert_not_awaited()
    campaign.assert_not_awaited()


# --------------------------------------------------------------------------- /email/change


def _change_user(**overrides) -> SimpleNamespace:
    base = dict(
        id=11,
        telegram_id=None,
        password_hash='hash',
        email='old@example.com',
        email_verified=False,
        email_verification_source=None,
        email_verification_token=None,
        email_verification_expires=None,
        password_reset_token='reset-for-old',
        password_reset_expires=datetime.now(UTC) + timedelta(hours=1),
        first_name='U',
        language='ru',
    )
    base.update(overrides)
    return SimpleNamespace(**base)


async def _change(monkeypatch, user, new_email: str = 'new@example.com'):
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(auth_routes.disposable_email_service, 'is_disposable', MagicMock(return_value=False))
    monkeypatch.setattr(auth_routes, 'is_email_taken', AsyncMock(return_value=False))
    return await auth_routes.request_email_change(
        request=EmailChangeRequest(new_email=new_email),
        raw_request=_raw_request(),  # type: ignore[arg-type]
        user=user,  # type: ignore[arg-type]
        db=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_unconfirmed_address_is_not_replaced_when_no_letter_can_be_sent(monkeypatch, open_gates) -> None:
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', True, raising=False)
    monkeypatch.setattr(auth_routes.email_service, 'is_configured', MagicMock(return_value=False))
    user = _change_user()

    with pytest.raises(HTTPException) as refused:
        await _change(monkeypatch, user)

    assert refused.value.status_code == 503
    assert refused.value.detail == 'Email service is not configured'
    assert user.email == 'old@example.com'


@pytest.mark.asyncio
async def test_replacing_an_unconfirmed_address_drops_the_old_reset_link(monkeypatch, open_gates, mailbox) -> None:
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', True, raising=False)
    user = _change_user(email_verification_source='guest_purchase')

    await _change(monkeypatch, user)

    assert user.email == 'new@example.com'
    assert user.email_verified is False
    assert user.email_verification_source is None
    assert user.password_reset_token is None
    mailbox.verification.assert_called_once()


@pytest.mark.asyncio
async def test_confirmed_change_drops_the_reset_link_of_the_old_address(monkeypatch) -> None:
    monkeypatch.setattr(user_crud, 'get_user_by_email', AsyncMock(return_value=None))
    user = _change_user(
        email_verified=True,
        email_verification_source='cabinet',
        email_change_new='new@example.com',
        email_change_code='123456',
        email_change_expires=datetime.now(UTC) + timedelta(minutes=10),
        updated_at=None,
    )

    ok, _message = await user_crud.verify_and_apply_email_change(AsyncMock(), user, '123456')  # type: ignore[arg-type]

    assert ok is True
    assert user.email == 'new@example.com'
    assert user.password_reset_token is None
    assert user.password_reset_expires is None


# --------------------------------------------------------------------------- /login/auto


@pytest.mark.asyncio
@pytest.mark.parametrize(('roles', 'allowed'), [([], True), ([SimpleNamespace(role_id=3)], False)])
async def test_auto_login_is_closed_to_accounts_with_a_cabinet_role(monkeypatch, roles, allowed) -> None:
    from app.cabinet.auth.auto_login import create_single_use_auto_login_token

    monkeypatch.setattr(settings, 'ADMIN_IDS', '', raising=False)
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.21'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    user = SimpleNamespace(
        id=77,
        status='active',
        telegram_id=None,
        email='staff@example.com',
        email_verified=True,
        email_verification_source='cabinet',
        cabinet_last_login=None,
    )
    monkeypatch.setattr(auth_routes, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(auth_routes.UserRoleCRUD, 'get_user_roles', AsyncMock(return_value=roles))
    issue = AsyncMock(return_value=SimpleNamespace(refresh_token='r'))
    monkeypatch.setattr(auth_routes, '_create_auth_response', issue)
    monkeypatch.setattr(auth_routes, '_store_refresh_token', AsyncMock())
    monkeypatch.setattr(auth_routes, 'consume_auto_login_token', AsyncMock(return_value=True))

    call = auth_routes.auto_login(
        request=AutoLoginRequest(token=create_single_use_auto_login_token(77)),
        raw_request=_raw_request(),  # type: ignore[arg-type]
        db=AsyncMock(),
    )
    if allowed:
        await call
        issue.assert_awaited_once()
    else:
        with pytest.raises(HTTPException) as refused:
            await call
        assert refused.value.status_code == 403
        issue.assert_not_awaited()
