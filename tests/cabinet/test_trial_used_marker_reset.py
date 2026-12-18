"""Отметка «триал получен» (`users.trial_used_at`) и все способы её снять.

Отметка живёт отдельно от подписок, поэтому удаление строки триала её не
снимает. Открыть триал заново может только админ: кнопка «Сбросить триал» в
кабинете (`trial_reset_at` позже отметки) и ботовая «Сбросить триалы». Если
активация сорвалась и подписка откатилась, триал человеку возвращается.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete

from app.cabinet.routes import admin_users
from app.config import settings
from app.database.crud.subscription import (
    activate_pending_subscription,
    activate_pending_trial_subscription,
    create_pending_trial_subscription,
    create_trial_subscription,
    reset_trials_for_users_without_paid_subscription,
)
from app.database.models import Base, Subscription, SubscriptionStatus, User, UserStatus
from app.services.trial_activation_service import (
    claim_trial_for_user,
    release_trial_claim,
    rollback_trial_subscription_activation,
)
from tests.fixtures.sqlite_memory import memory_session


TABLES = tuple(Base.metadata.sorted_tables)

NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def classic_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr('app.services.subscription_service.SubscriptionService', lambda: _NoPanel())


class _NoPanel(SimpleNamespace):
    is_configured = False


def _user(**extra) -> User:
    return User(
        telegram_id=1,
        first_name='U',
        status=UserStatus.ACTIVE.value,
        language='ru',
        balance_kopeks=0,
        **extra,
    )


async def _new_trial(db, user_id: int) -> Subscription:
    return await create_trial_subscription(db, user_id, duration_days=3, connected_squads=['sq'])


def test_trial_mark_alone_closes_the_trial() -> None:
    user = _user(trial_used_at=NOW - timedelta(days=5))
    user.subscriptions = []

    assert user.is_trial_already_used() is True


def test_admin_reset_after_the_mark_reopens_the_trial() -> None:
    user = _user(trial_used_at=NOW - timedelta(days=5), trial_reset_at=NOW - timedelta(days=1))
    user.subscriptions = []

    assert user.is_trial_already_used() is False


async def test_deleted_trial_row_keeps_trial_used(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.commit()

        await _new_trial(db, user.id)
        await db.execute(delete(Subscription).where(Subscription.user_id == user.id))
        await db.commit()
        await db.refresh(user, ['subscriptions'])

        assert user.trial_used_at is not None
        assert user.is_trial_already_used() is True


async def test_cabinet_admin_reset_reopens_trial_without_rows(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user(trial_used_at=NOW - timedelta(days=10))
        db.add(user)
        await db.commit()
        await db.refresh(user, ['subscriptions'])
        assert user.is_trial_already_used() is True

        response = await admin_users.reset_user_trial(
            user_id=user.id, request=admin_users.ResetTrialRequest(), admin=_user(), db=db
        )

        assert response.success is True
        assert response.trial_available is True

        # Сброс одноразовый: новый триал снова закрывает доступ.
        await _new_trial(db, user.id)
        await db.refresh(user, ['subscriptions'])
        assert user.is_trial_already_used() is True


async def test_bot_bulk_trial_reset_reopens_trial(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.commit()
        subscription = await _new_trial(db, user.id)
        subscription.status = SubscriptionStatus.EXPIRED.value
        subscription.end_date = NOW - timedelta(days=1)
        await db.commit()

        assert await reset_trials_for_users_without_paid_subscription(db) == 1

        await db.refresh(user, ['subscriptions'])
        assert user.subscriptions == []
        assert user.trial_used_at is None
        assert user.is_trial_already_used() is False


async def test_rolled_back_activation_returns_the_trial(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.commit()

        assert await claim_trial_for_user(db, user.id) is not None
        subscription = await _new_trial(db, user.id)

        assert await rollback_trial_subscription_activation(db, subscription) is True

        await db.refresh(user, ['subscriptions'])
        assert user.trial_used_at is None
        assert user.is_trial_already_used() is False


async def test_claim_refuses_a_used_trial(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user(trial_used_at=NOW - timedelta(days=2))
        db.add(user)
        await db.commit()

        assert await claim_trial_for_user(db, user.id) is None


async def test_activation_failed_before_subscription_returns_the_trial(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.commit()

        assert await claim_trial_for_user(db, user.id) is not None
        await db.commit()  # например, списание за платный триал уже сохранено

        await release_trial_claim(db, user.id)
        await db.commit()

        await db.refresh(user, ['subscriptions'])
        assert user.trial_used_at is None
        assert user.is_trial_already_used() is False


async def test_claim_keeps_unsaved_changes_of_the_user(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.commit()

        user.balance_kopeks = 500  # ещё не сохранено
        assert await claim_trial_for_user(db, user.id) is user
        await db.commit()

        await db.refresh(user)
        assert user.balance_kopeks == 500
        assert user.trial_used_at is not None


async def test_paid_trial_activated_by_payment_is_marked(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.commit()
        pending = await create_pending_trial_subscription(db, user.id, duration_days=3)
        await db.refresh(user, ['subscriptions'])
        assert user.is_trial_already_used() is False

        activated = await activate_pending_trial_subscription(db, pending.id, user.id)

        assert activated is not None
        assert activated.status == SubscriptionStatus.ACTIVE.value
        await db.refresh(user, ['subscriptions'])
        assert user.trial_used_at is not None
        assert user.is_trial_already_used() is True


async def test_paid_trial_activation_is_not_repeated(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.commit()
        pending = await create_pending_trial_subscription(db, user.id, duration_days=3)
        pending_id = pending.id

        assert await activate_pending_trial_subscription(db, pending_id, user.id) is not None
        assert await activate_pending_trial_subscription(db, pending_id, user.id) is None


async def test_pending_trial_activated_as_order_is_marked(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        db.add(user)
        await db.commit()
        pending = await create_pending_trial_subscription(db, user.id, duration_days=3)

        activated = await activate_pending_subscription(db, user.id, period_days=3, subscription_id=pending.id)

        assert activated is not None
        await db.refresh(user, ['subscriptions'])
        assert user.trial_used_at is not None
