"""Начисление билетов: классификатор, пороги, период, идемпотентность, пересечения, подарки."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.database.models import GuestPurchase, RafflePaymentAward, RaffleTicket
from app.services.raffle import accrual
from app.services.raffle.classifier import (
    facts_from_transaction,
    guest_gift_source_key,
    in_accrual_window,
    pick_threshold,
    transaction_is_candidate,
    transaction_source_key,
)
from app.services.raffle.freeze import freeze_raffle

from ._support import END, NOW, START, make_raffle, make_tx, raffle_db, user


def _tx(**kwargs):
    values = {
        'id': 1,
        'type': 'deposit',
        'payment_method': 'yookassa',
        'is_completed': True,
        'amount_kopeks': 50_000,
        'disputed_at': None,
        'completed_at': NOW,
        'created_at': NOW,
        'external_id': 'ext-1',
        'user_id': 1,
    }
    values.update(kwargs)
    return SimpleNamespace(**values)


@pytest.mark.parametrize(
    ('changes', 'expected'),
    [
        ({}, True),
        ({'type': 'subscription_payment', 'amount_kopeks': -50_000}, True),
        ({'type': 'gift_payment'}, True),
        ({'payment_method': 'telegram_stars'}, True),
        ({'payment_method': 'paypear'}, True),  # удалённый шлюз — всё ещё реальные деньги
        ({'payment_method': 'apple_iap'}, True),  # исключается настройкой розыгрыша, не классификатором
        ({'payment_method': 'balance'}, False),
        ({'payment_method': 'manual'}, False),
        ({'payment_method': None}, False),  # промокоды и бонусы
        ({'type': 'referral_reward'}, False),
        ({'type': 'poll_reward'}, False),
        ({'type': 'withdrawal'}, False),
        ({'type': 'refund'}, False),
        ({'is_completed': False}, False),
        ({'amount_kopeks': 0}, False),
        ({'disputed_at': NOW}, False),
    ],
)
def test_classifier_table(changes, expected):
    assert transaction_is_candidate(_tx(**changes)) is expected


def test_amount_is_absolute_value_of_stored_row():
    facts = facts_from_transaction(_tx(type='subscription_payment', amount_kopeks=-123_45))
    assert facts.amount_kopeks == 12_345


def test_source_keys():
    assert transaction_source_key(_tx()) == 'tx:yookassa:ext-1'
    assert transaction_source_key(_tx(id=77, external_id=None)) == 'txid:77'
    gift = SimpleNamespace(id=5, payment_method='rollypay_sbp', payment_id='p-9')
    assert guest_gift_source_key(gift) == 'gp:rollypay:p-9'
    assert guest_gift_source_key(SimpleNamespace(id=5, payment_method='yookassa', payment_id=None)) == 'gpid:5'


@pytest.mark.parametrize(
    ('amount', 'tickets'),
    [(499_00, None), (500_00, 2), (999_00, 2), (1000_00, 5), (4999_00, 12), (5000_00, 35), (100000_00, 35)],
)
def test_highest_reached_threshold(amount, tickets):
    thresholds = [(500_00, 2), (1000_00, 5), (2000_00, 12), (5000_00, 35)]
    picked = pick_threshold(thresholds, amount)
    assert (picked[1] if picked else None) == tickets


def test_two_payments_of_500_sum_to_four_one_of_1000_gives_five():
    thresholds = [(500_00, 2), (1000_00, 5)]
    assert pick_threshold(thresholds, 500_00)[1] * 2 == 4
    assert pick_threshold(thresholds, 1000_00)[1] == 5


def test_window_is_half_open():
    assert in_accrual_window(START, END, START)
    assert not in_accrual_window(START, END, END)
    assert not in_accrual_window(START, END, START - timedelta(seconds=1))


async def _tickets(db, raffle_id=None, user_id=1):
    query = select(func.count(RaffleTicket.id)).where(RaffleTicket.user_id == user_id)
    if raffle_id is not None:
        query = query.where(RaffleTicket.raffle_id == raffle_id)
    return await db.scalar(query)


async def test_accrual_is_idempotent_per_raffle_and_source(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db)
        tx = await make_tx(db, 1, 100_000, external_id='abc')
        first = await accrual.accrue_transaction(db, tx.id)
        second = await accrual.accrue_transaction(db, tx.id)
        reconciled = await accrual.reconcile_raffle(db, raffle)
        assert [o.tickets_count for o in first] == [5]
        assert second == [] and reconciled == 0
        assert await _tickets(db, raffle.id) == 5
        assert await db.scalar(select(func.count(RafflePaymentAward.id))) == 1
        codes = (await db.execute(select(RaffleTicket.public_code))).scalars().all()
        assert len(set(codes)) == 5 and all(len(code) == 9 and code[4] == '-' for code in codes)


async def test_below_threshold_and_excluded_method_give_nothing(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db)
        small = await make_tx(db, 1, 49_999)
        apple = await make_tx(db, 1, 100_000, method='apple_iap', external_id='a1')
        balance = await make_tx(db, 1, -100_000, method='balance', type_='subscription_payment')
        for tx in (small, apple, balance):
            assert await accrual.accrue_transaction(db, tx.id) == []
        assert await accrual.reconcile_raffle(db, raffle) == 0
        assert await _tickets(db) == 0


async def test_completed_at_decides_the_period(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db)
        # Счёт создан до старта, оплачен в периоде — считается.
        inside = await make_tx(db, 1, 50_000, created_at=START - timedelta(hours=1), paid_at=START + timedelta(hours=1))
        # Оплачен ровно в конце периода — не считается.
        at_end = await make_tx(db, 1, 50_000, paid_at=END)
        assert await accrual.reconcile_raffle(db, raffle) == 1
        awards = (await db.execute(select(RafflePaymentAward.transaction_id))).scalars().all()
        assert awards == [inside.id] and at_end.id not in awards


async def test_overlapping_raffles_each_use_own_thresholds(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        first = await make_raffle(db, thresholds=((50_000, 2),))
        second = await make_raffle(db, thresholds=((10_000, 1), (100_000, 7)))
        tx = await make_tx(db, 1, 100_000)
        outcomes = await accrual.accrue_transaction(db, tx.id)
        assert sorted((o.raffle_id, o.tickets_count) for o in outcomes) == [(first.id, 2), (second.id, 7)]


async def test_unpublished_raffle_is_caught_up_after_publish(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db, published=False)
        tx = await make_tx(db, 1, 50_000)
        assert await accrual.accrue_transaction(db, tx.id) == []
        raffle.is_published = True
        await db.commit()
        assert await accrual.reconcile_raffle(db, raffle) == 1
        assert await _tickets(db, raffle.id) == 2


async def test_mixed_cryptobot_renewal_counts_only_provider_row(monkeypatch):
    """finalize пишет две строки: провайдерская часть и доплата с баланса."""
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db, thresholds=((50_000, 2), (100_000, 5)))
        await make_tx(db, 1, -60_000, method='cryptobot', type_='subscription_payment')
        await make_tx(db, 1, -60_000, method='balance', type_='subscription_payment')
        assert await accrual.reconcile_raffle(db, raffle) == 1
        award = await db.scalar(select(RafflePaymentAward))
        assert award.amount_kopeks == 60_000 and award.tickets_count == 2


async def test_disputed_payment_gives_no_tickets(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db)
        tx = await make_tx(db, 1, 100_000)
        tx.disputed_at = NOW
        await db.commit()
        assert await accrual.accrue_transaction(db, tx.id) == []
        assert await accrual.reconcile_raffle(db, raffle) == 0


async def test_gift_gives_tickets_to_buyer_only(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add_all([user(1), user(2)])
        raffle = await make_raffle(db)

        def gift(token, buyer, method):
            return GuestPurchase(
                token=token,
                contact_type='telegram',
                contact_value='@x',
                is_gift=True,
                buyer_user_id=buyer,
                period_days=30,
                amount_kopeks=100_000,
                payment_method=method,
                payment_id=f'pay-{token}',
                status='paid',
                paid_at=NOW - timedelta(days=1),
            )

        db.add_all([gift('a', 1, 'rollypay_sbp'), gift('b', None, 'yookassa'), gift('c', 2, 'balance')])
        await db.commit()
        assert await accrual.reconcile_raffle(db, raffle) == 1
        award = await db.scalar(select(RafflePaymentAward))
        assert (award.user_id, award.source_key, award.payment_method) == (1, 'gp:rollypay:pay-a', 'rollypay')
        assert await _tickets(db, raffle.id, user_id=2) == 0


async def test_payment_after_freeze_burns_its_tickets(monkeypatch):
    """Решение владельца №7 (утро): билеты позднего платежа сгорают, а не теряются молча."""
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db)
        await freeze_raffle(db, raffle.id, actor_user_id=None)
        await db.commit()
        tx = await make_tx(db, 1, 100_000)
        outcomes = await accrual.accrue_transaction(db, tx.id)
        assert outcomes and outcomes[0].late and outcomes[0].tickets_count == 5
        assert outcomes[0].ticket_status == 'burned'
        award = await db.scalar(select(RafflePaymentAward))
        assert (award.status, award.tickets_count) == ('late', 5)
        statuses = (await db.execute(select(RaffleTicket.status))).scalars().all()
        assert statuses == ['burned'] * 5


def test_fast_path_hook_never_raises_and_skips_non_candidates(monkeypatch):
    spawned = []
    monkeypatch.setattr(accrual, '_spawn', lambda coro: (spawned.append(coro), coro.close()))
    accrual.set_accruing_cache(True)
    accrual.notify_real_payment(_tx(payment_method='balance'))
    accrual.notify_real_payment(object())  # без атрибутов — тихо игнорируется
    assert spawned == []
    accrual.notify_real_payment(_tx())
    assert len(spawned) == 1


def test_fast_path_skips_when_cache_says_no_raffle(monkeypatch):
    spawned = []
    monkeypatch.setattr(accrual, '_spawn', lambda coro: (spawned.append(coro), coro.close()))
    accrual.set_accruing_cache(False)
    try:
        accrual.notify_real_payment(_tx())
        assert spawned == []
    finally:
        accrual.set_accruing_cache(True)


def test_transaction_crud_calls_raffle_hook():
    """create_transaction(commit=True) и emit_transaction_side_effects зовут быстрый путь."""
    import inspect

    from app.database.crud import transaction as crud

    assert 'notify_real_payment(transaction)' in inspect.getsource(crud.create_transaction)
    assert 'notify_real_payment(transaction)' in inspect.getsource(crud.emit_transaction_side_effects)
