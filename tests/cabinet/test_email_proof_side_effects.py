"""Что выдаётся по подтверждённой почте и сколько раз.

* Подписка из панели по почте подтягивается один раз — при первом подтверждении.
  Повторный сброс пароля уже подтверждённого аккаунта панель не трогает: пробная
  подписка остаётся пробной, в мультитарифе не появляются копии.
* В одиночном режиме аккаунт панели по почте берётся, только если своего у
  пользователя нет, и среди найденных — с самой поздней датой окончания. В
  мультитарифе аккаунты, уже связанные с подписками пользователя, пропускаются.
* Код смены адреса подтверждает новый адрес и выдаёт то, что ждало подтверждения.
  У аккаунта с Telegram или соцсетью смену адреса начинают и подтверждают только
  из входа через них.
* Повторное письмо подтверждения ограничено и по аккаунту.
* Адрес из ADMIN_EMAILS не привязывается и в написании полноширинными символами.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.cabinet.routes import auth as auth_routes
from app.cabinet.schemas.auth import EmailChangeRequest, EmailChangeVerifyRequest, PasswordResetRequest
from app.config import settings
from app.database.models import (
    CabinetRefreshToken,
    GuestPurchase,
    PromoGroup,
    ReferralEarning,
    Subscription,
    Tariff,
    User,
)
from app.external.remnawave_api import RemnaWaveUser, TrafficLimitStrategy, UserStatus as PanelStatus
from app.services.rbac_bootstrap_service import has_proven_email, is_admin_contact_email
from tests.fixtures.sqlite_memory import memory_session


TABLES = [
    User.__table__,
    CabinetRefreshToken.__table__,
    GuestPurchase.__table__,
    ReferralEarning.__table__,
    Subscription.__table__,
    Tariff.__table__,
    PromoGroup.__table__,
]
NOW = datetime.now(UTC)


def _raw():
    return SimpleNamespace(client=SimpleNamespace(host='203.0.113.9'), headers={})


@pytest.fixture
def gates(monkeypatch):
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.9'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_subject_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes, 'enforce_verification_resend_throttle', AsyncMock())
    monkeypatch.setattr(auth_routes, 'hash_password_async', AsyncMock(return_value='new-hash'))
    monkeypatch.setattr(auth_routes, 'rotate_subscription_links', AsyncMock())
    # Подтверждённая смена адреса выдаёт новую сессию; ролей у этих аккаунтов нет.
    monkeypatch.setattr(auth_routes.UserRoleCRUD, 'get_user_permissions', AsyncMock(return_value=([], [], 0)))


def _panel_user(pid: int, *, expire_at: datetime, status: PanelStatus = PanelStatus.ACTIVE) -> RemnaWaveUser:
    return RemnaWaveUser(
        id=pid,
        short_uuid=f'short{pid}',
        username=f'user_{pid}',
        status=status,
        traffic_limit_bytes=0,
        traffic_limit_strategy=TrafficLimitStrategy.NO_RESET,
        expire_at=expire_at,
        telegram_id=None,
        email='owner@example.com',
        hwid_device_limit=3,
        description=None,
        tag=None,
        subscription_url=f'https://panel.example/sub/{pid}',
        active_internal_squads=[],
        created_at=NOW,
        updated_at=NOW,
    )


def _panel(panel_users):
    api = SimpleNamespace(find_users_by_email=AsyncMock(return_value=list(panel_users)))

    @asynccontextmanager
    async def get_api_client():
        yield api

    service = MagicMock(return_value=SimpleNamespace(is_configured=True, get_api_client=get_api_client))
    return service, api


def _owner(**overrides) -> User:
    fields = dict(
        auth_type='email',
        email='owner@example.com',
        email_verified=True,
        email_verification_source='cabinet',
        password_hash='h',
        status='active',
    )
    fields.update(overrides)
    return User(**fields)


def _subscription(user_id: int, panel_id: int | None, **overrides) -> Subscription:
    fields = dict(
        user_id=user_id,
        status='active',
        is_trial=False,
        start_date=NOW - timedelta(days=1),
        end_date=NOW + timedelta(days=30),
        remnawave_id=panel_id,
        remnawave_short_uuid=f'short{panel_id}',
        subscription_url=f'https://panel.example/sub/{panel_id}',
        remnawave_short_id=f's{panel_id}',
    )
    fields.update(overrides)
    return Subscription(**fields)


async def _reset(db, token: str):
    return await auth_routes.reset_password(
        request=PasswordResetRequest(token=token, password='new-pass-123'),
        raw_request=_raw(),  # type: ignore[arg-type]
        db=db,
    )


# --------------------------------------------------------------------------- повторный сброс


@pytest.mark.asyncio
async def test_reset_of_a_confirmed_account_does_not_touch_its_panel_subscription(monkeypatch, gates) -> None:
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    service, api = _panel([_panel_user(200, expire_at=NOW - timedelta(days=10))])
    async with memory_session(monkeypatch, TABLES) as db:
        user = _owner(remnawave_id=100, password_reset_token='r1', password_reset_expires=NOW + timedelta(hours=1))
        db.add(user)
        await db.flush()
        trial = _subscription(user.id, 100, status='trial', is_trial=True)
        db.add(trial)
        await db.commit()

        with patch('app.services.remnawave_service.RemnaWaveService', service):
            await _reset(db, 'r1')
        await db.refresh(trial)

    api.find_users_by_email.assert_not_awaited()
    assert trial.is_trial is True
    assert trial.remnawave_id == 100 and user.remnawave_id == 100


@pytest.mark.asyncio
async def test_repeated_resets_create_no_copies_in_multi_tariff(monkeypatch, gates) -> None:
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    service, api = _panel([_panel_user(300, expire_at=NOW - timedelta(days=3), status=PanelStatus.EXPIRED)])
    async with memory_session(monkeypatch, TABLES) as db:
        user = _owner()
        db.add(user)
        await db.flush()
        db.add(_subscription(user.id, 300, status='expired', end_date=NOW - timedelta(days=3)))
        await db.commit()

        for attempt in range(3):
            user.password_reset_token = f'tok{attempt}'
            user.password_reset_expires = NOW + timedelta(hours=1)
            await db.commit()
            with patch('app.services.remnawave_service.RemnaWaveService', service):
                await _reset(db, f'tok{attempt}')

        rows = (await db.execute(select(Subscription))).scalars().all()

    assert len(rows) == 1
    api.find_users_by_email.assert_not_awaited()


# --------------------------------------------------------------------------- выбор аккаунта панели


async def _adopt(db, user, panel_users):
    service, api = _panel(panel_users)
    with patch('app.services.remnawave_service.RemnaWaveService', service):
        await auth_routes._sync_subscription_from_panel_by_email(db, user)
    return api


@pytest.mark.asyncio
async def test_single_tariff_takes_the_latest_panel_account_when_the_user_has_none(monkeypatch) -> None:
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _owner()
        db.add(user)
        await db.commit()

        await _adopt(
            db,
            user,
            [
                _panel_user(50, expire_at=NOW - timedelta(days=10), status=PanelStatus.EXPIRED),
                _panel_user(100, expire_at=NOW + timedelta(days=30)),
                _panel_user(70, expire_at=NOW + timedelta(days=5)),
            ],
        )
        subscription = (await db.execute(select(Subscription))).scalars().one()

    assert user.remnawave_id == 100
    assert subscription.remnawave_id == 100
    assert subscription.subscription_url == 'https://panel.example/sub/100'


@pytest.mark.asyncio
@pytest.mark.parametrize('linked_by', ['user', 'subscription'])
async def test_single_tariff_keeps_the_panel_account_the_user_already_has(monkeypatch, linked_by) -> None:
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _owner(remnawave_id=100 if linked_by == 'user' else None)
        db.add(user)
        await db.flush()
        own = _subscription(user.id, 100, status='trial', is_trial=True)
        db.add(own)
        await db.commit()

        await _adopt(db, user, [_panel_user(50, expire_at=NOW + timedelta(days=90))])
        await db.refresh(own)

    assert own.remnawave_id == 100
    assert own.subscription_url == 'https://panel.example/sub/100'
    assert own.is_trial is True


@pytest.mark.asyncio
async def test_multi_tariff_adds_only_panel_accounts_not_held_by_the_user(monkeypatch) -> None:
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _owner()
        db.add(user)
        await db.flush()
        db.add(_subscription(user.id, 300))
        await db.commit()

        await _adopt(
            db,
            user,
            [_panel_user(300, expire_at=NOW + timedelta(days=30)), _panel_user(301, expire_at=NOW + timedelta(days=9))],
        )
        panel_ids = sorted(row.remnawave_id for row in (await db.execute(select(Subscription))).scalars())

    assert panel_ids == [300, 301]


# --------------------------------------------------------------------------- смена адреса


def _change_account(**overrides) -> User:
    fields = dict(
        auth_type='email',
        email='old@example.com',
        email_verified=True,
        email_verification_source=None,
        password_hash='h',
        status='active',
        email_change_new='new@example.com',
        email_change_code='123456',
        email_change_expires=NOW + timedelta(minutes=5),
    )
    fields.update(overrides)
    return User(**fields)


@pytest.mark.asyncio
async def test_confirmed_change_completes_what_waited_for_the_new_address(monkeypatch, gates) -> None:
    complete = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_routes, '_complete_email_proof', complete)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _change_account(pending_campaign_slug='spring')
        db.add(user)
        await db.commit()

        await auth_routes.verify_email_change(
            request=EmailChangeVerifyRequest(code='123456'),
            raw_request=_raw(),  # type: ignore[arg-type]
            user=user,
            db=db,
            session_method='email',
        )

    assert user.email == 'new@example.com'
    assert has_proven_email(user)
    complete.assert_awaited_once_with(db, user)


@pytest.mark.asyncio
@pytest.mark.parametrize('session_method', ['email', 'auto_login', 'merge', None])
async def test_telegram_account_changes_its_address_only_from_its_identity_session(
    monkeypatch, gates, session_method
) -> None:
    complete = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_routes, '_complete_email_proof', complete)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _change_account(telegram_id=700100600, auth_type='telegram')
        db.add(user)
        await db.commit()

        with pytest.raises(HTTPException) as refused_request:
            await auth_routes.request_email_change(
                request=EmailChangeRequest(new_email='other@example.com'),
                raw_request=_raw(),  # type: ignore[arg-type]
                user=user,
                db=db,
                session_method=session_method,
            )
        with pytest.raises(HTTPException) as refused_verify:
            await auth_routes.verify_email_change(
                request=EmailChangeVerifyRequest(code='123456'),
                raw_request=_raw(),  # type: ignore[arg-type]
                user=user,
                db=db,
                session_method=session_method,
            )

    for refused in (refused_request, refused_verify):
        assert refused.value.status_code == 403
        assert refused.value.detail['code'] == 'login_required_to_verify'
    assert user.email == 'old@example.com'
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_account_confirms_the_change_from_its_telegram_session(monkeypatch, gates) -> None:
    monkeypatch.setattr(auth_routes, '_complete_email_proof', AsyncMock(return_value=None))
    async with memory_session(monkeypatch, TABLES) as db:
        user = _change_account(telegram_id=700100601, auth_type='telegram')
        db.add(user)
        await db.commit()

        await auth_routes.verify_email_change(
            request=EmailChangeVerifyRequest(code='123456'),
            raw_request=_raw(),  # type: ignore[arg-type]
            user=user,
            db=db,
            session_method='telegram',
        )

    assert user.email == 'new@example.com'
    assert user.email_verification_source == 'cabinet'


@pytest.mark.asyncio
@pytest.mark.parametrize('typed', ['ａｄｍｉｎ@example.com', 'Admin@Example.com', 'admin@example.com '])
async def test_address_change_refuses_an_admin_address_in_any_spelling(monkeypatch, gates, typed) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'admin@example.com', raising=False)
    user = SimpleNamespace(id=1, email='old@example.com', email_verified=True, telegram_id=None, password_hash='h')

    with pytest.raises(HTTPException) as refused:
        await auth_routes.request_email_change(
            request=EmailChangeRequest.model_construct(new_email=typed),
            raw_request=_raw(),  # type: ignore[arg-type]
            user=user,
            db=AsyncMock(),
            session_method='email',
        )

    assert refused.value.status_code == 403


@pytest.mark.parametrize(
    ('typed', 'admin'),
    [
        ('ａｄｍｉｎ@example.com', True),
        ('ADMIN@EXAMPLE.COM', True),
        (' admin@example.com ', True),
        ('admin@example.org', False),
        ('', False),
        (None, False),
    ],
)
def test_admin_address_is_recognised_in_any_spelling(monkeypatch, typed, admin) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'Admin@Example.com', raising=False)

    assert is_admin_contact_email(typed) is admin


# --------------------------------------------------------------------------- повторное письмо


@pytest.mark.asyncio
async def test_resend_is_limited_per_account(monkeypatch, gates) -> None:
    limited = AsyncMock(return_value=True)
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_subject_rate_limited', limited)
    issue = AsyncMock(return_value=True)
    monkeypatch.setattr(auth_routes, '_issue_verification_email', issue)
    user = SimpleNamespace(
        id=7, email='owner@example.com', email_verified=False, email_verification_source=None, language='ru'
    )

    with pytest.raises(HTTPException) as refused:
        await auth_routes.resend_verification(raw_request=_raw(), user=user, db=AsyncMock())  # type: ignore[arg-type]

    assert refused.value.status_code == 429
    assert limited.await_args.args[:2] == ('user:7', 'email_resend_account')
    issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_resend_shares_the_limits_of_the_check_your_email_screen(monkeypatch, gates) -> None:
    throttle = AsyncMock(side_effect=HTTPException(status_code=429, detail='Too many requests'))
    monkeypatch.setattr(auth_routes, 'enforce_verification_resend_throttle', throttle)
    user = SimpleNamespace(
        id=7, email='owner@example.com', email_verified=False, email_verification_source=None, language='ru'
    )

    with pytest.raises(HTTPException) as refused:
        await auth_routes.resend_verification(raw_request=_raw(), user=user, db=AsyncMock())  # type: ignore[arg-type]

    assert refused.value.status_code == 429
    throttle.assert_awaited_once_with('203.0.113.9', 'owner@example.com')
