"""Parallel contest answers: one attempt per user and no more winners than ``max_winners``.

A user who wins several rounds at the same time gets every prize: the round
and then the user row are locked before the attempt is written.

``ContestAttemptService.submit_answer`` locks the round row before it reads the
user's attempt and the winner count, and commits the attempt, the winner slot
and the prize together. Bonus days are added to the subscription as it is
after the user and subscription locks, so a renewal committed meanwhile is
kept. SQLite ignores ``FOR UPDATE``, so this runs on PostgreSQL.

Each race keeps the contended row locked from a third session until every
player is queued behind it, so a test fails if no contention happened.
"""

import asyncio
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import Select, select, text, update

from app.config import Settings
from app.database.crud.transaction import create_transaction
from app.database.models import (
    Base,
    ContestAttempt,
    ContestRound,
    ContestTemplate,
    Subscription,
    Transaction,
    TransactionType,
    User,
)
from app.services.contests.attempt_service import ContestAttemptService
from tests.fixtures.postgres_db import postgres_sessions, wait_for_lock_waiter


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
ROUND_ID = 1
SUBSCRIPTION_ID = 50
TEXT_ROUND_PAYLOAD = {'letters': 'PNV', 'answer': 'VPN'}


@pytest.fixture(autouse=True)
def _quiet_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('app.services.event_emitter.event_emitter.emit', AsyncMock())
    monkeypatch.setattr(
        'app.services.promo_group_assignment.maybe_assign_promo_group_by_total_spent',
        AsyncMock(),
    )


async def _seed(
    db,
    *,
    max_winners: int,
    rounds: int = 1,
    slug: str = 'lock_hack',
    payload: dict | None = None,
    prize_type: str = 'balance',
    prize_value: str = '500',
) -> None:
    now = datetime.now(UTC)
    db.add_all(
        [
            User(id=1, telegram_id=1001, first_name='U1', language='ru', status='active', balance_kopeks=0),
            User(id=2, telegram_id=1002, first_name='U2', language='ru', status='active', balance_kopeks=0),
        ]
    )
    await db.flush()
    db.add(
        ContestTemplate(
            id=1,
            slug=slug,
            name='Game',
            prize_type=prize_type,
            prize_value=prize_value,
            max_winners=max_winners,
            is_enabled=True,
            payload={},
        )
    )
    await db.flush()
    db.add_all(
        [
            ContestRound(
                id=round_id,
                template_id=1,
                starts_at=now - timedelta(hours=1),
                ends_at=now + timedelta(hours=1),
                status='active',
                payload=payload or {'total': 20, 'secret_idx': 7},
                max_winners=max_winners,
                winners_count=0,
            )
            for round_id in range(ROUND_ID, ROUND_ID + rounds)
        ]
    )
    await db.commit()


async def _seed_subscription(db) -> datetime:
    now = datetime.now(UTC)
    end_date = now + timedelta(days=10)
    db.add(
        Subscription(
            id=SUBSCRIPTION_ID,
            user_id=1,
            status='active',
            is_trial=False,
            start_date=now - timedelta(days=20),
            end_date=end_date,
            traffic_limit_gb=0,
            device_limit=1,
            connected_squads=[],
        )
    )
    await db.commit()
    return end_date


async def _lock_waiters(observer) -> int:
    count = await observer.scalar(
        text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'")
    )
    await observer.rollback()
    return count or 0


async def _race(holder, observer, lock: Select, players: list[Coroutine[Any, Any, Any]]) -> list:
    """Run ``players`` while ``holder`` keeps ``lock``; release it once all of them wait on it."""
    await holder.execute(lock)
    tasks = [asyncio.create_task(player) for player in players]
    try:
        await wait_for_lock_waiter(observer)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while (waiting := await _lock_waiters(observer)) < len(tasks):
            assert loop.time() < deadline, f'only {waiting} of {len(tasks)} players queued for the lock'
            await asyncio.sleep(0.02)
    finally:
        await holder.rollback()
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=15)
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    return outcomes


