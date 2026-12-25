"""/email/verify завершает регистрацию по email — ровно один раз.

Регистрация по email только записывает пригласившего и кампанию. После
подтверждения ящика ``/email/verify`` выдаёт отложенное: аккаунт панели с тем же
email, бонус кампании и реферальную регистрацию (награды за регистрацию,
реферальный конкурс). Повтор подтверждения второй раз ничего не выдаёт:

* ссылка одноразовая — токен снимается одним ``UPDATE ... RETURNING``, и дальше
  проходит только запрос, который его снял;
* кампания снимается после первого раза;
* реферальную регистрацию защищает строка ``referral_registration_pending`` под
  частичным уникальным индексом — он объявлен и в модели, поэтому есть и в базе,
  созданной через ``create_all``.

Здесь работает настоящая ``process_referral_registration`` и настоящая запись
строки начисления на SQLite; подменены внешние сервисы и выдача токенов.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.cabinet.routes import auth as auth_routes
from app.cabinet.schemas.auth import EmailVerifyRequest
from app.config import settings
from app.database.models import ReferralEarning, User
from tests.fixtures.sqlite_memory import memory_session


TABLES = [User.__table__, ReferralEarning.__table__]
REFERRER_ID = 77
FIRST_LINK = 'token-1'


@asynccontextmanager
async def _no_bot():
    yield None


async def _seed(db, *, token: str = FIRST_LINK, **overrides) -> User:
    referrer = User(id=REFERRER_ID, telegram_id=None, email='partner@example.com', language='ru', status='active')
    fields = dict(
        auth_type='email',
        email='invited@example.com',
        email_verified=False,
        email_verification_token=token,
        email_verification_expires=datetime.now(UTC) + timedelta(hours=1),
        pending_campaign_slug='spring',
        referred_by_id=REFERRER_ID,
        first_name='Invited',
        language='ru',
        status='active',
    )
    fields.update(overrides)
    user = User(**fields)
    db.add_all([referrer, user])
    await db.commit()
    return user


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch):
    import app.services.referral_reward_service as reward_service
    from app import bot_factory
    from app.services import referral_service
    from app.services.campaign_service import AdvertisingCampaignService
    from app.services.referral_contest_service import referral_contest_service

    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.11'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(
        auth_routes,
        '_create_auth_response',
        AsyncMock(side_effect=lambda *_a, **_k: SimpleNamespace(refresh_token='r', campaign_bonus=None, user=None)),
    )
    monkeypatch.setattr(auth_routes, '_store_refresh_token', AsyncMock())
    monkeypatch.setattr(auth_routes, '_user_to_response', MagicMock(return_value='user-response'))
    panel_sync = AsyncMock()
    monkeypatch.setattr(auth_routes, '_sync_subscription_from_panel_by_email', panel_sync)
    attribute_campaign = AsyncMock(return_value=None)
    monkeypatch.setattr(AdvertisingCampaignService, 'attribute_campaign', attribute_campaign)
    monkeypatch.setattr(bot_factory, 'create_bot', lambda *a, **k: _no_bot())

    async def get_user_by_id(db, user_id):
        return await db.get(User, user_id)

    monkeypatch.setattr(referral_service, 'get_user_by_id', get_user_by_id)
    monkeypatch.setattr(referral_service, 'get_user_campaign_id', AsyncMock(return_value=None))
    contest = AsyncMock()
    monkeypatch.setattr(referral_contest_service, 'on_referral_registration', contest)
    monkeypatch.setattr(type(settings), 'is_referral_levels_scheme', lambda self: True)
    registration_rewards = AsyncMock(return_value=[])
    monkeypatch.setattr(reward_service, 'award_referral_rewards', registration_rewards)
    return SimpleNamespace(
        panel_sync=panel_sync,
        attribute_campaign=attribute_campaign,
        contest=contest,
        registration_rewards=registration_rewards,
    )


async def _verify(db, token: str, *, session_user=None, session_method=None):
    return await auth_routes.verify_email(
        request=EmailVerifyRequest(token=token),
        raw_request=SimpleNamespace(client=SimpleNamespace(host='203.0.113.11'), headers={}),  # type: ignore[arg-type]
        db=db,
        session_user=session_user,
        session_method=session_method,
    )


async def _pending_rows(db) -> list[tuple[int, int]]:
    rows = await db.execute(
        select(ReferralEarning.user_id, ReferralEarning.referral_id).where(
            ReferralEarning.reason == 'referral_registration_pending'
        )
    )
    return [tuple(row) for row in rows.all()]


@pytest.mark.asyncio
async def test_verification_completes_the_deferred_registration_once(monkeypatch, services) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db)

        response = await _verify(db, 'token-1')

        await db.refresh(user)
        assert user.email_verified is True
        assert user.email_verification_source == 'cabinet'
        assert user.email_verification_token is None
        assert user.pending_campaign_slug is None
        assert response.user == 'user-response', 'ответ несёт пользователя уже с подтверждённым адресом'
        assert services.panel_sync.await_count == 1
        services.attribute_campaign.assert_awaited_once()
        assert services.attribute_campaign.await_args.args[2] == 'spring'
        assert await _pending_rows(db) == [(REFERRER_ID, user.id)]
        services.contest.assert_awaited_once()
        services.registration_rewards.assert_awaited_once()


@pytest.mark.asyncio
async def test_replaying_the_same_link_grants_nothing_again(monkeypatch, services) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user_id = (await _seed(db)).id
        await _verify(db, 'token-1')

        with pytest.raises(HTTPException) as replay:
            await _verify(db, 'token-1')

        assert replay.value.status_code == 400
        assert replay.value.detail == 'Invalid verification token'
        assert services.panel_sync.await_count == 1
        assert services.attribute_campaign.await_count == 1
        assert await _pending_rows(db) == [(REFERRER_ID, user_id)]
        assert services.contest.await_count == 1
        assert services.registration_rewards.await_count == 1


@pytest.mark.asyncio
async def test_link_is_claimed_before_anything_is_granted(monkeypatch, services) -> None:
    """Токен снимается в том же запросе, что его проверяет: второй запрос не застаёт его вовсе."""
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        executed: list[str] = []
        original_execute = db.execute

        async def spy(statement, *args, **kwargs):
            executed.append(type(statement).__name__)
            return await original_execute(statement, *args, **kwargs)

        monkeypatch.setattr(db, 'execute', spy)
        await _verify(db, 'token-1')

    assert executed[0] == 'Update', 'первым запросом ссылка гасится, а не читается'


@pytest.mark.asyncio
async def test_expired_link_is_refused_and_kept(monkeypatch, services) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db, email_verification_expires=datetime.now(UTC) - timedelta(minutes=1))

        with pytest.raises(HTTPException) as expired:
            await _verify(db, 'token-1')

        assert expired.value.detail == 'Verification token has expired'
        await db.refresh(user)
        assert user.email_verification_token == 'token-1', 'повторное открытие снова скажет «истекла»'
        assert user.email_verified is False
        services.panel_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_second_confirmation_does_not_repeat_referral_rewards_or_campaign(monkeypatch, services) -> None:
    """Новый токен на тот же аккаунт: подтверждение проходит, но выдавать уже нечего."""
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db)
        await _verify(db, 'token-1')
        user.email_verified = False
        user.email_verification_token = 'token-2'
        user.email_verification_expires = datetime.now(UTC) + timedelta(hours=1)
        await db.commit()

        await _verify(db, 'token-2')

        await db.refresh(user)
        assert user.email_verified is True
        assert await _pending_rows(db) == [(REFERRER_ID, user.id)], 'вторая строка регистрации не пишется'
        assert services.contest.await_count == 1
        assert services.registration_rewards.await_count == 1
        assert services.attribute_campaign.await_count == 1, 'кампания уже снята после первого подтверждения'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'overrides',
    [{'referred_by_id': None}, {'auth_type': 'telegram', 'telegram_id': 700100400}],
    ids=['no-referrer', 'telegram-account'],
)
async def test_verification_skips_referral_registration_when_not_deferred(monkeypatch, services, overrides) -> None:
    """Telegram-аккаунт прошёл реферальную регистрацию при входе в бота — подтверждение почты её не повторяет."""
    async with memory_session(monkeypatch, TABLES) as db:
        user = await _seed(db, **overrides)

        # Адрес аккаунта с Telegram подтверждается из входа через Telegram.
        session = {'session_user': user, 'session_method': 'telegram'} if user.telegram_id else {}
        await _verify(db, 'token-1', **session)

        assert await _pending_rows(db) == []
        services.contest.assert_not_awaited()
        services.registration_rewards.assert_not_awaited()


@pytest.mark.asyncio
async def test_schema_from_models_rejects_a_second_registration_marker(monkeypatch) -> None:
    """База, созданная через create_all (свежая установка), держит тот же индекс, что миграция 0085."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all(
            [
                User(id=1, email='a@example.com', language='ru', status='active'),
                User(id=2, email='b@example.com', language='ru', status='active'),
            ]
        )
        await db.commit()
        db.add(ReferralEarning(user_id=1, referral_id=2, amount_kopeks=0, reason='referral_registration_pending'))
        await db.commit()
        # Другие строки той же пары повторяться могут: каждая комиссия — своя запись.
        db.add_all(
            [
                ReferralEarning(user_id=1, referral_id=2, amount_kopeks=100, reason='referral_commission_topup'),
                ReferralEarning(user_id=1, referral_id=2, amount_kopeks=100, reason='referral_commission_topup'),
            ]
        )
        await db.commit()

        db.add(ReferralEarning(user_id=1, referral_id=2, amount_kopeks=0, reason='referral_registration_pending'))
        with pytest.raises(IntegrityError):
            await db.commit()
