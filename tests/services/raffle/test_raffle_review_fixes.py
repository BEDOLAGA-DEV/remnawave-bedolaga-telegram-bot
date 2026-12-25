"""Очередь аннулирования, эффекты в SAVEPOINT, смена режима анкеты, рассылка и поиск."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.database.models import (
    RaffleAnnulRequest,
    RaffleDrawEntry,
    RaffleNotificationLog,
    RafflePaymentAward,
    RaffleTicket,
)
from app.services.raffle import accrual, annul, freeze, lifecycle, notifications, queries, side_effects, views

from ._support import make_raffle, make_tx, raffle_db, user


def _no_kick(monkeypatch):
    calls = []

    async def fake(transaction_id):
        calls.append(transaction_id)

    monkeypatch.setattr(annul, '_kick', fake)
    return calls


def _same_session(db):
    @contextlib.asynccontextmanager
    async def factory():
        yield db

    return factory


async def _statuses(db):
    return set((await db.execute(select(RaffleTicket.status))).scalars())


# --- 1. Возврат пишет запрос, аннулирует обработчик ------------------------------------------


async def test_refund_hook_queues_request_without_touching_raffle_rows(monkeypatch):
    kicks = _no_kick(monkeypatch)
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        await make_raffle(db)
        tx = await make_tx(db, 1, 100_000)
        await accrual.accrue_transaction(db, tx.id)

        await annul.safe_annul_for_transaction(db, tx.id, reason='payment_refund')
        await annul.safe_annul_for_transaction(db, tx.id, reason='payment_refund')  # повтор вебхука
        await db.commit()
        assert await _statuses(db) == {'active'}  # в транзакции возврата билеты не трогаются
        requests = (await db.execute(select(RaffleAnnulRequest))).scalars().all()
        assert [(r.action, r.version, r.processed_at) for r in requests] == [('annul', 2, None)]

        assert await annul.process_annul_requests(session_factory=_same_session(db)) == 1
        assert await _statuses(db) == {'annulled'}
        assert await annul.process_annul_requests(session_factory=_same_session(db)) == 0  # идемпотентно
        await db.refresh(requests[0])
        assert requests[0].processed_at is not None
        assert set(kicks) == {tx.id}  # фоновый запуск после commit


async def test_refund_then_reversal_before_processing_leaves_tickets(monkeypatch):
    _no_kick(monkeypatch)
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        await make_raffle(db)
        tx = await make_tx(db, 1, 100_000)
        await accrual.accrue_transaction(db, tx.id)
        await annul.safe_annul_for_transaction(db, tx.id, reason='payment_refund')
        await db.commit()
        await annul.safe_restore_for_transaction(db, tx.id, reason='payment_refund')
        await db.commit()
        await annul.process_annul_requests(session_factory=_same_session(db))
        assert await _statuses(db) == {'active'}
        assert await db.scalar(select(RafflePaymentAward.status)) == 'active'


async def test_failed_annulment_stays_queued_and_retries(monkeypatch):
    _no_kick(monkeypatch)
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        await make_raffle(db)
        tx = await make_tx(db, 1, 100_000)
        await accrual.accrue_transaction(db, tx.id)
        await annul.safe_annul_for_transaction(db, tx.id, reason='payment_refund')
        await db.commit()
        request_id = await db.scalar(select(RaffleAnnulRequest.id))

        real = annul.annul_for_transaction

        async def boom(*args, **kwargs):
            raise RuntimeError('lock timeout')

        monkeypatch.setattr(annul, 'annul_for_transaction', boom)
        assert await annul.process_annul_request(db, request_id) is False
        request = await db.get(RaffleAnnulRequest, request_id, populate_existing=True)
        assert (request.attempts, request.processed_at, request.last_error) == (1, None, 'RuntimeError')
        assert await _statuses(db) == {'active'}

        monkeypatch.setattr(annul, 'annul_for_transaction', real)
        assert await annul.process_annul_request(db, request_id) is True
        assert await _statuses(db) == {'annulled'}


async def test_request_hook_flushes_caller_state_before_savepoint(monkeypatch):
    """Ошибка в чужих изменениях всплывает к вызывающему, а не глотается SAVEPOINT."""
    _no_kick(monkeypatch)
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        await db.commit()
        db.add(user(1))  # дубликат PK — ошибка вызывающего
        try:
            await annul.safe_annul_for_transaction(db, 1, reason='payment_refund')
        except Exception as error:
            assert 'UNIQUE' in str(error) or 'IntegrityError' in type(error).__name__
        else:
            raise AssertionError('caller flush error was swallowed')


# --- 2. Эффекты из откатившегося SAVEPOINT не выполняются ------------------------------------


async def test_effects_from_rolled_back_savepoint_are_dropped(monkeypatch):
    ran: list[str] = []
    monkeypatch.setattr(side_effects, 'run_detached', lambda effects: ran.extend(e.__name__ for e in effects))

    def make(name):
        async def effect():
            return None

        effect.__name__ = name
        return effect

    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        await db.flush()
        side_effects.on_commit(db, make('outer'))
        try:
            async with db.begin_nested():
                side_effects.on_commit(db, make('inner_failed'))
                async with db.begin_nested():
                    side_effects.on_commit(db, make('deep_failed'))
                raise RuntimeError('savepoint fails')
        except RuntimeError:
            pass
        async with db.begin_nested():
            side_effects.on_commit(db, make('inner_ok'))
        await db.commit()
        assert ran == ['outer', 'inner_ok']

        db.add(user(2))
        await db.flush()
        side_effects.on_commit(db, make('rolled_back'))
        await db.rollback()
        await db.commit()
        assert ran == ['outer', 'inner_ok']


# --- 3. Смена режима анкеты не оставляет билеты pending_profile ------------------------------


async def test_profile_mode_change_promotes_pending_tickets(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db, profile_mode='before_draw')
        tx = await make_tx(db, 1, 50_000)
        await accrual.accrue_transaction(db, tx.id)
        assert await _statuses(db) == {'pending_profile'}
        await lifecycle.update_raffle(db, raffle.id, {'profile_mode': 'at_handover'}, version=1, actor_user_id=99)
        await db.commit()
        assert await _statuses(db) == {'active'}


async def test_freeze_promotes_pending_tickets_outside_before_draw(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db, profile_mode='before_draw')
        tx = await make_tx(db, 1, 50_000)
        await accrual.accrue_transaction(db, tx.id)
        # Режим сменён в обход update_raffle (например, старые данные) — заморозка всё равно включает билеты.
        await db.execute(update(type(raffle)).where(type(raffle).id == raffle.id).values(profile_mode='none'))
        await db.commit()
        result = await freeze.freeze_raffle(db, raffle.id, actor_user_id=99)
        await db.commit()
        assert result.entries_count == 2
        assert await _statuses(db) == {'active'}
        assert len((await db.execute(select(RaffleDrawEntry))).all()) == 2


# --- 4–5. Рассылка: несколько пачек за тик, зависшие claimed ----------------------------------


async def _queue(db, count):
    for index in range(count):
        db.add(user(100 + index))
    raffle = await make_raffle(db)
    for index in range(count):
        db.add(
            RaffleNotificationLog(
                raffle_id=raffle.id,
                user_id=100 + index,
                event_key='tickets_accrued',
                channel='telegram',
                dedupe_key=f'k{index}',
                status='queued',
            )
        )
    await db.commit()


async def test_dispatcher_drains_more_than_one_batch_per_call(monkeypatch):
    async def fake_deliver(db, row, *, bot):
        return 'sent', None

    monkeypatch.setattr(notifications, 'deliver', fake_deliver)
    async with raffle_db(monkeypatch) as db:
        await _queue(db, 7)
        assert await notifications.dispatch_pending(db, bot=None, limit=3) == 7
        assert not await notifications.has_backlog(db)


async def test_dispatcher_stops_at_time_budget(monkeypatch):
    async def fake_deliver(db, row, *, bot):
        return 'sent', None

    monkeypatch.setattr(notifications, 'deliver', fake_deliver)
    async with raffle_db(monkeypatch) as db:
        await _queue(db, 3)
        assert await notifications.dispatch_pending(db, bot=None, limit=3, time_budget=0) == 0
        assert await notifications.has_backlog(db)


async def test_stale_claims_are_requeued(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        await _queue(db, 3)
        now = datetime.now(UTC)
        rows = (await db.execute(select(RaffleNotificationLog).order_by(RaffleNotificationLog.id))).scalars().all()
        rows[0].status, rows[0].claimed_at, rows[0].attempts = 'claimed', now - timedelta(minutes=11), 1
        rows[1].status, rows[1].claimed_at, rows[1].attempts = 'claimed', now - timedelta(minutes=2), 1
        rows[2].status, rows[2].claimed_at, rows[2].attempts = 'claimed', now - timedelta(minutes=30), 3
        await db.commit()
        assert await notifications.requeue_stale_claims(db) == 1
        for row in rows:
            await db.refresh(row)
        assert [row.status for row in rows] == ['queued', 'claimed', 'failed']


# --- 7. Поиск участников: % и _ — буквальные символы -----------------------------------------


async def test_participant_search_escapes_like_wildcards(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add_all([user(1, username='alpha'), user(2, username='al_pha'), user(3, username='100%real')])
        raffle = await make_raffle(db)
        for user_id in (1, 2, 3):
            tx = await make_tx(db, user_id, 50_000)
            await accrual.accrue_transaction(db, tx.id)

        async def found(q):
            result = await queries.participants(db, raffle.id, include_pii=True, q=q)
            return sorted(item['user_id'] for item in result['items'])

        assert await found('%') == [3]
        assert await found('l_p') == [2]
        assert await found('alpha') == [1]


# --- 8. Аннулированные билеты не входят в «сколько билетов» ------------------------------------


async def test_annulled_tickets_are_not_counted_as_held(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        owner = user(1)
        db.add(owner)
        raffle = await make_raffle(db)
        tx_ids = [(await make_tx(db, 1, 50_000)).id for _ in range(2)]
        for tx_id in tx_ids:
            await accrual.accrue_transaction(db, tx_id)
        await db.refresh(raffle)
        await db.refresh(owner)
        before = (await views.raffle_card(db, raffle, owner, 'ru'))['my_tickets_summary']['total']
        await annul.annul_for_transaction(db, tx_ids[1], reason='payment_refund')
        await db.refresh(raffle)
        await db.refresh(owner)

        card = await views.raffle_card(db, raffle, owner, 'ru')
        held = card['my_tickets_summary']['total']
        assert before == held * 2 > 0
        assert card['max_tickets_per_user'] is None
        raffle.max_tickets_per_user = 7
        assert (await views.raffle_card(db, raffle, owner, 'ru'))['max_tickets_per_user'] == 7

        tickets = await views.user_tickets(db, raffle, 1)
        assert tickets['total'] == before  # список и страницы — со всеми билетами
        assert tickets['by_status']['annulled'] == held

        [participant] = (await queries.participants(db, raffle.id, include_pii=False))['items']
        assert participant['tickets_total'] == held
        assert participant['tickets_by_status']['annulled'] == held
        assert (await queries.stats(db, raffle.id))['tickets_total'] == held
