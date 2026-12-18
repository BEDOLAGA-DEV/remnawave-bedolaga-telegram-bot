"""Синхронизация из панели не отдаёт аккаунт панели по почте, владение которой не подтверждено.

Аккаунт панели с почтой, но без Telegram, массовый проход сопоставляет с
пользователем бота по email. Это допустимо, только если пользователь подтвердил
ящик (``has_proven_email``): иначе чужой оплаченный аккаунт достался бы любому,
кто ввёл этот адрес при регистрации или покупке. В мультитарифе по такой почте
можно лишь перепривязать собственную подписку, опознанную по суффиксу имени.
"""

from __future__ import annotations

import contextlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

import app.database.crud.subscription as sub_crud
import app.services.grace_access_runtime as grace_runtime
from app.config import Settings, settings
from app.database.models import Base, Subscription, SubscriptionStatus, User
from app.services.remnawave_service import RemnaWaveService
from tests.fixtures.sqlite_memory import memory_session


NOW = datetime.now(UTC)


def _panel_account(**overrides) -> SimpleNamespace:
    base = dict(
        id=4242,
        short_uuid='panel-short',
        username='someone',
        status=SimpleNamespace(value='ACTIVE'),
        telegram_id=None,
        email='owner@example.com',
        expire_at=NOW + timedelta(days=300),
        traffic_limit_bytes=0,
        used_traffic_bytes=0,
        hwid_device_limit=None,
        subscription_url='https://panel.example/sub/owner',
        happ_crypto_link=None,
        active_internal_squads=[],
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _single_tariff_service(monkeypatch, user) -> tuple[RemnaWaveService, AsyncMock, AsyncMock]:
    monkeypatch.setattr(Settings, 'is_multi_tariff_enabled', lambda self: False)
    api = AsyncMock()
    api.get_all_users_page_stream = AsyncMock(
        return_value={'users': [_panel_account()], 'hasMore': False, 'nextCursor': None}
    )
    service = RemnaWaveService()
    service._config_error = None

    @asynccontextmanager
    async def client():
        yield api

    monkeypatch.setattr(service, 'get_api_client', client)
    monkeypatch.setattr(grace_runtime, 'get_open_grace_subscription_ids', AsyncMock(return_value=set()))
    monkeypatch.setattr(sub_crud, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    created = AsyncMock()
    monkeypatch.setattr(service, '_create_subscription_from_panel_data', created)

    users_result = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [user]), scalar_one_or_none=lambda: None)
    empty = SimpleNamespace(scalars=lambda: SimpleNamespace(all=list), scalar_one_or_none=lambda: None)
    calls = {'n': 0}

    async def execute(_statement, *_args, **_kwargs):
        calls['n'] += 1
        return users_result if calls['n'] == 1 else empty

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=execute)
    return service, created, db


def _bot_user(source: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=900,
        telegram_id=None,
        email='owner@example.com',
        email_verified=True,
        email_verification_source=source,
        remnawave_id=None,
        subscriptions=[],
        auth_type='email',
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('sync_type', ['new_only', 'all'])
@pytest.mark.parametrize('source', [None, 'guest_purchase', 'oauth_vk'])
async def test_single_tariff_sync_does_not_hand_out_a_panel_account_by_an_unconfirmed_email(
    monkeypatch, sync_type, source
) -> None:
    user = _bot_user(source)
    service, created, db = _single_tariff_service(monkeypatch, user)

    with contextlib.suppress(Exception):  # поздние фазы прохода требуют своих заглушек
        await service.sync_users_from_panel(db, sync_type)

    assert user.remnawave_id is None
    created.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_tariff_sync_still_links_a_confirmed_email(monkeypatch) -> None:
    user = _bot_user('cabinet')
    service, created, db = _single_tariff_service(monkeypatch, user)

    with contextlib.suppress(Exception):
        await service.sync_users_from_panel(db, 'all')

    assert user.remnawave_id == 4242
    created.assert_awaited_once()


@pytest.mark.asyncio
async def test_single_tariff_sync_keeps_the_users_own_panel_account(monkeypatch) -> None:
    """Второй аккаунт панели с тем же адресом не заменяет аккаунт, уже связанный с пользователем."""
    user = _bot_user('cabinet')
    user.remnawave_id = 1111
    service, created, db = _single_tariff_service(monkeypatch, user)

    with contextlib.suppress(Exception):
        await service.sync_users_from_panel(db, 'all')

    assert user.remnawave_id == 1111
    created.assert_not_awaited()


def _multi_service(monkeypatch, accounts) -> RemnaWaveService:
    api = AsyncMock()
    api.get_all_users_page_stream.return_value = {'users': accounts, 'hasMore': False, 'nextCursor': None}
    api.get_user_by_id.side_effect = lambda panel_id: next(a for a in accounts if a.id == panel_id)

    @contextlib.asynccontextmanager
    async def client(self):
        yield api

    monkeypatch.setattr(RemnaWaveService, 'get_api_client', client)
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', True)
    monkeypatch.setattr(grace_runtime, 'get_open_grace_subscription_ids', AsyncMock(return_value=set()))
    return RemnaWaveService()


@pytest.mark.asyncio
@pytest.mark.parametrize(('source', 'imported'), [(None, False), ('guest_purchase', False), ('cabinet', True)])
async def test_multi_tariff_sync_imports_by_email_only_for_a_confirmed_address(monkeypatch, source, imported) -> None:
    service = _multi_service(monkeypatch, [_panel_account(username='someone_else_x1')])
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        db.add(
            User(
                email='owner@example.com',
                email_verified=True,
                email_verification_source=source,
                first_name='U',
                language='ru',
                status='active',
            )
        )
        await db.commit()

        await service._sync_users_from_panel_multi(db, 'all')

        rows = (await db.execute(select(Subscription))).scalars().all()

    assert bool(rows) is imported


@pytest.mark.asyncio
async def test_multi_tariff_sync_relinks_own_subscription_for_an_unconfirmed_address(monkeypatch) -> None:
    """Аккаунт пересоздан с новым id: своя подписка опознаётся по суффиксу имени и перепривязывается."""
    service = _multi_service(
        monkeypatch, [_panel_account(id=777, username='user_email_owner_1_own123', short_uuid='su-new')]
    )
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        user = User(
            email='owner@example.com',
            email_verified=True,
            email_verification_source='guest_purchase',
            first_name='U',
            language='ru',
            status='active',
        )
        db.add(user)
        await db.flush()
        db.add(
            Subscription(
                user_id=user.id,
                status=SubscriptionStatus.ACTIVE.value,
                is_trial=False,
                start_date=NOW,
                end_date=NOW + timedelta(days=10),
                traffic_limit_gb=0,
                device_limit=2,
                connected_squads=[],
                remnawave_id=555,
                remnawave_short_id='own123',
            )
        )
        await db.commit()

        await service._sync_users_from_panel_multi(db, 'all')

        rows = (await db.execute(select(Subscription))).scalars().all()

    assert len(rows) == 1
    assert rows[0].remnawave_id == 777
