"""К выводу доступен реферальный доход, который ещё лежит в кошельке.

Кошелёк проходится по времени двумя корзинами: трата берёт сначала свои деньги,
доступные на момент траты, и только остаток — реферальный доход; удержание и
вывод берут сначала реферальный доход. Первая часть — чистая функция хронологии,
вторая — те же сценарии на реальных строках SQLite через общую формулу сервиса,
кабинета и бота.
"""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.cabinet.routes import referral as referral_routes, withdrawal
from app.config import settings
from app.database.crud import transaction as transaction_crud
from app.database.models import (
    Base,
    ReferralEarning,
    ReferralRewardType,
    Transaction,
    TransactionType,
    User,
    WithdrawalRequest,
)
from app.services.referral_commission_ledger import restore_external_id, reversal_external_id
from app.services.referral_withdrawal_ledger import (
    EARNING_KIND,
    TEST_EARNING_REASON,
    TRANSACTION_KIND,
    LedgerRow,
    compute_referral_ledger,
    load_ledger_rows,
    walk_referral_ledger,
)
from app.services.referral_withdrawal_service import referral_withdrawal_service
from tests.fixtures.sqlite_memory import memory_session


T0 = datetime(2026, 6, 1, tzinfo=UTC)
_ids = itertools.count(1)


def _at(days: float) -> datetime:
    return T0 + timedelta(days=days)


def earning(
    day: float,
    amount: int,
    reason: str = 'referral_commission_topup',
    *,
    source: int | None = None,
    reversed_day: float | None = None,
) -> LedgerRow:
    return LedgerRow(
        kind=EARNING_KIND,
        id=next(_ids),
        ts=_at(day),
        type='referral_earning',
        amount=amount,
        note=reason,
        source_id=source,
        reversed_at=_at(reversed_day) if reversed_day is not None else None,
    )


def tx(
    day: float,
    type_: TransactionType,
    amount: int,
    *,
    method: str | None = None,
    note: str | None = None,
    hold: int | None = None,
    release: int | None = None,
    external_id: str | None = None,
) -> LedgerRow:
    return LedgerRow(
        kind=TRANSACTION_KIND,
        id=next(_ids),
        ts=_at(day),
        type=type_.value,
        amount=amount,
        method=method,
        note=note,
        hold_request_id=hold,
        release_request_id=release,
        external_id=external_id,
    )


def walk(*rows: LedgerRow, hold_days: int = 0, now_day: float = 365, excluding_request_id: int | None = None):
    return walk_referral_ledger(rows, hold_days=hold_days, now=_at(now_day), excluding_request_id=excluding_request_id)


def clawback(day: float, amount: int, source: int) -> LedgerRow:
    return tx(
        day,
        TransactionType.REFERRAL_REWARD,
        -amount,
        note=f'Сторно комиссии по платежу #{source}',
        external_id=reversal_external_id(source),
    )


def clawback_restore(day: float, amount: int, source: int) -> LedgerRow:
    return tx(
        day,
        TransactionType.REFERRAL_REWARD,
        amount,
        note=f'Возврат сторно комиссии по платежу #{source}',
        external_id=restore_external_id(source),
    )


def deposit(day: float, amount: int, method: str = 'yookassa') -> LedgerRow:
    return tx(day, TransactionType.DEPOSIT, amount, method=method, note='Пополнение')


def purchase(day: float, amount: int, method: str | None = 'balance') -> LedgerRow:
    return tx(day, TransactionType.SUBSCRIPTION_PAYMENT, -amount, method=method, note='Покупка подписки на 30 дней')


# --- хронология: своё сначала -------------------------------------------------------


def test_referral_income_spent_then_own_topup_is_not_withdrawable() -> None:
    ledger = walk(earning(1, 1000), purchase(2, 1000), deposit(3, 1000))

    assert ledger.matured == 0
    assert ledger.spent_from_referral == 1000


def test_own_money_is_spent_before_referral_income() -> None:
    ledger = walk(deposit(1, 500), earning(2, 1000), purchase(3, 500))

    assert ledger.matured == 1000
    assert ledger.spent_from_referral == 0


def test_spend_beyond_own_money_takes_the_oldest_referral_income() -> None:
    ledger = walk(
        deposit(1, 300),
        earning(2, 400),
        earning(40, 600),
        purchase(41, 500),  # 300 своих + 200 из первой партии
        hold_days=30,
        now_day=45,
    )

    assert (ledger.matured, ledger.maturing, ledger.spent_from_referral) == (200, 600, 200)


