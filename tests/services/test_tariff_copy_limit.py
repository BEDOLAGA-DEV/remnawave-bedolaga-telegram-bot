"""Копии тарифа держат лимит MAX_ACTIVE_SUBSCRIPTIONS.

До копий число живых подписок в мультитарифе ограничивалось числом тарифов.
Копии это снимают, поэтому каждый путь, который заводит новую копию, сверяется
с лимитом до списания, а создание подписки повторяет проверку как страховку.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database.crud import subscription as sub_crud
from app.database.crud.landing import generate_purchase_token
from app.database.models import Base, GuestPurchase, GuestPurchaseStatus, Subscription, Tariff, User
from tests.fixtures.sqlite_memory import memory_session


_TABLES = list(Base.metadata.sorted_tables)
NOW = datetime.now(UTC)


@pytest.fixture
def multi_tariff(monkeypatch):
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', True)
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MAX_ACTIVE_SUBSCRIPTIONS', 2)


def _live(sub_id: int, *, copy_key: str | None = None, is_trial: bool = False) -> Subscription:
    return Subscription(
        id=sub_id,
        user_id=20,
        tariff_id=1,
        status='trial' if is_trial else 'active',
        is_trial=is_trial,
        start_date=NOW - timedelta(days=1),
        end_date=NOW + timedelta(days=10),
        device_limit=1,
        remnawave_short_id=f'own-{sub_id}',
        copy_key=copy_key,
    )


async def _seed(db, *subscriptions: Subscription) -> None:
    db.add_all(
        [
            Tariff(
                id=1, name='Premium', is_active=True, device_limit=1, traffic_limit_gb=50, period_prices={'30': 300}
            ),
            User(id=20, telegram_id=22222, username='owner', balance_kopeks=0),
            *subscriptions,
        ]
    )
    await db.commit()


async def _count(db) -> int:
    return len((await db.execute(select(Subscription).where(Subscription.user_id == 20))).scalars().all())


async def test_copy_at_the_limit_is_refused_before_insert(monkeypatch, multi_tariff):
    async with memory_session(monkeypatch, _TABLES) as db:
        await _seed(db, _live(5), _live(6, copy_key='a' * 32))

        with pytest.raises(sub_crud.TariffCopyLimitError) as refused:
            await sub_crud.create_paid_subscription(
                db, user_id=20, duration_days=30, tariff_id=1, copy_key=sub_crud.new_tariff_copy_key(), commit=False
            )

        assert refused.value.as_detail() == {
            'code': 'max_subscriptions_reached',
            'message': 'Maximum number of subscriptions reached',
            'max': 2,
        }
        await db.rollback()
        assert await _count(db) == 2


async def test_trial_does_not_take_a_slot(monkeypatch, multi_tariff):
    async with memory_session(monkeypatch, _TABLES) as db:
        await _seed(db, _live(5))

        await sub_crud.ensure_tariff_copy_allowed(db, 20)  # один платный — копия ещё помещается


async def test_replay_of_the_same_copy_still_hits_the_key(monkeypatch, multi_tariff):
    """Повтор той же покупки у лимита — прежний отказ уникальности, а не лимит."""
    async with memory_session(monkeypatch, _TABLES) as db:
        await _seed(db, _live(5), _live(6, copy_key='a' * 32))

        with pytest.raises(IntegrityError) as replay:
            await sub_crud.create_paid_subscription(
                db, user_id=20, duration_days=30, tariff_id=1, copy_key='a' * 32, commit=False
            )
        assert not isinstance(replay.value, sub_crud.TariffAlreadyActiveError)


async def test_copy_key_is_ignored_in_single_tariff_mode(monkeypatch):
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    async with memory_session(monkeypatch, _TABLES) as db:
        await _seed(db)

        created = await sub_crud.create_paid_subscription(
            db, user_id=20, duration_days=30, tariff_id=1, copy_key='k' * 32, commit=False
        )

        assert created.copy_key is None


async def test_recurrent_copy_placeholder_respects_the_limit(monkeypatch, multi_tariff):
    async with memory_session(monkeypatch, _TABLES) as db:
        await _seed(db, _live(5), _live(6, copy_key='a' * 32))
        tariff = await db.get(Tariff, 1)

        with pytest.raises(sub_crud.TariffCopyLimitError):
            await sub_crud.create_sbp_pending_subscription(
                db, 20, tariff, commit=False, copy_key=sub_crud.new_tariff_copy_key()
            )


async def test_recurrent_copy_checkout_is_refused_at_the_limit(monkeypatch, multi_tariff):
    from app.services.recurrent_purchase_selection import _resolve_new_device_target, resolve_new_copy_placeholder

    async with memory_session(monkeypatch, _TABLES) as db:
        await _seed(db, _live(5), _live(6, copy_key='a' * 32))
        tariff = await db.get(Tariff, 1)
        user = SimpleNamespace(id=20, get_primary_promo_group=lambda: None)

        with pytest.raises(sub_crud.TariffCopyLimitError):
            await _resolve_new_device_target(db, user, tariff, None, as_copy=True)
        with pytest.raises(sub_crud.TariffCopyLimitError):
            await resolve_new_copy_placeholder(db, user_id=20, tariff=tariff)


async def test_cabinet_copy_preview_answers_max_subscriptions(monkeypatch, multi_tariff):
    from app.cabinet.routes.subscription_modules import purchase
    from app.cabinet.schemas.subscription import TariffPurchasePreviewRequest

    async with memory_session(monkeypatch, _TABLES) as db:
        await _seed(db, _live(5), _live(6, copy_key='a' * 32))
        user = await db.get(User, 20)
        tariff = await db.get(Tariff, 1)

        with pytest.raises(HTTPException) as refused:
            await purchase._resolve_tariff_purchase_target(
                db, user, tariff, TariffPurchasePreviewRequest(tariff_id=1, period_days=30, as_copy=True)
            )

        assert refused.value.status_code == 409
        assert refused.value.detail['code'] == 'max_subscriptions_reached'
        assert refused.value.detail['max'] == 2


async def test_gift_activation_as_copy_respects_the_limit(monkeypatch, multi_tariff):
    from app.services.gift_claim_service import claim_gift_for_user
    from app.services.guest_purchase_service import GuestPurchaseError

    async with memory_session(monkeypatch, _TABLES) as db:
        await _seed(db, _live(5), _live(6, copy_key='a' * 32))
        token = generate_purchase_token()
        db.add(
            GuestPurchase(
                token=token,
                contact_type='email',
                contact_value='gift@example.com',
                is_gift=True,
                status=GuestPurchaseStatus.PAID.value,
                tariff_id=1,
                period_days=30,
                amount_kopeks=300,
            )
        )
        await db.commit()

        with patch('app.services.subscription_service.SubscriptionService.create_remnawave_user', AsyncMock()):
            with pytest.raises(GuestPurchaseError) as refused:
                await claim_gift_for_user(db, claimant_user_id=20, claim_input=token, as_copy=True)

        assert refused.value.status_code == 409
        assert refused.value.message == 'Maximum number of subscriptions reached'
        await db.rollback()
        assert await _count(db) == 2
