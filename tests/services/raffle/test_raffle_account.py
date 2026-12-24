"""Слияние и удаление аккаунта: строки розыгрышей переходят, победы снимаются."""

from __future__ import annotations

import inspect

from sqlalchemy import select

from app.database.models import (
    RaffleParticipantProfile,
    RaffleParticipation,
    RafflePrize,
    RaffleTicket,
    RaffleWinner,
)
from app.services.raffle import accrual, freeze, live
from app.services.raffle.account import merge_accounts, revoke_for_deleted_user

from ._support import make_raffle, make_tx, raffle_db, user


async def test_merge_moves_rows_and_dedupes_participation(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add_all([user(1), user(2)])
        raffle = await make_raffle(db)
        await make_tx(db, 1, 50_000)
        await make_tx(db, 2, 50_000)
        await accrual.reconcile_raffle(db, raffle)
        db.add(RaffleParticipantProfile(user_id=2, first_name='Second', pd_consent_at=raffle.created_at))
        await db.commit()
        await merge_accounts(db, 1, 2)
        await db.commit()
        owners = set((await db.execute(select(RaffleTicket.user_id))).scalars())
        parts = (await db.execute(select(RaffleParticipation.user_id))).scalars().all()
        profile = await db.get(RaffleParticipantProfile, 1)
        assert owners == {1} and parts == [1]
        assert profile is not None and profile.first_name == 'Second'
        assert await db.get(RaffleParticipantProfile, 2) is None


async def test_account_deletion_revokes_confirmed_win(monkeypatch):
    async with raffle_db(monkeypatch) as db:
        db.add(user(1))
        raffle = await make_raffle(db, thresholds=((50_000, 1),))
        await make_tx(db, 1, 50_000)
        await accrual.reconcile_raffle(db, raffle)
        prize = RafflePrize(raffle_id=raffle.id, title_i18n={'ru': 'P'}, quantity=1)
        db.add(prize)
        await db.commit()
        await freeze.freeze_raffle(db, raffle.id, actor_user_id=9)
        found = await live.lookup(db, raffle.id, actor_user_id=9, input_raw='1')
        await live.fix_winner(db, raffle.id, actor_user_id=9, lookup_id=found['lookup_id'], prize_id=prize.id)
        await db.commit()
        assert await revoke_for_deleted_user(db, 1) == 1
        await db.commit()
        winner = await db.scalar(select(RaffleWinner))
        assert (winner.status, winner.revoked_reason, winner.needs_redraw) == ('revoked', 'account_deleted', True)


def test_lifecycle_hooks_are_wired():
    from app.services import account_merge_service, backup_service, user_service

    assert 'merge_raffle_accounts(db, primary.id, secondary.id)' in inspect.getsource(account_merge_service)
    assert 'revoke_for_deleted_user(db, user_id)' in inspect.getsource(user_service)
    source = inspect.getsource(backup_service)
    for name in ('Raffle,', 'RaffleTicket,', 'RaffleWinner,', 'RaffleDrawEvent,', 'RaffleParticipantProfile,'):
        assert name in source


def test_refund_sites_annul_raffle_tickets():
    from app.services import apple_iap, payment_refund_share, referral_commission_ledger, tribute_service
    from app.services.payment import cashera, provider_refunds

    # Возвраты идут через общий помощник доли возврата, он ставит пересчёт билетов.
    for module in (apple_iap, tribute_service, cashera, provider_refunds):
        assert 'reverse_rewards_for_refund' in inspect.getsource(module), module.__name__
    for module in (payment_refund_share, referral_commission_ledger):
        assert 'safe_annul_for_transaction' in inspect.getsource(module), module.__name__
    assert 'safe_restore_for_transaction' in inspect.getsource(apple_iap)