def test_own_money_arriving_later_does_not_refill_referral_income() -> None:
    ledger = walk(earning(1, 1000), purchase(2, 400), deposit(3, 1000), purchase(4, 1000))

    assert ledger.matured == 600


def test_whole_spend_history_is_walked_in_order() -> None:
    ledger = walk(
        earning(1, 1000),
        deposit(2, 200),
        purchase(3, 700),  # 200 своих + 500 реферальных
        deposit(4, 1000),
        purchase(5, 300),  # только свои
    )

    assert (ledger.matured, ledger.spent_from_referral) == (500, 500)


# --- вывод: удержание, возврат удержания, старые заявки ------------------------------


def test_hold_takes_referral_income_first_and_release_puts_back_the_same_lots() -> None:
    rows = [
        deposit(1, 500),
        earning(2, 1000),
        tx(3, TransactionType.WITHDRAWAL, -1200, note='Удержание под заявку #7', hold=7),
    ]
    held = walk(*rows)
    assert held.matured == 0

    release = tx(4, TransactionType.REFUND, 1200, note='Возврат удержания по заявке #7', release=7)
    released = walk(*rows, release, purchase(5, 500), hold_days=30, now_day=20)

    # Партия вернулась со своей датой начисления: созревает, как и до удержания.
    assert (released.matured, released.maturing) == (0, 1000)
    assert walk(*rows, release, purchase(5, 500)).matured == 1000


def test_release_of_an_unknown_hold_counts_as_own_money() -> None:
    ledger = walk(earning(1, 1000), tx(2, TransactionType.REFUND, 300, release=99), purchase(3, 300))

    assert ledger.matured == 1000


def test_legacy_approval_debit_takes_referral_income_first() -> None:
    legacy = tx(3, TransactionType.WITHDRAWAL, -1000, note='Вывод реферального баланса (заявка #3)')
    ledger = walk(deposit(1, 500), earning(2, 1000), legacy)

    assert ledger.matured == 0
    # Остальные списания (например, ручное списание админом) берут сначала своё.
    manual = tx(3, TransactionType.WITHDRAWAL, 500, method='manual', note='Корректировка')
    assert walk(deposit(1, 500), earning(2, 1000), manual).matured == 1000


# --- что не двигает кошелёк и что двигает --------------------------------------------


def test_direct_provider_purchase_does_not_touch_the_wallet() -> None:
    ledger = walk(
        earning(1, 1000),
        purchase(2, 2000, method='yookassa'),
        tx(3, TransactionType.GIFT_PAYMENT, -500, method='telegram_stars', note='Gift'),
    )

    assert ledger.matured == 1000


def test_purchase_from_wallet_is_a_debit_with_any_sign() -> None:
    positive = tx(2, TransactionType.SUBSCRIPTION_PAYMENT, 400, method=None, note='Докупка устройств')
    gift = tx(3, TransactionType.GIFT_PAYMENT, -100, method='balance', note='Gift')

    assert walk(earning(1, 1000), positive, gift).matured == 500


def test_provider_refund_is_a_debit() -> None:
    apple = tx(3, TransactionType.REFUND, 500, method='apple_iap', note='Возврат Apple IAP: monthly')
    tribute = tx(3, TransactionType.REFUND, -500, method='tribute', note='Возврат Tribute платежа 1')
    cashera = tx(3, TransactionType.WITHDRAWAL, 500, method='cashera', note='Возврат платежа')

    for refund in (apple, tribute, cashera):
        ledger = walk(deposit(1, 500, method=refund.method), earning(2, 1000), refund, purchase(4, 500))
        assert ledger.matured == 500, refund.method


def test_rollback_of_a_purchase_returns_what_it_took() -> None:
    rollback = tx(3, TransactionType.REFUND, 1000, method='balance', note='Возврат отменённого изменения устройств')
    ledger = walk(earning(1, 1000), purchase(2, 1000), rollback)

    assert (ledger.matured, ledger.spent_from_referral) == (1000, 0)