def _round_lock() -> Select:
    return select(ContestRound.id).where(ContestRound.id == ROUND_ID).with_for_update()


async def test_parallel_answers_of_one_user_record_one_attempt(postgres_database) -> None:
    service = ContestAttemptService()
    async with postgres_sessions(postgres_database, TABLES, count=4) as (a, b, holder, check):
        await _seed(a, max_winners=5)

        results = await _race(
            holder,
            check,
            _round_lock(),
            [
                service.submit_answer(a, round_id=ROUND_ID, user_id=1, answer='locks_7', language='ru'),
                service.submit_answer(b, round_id=ROUND_ID, user_id=1, answer='locks_7', language='ru'),
            ],
        )

        assert sorted(result.is_winner for result in results) == [False, True]
        assert [result.already_played for result in results].count(True) == 1
        assert len((await check.scalars(select(ContestAttempt))).all()) == 1
        assert (await check.get(ContestRound, ROUND_ID)).winners_count == 1
        transactions = (await check.scalars(select(Transaction))).all()
        assert [(t.user_id, t.amount_kopeks) for t in transactions] == [(1, 500)]
        assert (await check.get(User, 1)).balance_kopeks == 500


async def test_parallel_correct_answers_respect_max_winners(postgres_database) -> None:
    service = ContestAttemptService()
    async with postgres_sessions(postgres_database, TABLES, count=4) as (a, b, holder, check):
        await _seed(a, max_winners=1)

        results = await _race(
            holder,
            check,
            _round_lock(),
            [
                service.submit_answer(a, round_id=ROUND_ID, user_id=1, answer='locks_7', language='ru'),
                service.submit_answer(b, round_id=ROUND_ID, user_id=2, answer='locks_7', language='ru'),
            ],
        )

        assert sorted(result.is_winner for result in results) == [False, True]
        attempts = (await check.scalars(select(ContestAttempt))).all()
        assert sorted(attempt.is_winner for attempt in attempts) == [False, True]
        assert (await check.get(ContestRound, ROUND_ID)).winners_count == 1
        assert len((await check.scalars(select(Transaction))).all()) == 1


async def test_parallel_text_answers_to_one_pending_attempt_win_once(postgres_database) -> None:
    service = ContestAttemptService()
    async with postgres_sessions(postgres_database, TABLES, count=4) as (a, b, holder, check):
        await _seed(a, max_winners=5, slug='anagram', payload=TEXT_ROUND_PAYLOAD)
        await service.create_pending_attempt(a, ROUND_ID, 1)
        round_a = await a.get(ContestRound, ROUND_ID)
        round_b = await b.get(ContestRound, ROUND_ID)
        await a.commit()
        await b.commit()

        results = await _race(
            holder,
            check,
            _round_lock(),
            [
                service.process_text_attempt(a, round_a, 1, 'vpn', 'ru'),
                service.process_text_attempt(b, round_b, 1, 'vpn', 'ru'),
            ],
        )

        assert sorted((result.is_winner, result.already_played) for result in results) == [(False, True), (True, False)]
        attempts = (await check.scalars(select(ContestAttempt))).all()
        assert [(attempt.answer, attempt.is_winner) for attempt in attempts] == [('VPN', True)]
        assert (await check.get(ContestRound, ROUND_ID)).winners_count == 1
        transactions = (await check.scalars(select(Transaction))).all()
        assert [(t.user_id, t.amount_kopeks) for t in transactions] == [(1, 500)]


async def test_one_user_winning_parallel_rounds_gets_every_prize(postgres_database) -> None:
    service = ContestAttemptService()
    rounds = 4
    async with postgres_sessions(postgres_database, TABLES, count=rounds + 2) as sessions:
        *players, holder, check = sessions
        await _seed(players[0], max_winners=1, rounds=rounds)

        results = await _race(
            holder,
            check,
            select(User.id).where(User.id == 1).with_for_update(),
            [
                service.submit_answer(db, round_id=ROUND_ID + offset, user_id=1, answer='locks_7', language='ru')
                for offset, db in enumerate(players)
            ],
        )

        assert [(result.success, result.is_winner) for result in results] == [(True, True)] * rounds
        assert len((await check.scalars(select(ContestAttempt))).all()) == rounds
        transactions = (await check.scalars(select(Transaction))).all()
        assert [(t.user_id, t.amount_kopeks) for t in transactions] == [(1, 500)] * rounds
        assert (await check.get(User, 1)).balance_kopeks == 500 * rounds


