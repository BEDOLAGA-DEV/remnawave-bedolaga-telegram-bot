"""Сброс пароля, переход аккаунта и вход по паролю на настоящих блокировках PostgreSQL.

* Сброс пароля и переход аккаунта к владельцу ящика держат строку пользователя
  под FOR UPDATE и поднимают версию входов.
* Вход по паролю, проверивший пароль до их commit, ждёт блокировку и получает
  отказ: версия уже другая.
* Вторая попытка сброса по той же ссылке ждёт первую и получает «ссылка
  недействительна».
* Миграции 0149 и 0150 на PostgreSQL: колонка версии и снятие отметки с адресов,
  отмеченных без письма.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import select

from app.cabinet.auth.account_handover import hand_over_to_email_owner, lock_user_row
from app.cabinet.auth.password_utils import hash_password
from app.cabinet.routes import auth as auth_routes
from app.cabinet.schemas.auth import EmailLoginRequest, PasswordResetRequest
from app.config import settings
from app.database.models import Base, CabinetRefreshToken, GuestPurchase, ReferralEarning, User
from tests.database.test_retired_gateway_migration_postgres import _load
from tests.fixtures.postgres_db import postgres_engine, postgres_sessions, wait_for_lock_waiter


pytestmark = pytest.mark.postgres

TABLES = [User.__table__, CabinetRefreshToken.__table__, GuestPurchase.__table__, ReferralEarning.__table__]
PASSWORD = 'typed-at-sign-up'


def _raw():
    return SimpleNamespace(client=SimpleNamespace(host='203.0.113.41'), headers={})


@pytest.fixture
def gates(monkeypatch):
    monkeypatch.setattr(settings, 'TEST_EMAIL', '', raising=False)
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', False, raising=False)
    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.41'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes, 'rotate_subscription_links', AsyncMock())
    monkeypatch.setattr(auth_routes, '_complete_email_proof', AsyncMock(return_value=None))
    monkeypatch.setattr(auth_routes, '_store_refresh_token', AsyncMock())
    monkeypatch.setattr(auth_routes, '_process_campaign_bonus', AsyncMock(return_value=None))
    issue = AsyncMock(side_effect=lambda *_a, **_k: SimpleNamespace(refresh_token='r', campaign_bonus=None, user=None))
    monkeypatch.setattr(auth_routes, '_create_auth_response', issue)
    return SimpleNamespace(issue=issue)


def _purchase_account(**overrides) -> User:
    fields = dict(
        id=701,
        auth_type='email',
        email='mailbox@example.com',
        email_verified=True,
        email_verification_source='guest_purchase',
        password_hash=hash_password(PASSWORD),
        pending_campaign_slug=None,
        language='ru',
        status='active',
    )
    fields.update(overrides)
    return User(**fields)


@pytest.mark.asyncio
async def test_password_login_racing_a_handover_is_refused(postgres_database, gates) -> None:
    async with postgres_sessions(postgres_database, TABLES, count=3) as (handover, login, observer):
        handover.add(_purchase_account())
        await handover.commit()

        # Владелец ящика подтвердил адрес: аккаунт под блокировкой, commit ещё не сделан.
        user = await lock_user_row(handover, 701)
        await hand_over_to_email_owner(handover, user)

        attempt = asyncio.create_task(
            auth_routes.login_email(
                request=EmailLoginRequest(email='mailbox@example.com', password=PASSWORD, campaign_slug='spring'),
                raw_request=_raw(),  # type: ignore[arg-type]
                db=login,
            )
        )
        await wait_for_lock_waiter(observer)
        await handover.commit()

        with pytest.raises(HTTPException) as refused:
            await attempt

        assert refused.value.status_code == 401
        gates.issue.assert_not_awaited()
        row = (await observer.execute(select(User).where(User.id == 701))).scalar_one()
        assert row.cabinet_auth_version == 1
        assert row.password_hash is None
        assert row.pending_campaign_slug is None, 'кампания прежнего входа не записана поверх передачи'


@pytest.mark.asyncio
async def test_password_login_without_a_concurrent_change_carries_the_current_version(postgres_database, gates) -> None:
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        db.add(_purchase_account(email_verification_source='cabinet', cabinet_auth_version=3))
        await db.commit()

        await auth_routes.login_email(
            request=EmailLoginRequest(email='mailbox@example.com', password=PASSWORD),
            raw_request=_raw(),  # type: ignore[arg-type]
            db=db,
        )

    assert gates.issue.await_args.kwargs['auth_version'] == 3


@pytest.mark.asyncio
async def test_second_reset_with_the_same_link_waits_and_is_refused(postgres_database, gates) -> None:
    async with postgres_sessions(postgres_database, TABLES, count=3) as (first, second, observer):
        first.add(
            _purchase_account(
                password_reset_token='reset-link-1',
                password_reset_expires=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await first.commit()

        # Первый сброс по ссылке держит строку и уже снял токен.
        user = await lock_user_row(first, 701)
        await hand_over_to_email_owner(first, user, keep_password=True)
        user.password_hash = hash_password('first-new-pass')

        attempt = asyncio.create_task(
            auth_routes.reset_password(
                request=PasswordResetRequest(token='reset-link-1', password='second-new-pass'),
                raw_request=_raw(),  # type: ignore[arg-type]
                db=second,
            )
        )
        await wait_for_lock_waiter(observer)
        await first.commit()

        with pytest.raises(HTTPException) as refused:
            await attempt

        assert refused.value.status_code == 400
        row = (await observer.execute(select(User).where(User.id == 701))).scalar_one()
        assert row.cabinet_auth_version == 1


@pytest.mark.asyncio
async def test_reset_bumps_the_version_and_ends_purchase_logins(postgres_database, gates) -> None:
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        db.add(
            _purchase_account(
                password_reset_token='reset-link-2',
                password_reset_expires=datetime.now(UTC) + timedelta(hours=1),
                referred_by_id=None,
            )
        )
        await db.flush()
        db.add(
            GuestPurchase(
                token='p' * 64,
                period_days=30,
                amount_kopeks=100,
                contact_type='email',
                contact_value='mailbox@example.com',
                payment_method='test',
                status='delivered',
                user_id=701,
                auto_login_token='auto-login-jwt',
                cabinet_password='plain',
            )
        )
        db.add(CabinetRefreshToken(user_id=701, token_hash='h701', expires_at=datetime.now(UTC) + timedelta(days=1)))
        await db.commit()

        await auth_routes.reset_password(
            request=PasswordResetRequest(token='reset-link-2', password='brand-new-pass'),
            raw_request=_raw(),  # type: ignore[arg-type]
            db=db,
        )

        user = (await db.execute(select(User).where(User.id == 701))).scalar_one()
        purchase = (await db.execute(select(GuestPurchase))).scalar_one()
        token = (await db.execute(select(CabinetRefreshToken))).scalar_one()

        assert user.cabinet_auth_version == 1
        assert user.email_verification_source == 'cabinet'
        assert purchase.auto_login_token is None and purchase.cabinet_password is None
        assert token.revoked_at is not None


# --------------------------------------------------------------------------- миграции


T0 = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_email_mark_migrations_on_postgres(postgres_database) -> None:
    version_migration = _load('0149_users_cabinet_auth_version.py')
    marks_migration = _load('0150_unproven_legacy_email_marks.py')
    users = [
        # id, auth_type, source, created_at, email_verified_at, expected
        (1, 'email', 'cabinet', T0 + timedelta(minutes=1), T0 + timedelta(minutes=1), None),
        (2, 'email', 'cabinet', T0 - timedelta(days=90), T0 - timedelta(days=89), 'cabinet'),
        (3, 'email', 'cabinet', T0 - timedelta(days=90), T0 + timedelta(minutes=3), None),
        (4, 'telegram', 'cabinet', T0 - timedelta(days=90), T0 - timedelta(days=80), None),
        (5, 'google', 'oauth_google', T0 - timedelta(days=90), T0 - timedelta(days=80), 'oauth_google'),
        (6, 'email', 'cabinet', T0 - timedelta(days=90), T0 - timedelta(days=90), 'cabinet'),
    ]
    async with postgres_engine(postgres_database, list(Base.metadata.sorted_tables)) as engine:
        async with engine.begin() as conn:

            def exercise(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    for user_id, auth_type, source, created_at, verified_at, _expected in users:
                        sync.execute(
                            User.__table__.insert().values(
                                id=user_id,
                                auth_type=auth_type,
                                email=f'user{user_id}@example.com',
                                email_verified=True,
                                email_verification_source=source,
                                created_at=created_at,
                                email_verified_at=verified_at,
                                cabinet_auth_version=5,
                            )
                        )
                    version_migration.downgrade()
                    assert 'cabinet_auth_version' not in {c['name'] for c in sa.inspect(sync).get_columns('users')}
                    version_migration.upgrade()
                    version_migration.upgrade()
                    assert sync.scalar(sa.text('SELECT max(cabinet_auth_version) FROM users')) == 0
                    for user_id in (1, 2, 3):
                        sync.execute(
                            GuestPurchase.__table__.insert().values(
                                token=f'{user_id}' * 64,
                                period_days=30,
                                amount_kopeks=100,
                                contact_type='email',
                                contact_value=f'user{user_id}@example.com',
                                payment_method='test',
                                status='delivered',
                                user_id=user_id,
                                created_at=T0,
                                paid_at=T0 + timedelta(seconds=30),
                                delivered_at=T0 + timedelta(minutes=1),
                            )
                        )
                    marks_migration.upgrade()
                    marks_migration.upgrade()
                    return dict(sync.execute(sa.text('SELECT id, email_verification_source FROM users')).fetchall())

            sources = await conn.run_sync(exercise)

    assert sources == {user_id: expected for user_id, *_rest, expected in users}