def test_other_balance_refunds_are_own_money() -> None:
    partial = tx(3, TransactionType.REFUND, 400, note='Возврат за неудачную активацию триала')
    assert walk(earning(1, 1000), purchase(2, 1000), partial).matured == 0

    wheel = tx(4, TransactionType.REFUND, 1000, note='Возврат за спин колеса без подписки (50 Stars)')
    # Между покупкой и возвратом было пополнение — это не откат покупки.
    assert walk(earning(1, 1000), purchase(2, 1000), deposit(3, 100), wheel).matured == 0
    # Возврат за спин колеса — свои деньги, даже сразу после покупки на ту же сумму.
    limit = tx(3, TransactionType.REFUND, 1000, note='Возврат за спин колеса (достигнут дневной лимит, 50 Stars)')
    assert walk(earning(1, 1000), purchase(2, 1000), limit).matured == 0


def test_failed_checkout_refund_returns_what_the_purchase_took() -> None:
    # Покупка в оформлении заказа не прошла: списание и компенсирующий возврат.
    refund = tx(3, TransactionType.REFUND, 1000, note='Возврат: ошибка автопокупки тарифа')
    ledger = walk(earning(1, 1000), purchase(2, 1000), refund, purchase(4, 1000), deposit(5, 1000))

    assert ledger.matured == 0


def test_admin_test_earning_can_be_spent_but_not_withdrawn() -> None:
    assert walk(earning(1, 1000, reason=TEST_EARNING_REASON)).matured == 0

    ledger = walk(earning(1, 1000, reason=TEST_EARNING_REASON), earning(2, 1000), purchase(3, 1000))
    assert ledger.matured == 1000


def test_referral_reward_transactions_are_represented_by_earnings() -> None:
    reward = tx(1, TransactionType.REFERRAL_REWARD, 1000, note='Реферальная награда, уровень 1')
    failed = tx(4, TransactionType.FAILED_REFUND, 700, note='Возврат не прошёл')

    assert walk(reward, earning(1, 1000), failed).matured == 1000


def test_other_referral_debit_takes_referral_income_first() -> None:
    debit = tx(3, TransactionType.REFERRAL_REWARD, -300, note='Списание реферальной награды')

    assert walk(deposit(1, 500), earning(2, 1000), debit).matured == 700


# --- сторно начислений ----------------------------------------------------------------


def test_clawback_of_spent_income_comes_from_own_money_and_later_income_stays_spent() -> None:
    # Начисление E потрачено, кошелёк пополнен своими, сторно E забрало свои деньги.
    # Новое начисление F потрачено и снова пополнено своими — к выводу ничего.
    ledger = walk(
        earning(1, 1000, source=7, reversed_day=4),
        purchase(2, 1000),
        deposit(3, 1000),
        clawback(4, 1000, source=7),
        earning(5, 1000),
        purchase(6, 1000),
        deposit(7, 1000),
    )

    assert ledger.matured == 0


def test_clawback_of_spent_income_takes_later_referral_income() -> None:
    # Начисление B потрачено, пришло начисление A, сторно B списало деньги A.
    ledger = walk(
        earning(1, 1000, source=9, reversed_day=4),
        purchase(2, 1000),
        earning(3, 1000),
        clawback(4, 1000, source=9),
        deposit(5, 1000),
    )

    assert ledger.matured == 0


def test_clawback_of_unspent_income_removes_only_that_income() -> None:
    ledger = walk(
        earning(1, 1000, source=11, reversed_day=3),
        earning(2, 1000),
        clawback(3, 1000, source=11),
    )

    assert ledger.matured == 1000


def test_reversed_income_leaves_at_reversal_even_without_a_clawback() -> None:
    # Баланс был пуст — сторно ничего не списало. Трата после сторно берёт G, а не E.
    ledger = walk(
        earning(1, 1000, source=13, reversed_day=2),
        earning(3, 1000),
        purchase(4, 1000),
    )

    assert ledger.matured == 0


def test_restored_clawback_and_its_restore_cancel_out() -> None:
    rows = (earning(1, 1000, source=5), earning(1.5, 1000), clawback(2, 1000, source=5), clawback_restore(3, 1000, 5))
    assert walk(*rows).matured == 2000

    # Платёж снова возвращён: действует только последнее сторно.
    again = (
        earning(1, 1000, source=5, reversed_day=4),
        earning(1.5, 1000),
        clawback(2, 1000, source=5),
        clawback_restore(3, 1000, 5),
        clawback(4, 1000, source=5),
    )
    assert walk(*again).matured == 1000


# --- непокрытые списания -------------------------------------------------------------


