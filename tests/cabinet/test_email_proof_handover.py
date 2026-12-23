"""Кто и откуда подтверждает адрес и что при этом происходит с прежними входами.

* У аккаунта с Telegram или соцсетью адрес подтверждается только из этого
  аккаунта — входом через Telegram или соцсеть. Ссылка из письма без такого
  входа отвечает 403 ``login_required_to_verify`` и остаётся действительной, а
  сброс пароля у такого аккаунта меняет только пароль.
* Аккаунт, который входит лишь по почте, подтверждается ссылкой или сбросом, как
  раньше. Если им уже можно было пользоваться без подтверждения и ссылку открыли
  не из него, аккаунт переходит к владельцу ящика: пароль снимается, все прежние
  входы гаснут (версия входов, refresh-токены, вход со страницы покупки),
  пригласивший и кампания снимаются, ссылки подписок меняются.
* Подписка из панели, бонус кампании и реферальная регистрация выдаются только
  при первом подтверждении.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.cabinet.auth.auto_login import create_single_use_auto_login_token
from app.cabinet.auth.jwt_handler import AUTH_VERSION_CLAIM
from app.cabinet.routes import auth as auth_routes
from app.cabinet.schemas.auth import AutoLoginRequest, EmailVerifyRequest, PasswordResetRequest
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
LINK = 'verification-link'
RESET = 'reset-link'


def _raw_request() -> SimpleNamespace:
    return SimpleNamespace(client=SimpleNamespace(host='203.0.113.40'), headers={})


@pytest.fixture
def flows(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.40'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes, 'hash_password_async', AsyncMock(return_value='owner-hash'))
    monkeypatch.setattr(
        auth_routes,
        '_create_auth_response',
        AsyncMock(side_effect=lambda *_a, **_k: SimpleNamespace(refresh_token='r', campaign_bonus=None, user=None)),
    )
    monkeypatch.setattr(auth_routes, '_store_refresh_token', AsyncMock())
    monkeypatch.setattr(auth_routes, '_user_to_response', MagicMock(return_value='user-response'))
    complete = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_routes, '_complete_email_proof', complete)
    rotate = AsyncMock()
    monkeypatch.setattr(auth_routes, 'rotate_subscription_links', rotate)
    return SimpleNamespace(complete=complete, rotate=rotate, issue=auth_routes._create_auth_response)


async def _seed(db, **overrides) -> User:
    referrer = User(id=900, email='partner@example.com', language='ru', status='active')
    fields = dict(
        id=31,
        auth_type='email',
        email='owner@example.com',
        email_verified=True,
        email_verification_source='guest_purchase',
        email_verification_token=LINK,
        email_verification_expires=datetime.now(UTC) + timedelta(hours=1),
        password_reset_token=RESET,
        password_reset_expires=datetime.now(UTC) + timedelta(hours=1),
        password_hash='set-before-proof',
        referred_by_id=900,
        pending_campaign_slug='spring',
        email_change_new='other@example.com',
        email_change_code='123456',
        language='ru',
        status='active',
    )
    fields.update(overrides)
    user = User(**fields)
    db.add_all([referrer, user])
    await db.flush()
    db.add(
        CabinetRefreshToken(user_id=user.id, token_hash='earlier-session', expires_at=datetime.now(UTC) + timedelta(7))
    )
    db.add(
        GuestPurchase(
            token='p' * 64,
            period_days=30,
            amount_kopeks=100,
            contact_type='email',
            contact_value='owner@example.com',
            payment_method='test',
            status='delivered',
            user_id=user.id,
            cabinet_password='shown-on-the-purchase-page',
            auto_login_token='purchase-auto-login',
        )
    )
    db.add(ReferralEarning(user_id=900, referral_id=user.id, amount_kopeks=0, reason='referral_registration_pending'))
    await db.commit()
    return user


async def _verify(db, *, session_user=None, session_method=None):
    return await auth_routes.verify_email(
        request=EmailVerifyRequest(token=LINK),
        raw_request=_raw_request(),  # type: ignore[arg-type]
        db=db,
        session_user=session_user,
        session_method=session_method,
    )


async def _reset(db):
    return await auth_routes.reset_password(
        request=PasswordResetRequest(token=RESET, password='owner-pass-123'),
        raw_request=_raw_request(),  # type: ignore[arg-type]
        db=db,
    )


async def _live_sessions(db, user_id: int) -> int:
    rows = await db.execute(
        select(CabinetRefreshToken).where(
            CabinetRefreshToken.user_id == user_id, CabinetRefreshToken.revoked_at.is_(None)
        )
    )
    return len(rows.scalars().all())


async def _assert_handed_over(db, user: User, *, password: str | None) -> None:
    await db.refresh(user)
    assert has_proven_email(user)
    assert user.password_hash == password
    assert user.cabinet_auth_version == 1
    assert await _live_sessions(db, user.id) == 0
    purchase = (await db.execute(select(GuestPurchase))).scalars().one()
    assert purchase.auto_login_token is None and purchase.cabinet_password is None
    assert user.referred_by_id is None
    assert user.pending_campaign_slug is None
    assert user.email_change_new is None and user.email_change_code is None
    markers = (await db.execute(select(ReferralEarning).where(ReferralEarning.referral_id == user.id))).scalars().all()
    assert markers == []


# --------------------------------------------------------------------------- /email/verify


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('session', 'method'),
    [(None, None), ('own', 'email'), ('own', 'auto_login'), ('other', 'telegram')],
    ids=['no-session', 'password-session', 'purchase-session', 'someone-elses-session'],
)
async def test_account_with_telegram_confirms_only_from_its_telegram_session(
    monkeypatch, flows, session, method
) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db, auth_type='telegram', telegram_id=700100900, email_verification_source=None)
        session_user = {'own': user, 'other': SimpleNamespace(id=777)}.get(session)

        with pytest.raises(HTTPException) as refused:
            await _verify(db, session_user=session_user, session_method=method)

        assert refused.value.status_code == 403
        assert refused.value.detail['code'] == 'login_required_to_verify'
        await db.refresh(user)
        assert user.email_verification_token == LINK, 'после входа ссылку открывают снова'
        assert not has_proven_email(user)
        assert user.password_hash == 'set-before-proof'
        assert user.cabinet_auth_version == 0
    flows.complete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['telegram', 'oauth'])
async def test_account_with_telegram_confirms_from_its_own_identity_session(monkeypatch, flows, method) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db, auth_type='telegram', telegram_id=700100901, email_verification_source=None)

        await _verify(db, session_user=user, session_method=method)

        await db.refresh(user)
        assert has_proven_email(user)
        assert user.password_hash == 'set-before-proof', 'вход изнутри аккаунта — ничего не отнимается'
        assert user.cabinet_auth_version == 0
        assert await _live_sessions(db, user.id) == 1
    flows.complete.assert_awaited_once()
    flows.rotate.assert_not_awaited()
    assert flows.issue.await_args.kwargs['auth_method'] == method


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['guest_purchase', None, 'oauth_vk'])
async def test_link_opened_outside_a_usable_unconfirmed_account_hands_it_to_the_mailbox_owner(
    monkeypatch, flows, source
) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db, email_verification_source=source)

        response = await _verify(db)

        await _assert_handed_over(db, user, password=None)
    assert response.password_cleared is True
    flows.rotate.assert_awaited_once()
    flows.complete.assert_awaited_once()
    assert flows.issue.await_args.kwargs['auth_method'] == 'email'


@pytest.mark.asyncio
async def test_link_opened_inside_the_account_keeps_its_sign_in(monkeypatch, flows) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db)

        await _verify(db, session_user=user, session_method='auto_login')

        await db.refresh(user)
        assert has_proven_email(user)
        assert user.password_hash == 'set-before-proof'
        assert user.cabinet_auth_version == 0
        assert user.referred_by_id == 900
    flows.rotate.assert_not_awaited()
    flows.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_registration_confirmed_by_its_letter_keeps_the_password(monkeypatch, flows) -> None:
    """Обычная регистрация с письмом: до подтверждения войти было нельзя, отнимать нечего."""
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db, email_verified=False, email_verification_source=None)

        response = await _verify(db)

        await db.refresh(user)
        assert has_proven_email(user)
        assert user.password_hash == 'set-before-proof'
        assert user.referred_by_id == 900
    assert response.password_cleared is False
    flows.rotate.assert_not_awaited()
    flows.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_already_confirmed_address_is_not_completed_twice(monkeypatch, flows) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, email_verification_source='cabinet')

        await _verify(db)

    flows.complete.assert_not_awaited()
    flows.rotate.assert_not_awaited()


# --------------------------------------------------------------------------- /password/reset


@pytest.mark.asyncio
async def test_reset_on_an_account_with_telegram_only_changes_the_password(monkeypatch, flows) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db, auth_type='telegram', telegram_id=7000001, email_verification_source=None)

        await _reset(db)

        await db.refresh(user)
        assert user.password_hash == 'owner-hash'
        assert user.telegram_id == 7000001
        assert not has_proven_email(user), 'адрес такого аккаунта подтверждается изнутри него'
        assert user.cabinet_auth_version == 1
        assert await _live_sessions(db, user.id) == 0
        assert user.referred_by_id == 900
    flows.complete.assert_not_awaited()
    flows.rotate.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_of_a_confirmed_account_ends_sessions_without_new_grants(monkeypatch, flows) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db, email_verification_source='cabinet')

        await _reset(db)

        await db.refresh(user)
        assert user.password_hash == 'owner-hash'
        assert user.cabinet_auth_version == 1
        assert await _live_sessions(db, user.id) == 0
        purchase = (await db.execute(select(GuestPurchase))).scalars().one()
        assert purchase.auto_login_token is None
        assert user.referred_by_id == 900
    flows.complete.assert_not_awaited()
    flows.rotate.assert_not_awaited()


@pytest.mark.asyncio
async def test_first_proof_by_reset_hands_the_account_to_the_mailbox_owner(monkeypatch, flows) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db)

        await _reset(db)

        await _assert_handed_over(db, user, password='owner-hash')
    flows.rotate.assert_awaited_once()
    flows.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_reset_link_used_twice_is_refused(monkeypatch, flows) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, email_verification_source='cabinet')
        await _reset(db)

        with pytest.raises(HTTPException) as refused:
            await _reset(db)

    assert refused.value.status_code == 400


# --------------------------------------------------------------------------- версия входов


@pytest.mark.asyncio
async def test_purchase_auto_login_stops_working_after_the_handover(monkeypatch, flows) -> None:
    monkeypatch.setattr(auth_routes.UserRoleCRUD, 'get_user_roles', AsyncMock(return_value=[]))
    # Разовость автовхода проверена отдельно; здесь решает только версия входов.
    monkeypatch.setattr(auth_routes, 'consume_auto_login_token', AsyncMock(return_value=True))

    async def get_user_by_id(db, user_id):
        return await db.get(User, user_id)

    monkeypatch.setattr(auth_routes, 'get_user_by_id', get_user_by_id)
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db)
        earlier = create_single_use_auto_login_token(user.id, extra_claims={AUTH_VERSION_CLAIM: 0})
        await _verify(db)

        with pytest.raises(HTTPException) as refused:
            await auth_routes.auto_login(
                request=AutoLoginRequest(token=earlier),
                raw_request=_raw_request(),  # type: ignore[arg-type]
                db=db,
            )

    assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_purchase_auto_login_issued_after_the_handover_still_works(monkeypatch, flows) -> None:
    monkeypatch.setattr(auth_routes.UserRoleCRUD, 'get_user_roles', AsyncMock(return_value=[]))
    # Разовость автовхода проверена отдельно; здесь решает только версия входов.
    monkeypatch.setattr(auth_routes, 'consume_auto_login_token', AsyncMock(return_value=True))

    async def get_user_by_id(db, user_id):
        return await db.get(User, user_id)

    monkeypatch.setattr(auth_routes, 'get_user_by_id', get_user_by_id)
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db, email_verification_source='cabinet', cabinet_auth_version=3)

        await auth_routes.auto_login(
            request=AutoLoginRequest(
                token=create_single_use_auto_login_token(user.id, extra_claims={AUTH_VERSION_CLAIM: 3})
            ),
            raw_request=_raw_request(),  # type: ignore[arg-type]
            db=db,
        )

    assert flows.issue.await_args.kwargs == {'auth_method': 'auto_login', 'auth_version': 3}
