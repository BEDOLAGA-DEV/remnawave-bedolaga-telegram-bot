"""Общие помощники тестов модуля розыгрышей (SQLite в памяти)."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta

from app.database.models import (
    AdminRole,
    AdminTestPayment,
    CryptoBotPayment,
    FreekassaPayment,
    GuestPurchase,
    KassaAiPayment,
    LegalConsent,
    MulenPayPayment,
    Pal24Payment,
    Raffle,
    RaffleAnnulRequest,
    RaffleDrawEntry,
    RaffleDrawEvent,
    RaffleNotificationLog,
    RaffleNotificationRule,
    RaffleParticipantProfile,
    RaffleParticipation,
    RafflePaymentAward,
    RafflePdConsentPage,
    RafflePiiKey,
    RafflePrize,
    RaffleThreshold,
    RaffleTicket,
    RaffleWinner,
    RioPayPayment,
    Transaction,
    User,
    UserRole,
    YooKassaPayment,
)
from app.services.raffle.queue import default_rules
from tests.fixtures.sqlite_memory import memory_session


TABLES = [
    User.__table__,
    AdminRole.__table__,
    UserRole.__table__,
    Transaction.__table__,
    GuestPurchase.__table__,
    LegalConsent.__table__,
    Raffle.__table__,
    RaffleThreshold.__table__,
    RafflePrize.__table__,
    RafflePaymentAward.__table__,
    RaffleTicket.__table__,
    RaffleDrawEvent.__table__,
    RaffleDrawEntry.__table__,
    RaffleWinner.__table__,
    RaffleParticipantProfile.__table__,
    RaffleParticipation.__table__,
    RaffleNotificationRule.__table__,
    RaffleNotificationLog.__table__,
    RaffleAnnulRequest.__table__,
    RafflePdConsentPage.__table__,
    YooKassaPayment.__table__,
    RafflePiiKey.__table__,
    AdminTestPayment.__table__,
    MulenPayPayment.__table__,
    Pal24Payment.__table__,
    CryptoBotPayment.__table__,
    FreekassaPayment.__table__,
    KassaAiPayment.__table__,
    RioPayPayment.__table__,
]

NOW = datetime.now(UTC).replace(microsecond=0)
START = NOW - timedelta(days=10)
END = NOW - timedelta(hours=1)
DRAW = NOW + timedelta(days=1)


@contextlib.asynccontextmanager
async def raffle_db(monkeypatch):
    async def _not_test(db, transaction_id):
        return False

    monkeypatch.setattr('app.services.referral_commission_ledger.is_test_payment_transaction', _not_test)
    async with memory_session(monkeypatch, TABLES) as db:
        yield db


def user(user_id: int, **kwargs) -> User:
    values = {
        'id': user_id,
        'telegram_id': 10_000 + user_id,
        'first_name': f'U{user_id}',
        'language': 'ru',
        'status': 'active',
        'balance_kopeks': 0,
    }
    values.update(kwargs)
    return User(**values)


async def make_raffle(
    db,
    *,
    thresholds=((50_000, 2), (100_000, 5)),
    status='active',
    published=True,
    start=START,
    end=END,
    draw=DRAW,
    **kwargs,
) -> Raffle:
    values = {
        'status': status,
        'is_published': published,
        'title_i18n': {'ru': 'Розыгрыш', 'en': 'Raffle'},
        'accrual_starts_at': start,
        'accrual_ends_at': end,
        'draw_at': draw,
        'timezone': 'UTC',
        'profile_mode': 'none',
        'profile_fields': {},
        'excluded_payment_methods': ['apple_iap'],
        'exclude_admins': True,
        'version': 1,
    }
    values.update(kwargs)
    raffle = Raffle(**values)
    db.add(raffle)
    await db.flush()
    for amount, tickets in thresholds:
        db.add(RaffleThreshold(raffle_id=raffle.id, min_amount_kopeks=amount, tickets_count=tickets))
    db.add_all(default_rules(raffle.id))
    await db.commit()
    return raffle


async def make_tx(
    db,
    user_id: int,
    amount: int,
    *,
    method='yookassa',
    type_='deposit',
    external_id=None,
    paid_at=None,
    created_at=None,
    completed=True,
) -> Transaction:
    paid_at = paid_at or (NOW - timedelta(days=2))
    tx = Transaction(
        user_id=user_id,
        type=type_,
        amount_kopeks=amount,
        payment_method=method,
        external_id=external_id,
        is_completed=completed,
        created_at=created_at or paid_at,
        completed_at=paid_at if completed else None,
    )
    db.add(tx)
    await db.commit()
    return tx