def test_debit_before_the_income_it_spent_is_carried_as_debt() -> None:
    # Покупка записана раньше начисления, которое она потратила (время транзакции БД).
    ledger = walk(purchase(1, 1000), earning(2, 1000), deposit(3, 1000))

    assert (ledger.matured, ledger.debt) == (0, 0)


def test_debt_is_repaid_by_referral_income_first() -> None:
    # Списание без покрытия в истории, затем свои и реферальные поступления.
    ledger = walk(purchase(1, 1000), deposit(2, 1000), earning(3, 1000))

    assert ledger.matured == 0
    assert walk(purchase(1, 1000), deposit(2, 1000), earning(3, 1500)).matured == 500


def test_unpaid_debt_is_reported() -> None:
    assert walk(purchase(1, 700)).debt == 700


def test_excluded_request_hold_is_skipped() -> None:
    hold = tx(3, TransactionType.WITHDRAWAL, -1000, note='Удержание под заявку #7', hold=7)

    assert walk(earning(1, 1000), hold).matured == 0
    assert walk(earning(1, 1000), hold, excluding_request_id=7).matured == 1000


def test_referee_bonus_is_own_money() -> None:
    bonus = tx(1, TransactionType.REFERRAL_REWARD, 100, note='Бонус по реферальной программе')

    assert walk(bonus, earning(2, 1000), purchase(3, 100)).matured == 1000


def test_legacy_commission_deposit_is_not_counted_twice() -> None:
    legacy_credit = tx(1, TransactionType.DEPOSIT, 1000, note='Комиссия 10% с пополнения Bob')
    legacy_bonus = tx(1, TransactionType.DEPOSIT, 500, note='Бонус за первое пополнение реферала Bob')
    rows = (legacy_credit, earning(1, 1000), legacy_bonus, earning(1, 500), purchase(2, 1500), deposit(3, 1500))

    assert walk(*rows).matured == 0
    first_purchase = tx(1, TransactionType.DEPOSIT, 300, note='Реферальная награда за первую покупку Bob')
    assert walk(first_purchase, earning(1, 300), purchase(2, 300), deposit(3, 300)).matured == 0
    # Бонус самому приглашённому старой записью — его собственные деньги.
    own_bonus = tx(1, TransactionType.DEPOSIT, 100, note='Бонус за первое пополнение по реферальной программе')
    assert walk(own_bonus, earning(2, 1000), purchase(3, 100)).matured == 1000


def test_maturity_follows_the_lots_that_remain() -> None:
    ledger = walk(earning(1, 600), earning(25, 400), purchase(26, 500), hold_days=10, now_day=30)

    # Трата взяла 500 из старой партии: осталось 100 созревших и 400 созревающих.
    assert (ledger.matured, ledger.maturing) == (100, 400)


# --- реальные строки: одна формула для сервиса, кабинета и бота ----------------------


TABLES = list(Base.metadata.sorted_tables)
PARTNER, REFEREE = 1, 2
RUB_1000 = 100_000


@pytest.fixture(autouse=True)
def withdrawal_on(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS', RUB_1000)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_COOLDOWN_DAYS', 30)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_TEST_MODE', False)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD', 0)
    monkeypatch.setattr(settings, 'BOT_TOKEN', '')
    monkeypatch.setattr(transaction_crud, 'emit_transaction_side_effects', AsyncMock())


def _days_ago(days: float) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


async def _partner(db, balance: int) -> User:
    partner = User(id=PARTNER, telegram_id=1001, first_name='Partner', language='ru', balance_kopeks=balance)
    db.add_all([partner, User(id=REFEREE, telegram_id=1002, first_name='Referee', language='ru')])
    await db.flush()
    return partner


def _earning_row(days_ago: float, amount: int, **extra) -> ReferralEarning:
    return ReferralEarning(
        user_id=PARTNER,
        referral_id=REFEREE,
        amount_kopeks=amount,
        reason=extra.pop('reason', 'referral_commission_topup'),
        created_at=extra.pop('created_at', None) or _days_ago(days_ago),
        **extra,
    )


def _tx_row(days_ago: float, type_: TransactionType, amount: int, method: str | None = None, **extra) -> Transaction:
    created_at = extra.pop('created_at', None) or _days_ago(days_ago)
    return Transaction(
        user_id=PARTNER,
        type=type_.value,
        amount_kopeks=amount,
        payment_method=method,
        description=extra.pop('description', type_.value),
        is_completed=extra.pop('is_completed', True),
        created_at=created_at,
        **extra,
    )


