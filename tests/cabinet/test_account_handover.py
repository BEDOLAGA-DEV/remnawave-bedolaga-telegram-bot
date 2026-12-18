"""Передача аккаунта владельцу почты и конец прежних входов — на настоящих строках.

* ``end_cabinet_sessions`` поднимает счётчик входов, отзывает refresh-токены и
  гасит автовход и пароль на страницах покупок этого аккаунта; чужие строки не
  трогает.
* ``hand_over_to_email_owner`` вдобавок снимает пароль (кроме сброса пароля),
  пригласившего, кампанию и ожидающую реферальную регистрацию этого аккаунта.
* ``rotate_subscription_links`` после передачи выдаёт подпискам новые ссылки через
  панель и не роняет запрос, если панель недоступна.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from app.cabinet.auth import account_handover
from app.config import settings
from app.database.models import CabinetRefreshToken, GuestPurchase, ReferralEarning, Subscription, User
from app.services.panel_sync import rotate_subscription_link
from tests.fixtures.sqlite_memory import memory_session


TABLES = [
    User.__table__,
    CabinetRefreshToken.__table__,
    GuestPurchase.__table__,
    ReferralEarning.__table__,
    Subscription.__table__,
]
LATER = datetime.now(UTC) + timedelta(days=1)


def _account(user_id: int, **overrides) -> User:
    fields = dict(
        id=user_id,
        auth_type='email',
        email=f'user{user_id}@example.com',
        email_verified=True,
        email_verification_source='guest_purchase',
        password_hash='typed-by-buyer',
        referred_by_id=None,
        pending_campaign_slug='spring',
        language='ru',
        status='active',
    )
    fields.update(overrides)
    return User(**fields)


def _purchase(token: str, user_id: int) -> GuestPurchase:
    return GuestPurchase(
        token=token,
        period_days=30,
        amount_kopeks=100,
        contact_type='email',
        contact_value='buyer@example.com',
        payment_method='test',
        status='delivered',
        user_id=user_id,
        auto_login_token=f'auto-{token[:4]}',
        cabinet_password='plain',
    )


async def _seed(db) -> None:
    db.add_all([_account(1), _account(2, referred_by_id=1), _account(3)])
    await db.flush()
    db.add_all(
        [
            CabinetRefreshToken(user_id=2, token_hash='h2', expires_at=LATER),
            CabinetRefreshToken(user_id=3, token_hash='h3', expires_at=LATER),
            _purchase('a' * 64, 2),
            _purchase('b' * 64, 3),
            ReferralEarning(user_id=1, referral_id=2, amount_kopeks=0, reason='referral_registration_pending'),
            ReferralEarning(user_id=1, referral_id=2, amount_kopeks=500, reason='referral_commission'),
            ReferralEarning(user_id=1, referral_id=3, amount_kopeks=0, reason='referral_registration_pending'),
        ]
    )
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize('keep_password', [False, True], ids=['handover', 'reset'])
async def test_handover_closes_every_earlier_sign_in_of_this_account_only(monkeypatch, keep_password) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        user = await account_handover.lock_user_row(db, 2)
        user.email_change_new = 'other@example.com'

        await account_handover.hand_over_to_email_owner(db, user, keep_password=keep_password)
        await db.commit()

        tokens = {row.user_id: row.revoked_at for row in (await db.execute(select(CabinetRefreshToken))).scalars()}
        purchases = {row.user_id: row for row in (await db.execute(select(GuestPurchase))).scalars()}
        earnings = {(row.referral_id, row.reason) for row in (await db.execute(select(ReferralEarning))).scalars()}

    assert user.cabinet_auth_version == 1
    assert (user.password_hash is None) is not keep_password
    assert user.referred_by_id is None and user.pending_campaign_slug is None
    assert user.email_change_new is None
    assert tokens[2] is not None and tokens[3] is None
    assert purchases[2].auto_login_token is None and purchases[2].cabinet_password is None
    assert purchases[3].auto_login_token is not None
    assert earnings == {
        (2, 'referral_commission'),
        (3, 'referral_registration_pending'),
    }


@pytest.mark.asyncio
async def test_ending_sessions_keeps_the_password_and_the_referrer(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        user = await account_handover.lock_user_row(db, 2)

        await account_handover.end_cabinet_sessions(db, user)
        await db.commit()

    assert user.cabinet_auth_version == 1
    assert user.password_hash == 'typed-by-buyer'
    assert user.referred_by_id == 1


@pytest.mark.asyncio
async def test_locked_row_is_read_again_from_the_database(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_account(5))
        await db.commit()
        stale = await db.get(User, 5)
        stale.password_hash = 'not-flushed'

        fresh = await account_handover.lock_user_row(db, 5)

    assert fresh is stale
    assert fresh.password_hash == 'typed-by-buyer'


# --------------------------------------------------------------------------- ссылки подписок


class _PanelApi:
    def __init__(self, *, url: str | None = 'https://panel.example/sub/new', devices_fail: bool = False):
        self.revoked: list[int] = []
        self.devices_reset: list[int] = []
        self._url = url
        self._devices_fail = devices_fail

    async def revoke_user_subscription(self, panel_user_id):
        self.revoked.append(panel_user_id)
        return SimpleNamespace(short_uuid=f'new-{panel_user_id}', subscription_url=self._url, happ_crypto_link='happ')

    async def reset_user_devices(self, panel_user_id):
        if self._devices_fail:
            raise RuntimeError('panel timeout')
        self.devices_reset.append(panel_user_id)
        return True


@pytest.mark.asyncio
async def test_rotated_link_replaces_the_stored_one_and_resets_devices() -> None:
    api = _PanelApi()
    subscription = SimpleNamespace(
        remnawave_short_uuid='old', subscription_url='https://panel.example/sub/old', subscription_crypto_link=None
    )

    assert await rotate_subscription_link(api, subscription, panel_user_id=7) is True

    assert subscription.subscription_url == 'https://panel.example/sub/new'
    assert subscription.remnawave_short_uuid == 'new-7'
    assert subscription.subscription_crypto_link == 'happ'
    assert api.devices_reset == [7]


@pytest.mark.asyncio
async def test_link_is_kept_when_the_panel_returns_none() -> None:
    subscription = SimpleNamespace(
        remnawave_short_uuid='old', subscription_url='old-url', subscription_crypto_link=None
    )

    assert await rotate_subscription_link(_PanelApi(url=None), subscription, panel_user_id=7) is False

    assert subscription.subscription_url == 'old-url'


@pytest.mark.asyncio
async def test_device_reset_failure_does_not_undo_the_new_link() -> None:
    subscription = SimpleNamespace(
        remnawave_short_uuid='old', subscription_url='old-url', subscription_crypto_link=None
    )

    assert await rotate_subscription_link(_PanelApi(devices_fail=True), subscription, panel_user_id=7) is True

    assert subscription.subscription_url == 'https://panel.example/sub/new'


def _panel_service(monkeypatch, api, *, configured: bool = True) -> None:
    from app.services import subscription_service

    @asynccontextmanager
    async def client():
        yield api

    monkeypatch.setattr(
        subscription_service,
        'SubscriptionService',
        MagicMock(return_value=SimpleNamespace(is_configured=configured, get_api_client=client)),
    )


def _subscription(sub_id: int, user_id: int, remnawave_id: int | None) -> Subscription:
    return Subscription(
        id=sub_id,
        user_id=user_id,
        status='active',
        start_date=datetime.now(UTC),
        end_date=LATER,
        remnawave_id=remnawave_id,
        remnawave_short_id=f's{sub_id}',
        subscription_url=f'https://panel.example/sub/{sub_id}',
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('multi_tariff', 'user_panel_id', 'subs', 'rotated'),
    [
        (True, None, [(10, 100), (11, 101), (12, None)], [100, 101]),
        (False, 200, [(10, None)], [200]),
        (False, None, [(10, None)], []),
    ],
    ids=['multi-tariff', 'single-tariff-user-link', 'not-in-panel'],
)
async def test_handover_rotates_the_links_of_every_panel_account(
    monkeypatch, multi_tariff, user_panel_id, subs, rotated
) -> None:
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: multi_tariff)
    api = _PanelApi()
    _panel_service(monkeypatch, api)
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_account(2, remnawave_id=user_panel_id))
        db.add_all([_subscription(sub_id, 2, panel_id) for sub_id, panel_id in subs])
        db.add(_subscription(99, 3, 300))
        await db.commit()

        await account_handover.rotate_subscription_links(db, 2)
        urls = {row.id: row.subscription_url for row in (await db.execute(select(Subscription))).scalars()}

    assert api.revoked == rotated
    assert urls[99] == 'https://panel.example/sub/99'
    if rotated:
        assert urls[10] == 'https://panel.example/sub/new'


@pytest.mark.asyncio
async def test_rotation_without_a_panel_only_warns(monkeypatch) -> None:
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    api = _PanelApi()
    _panel_service(monkeypatch, api, configured=False)
    warnings: list[str] = []
    monkeypatch.setattr(account_handover.logger, 'warning', lambda message, **_kw: warnings.append(message))
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_account(2))
        db.add(_subscription(10, 2, 100))
        await db.commit()

        await account_handover.rotate_subscription_links(db, 2)

    assert api.revoked == []
    assert warnings


@pytest.mark.asyncio
async def test_rotation_never_raises() -> None:
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=RuntimeError('connection lost'))

    await account_handover.rotate_subscription_links(db, 2)

    db.rollback.assert_awaited_once()
