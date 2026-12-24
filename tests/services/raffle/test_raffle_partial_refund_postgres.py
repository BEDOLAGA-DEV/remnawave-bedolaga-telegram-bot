"""Частичный возврат пересчитывает билеты по остатку платежа (PostgreSQL).

Остаток = платёж − все возвраты (``transactions.refunded_kopeks``). Билеты — по
порогам розыгрыша на момент начисления, не больше выданных; лишние аннулируются
начиная с последних выданных, остаток ниже порога — начисление целиком.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import (
    Base,
    RaffleDrawEntry,
    RafflePaymentAward,
    RafflePrize,
    RaffleThreshold,
    RaffleTicket,
    RaffleWinner,
    Transaction,
    User,
)
from app.services.payment_refund_share import clear_source_refund, reverse_rewards_for_refund
from app.services.raffle import accrual, annul, freeze, live
from tests.fixtures.postgres_db import postgres_sessions

from ._support import NOW, make_raffle, make_tx, user


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
THRESHOLDS = ((10_000, 1), (20_000, 3))
TIMEOUT = 20


def _maker(session):
    return async_sessionmaker(session.bind, expire_on_commit=False, autoflush=False)


@pytest.fixture(autouse=True)
def no_kick(monkeypatch):
    async def fake(transaction_id):
        return None

    monkeypatch.setattr(annul, '_kick', fake)


async def _refund(db, tx_id: int, amount: int, *, payer_id: int = 1) -> None:
    """Как платёжный путь: плательщик под блокировкой, доля, запрос — один commit; затем обработчик."""
    await db.execute(select(User.id).where(User.id == payer_id).with_for_update())
    await reverse_rewards_for_refund(db, tx_id, amount)
    await db.commit()


async def _process(db) -> None:
    await annul.process_annul_requests(session_factory=_maker(db))
    await db.rollback()


async def _tickets(db, tx_id: int) -> list[tuple[int, str]]:
    award_ids = select(RafflePaymentAward.id).where(RafflePaymentAward.transaction_id == tx_id)
    rows = await db.execute(
        select(RaffleTicket.id, RaffleTicket.status)
        .where(RaffleTicket.award_id.in_(award_ids))
        .order_by(RaffleTicket.id)
    )
    return [tuple(row) for row in rows.all()]


async def _award_status(db, tx_id: int) -> str:
    return await db.scalar(select(RafflePaymentAward.status).where(RafflePaymentAward.transaction_id == tx_id))


async def _seed(db, *, amount=30_000, thresholds=THRESHOLDS, **raffle_kwargs):
    db.add(user(1))
    await db.commit()
    raffle = await make_raffle(db, thresholds=thresholds, **raffle_kwargs)
    tx = await make_tx(db, 1, amount, external_id='p-1')
    return raffle, tx.id


async def test_refund_above_threshold_keeps_tickets_and_below_trims_newest_first(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        raffle, tx_id = await _seed(db)
        await accrual.accrue_transaction(db, tx_id)
        await db.commit()
        issued = await _tickets(db, tx_id)
        assert [status for _, status in issued] == ['active'] * 3
        snapshot = await db.scalar(select(RafflePaymentAward.thresholds_snapshot))
        assert snapshot == [[10_000, 1], [20_000, 3]]

        # Остаток 25 000 — всё ещё порог «20 000 → 3»: ничего не снимается.
        await _refund(db, tx_id, 5_000)
        await _process(db)
        assert [status for _, status in await _tickets(db, tx_id)] == ['active'] * 3

        # Пороги поменяли после начисления — считается по снимку.
        await db.execute(RaffleThreshold.__table__.delete().where(RaffleThreshold.raffle_id == raffle.id))
        db.add(RaffleThreshold(raffle_id=raffle.id, min_amount_kopeks=1_000, tickets_count=50))
        await db.commit()

        # Остаток 15 000 — порог «10 000 → 1»: остаётся самый ранний билет.
        await _refund(db, tx_id, 10_000)
        await _process(db)
        tickets = await _tickets(db, tx_id)
        assert tickets == [(issued[0][0], 'active'), (issued[1][0], 'annulled'), (issued[2][0], 'annulled')]
        assert await _award_status(db, tx_id) == 'active'

        # Повторная обработка с тем же остатком ничего не меняет.
        await annul.safe_annul_for_transaction(db, tx_id, reason='payment_refund')
        await db.commit()
        await _process(db)
        assert await _tickets(db, tx_id) == tickets

        # Остаток 5 000 — ниже порога: начисление аннулировано целиком.
        await _refund(db, tx_id, 10_000)
        await _process(db)
        assert {status for _, status in await _tickets(db, tx_id)} == {'annulled'}
        assert await _award_status(db, tx_id) == 'annulled'


async def test_cap_is_respected_when_the_remainder_still_earns_more(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        _, tx_id = await _seed(db, max_tickets_per_user=2)
        await accrual.accrue_transaction(db, tx_id)
        await db.commit()
        assert [status for _, status in await _tickets(db, tx_id)] == ['active'] * 2

        await _refund(db, tx_id, 5_000)  # остаток даёт 3, выдано 2 — остаются 2
        await _process(db)
        assert [status for _, status in await _tickets(db, tx_id)] == ['active'] * 2

        await _refund(db, tx_id, 10_000)  # остаток даёт 1
        await _process(db)
        assert [status for _, status in await _tickets(db, tx_id)] == ['active', 'annulled']


async def test_refund_before_accrual_accrues_by_the_remainder(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        _, tx_id = await _seed(db)
        await _refund(db, tx_id, 15_000)
        await _process(db)
        # Начисления ещё не было — «надгробия» нет, сверка начисляет по остатку 15 000.
        assert await db.scalar(select(RafflePaymentAward.id)) is None
        await accrual.accrue_transaction(db, tx_id)
        await db.commit()
        assert [status for _, status in await _tickets(db, tx_id)] == ['active']
        assert await db.scalar(select(RafflePaymentAward.amount_kopeks)) == 30_000


async def test_full_refund_through_partials_annuls_everything(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        _, tx_id = await _seed(db)
        await accrual.accrue_transaction(db, tx_id)
        await db.commit()
        await _refund(db, tx_id, 12_000)
        await _refund(db, tx_id, 18_000)
        await _process(db)
        assert {status for _, status in await _tickets(db, tx_id)} == {'annulled'}
        assert await _award_status(db, tx_id) == 'annulled'
        assert await db.scalar(select(Transaction.refunded_kopeks).where(Transaction.id == tx_id)) == 30_000


async def _frozen_with_winner(db):
    """Розыгрыш заморожен, победа зафиксирована на последнем билете платежа 1."""
    db.add_all([user(1), user(2), user(101)])
    await db.commit()
    raffle = await make_raffle(db, thresholds=THRESHOLDS)
    tx1 = await make_tx(db, 1, 30_000, external_id='w-1', paid_at=NOW - timedelta(days=3))
    await make_tx(db, 2, 30_000, external_id='w-2', paid_at=NOW - timedelta(days=3, minutes=-1))
    await accrual.reconcile_raffle(db, raffle)
    prize = RafflePrize(raffle_id=raffle.id, position=0, title_i18n={'ru': 'P'}, quantity=1)
    db.add(prize)
    await db.commit()
    await freeze.freeze_raffle(db, raffle.id, actor_user_id=None)
    await db.commit()

    newest = await db.scalar(
        select(RaffleTicket.id)
        .join(RafflePaymentAward, RafflePaymentAward.id == RaffleTicket.award_id)
        .where(RafflePaymentAward.transaction_id == tx1.id)
        .order_by(RaffleTicket.issued_at.desc(), RaffleTicket.id.desc())
        .limit(1)
    )
    number = await db.scalar(select(RaffleDrawEntry.live_number).where(RaffleDrawEntry.ticket_id == newest))
    found = await live.lookup(db, raffle.id, actor_user_id=101, input_raw=str(number))
    await db.commit()
    await live.fix_winner(db, raffle.id, actor_user_id=101, lookup_id=found['lookup_id'], prize_id=prize.id)
    await db.commit()
    return raffle, tx1.id, newest


async def test_partial_refund_after_freeze_revokes_the_newest_winning_ticket(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        raffle, tx_id, newest = await _frozen_with_winner(db)

        await _refund(db, tx_id, 15_000)  # остаток 15 000 → 1 билет из 3
        await _process(db)

        tickets = dict(await _tickets(db, tx_id))
        assert tickets[newest] == 'annulled'
        assert sorted(tickets.values()) == ['active', 'annulled', 'annulled']
        winner = await db.scalar(select(RaffleWinner).where(RaffleWinner.raffle_id == raffle.id))
        assert (winner.status, winner.revoked_reason, winner.needs_redraw) == ('revoked', 'payment_refund', True)
        excluded = dict(
            (
                await db.execute(
                    select(RaffleDrawEntry.ticket_id, RaffleDrawEntry.excluded_at.is_not(None)).where(
                        RaffleDrawEntry.ticket_id.in_(list(tickets))
                    )
                )
            ).all()
        )
        assert excluded == {ticket_id: status == 'annulled' for ticket_id, status in tickets.items()}
        # Билеты другого участника не тронуты.
        others = (await db.execute(select(RaffleTicket.status).where(RaffleTicket.user_id == 2).distinct())).scalars()
        assert set(others) == {'active'}


async def test_restore_after_partial_refund_returns_tickets_before_freeze(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        _, tx_id = await _seed(db)
        await accrual.accrue_transaction(db, tx_id)
        await db.commit()
        await _refund(db, tx_id, 15_000)
        await _process(db)
        assert [status for _, status in await _tickets(db, tx_id)] == ['active', 'annulled', 'annulled']

        await clear_source_refund(db, tx_id)
        await annul.safe_restore_for_transaction(db, tx_id, reason='payment_refund')
        await db.commit()
        await _process(db)
        assert [status for _, status in await _tickets(db, tx_id)] == ['active'] * 3


async def test_dispute_after_partial_refund_annuls_all_and_restore_does_not_bring_back(postgres_database):
    from app.services.referral_commission_ledger import mark_deposit_disputed

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        _, tx_id = await _seed(db)
        await accrual.accrue_transaction(db, tx_id)
        await db.commit()
        await _refund(db, tx_id, 15_000)
        await _process(db)
        await mark_deposit_disputed(db, tx_id, reason='chargeback')
        await _process(db)
        assert {status for _, status in await _tickets(db, tx_id)} == {'annulled'}

        await clear_source_refund(db, tx_id)
        await annul.safe_restore_for_transaction(db, tx_id, reason='payment_refund')
        await db.commit()
        await _process(db)
        assert {status for _, status in await _tickets(db, tx_id)} == {'annulled'}


async def test_concurrent_partial_refunds_trim_by_the_total(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=3) as (db, a, b):
        _, tx_id = await _seed(db)
        await accrual.accrue_transaction(db, tx_id)
        await db.commit()

        await asyncio.wait_for(asyncio.gather(_refund(a, tx_id, 6_000), _refund(b, tx_id, 9_000)), TIMEOUT)
        await _process(db)

        assert await db.scalar(select(Transaction.refunded_kopeks).where(Transaction.id == tx_id)) == 15_000
        assert [status for _, status in await _tickets(db, tx_id)] == ['active', 'annulled', 'annulled']
