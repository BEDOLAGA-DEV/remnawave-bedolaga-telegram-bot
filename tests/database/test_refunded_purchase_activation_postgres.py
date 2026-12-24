"""Покупка на лендинге или подарок, возвращённые целиком до выдачи, больше не активируются.

Решение владельца: после полного возврата или проигранного чарджбэка невыданная покупка
закрывается (FAILED — выходит из повторов и «ожидает активации»), а уже выданная подписка
не трогается. Частичный возврат не блокирует. Возврат и активация берут одну строку покупки
FOR UPDATE — исход гонки ровно один (PostgreSQL).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, text

from app.database.models import Base, GuestPurchase, GuestPurchaseStatus, TabPayPayment, User
from app.services import guest_purchase_service
from app.services.gift_claim_service import GiftClaimRefundedError, claim_gift_for_user
from app.services.payment.tabpay import TabPayPaymentMixin
from tests.fixtures.postgres_db import postgres_sessions


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
AMOUNT = 20_000
TOKEN = 'p' * 64


@pytest.fixture(autouse=True)
def alerts(monkeypatch):
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr('app.services.raffle.annul._kick', AsyncMock())
    alert = MagicMock()
    monkeypatch.setattr('app.services.payment.provider_reversals.alert_logger', alert)
    return alert


async def _seed(db, *, status: str, is_gift: bool = False, user_id: int | None = 1):
    db.add_all([User(id=1, telegram_id=1, balance_kopeks=0), User(id=3, telegram_id=3, balance_kopeks=0)])
    await db.flush()
    db.add(
        GuestPurchase(
            token=TOKEN,
            contact_type='email',
            contact_value='buyer@example.com',
            period_days=30,
            amount_kopeks=AMOUNT,
            is_gift=is_gift,
            status=status,
            user_id=user_id,
            payment_method='tabpay',
            payment_id='tp-x',
            paid_at=datetime.now(UTC),
        )
    )
    db.add(
        TabPayPayment(
            order_id='tp-x',
            amount_kopeks=AMOUNT,
            status='success',
            is_paid=True,
            tabpay_payment_id='tx',
            metadata_json={'purpose': 'guest_purchase', 'purchase_token': TOKEN},
        )
    )
    await db.commit()


async def _refund(db, amount=AMOUNT, refund_id='tx'):
    payload = {'id': refund_id, 'orderId': 'tp-x', 'status': 'REFUNDED', 'amountKopecks': amount}
    return await TabPayPaymentMixin().process_tabpay_callback(db, payload)


async def _status(db) -> str:
    await db.rollback()
    return await db.scalar(select(GuestPurchase.status))


async def test_full_refund_closes_a_pending_activation_and_activation_is_refused(postgres_database, alerts):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await _seed(db, status=GuestPurchaseStatus.PENDING_ACTIVATION.value)
        assert await _refund(db)
        assert await _status(db) == GuestPurchaseStatus.FAILED.value  # вне очередей повтора и «ожидает активации»
        assert alerts.error.call_args.kwargs['alert_kind'] == 'before_activation_blocked'

        with pytest.raises(guest_purchase_service.GuestPurchaseRefundedError) as error:
            await guest_purchase_service.activate_purchase(db, TOKEN)
        assert error.value.as_detail()['code'] == 'purchase_refunded'


async def test_paid_purchase_refunded_before_fulfilment_is_not_delivered(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await _seed(db, status=GuestPurchaseStatus.PAID.value, user_id=None)
        purchase = await db.scalar(select(GuestPurchase))
        purchase.refunded_kopeks = AMOUNT  # возврат учтён, статус ещё PAID (старый путь)
        await db.commit()

        result = await guest_purchase_service.fulfill_purchase(db, TOKEN)
        assert result.status == GuestPurchaseStatus.FAILED.value
        assert await _status(db) == GuestPurchaseStatus.FAILED.value
        assert await db.scalar(select(GuestPurchase.user_id)) is None  # аккаунт не создавался


async def test_partial_refund_does_not_block(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await _seed(db, status=GuestPurchaseStatus.PENDING_ACTIVATION.value)
        purchase = await db.scalar(select(GuestPurchase))
        purchase.refunded_kopeks = AMOUNT - 1
        await db.commit()
        purchase = await db.scalar(select(GuestPurchase).with_for_update())
        assert guest_purchase_service.refuse_if_refunded(purchase) is False
        assert purchase.status == GuestPurchaseStatus.PENDING_ACTIVATION.value


async def test_refunded_gift_cannot_be_claimed(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await _seed(db, status=GuestPurchaseStatus.PAID.value, is_gift=True, user_id=None)
        assert await _refund(db)
        assert await guest_purchase_service.get_claimable_gift(db, TOKEN, for_update=False) is None
        with pytest.raises(GiftClaimRefundedError):
            await claim_gift_for_user(db, 3, TOKEN)
        assert await _status(db) == GuestPurchaseStatus.FAILED.value
        assert await db.scalar(select(GuestPurchase.user_id)) is None  # не привязан к получателю


async def test_delivered_purchase_is_not_touched_by_a_full_refund(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await _seed(db, status=GuestPurchaseStatus.DELIVERED.value)
        assert await _refund(db)
        assert await _status(db) == GuestPurchaseStatus.DELIVERED.value


async def _wait_for_waiter(observer):
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    for _ in range(250):
        found = (await observer.execute(query)).scalar()
        await observer.rollback()
        if found:
            return
        await asyncio.sleep(0.02)
    raise AssertionError('возврат не встал в очередь за строкой покупки')


async def test_activation_holding_the_row_wins_and_the_refund_leaves_it_delivered(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=3) as (activation, refund, observer):
        await _seed(activation, status=GuestPurchaseStatus.PENDING_ACTIVATION.value)
        # Активация держит строку покупки, как activate_purchase, и выдаёт подписку.
        purchase = await activation.scalar(select(GuestPurchase).with_for_update())
        refunding = asyncio.create_task(_refund(refund))
        await _wait_for_waiter(observer)
        purchase.status = GuestPurchaseStatus.DELIVERED.value
        await activation.commit()
        assert await asyncio.wait_for(refunding, 20)

        assert await _status(activation) == GuestPurchaseStatus.DELIVERED.value  # выданное не трогаем
        assert await activation.scalar(select(GuestPurchase.refunded_kopeks)) == AMOUNT


async def test_refund_holding_the_row_wins_and_the_activation_is_refused(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=3) as (refund, activation, observer):
        await _seed(refund, status=GuestPurchaseStatus.PENDING_ACTIVATION.value)
        # Возврат взял строку покупки первым; активация ждёт и после него отказывает.
        locked = await refund.scalar(select(GuestPurchase).with_for_update())
        activating = asyncio.create_task(guest_purchase_service.activate_purchase(activation, TOKEN))
        await _wait_for_waiter(observer)
        locked.refunded_kopeks = AMOUNT
        guest_purchase_service.refuse_if_refunded(locked)
        await refund.commit()
        with pytest.raises(guest_purchase_service.GuestPurchaseRefundedError):
            await asyncio.wait_for(activating, 20)
        assert await _status(refund) == GuestPurchaseStatus.FAILED.value
