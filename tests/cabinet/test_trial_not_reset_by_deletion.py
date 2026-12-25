"""Удаление подписки не должно возвращать право на бесплатный триал.

Раньше доступность триала определялась только наличием строк подписок и
отметкой об оплате. Человек брал триал, ждал его окончания, удалял истёкшую
подписку (кабинет DELETE /cabinet/subscriptions/{id} или кнопка в боте) — и
получал новый триал, сколько угодно раз.

Теперь факт получения триала хранится у пользователя (`users.trial_used_at`),
а сам человек триальную подписку удалить не может.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select

from app.cabinet.routes.subscription_modules import multi_tariff, purchase
from app.config import settings
from app.database.models import (
    CisPaySubscription,
    GraceAccessSessionModel,
    PromoGroup,
    ServerSquad,
    Subscription,
    SubscriptionServer,
    SubscriptionStatus,
    Tariff,
    Transaction,
    User,
    UserPromoGroup,
    UserStatus,
    tariff_promo_groups,
)
from tests.fixtures.sqlite_memory import memory_session


TABLES = (
    User.__table__,
    Subscription.__table__,
    Tariff.__table__,
    Transaction.__table__,
    PromoGroup.__table__,
    UserPromoGroup.__table__,
    GraceAccessSessionModel.__table__,
    ServerSquad.__table__,
    SubscriptionServer.__table__,
    CisPaySubscription.__table__,
    tariff_promo_groups,
)


@pytest.fixture
def free_trial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 3)
    monkeypatch.setattr(settings, 'TRIAL_PAYMENT_ENABLED', False)
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'none')
    monkeypatch.setattr(settings, 'TRIAL_TARIFF_ID', 0)
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False)
    monkeypatch.setattr('app.services.checkout_squad_validation.validate_trial_checkout_squads', AsyncMock())
    monkeypatch.setattr('app.database.crud.tariff.get_trial_tariff', AsyncMock(return_value=None))
    monkeypatch.setattr('app.database.crud.server_squad.get_random_trial_squad_uuid', AsyncMock(return_value=None))
    monkeypatch.setattr('app.database.crud.server_squad.get_effective_tariff_squad_uuids', AsyncMock(return_value=[]))
    monkeypatch.setattr('app.services.yandex_offline_conv_service.store_cid_and_fire_trial', AsyncMock(), raising=False)
    monkeypatch.setattr(purchase, 'SubscriptionService', lambda: SimpleNamespace(is_configured=False))


def _user() -> User:
    return User(
        telegram_id=777001,
        first_name='A',
        status=UserStatus.ACTIVE.value,
        language='ru',
        balance_kopeks=0,
    )


async def _expire_all(db, user_id: int) -> Subscription:
    subscription = (await db.execute(select(Subscription).where(Subscription.user_id == user_id))).scalar_one()
    subscription.status = SubscriptionStatus.EXPIRED.value
    subscription.end_date = datetime.now(UTC) - timedelta(minutes=1)
    await db.commit()
    return subscription


async def test_owner_cannot_delete_expired_trial_subscription(monkeypatch, free_trial) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.commit()

        await purchase.activate_trial(None, user, db)
        subscription = await _expire_all(db, user.id)

        with pytest.raises(HTTPException) as exc:
            await multi_tariff.delete_subscription(subscription.id, user, db)

        assert exc.value.status_code == 400
        assert (await db.execute(select(Subscription.id))).scalars().all() == [subscription.id]


async def test_second_trial_refused_after_trial_row_is_gone(monkeypatch, free_trial) -> None:
    """Строка триала пропала (удалена раньше, до запрета) — триал всё равно получен."""
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.commit()

        await purchase.activate_trial(None, user, db)
        await _expire_all(db, user.id)
        await db.execute(delete(Subscription).where(Subscription.user_id == user.id))
        await db.commit()
        await db.refresh(user, ['subscriptions'])
        assert user.subscriptions == []

        with pytest.raises(HTTPException) as exc:
            await purchase.activate_trial(None, user, db)

        assert exc.value.status_code == 400
        assert exc.value.detail == 'Trial already used'
        assert (await db.execute(select(Subscription.id))).scalars().all() == []


async def test_regular_expired_subscription_can_still_be_deleted(monkeypatch) -> None:
    deleted = AsyncMock()
    monkeypatch.setattr('app.services.subscription_deletion_service.delete_subscription_record', deleted)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.flush()
        subscription = Subscription(
            user_id=user.id,
            status=SubscriptionStatus.EXPIRED.value,
            is_trial=False,
            start_date=datetime.now(UTC) - timedelta(days=40),
            end_date=datetime.now(UTC) - timedelta(days=10),
            remnawave_short_id='paidexp',
        )
        db.add(subscription)
        await db.commit()

        assert await multi_tariff.delete_subscription(subscription.id, user, db) == {'message': 'Subscription deleted'}
        deleted.assert_awaited_once()