async def test_days_prize_does_not_deadlock_with_recurring_payment(postgres_database, monkeypatch) -> None:
    monkeypatch.setattr(Settings, 'is_multi_tariff_enabled', lambda self: False)
    service = ContestAttemptService()
    async with postgres_sessions(postgres_database, TABLES, count=3) as (recurring, player, observer):
        await _seed(recurring, max_winners=1, prize_type='days', prize_value='3')
        start_end = await _seed_subscription(recurring)
        await recurring.execute(text("SET deadlock_timeout = '100ms'"))
        await recurring.execute(select(Subscription.id).where(Subscription.id == SUBSCRIPTION_ID).with_for_update())
        task = asyncio.create_task(
            service.submit_answer(player, round_id=ROUND_ID, user_id=1, answer='locks_7', language='ru')
        )
        try:
            await wait_for_lock_waiter(observer)
            # A recurring payment owns the subscription and records the payment:
            # the foreign key takes KEY SHARE on the user the winner has locked.
            await create_transaction(
                recurring,
                1,
                TransactionType.SUBSCRIPTION_PAYMENT,
                1000,
                description='Recurring payment',
                commit=False,
            )
            await recurring.execute(
                update(Subscription)
                .where(Subscription.id == SUBSCRIPTION_ID)
                .values(end_date=start_end + timedelta(days=30))
            )
            await recurring.commit()
            result = await asyncio.wait_for(task, 5)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert (result.success, result.is_winner, result.prize.error) == (True, True, None)
        end_date = await observer.scalar(select(Subscription.end_date).where(Subscription.id == SUBSCRIPTION_ID))
        assert end_date - start_end == timedelta(days=33)
        transactions = (await observer.scalars(select(Transaction))).all()
        assert [(t.user_id, t.type) for t in transactions] == [(1, TransactionType.SUBSCRIPTION_PAYMENT.value)]


async def test_cabinet_days_prize_keeps_parallel_renewal(postgres_database, monkeypatch) -> None:
    from app.cabinet.routes import contests as routes
    from app.database.crud.user import get_user_by_id, lock_user_for_pricing

    monkeypatch.setattr(Settings, 'is_multi_tariff_enabled', lambda self: False)
    async with postgres_sessions(postgres_database, TABLES, count=3) as (cabinet, renewal, observer):
        await _seed(cabinet, max_winners=5, prize_type='days', prize_value='3')
        start_end = await _seed_subscription(cabinet)
        # The request starts: the auth dependency loads the user with the subscription.
        user = await get_user_by_id(cabinet, 1)
        # A renewal locks the user as purchase flows do and adds 30 days, not committed yet.
        await lock_user_for_pricing(renewal, 1)
        await renewal.execute(
            update(Subscription)
            .where(Subscription.id == SUBSCRIPTION_ID)
            .values(end_date=start_end + timedelta(days=30))
        )
        task = asyncio.create_task(
            routes.submit_contest_answer(
                round_id=ROUND_ID,
                request=routes.ContestAnswerRequest(round_id=ROUND_ID, answer='7'),
                user=user,
                db=cabinet,
            )
        )
        try:
            await wait_for_lock_waiter(observer)
            await renewal.commit()
            result = await asyncio.wait_for(task, 15)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert result.is_winner is True
        assert result.message == '🎉 Congratulations! You won! Subscription extended by 3 days'
        end_date = await observer.scalar(select(Subscription.end_date).where(Subscription.id == SUBSCRIPTION_ID))
        assert end_date - start_end == timedelta(days=33), 'the renewal +30 and the prize +3 are both kept'
