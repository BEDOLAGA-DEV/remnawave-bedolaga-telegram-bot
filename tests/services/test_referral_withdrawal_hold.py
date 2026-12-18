"""Заявка на вывод удерживает сумму с баланса до решения админа.

Создание заявки списывает сумму транзакцией «Удержание под заявку #N» одним commit
с заявкой: пока заявка ждёт решения, потратить эти деньги нельзя. Отказ и отмена
возвращают сумму («Возврат удержания по заявке #N»), одобрение удержанной заявки
только меняет статус. Заявки, созданные до удержания, по-прежнему списываются при
одобрении. Расчёт «доступно к выводу» учитывает удержание ровно один раз в обоих
режимах (только реферальный доход и весь кошелёк).

Проверяется на SQLite: реальные строки пользователя, заявки и транзакций.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database.crud.user import subtract_user_balance
from app.database.models import (
    Base,
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
    WithdrawalRequest,
    WithdrawalRequestStatus,
)
from app.services.referral_withdrawal_service import (
    CANCEL_NOT_FOUND,
    CANCEL_NOT_PENDING,
    RISK_CONFIRMATION_REQUIRED,
    referral_withdrawal_service,
)
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)
EARNED = 150_000  # 1500 ₽ реферального дохода
PARTNER, REFEREE, ADMIN = 1, 2, 10


@pytest.fixture(autouse=True)
def withdrawal_on(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS', 100_000)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_COOLDOWN_DAYS', 30)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_TEST_MODE', False)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD', 0)


async def _seed(db, *, balance: int = EARNED, earned: int = EARNED) -> None:
    db.add_all(
        [
            User(id=PARTNER, telegram_id=1001, first_name='Partner', language='ru', balance_kopeks=balance),
            User(id=REFEREE, telegram_id=1002, first_name='Referee', language='ru', referred_by_id=PARTNER),
            User(id=ADMIN, telegram_id=10, first_name='Admin', language='ru'),
        ]
    )
    if earned:
        db.add(
            ReferralEarning(
                user_id=PARTNER,
                referral_id=REFEREE,
                amount_kopeks=earned,
                reason='referral_commission_topup',
                created_at=datetime.now(UTC) - timedelta(days=60),
            )
        )
    await db.commit()


async def _balance(db) -> int:
    return await db.scalar(select(User.balance_kopeks).where(User.id == PARTNER))


async def _transactions(db, type_: TransactionType) -> list[Transaction]:
    rows = await db.execute(
        select(Transaction)
        .where(Transaction.user_id == PARTNER, Transaction.type == type_.value)
        .order_by(Transaction.id)
    )
    return list(rows.scalars().all())


async def _create(db, amount: int = EARNED) -> WithdrawalRequest:
    request, error = await referral_withdrawal_service.create_withdrawal_request(
        db, user_id=PARTNER, amount_kopeks=amount, payment_details='SBP +7 900 000-00-00'
    )
    assert request is not None, error
    return request


async def _legacy_request(db, amount: int) -> WithdrawalRequest:
    """Заявка в ожидании, созданная до удержания: hold_transaction_id пуст."""
    request = WithdrawalRequest(user_id=PARTNER, amount_kopeks=amount, payment_details='card')
    db.add(request)
    await db.commit()
    return request


# --- создание: удержание ------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_withdrawal_amount_cannot_be_spent(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request = await _create(db)
        request_id = request.id  # отказ откатывает сессию: id берём заранее

        holds = await _transactions(db, TransactionType.WITHDRAWAL)
        assert [(t.amount_kopeks, t.description) for t in holds] == [(-EARNED, f'Удержание под заявку #{request_id}')]
        assert request.hold_transaction_id == holds[0].id
        assert request.release_transaction_id is None
        assert await _balance(db) == 0

        # Тот же баланс уходит на покупку (так списывают подписки и подарки с баланса).
        partner = await db.get(User, PARTNER)
        spent = await subtract_user_balance(db, partner, EARNED, 'Gift: tariff (30d)')

        assert spent is False
        assert (await db.get(WithdrawalRequest, request_id)).status == WithdrawalRequestStatus.PENDING.value


@pytest.mark.asyncio
@pytest.mark.parametrize('amount', [0, -50_000])
async def test_non_positive_amount_is_refused(monkeypatch, amount) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request, error = await referral_withdrawal_service.create_withdrawal_request(
            db, user_id=PARTNER, amount_kopeks=amount, payment_details='card'
        )

        assert request is None
        assert error == 'Сумма вывода должна быть больше нуля'
        assert await _balance(db) == EARNED
        assert await db.scalar(select(func.count(WithdrawalRequest.id))) == 0


@pytest.mark.asyncio
async def test_amount_below_minimum_is_refused(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request, error = await referral_withdrawal_service.create_withdrawal_request(
            db, user_id=PARTNER, amount_kopeks=50_000, payment_details='card'
        )

        assert request is None
        assert error.startswith('Минимальная сумма вывода')
        assert await _balance(db) == EARNED


@pytest.mark.asyncio
async def test_amount_above_available_is_refused(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request, error = await referral_withdrawal_service.create_withdrawal_request(
            db, user_id=PARTNER, amount_kopeks=EARNED + 1, payment_details='card'
        )

        assert request is None
        assert error.startswith('Недостаточно средств')
        assert await _balance(db) == EARNED


@pytest.mark.asyncio
async def test_second_pending_request_is_blocked_by_unique_index(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        db.add(WithdrawalRequest(user_id=PARTNER, amount_kopeks=100_000, status='rejected'))
        db.add(WithdrawalRequest(user_id=PARTNER, amount_kopeks=100_000))
        await db.commit()

        db.add(WithdrawalRequest(user_id=PARTNER, amount_kopeks=100_000))
        with pytest.raises(IntegrityError):
            await db.commit()


# --- отказ и отмена: возврат удержания ---------------------------------------------


@pytest.mark.asyncio
async def test_reject_returns_held_amount(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request = await _create(db)
        request_id = request.id  # отказ откатывает сессию: id берём заранее

        assert await referral_withdrawal_service.reject_request(db, request_id, ADMIN, 'no') == (True, '')

        refunds = await _transactions(db, TransactionType.REFUND)
        assert [(t.amount_kopeks, t.description) for t in refunds] == [
            (EARNED, f'Возврат удержания по заявке #{request_id}')
        ]
        stored = await db.get(WithdrawalRequest, request_id)
        assert stored.status == WithdrawalRequestStatus.REJECTED.value
        assert stored.release_transaction_id == refunds[0].id
        assert await _balance(db) == EARNED

        # Вернувшееся удержание — не трата и не вывод: доступно снова всё.
        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert stats['spending'] == 0
        assert (stats['withdrawn'], stats['pending'], stats['available_referral']) == (0, 0, EARNED)

        # Повторный отказ ничего не возвращает второй раз.
        assert await referral_withdrawal_service.reject_request(db, request_id, ADMIN) == (
            False,
            'Заявка уже обработана',
        )
        assert len(await _transactions(db, TransactionType.REFUND)) == 1
        assert await _balance(db) == EARNED


@pytest.mark.asyncio
async def test_owner_cancel_returns_held_amount_once(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request = await _create(db)
        request_id = request.id  # отказ откатывает сессию: id берём заранее

        assert await referral_withdrawal_service.cancel_request(db, request_id, REFEREE) == (False, CANCEL_NOT_FOUND)
        assert await referral_withdrawal_service.cancel_request(db, 999, PARTNER) == (False, CANCEL_NOT_FOUND)
        assert await _balance(db) == 0

        assert await referral_withdrawal_service.cancel_request(db, request_id, PARTNER) == (True, '')
        assert await referral_withdrawal_service.cancel_request(db, request_id, PARTNER) == (False, CANCEL_NOT_PENDING)

        stored = await db.get(WithdrawalRequest, request_id)
        assert stored.status == WithdrawalRequestStatus.CANCELLED.value
        assert stored.release_transaction_id is not None
        assert len(await _transactions(db, TransactionType.REFUND)) == 1
        assert await _balance(db) == EARNED


# --- одобрение ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approving_held_request_only_changes_status(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request = await _create(db)
        request_id = request.id  # отказ откатывает сессию: id берём заранее

        assert await referral_withdrawal_service.approve_request(db, request_id, ADMIN) == (True, '')

        assert await _balance(db) == 0
        assert len(await _transactions(db, TransactionType.WITHDRAWAL)) == 1  # только удержание
        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert (stats['withdrawn'], stats['pending'], stats['available_total']) == (EARNED, 0, 0)

        # Повторное одобрение и отказ после одобрения не двигают деньги.
        assert await referral_withdrawal_service.approve_request(db, request_id, ADMIN) == (
            False,
            'Заявка уже обработана',
        )
        assert await referral_withdrawal_service.reject_request(db, request_id, ADMIN) == (
            False,
            'Заявка уже обработана',
        )
        assert await _balance(db) == 0
        assert await _transactions(db, TransactionType.REFUND) == []

        assert await referral_withdrawal_service.complete_request(db, request_id, ADMIN, 'paid') == (True, '')
        assert (await db.get(WithdrawalRequest, request_id)).status == WithdrawalRequestStatus.COMPLETED.value
        assert await referral_withdrawal_service.complete_request(db, request_id, ADMIN) == (
            False,
            'Заявка не в статусе "одобрена"',
        )


@pytest.mark.asyncio
async def test_legacy_request_without_hold_is_debited_on_approve(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request = await _legacy_request(db, 100_000)
        request_id = request.id  # отказ откатывает сессию: id берём заранее

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert (stats['pending'], stats['pending_held']) == (100_000, 0)
        assert stats['available_referral'] == EARNED - 100_000

        assert await referral_withdrawal_service.approve_request(db, request_id, ADMIN) == (True, '')

        debits = await _transactions(db, TransactionType.WITHDRAWAL)
        assert [(t.amount_kopeks, t.description) for t in debits] == [
            (-100_000, f'Вывод реферального баланса (заявка #{request_id})')
        ]
        assert await _balance(db) == EARNED - 100_000


@pytest.mark.asyncio
async def test_legacy_request_reject_has_nothing_to_return(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request = await _legacy_request(db, 100_000)
        request_id = request.id  # отказ откатывает сессию: id берём заранее

        assert await referral_withdrawal_service.reject_request(db, request_id, ADMIN) == (True, '')

        assert await _transactions(db, TransactionType.REFUND) == []
        assert (await db.get(WithdrawalRequest, request_id)).release_transaction_id is None
        assert await _balance(db) == EARNED


@pytest.mark.asyncio
async def test_legacy_request_is_not_approved_without_funds(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, balance=50_000)
        request = await _legacy_request(db, 100_000)
        request_id = request.id  # отказ откатывает сессию: id берём заранее

        ok, error = await referral_withdrawal_service.approve_request(db, request_id, ADMIN)

        assert ok is False
        assert error.startswith('Недостаточно средств на балансе')
        assert (await db.get(WithdrawalRequest, request_id)).status == WithdrawalRequestStatus.PENDING.value
        assert await _balance(db) == 50_000


# --- расчёт доступного: удержание учитывается один раз -----------------------------


@pytest.mark.asyncio
async def test_referral_mode_available_is_min_of_wallet_and_entitlement(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        # Часть дохода потрачена: доступно не больше, чем лежит в кошельке.
        await _seed(db, balance=100_000, earned=EARNED)
        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert stats['available_referral'] == 100_000

        # Свои деньги в кошельке не выводятся: доступно не больше заработанного.
        partner = await db.get(User, PARTNER)
        partner.balance_kopeks = 300_000
        await db.commit()
        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert stats['available_referral'] == EARNED


@pytest.mark.asyncio
async def test_referral_mode_hold_is_not_subtracted_twice(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, balance=300_000, earned=300_000)
        await _create(db, 100_000)

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)

        assert await _balance(db) == 200_000
        assert (stats['pending'], stats['pending_held']) == (100_000, 100_000)
        assert stats['available_referral'] == 200_000


@pytest.mark.asyncio
async def test_wallet_mode_hold_is_not_subtracted_twice(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE', False)
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, balance=300_000, earned=0)
        request = await _create(db, 200_000)
        request_id = request.id  # отказ откатывает сессию: id берём заранее

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert await _balance(db) == 100_000
        assert stats['available_total'] == 100_000  # не 300 000 − 200 000 − 200 000

        assert await referral_withdrawal_service.approve_request(db, request_id, ADMIN) == (True, '')
        assert await _balance(db) == 100_000


@pytest.mark.asyncio
async def test_wallet_mode_subtracts_legacy_pending_request(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE', False)
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, balance=300_000, earned=0)
        await _legacy_request(db, 100_000)

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)

        assert stats['available_total'] == 200_000


# --- подтверждение риска ------------------------------------------------------------


async def _risky_request(db, score: int) -> WithdrawalRequest:
    request = await _create(db)
    request.risk_score = score
    await db.commit()
    return request


@pytest.mark.asyncio
async def test_risky_request_needs_explicit_confirmation(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD', 70)
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request = await _risky_request(db, 80)
        request_id = request.id  # отказ откатывает сессию: id берём заранее

        assert await referral_withdrawal_service.approve_request(db, request_id, ADMIN) == (
            False,
            RISK_CONFIRMATION_REQUIRED,
        )
        assert (await db.get(WithdrawalRequest, request_id)).status == WithdrawalRequestStatus.PENDING.value

        assert await referral_withdrawal_service.approve_request(db, request_id, ADMIN, 'ok', confirm_risk=True) == (
            True,
            '',
        )
        stored = await db.get(WithdrawalRequest, request_id)
        assert stored.status == WithdrawalRequestStatus.APPROVED.value
        assert stored.admin_comment == 'ok\nОдобрено с подтверждением риска 80/100 (порог 70)'


@pytest.mark.asyncio
@pytest.mark.parametrize(('threshold', 'score'), [(70, 69), (0, 100)])
async def test_request_below_threshold_or_with_gate_off_is_approved_directly(monkeypatch, threshold, score) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD', threshold)
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request = await _risky_request(db, score)
        request_id = request.id  # отказ откатывает сессию: id берём заранее

        assert await referral_withdrawal_service.approve_request(db, request_id, ADMIN) == (True, '')
        assert (await db.get(WithdrawalRequest, request_id)).admin_comment is None
