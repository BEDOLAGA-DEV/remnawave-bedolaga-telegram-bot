"""Конкурентность модуля розыгрышей на настоящем PostgreSQL (§13, PG-тесты 1–6)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import (
    Base,
    Raffle,
    RaffleDrawEntry,
    RafflePaymentAward,
    RafflePrize,
    RaffleTicket,
    RaffleWinner,
    User,
)
from app.services.raffle import accrual, annul, freeze, live
from app.services.raffle.errors import RaffleError
from tests.fixtures.postgres_db import postgres_sessions, wait_for_lock_waiter

from ._support import END, NOW, make_raffle, make_tx, user


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
TIMEOUT = 20


def _maker(session):
    return async_sessionmaker(session.bind, expire_on_commit=False, autoflush=False)


@pytest.fixture
def no_kick(monkeypatch):
    """Фоновый запуск обработчика после commit ходит в боевой AsyncSessionLocal — в тесте вызываем сами."""

    async def fake(transaction_id):
        return None

    monkeypatch.setattr(annul, '_kick', fake)


async def _seed(db, users=(1,), *, thresholds=((50_000, 3),), raffle_kwargs=None):
    for user_id in users:
        db.add(user(user_id))
    await db.commit()
    return await make_raffle(db, thresholds=thresholds, **(raffle_kwargs or {}))


async def test_concurrent_fast_path_and_reconcile_give_one_award(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=7) as sessions:
        seed, *workers = sessions
        raffle = await _seed(seed)
        tx = await make_tx(seed, 1, 60_000, external_id='race-1')

        async def fast(db):
            return await accrual.accrue_transaction(db, tx.id)

        async def reconcile(db):
            target = await db.get(Raffle, raffle.id)
            return await accrual.reconcile_raffle(db, target)

        jobs = [fast(db) for db in workers[:4]] + [reconcile(db) for db in workers[4:]]
        await asyncio.wait_for(asyncio.gather(*jobs, return_exceptions=True), TIMEOUT)
        assert await seed.scalar(select(func.count(RafflePaymentAward.id))) == 1
        assert await seed.scalar(select(func.count(RaffleTicket.id))) == 3


async def test_accrual_racing_freeze_never_leaves_active_ticket_outside_snapshot(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=4) as (seed, a, b, c):
        raffle = await _seed(seed, users=(1, 2))
        tx1 = await make_tx(seed, 1, 60_000, external_id='f-1')
        tx2 = await make_tx(seed, 2, 60_000, external_id='f-2', paid_at=END - timedelta(minutes=1))

        async def do_freeze():
            await freeze.freeze_raffle(c, raffle.id, actor_user_id=None)
            await c.commit()

        await asyncio.wait_for(
            asyncio.gather(
                accrual.accrue_transaction(a, tx1.id),
                accrual.accrue_transaction(b, tx2.id),
                do_freeze(),
                return_exceptions=True,
            ),
            TIMEOUT,
        )
        await seed.rollback()
        outside = await seed.scalar(
            select(func.count(RaffleTicket.id)).where(
                RaffleTicket.raffle_id == raffle.id,
                RaffleTicket.status == 'active',
                ~RaffleTicket.id.in_(select(RaffleDrawEntry.ticket_id).where(RaffleDrawEntry.raffle_id == raffle.id)),
            )
        )
        assert outside == 0
        awards = await seed.scalar(select(func.count(RafflePaymentAward.id)))
        assert awards == 2  # каждый платёж либо в снимке, либо late — и ровно один раз


async def _frozen(seed, users, *, tickets=1, quantity=2):
    # 101 и 102 — ведущие (fixed_by_user_id ссылается на users).
    seed.add_all([user(101), user(102)])
    raffle = await _seed(seed, users=users, thresholds=((50_000, tickets),))
    for index, user_id in enumerate(users):
        await make_tx(
            seed, user_id, 60_000, external_id=f'w-{user_id}', paid_at=NOW - timedelta(days=3, minutes=-index)
        )
    await accrual.reconcile_raffle(seed, raffle)
    prizes = [
        RafflePrize(raffle_id=raffle.id, position=i, title_i18n={'ru': f'P{i}'}, quantity=quantity) for i in range(2)
    ]
    seed.add_all(prizes)
    await seed.commit()
    await freeze.freeze_raffle(seed, raffle.id, actor_user_id=None)
    await seed.commit()
    return raffle, prizes


async def _attempt_fix(db, raffle_id, lookup_id, actor, prize_id, slot_no=None):
    try:
        await live.fix_winner(
            db, raffle_id, actor_user_id=actor, lookup_id=lookup_id, prize_id=prize_id, slot_no=slot_no
        )
        await db.commit()
        return 'ok'
    except (RaffleError, IntegrityError) as error:
        await db.rollback()
        return getattr(error, 'code', 'integrity')


@pytest.mark.parametrize('scenario', ['same_ticket', 'same_owner', 'same_slot'])
async def test_concurrent_winner_fixing_yields_one_confirmed(postgres_database, scenario):
    async with postgres_sessions(postgres_database, TABLES, count=3) as (seed, a, b):
        users = (1,) if scenario == 'same_owner' else (1, 2)
        raffle, prizes = await _frozen(seed, users, tickets=2 if scenario == 'same_owner' else 1)
        numbers = {'same_ticket': ('1', '1'), 'same_owner': ('1', '2'), 'same_slot': ('1', '2')}[scenario]
        lookup_a = await live.lookup(a, raffle.id, actor_user_id=101, input_raw=numbers[0])
        await a.commit()
        lookup_b = await live.lookup(b, raffle.id, actor_user_id=102, input_raw=numbers[1])
        await b.commit()
        if scenario == 'same_slot':
            targets = ((prizes[0].id, 1), (prizes[0].id, 1))
        else:
            targets = ((prizes[0].id, None), (prizes[1].id, None))
        results = await asyncio.wait_for(
            asyncio.gather(
                _attempt_fix(a, raffle.id, lookup_a['lookup_id'], 101, *targets[0]),
                _attempt_fix(b, raffle.id, lookup_b['lookup_id'], 102, *targets[1]),
            ),
            TIMEOUT,
        )
        assert sorted(results).count('ok') == 1, results
        confirmed = await seed.scalar(
            select(func.count(RaffleWinner.id)).where(
                RaffleWinner.raffle_id == raffle.id, RaffleWinner.status == 'confirmed'
            )
        )
        assert confirmed == 1


async def test_dispute_racing_winner_fix_is_consistent(postgres_database, no_kick):
    from app.services.referral_commission_ledger import mark_deposit_disputed

    async with postgres_sessions(postgres_database, TABLES, count=3) as (seed, a, b):
        raffle, prizes = await _frozen(seed, (1, 2))
        tx_id = await seed.scalar(select(RafflePaymentAward.transaction_id).where(RafflePaymentAward.user_id == 1))
        found = await live.lookup(a, raffle.id, actor_user_id=101, input_raw='1')
        await a.commit()

        async def dispute():
            await mark_deposit_disputed(b, tx_id, reason='chargeback')

        results = await asyncio.wait_for(
            asyncio.gather(
                _attempt_fix(a, raffle.id, found['lookup_id'], 101, prizes[0].id),
                dispute(),
                return_exceptions=True,
            ),
            TIMEOUT,
        )
        assert not any(isinstance(item, Exception) for item in results), results
        # Оспаривание только ставит запрос; билеты снимает обработчик после commit.
        assert await annul.process_annul_requests(session_factory=_maker(seed)) == 1
        winners = (await seed.execute(select(RaffleWinner).where(RaffleWinner.raffle_id == raffle.id))).scalars().all()
        fixed, _ = results
        if fixed == 'ok':
            # Фиксация успела раньше: оспаривание сняло победу и требует переразыгрыша.
            assert len(winners) == 1 and winners[0].status == 'revoked' and winners[0].needs_redraw
        else:
            # Оспаривание успело раньше: фиксация отклонена, победы нет.
            assert fixed in ('excluded', 'ticket_not_active') and winners == []
        entry = await seed.get(RaffleDrawEntry, (raffle.id, 1))
        assert entry.excluded_at is not None


async def test_refund_racing_freeze_neither_deadlocks_nor_leaves_ticket_alive(postgres_database, no_kick):
    """Возврат держит User FOR UPDATE; заморозка держит розыгрыш FOR UPDATE и ждёт User (FK).

    Раньше хук возврата брал розыгрыш FOR SHARE — взаимная блокировка. Теперь он
    пишет только запрос, а обработчик после commit исключает номер из снимка.
    """
    async with postgres_sessions(postgres_database, TABLES, count=4) as (seed, refund, freezer, observer):
        raffle = await _seed(seed, users=(1, 2))
        raffle_id = raffle.id
        tx1 = await make_tx(seed, 1, 60_000, external_id='rf-1')
        tx1_id = tx1.id
        await make_tx(seed, 2, 60_000, external_id='rf-2')
        await accrual.reconcile_raffle(seed, raffle)
        await seed.commit()

        await refund.execute(select(User.id).where(User.id == 1).with_for_update())

        async def do_freeze():
            await freeze.freeze_raffle(freezer, raffle_id, actor_user_id=None)
            await freezer.commit()

        freezing = asyncio.create_task(do_freeze())
        await wait_for_lock_waiter(observer)  # заморозка взяла розыгрыш и ждёт User 1
        await asyncio.wait_for(annul.safe_annul_for_transaction(refund, tx1_id, reason='payment_refund'), TIMEOUT)
        await refund.commit()
        await asyncio.wait_for(freezing, TIMEOUT)

        assert await annul.process_annul_requests(session_factory=_maker(seed)) == 1
        await seed.rollback()
        statuses = dict((await seed.execute(select(RaffleTicket.user_id, RaffleTicket.status).distinct())).all())
        assert statuses == {1: 'annulled', 2: 'active'}
        excluded = dict(
            (
                await seed.execute(
                    select(RaffleDrawEntry.user_id, RaffleDrawEntry.excluded_at.is_not(None)).where(
                        RaffleDrawEntry.raffle_id == raffle_id
                    )
                )
            ).all()
        )
        assert excluded == {1: True, 2: False}
        # Повторная обработка — ничего не меняет.
        assert await annul.process_annul_requests(session_factory=_maker(seed)) == 0


async def test_annul_request_upsert_and_reprocess_on_postgres(postgres_database, no_kick):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await _seed(db, users=(1,))
        tx = await make_tx(db, 1, 60_000, external_id='up-1')
        tx_id = tx.id
        await accrual.accrue_transaction(db, tx_id)
        for _ in range(2):
            await annul.safe_annul_for_transaction(db, tx_id, reason='payment_refund')
            await db.commit()
        assert await annul.process_annul_requests(session_factory=_maker(db)) == 1
        await annul.safe_restore_for_transaction(db, tx_id, reason='payment_refund')
        await db.commit()
        assert await annul.process_annul_requests(session_factory=_maker(db)) == 1
        await db.rollback()
        assert set((await db.execute(select(RaffleTicket.status))).scalars()) == {'active'}


async def test_partial_unique_indexes_and_varchar_limits(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        raffle, prizes = await _frozen(db, (1, 2))
        base = {
            'raffle_id': raffle.id,
            'prize_id': prizes[0].id,
            'slot_no': 1,
            'status': 'confirmed',
            'needs_redraw': False,
            'handover_status': 'pending',
        }
        db.add(RaffleWinner(**base, live_number=1, user_id=1, unique_user_key=1))
        await db.commit()
        db.add(RaffleWinner(**base, live_number=2, user_id=2, unique_user_key=2))
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()
        # Снятая победа слот не занимает.
        db.add(RaffleWinner(**{**base, 'status': 'revoked'}, live_number=2, user_id=2, unique_user_key=2))
        await db.commit()
        lengths = dict(
            (
                await db.execute(
                    text(
                        "SELECT table_name || '.' || column_name, character_maximum_length FROM information_schema.columns "
                        "WHERE table_name IN ('raffle_payment_awards', 'raffle_draw_events') "
                        "AND column_name IN ('source_key', 'input_raw')"
                    )
                )
            ).all()
        )
        assert lengths == {'raffle_payment_awards.source_key': 300, 'raffle_draw_events.input_raw': 64}
        kind = await db.scalar(
            text(
                'SELECT data_type FROM information_schema.columns '
                "WHERE table_name = 'raffle_tickets' AND column_name = 'issued_at'"
            )
        )
        assert kind == 'timestamp with time zone'


# --- Решения владельца (0156) -----------------------------------------------------------


async def test_concurrent_accruals_respect_ticket_cap(postgres_database):
    """Лимит на участника держится при параллельных платежах: строка участия FOR UPDATE."""
    async with postgres_sessions(postgres_database, TABLES, count=6) as sessions:
        seed, *workers = sessions
        raffle = await _seed(seed, raffle_kwargs={'max_tickets_per_user': 7})
        txs = [await make_tx(seed, 1, 60_000, external_id=f'cap-{i}') for i in range(len(workers))]
        await asyncio.wait_for(
            asyncio.gather(
                *(accrual.accrue_transaction(db, tx.id) for db, tx in zip(workers, txs, strict=True)),
                return_exceptions=True,
            ),
            TIMEOUT,
        )
        held = await seed.scalar(
            select(func.count(RaffleTicket.id)).where(
                RaffleTicket.raffle_id == raffle.id, RaffleTicket.status == 'active'
            )
        )
        assert held == 7
        assert await seed.scalar(select(func.count(RafflePaymentAward.id))) == len(workers)


async def test_encrypted_profile_fits_columns_and_recurrent_clause_runs(postgres_database):
    from app.database.models import RaffleParticipantProfile, YooKassaPayment
    from app.services.raffle import pii

    async with postgres_sessions(postgres_database, TABLES, count=1) as (seed,):
        await _seed(seed)
        await pii.ensure_keyring(seed)
        longest = 'Я' * 64  # 128 байт UTF-8 — самый длинный шифротекст поля ФИО
        row = RaffleParticipantProfile(user_id=1)
        pii.write_values(
            row,
            {
                'last_name': longest,
                'first_name': longest,
                'middle_name': longest,
                'phone': '+' + '9' * 15,
                'telegram_username': 'a' * 32,
                'whatsapp': '+' + '9' * 15,
            },
        )
        seed.add(row)
        await seed.commit()
        stored = await seed.get(RaffleParticipantProfile, 1, populate_existing=True)
        assert pii.view(stored).last_name == longest
        lengths = await seed.execute(
            text(
                'SELECT column_name, character_maximum_length FROM information_schema.columns '
                "WHERE table_name = 'raffle_participant_profiles' AND column_name IN ('last_name', 'phone')"
            )
        )
        assert {name: length for name, length in lengths.all()} == {'last_name': 512, 'phone': 512}

        tx = await make_tx(seed, 1, 60_000, external_id='yk-auto')
        seed.add(
            YooKassaPayment(
                user_id=1,
                yookassa_payment_id='yk-auto',
                amount_kopeks=60_000,
                status='succeeded',
                metadata_json={'purpose': 'recurrent_topup'},
                transaction_id=tx.id,
            )
        )
        await seed.commit()
        assert await accrual.is_recurrent_transaction(seed, tx.id)