async def _spent_referral_then_topped_up(db) -> User:
    """Заработал 1000 ₽ → потратил 1000 ₽ на подписку → пополнил 1000 ₽ своих."""
    partner = await _partner(db, balance=RUB_1000)
    db.add_all(
        [
            _earning_row(60, RUB_1000),
            _tx_row(50, TransactionType.SUBSCRIPTION_PAYMENT, -RUB_1000, 'balance'),
            _tx_row(40, TransactionType.DEPOSIT, RUB_1000, 'yookassa'),
        ]
    )
    await db.commit()
    return partner


async def _spent_own_money_first(db) -> User:
    """Пополнил 500 ₽ → заработал 1000 ₽ → потратил 500 ₽."""
    partner = await _partner(db, balance=RUB_1000)
    db.add_all(
        [
            _tx_row(60, TransactionType.DEPOSIT, RUB_1000 // 2, 'yookassa'),
            _earning_row(50, RUB_1000),
            _tx_row(40, TransactionType.SUBSCRIPTION_PAYMENT, -(RUB_1000 // 2), 'balance'),
        ]
    )
    await db.commit()
    return partner


@pytest.mark.asyncio
async def test_own_topup_after_spending_referral_income_cannot_be_withdrawn(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        partner = await _spent_referral_then_topped_up(db)

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert (stats['available_referral'], stats['available_total']) == (0, 0)
        assert stats['referral_spent'] == RUB_1000

        request, error = await referral_withdrawal_service.create_withdrawal_request(
            db, user_id=PARTNER, amount_kopeks=RUB_1000, payment_details='SBP'
        )
        assert request is None
        assert error

        # Кабинет показывает то же самое: обе ручки берут общую формулу.
        assert (await referral_routes.get_referral_info(user=partner, db=db)).available_balance_kopeks == 0
        assert (await withdrawal.get_withdrawal_balance(user=partner, db=db)).available_total == 0


@pytest.mark.asyncio
async def test_referral_income_kept_while_own_money_was_spent_can_be_withdrawn(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        partner = await _spent_own_money_first(db)

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert (stats['available_referral'], stats['available_total']) == (RUB_1000, RUB_1000)
        assert stats['referral_spent'] == 0
        assert (await referral_routes.get_referral_info(user=partner, db=db)).available_balance_kopeks == RUB_1000

        request, error = await referral_withdrawal_service.create_withdrawal_request(
            db, user_id=PARTNER, amount_kopeks=RUB_1000, payment_details='SBP'
        )
        assert request is not None, error

        # Удержание взяло реферальный доход: больше выводить нечего.
        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert (stats['available_referral'], stats['pending_held']) == (0, RUB_1000)

        cancelled, _code = await referral_withdrawal_service.cancel_request(db, request.id, PARTNER)
        assert cancelled
        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert stats['available_referral'] == RUB_1000


@pytest.mark.asyncio
async def test_whole_wallet_mode_is_limited_only_by_the_balance(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE', False)
    async with memory_session(monkeypatch, TABLES) as db:
        await _spent_referral_then_topped_up(db)

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)

        assert stats['available_referral'] == 0
        assert stats['available_total'] == RUB_1000


@pytest.mark.asyncio
async def test_maturing_shows_the_referral_income_left_in_the_wallet(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS', 14)
    async with memory_session(monkeypatch, TABLES) as db:
        await _partner(db, balance=RUB_1000)
        db.add_all(
            [
                _earning_row(30, RUB_1000 // 2),
                _earning_row(3, RUB_1000),
                _tx_row(2, TransactionType.SUBSCRIPTION_PAYMENT, -(RUB_1000 // 2), 'balance'),
            ]
        )
        await db.commit()

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)

        # Трата взяла старую (созревшую) партию — остаётся созревающая.
        assert (stats['available_referral'], stats['maturing']) == (0, RUB_1000)


@pytest.mark.asyncio
async def test_timeline_query_links_holds_and_skips_what_does_not_count(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _partner(db, balance=0)
        same_moment = _days_ago(10)
        source = Transaction(
            user_id=REFEREE, type=TransactionType.DEPOSIT.value, amount_kopeks=3000, payment_method='yookassa'
        )
        hold = _tx_row(0, TransactionType.WITHDRAWAL, -500, description='Удержание', created_at=_days_ago(5))
        release = _tx_row(0, TransactionType.REFUND, 500, description='Возврат удержания', created_at=_days_ago(4))
        spend = _tx_row(0, TransactionType.SUBSCRIPTION_PAYMENT, -700, 'balance', created_at=same_moment)
        db.add_all([source, hold, release, spend])
        await db.flush()
        db.add(
            WithdrawalRequest(
                user_id=PARTNER,
                amount_kopeks=500,
                payment_details='card',
                status='cancelled',
                hold_transaction_id=hold.id,
                release_transaction_id=release.id,
            )
        )
        db.add_all(
            [
                _earning_row(0, 700, created_at=same_moment),
                _earning_row(
                    21,
                    300,
                    source_transaction_id=source.id,
                    reversed_at=_days_ago(1),
                    reversal_reason='payment_refund',
                ),
                _earning_row(20, 0, reward_type=ReferralRewardType.DAYS.value, days_granted=7),
                _earning_row(20, 200, reason=TEST_EARNING_REASON),
                _tx_row(15, TransactionType.DEPOSIT, 900, 'yookassa', is_completed=False),
                _tx_row(14, TransactionType.SUBSCRIPTION_PAYMENT, -900, 'yookassa', is_completed=False),
                # Покупка в оформлении заказа: баланс уже списан, строка ещё не завершена.
                _tx_row(3, TransactionType.SUBSCRIPTION_PAYMENT, -100, 'balance', is_completed=False),
                _tx_row(
                    1,
                    TransactionType.REFERRAL_REWARD,
                    -300,
                    description=f'Сторно комиссии по платежу #{source.id}',
                    external_id=reversal_external_id(source.id),
                ),
            ]
        )
        await db.commit()

        rows = await load_ledger_rows(db, PARTNER)

        assert [(row.kind, row.type, row.amount) for row in rows] == [
            # Сторнированное начисление остаётся в хронологии до момента сторно.
            (EARNING_KIND, 'referral_earning', 300),
            (EARNING_KIND, 'referral_earning', 200),
            # В один момент начисление идёт раньше траты.
            (EARNING_KIND, 'referral_earning', 700),
            (TRANSACTION_KIND, TransactionType.SUBSCRIPTION_PAYMENT.value, -700),
            (TRANSACTION_KIND, TransactionType.WITHDRAWAL.value, -500),
            (TRANSACTION_KIND, TransactionType.REFUND.value, 500),
            (TRANSACTION_KIND, TransactionType.SUBSCRIPTION_PAYMENT.value, -100),
            (TRANSACTION_KIND, TransactionType.REFERRAL_REWARD.value, -300),
        ]
        assert (rows[0].source_id, rows[0].reversed_at is not None) == (source.id, True)
        assert rows[1].note == TEST_EARNING_REASON
        assert rows[7].external_id == reversal_external_id(source.id)
        assert all(row.ts is not None and row.ts.tzinfo is not None for row in rows)
        request_id = rows[4].hold_request_id
        assert request_id is not None
        assert (rows[4].release_request_id, rows[5].hold_request_id, rows[5].release_request_id) == (
            None,
            None,
            request_id,
        )
        # Трата 700: 200 тестовых + сторнированные 300 + 200 из партии 700. Удержание
        # взяло остаток 500, возврат положил его обратно. Незавершённая покупка с
        # баланса взяла 100, сторно — ещё 300 (своего остатка у сторнированного нет).
        ledger = await compute_referral_ledger(db, PARTNER, hold_days=0)
        assert ledger.matured == 100
        assert (await compute_referral_ledger(db, PARTNER, hold_days=0, excluding_request_id=request_id)).matured == 100


@pytest.mark.asyncio
async def test_failed_checkout_does_not_turn_referral_income_into_own_money(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _partner(db, balance=RUB_1000)
        db.add_all(
            [
                _earning_row(60, RUB_1000),
                # Оформление заказа: баланс списан, активация не удалась, возврат.
                _tx_row(50, TransactionType.SUBSCRIPTION_PAYMENT, -RUB_1000, 'balance', is_completed=False),
                _tx_row(49, TransactionType.REFUND, RUB_1000, description='Возврат: ошибка автопокупки тарифа'),
                _tx_row(40, TransactionType.SUBSCRIPTION_PAYMENT, -RUB_1000, 'balance'),
                _tx_row(30, TransactionType.DEPOSIT, RUB_1000, 'yookassa'),
            ]
        )
        await db.commit()

        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)

        assert (stats['available_referral'], stats['available_total']) == (0, 0)
