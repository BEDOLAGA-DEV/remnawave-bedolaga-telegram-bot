"""Спин колеса за эквивалент Stars с баланса пишет списание строкой истории.

Раньше ``_process_stars_payment`` уменьшал баланс без транзакции: списание не было
видно ни в истории, ни хронологии реферального дохода. Теперь в том же commit,
что и спин, пишется ``WITHDRAWAL`` с методом «баланс» и отрицательной суммой.

Почему WITHDRAWAL: это «Списание» в истории кабинета; в доход, выручку и число
продаж подписок он не входит (SUBSCRIPTION_PAYMENT исказил бы продажи, продления
и автовыдачу промогрупп, GIFT_PAYMENT показывался бы «Оплатой подарка»), а
расходом сервиса списание с методом «баланс» не считается. Хронология реферального
дохода видит его как трату, но не как покупку: возврат той же суммы сразу после
спина не принимается за откат.

Спин за настоящие Stars (оплата через Telegram) баланс не трогает и строк не пишет.

Проверяется на SQLite: реальные строки пользователя, колеса и транзакций.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from app.cabinet.routes.admin_sales_stats import get_sales_stats, get_sales_summary
from app.cabinet.routes.admin_stats import get_recent_payments
from app.cabinet.routes.balance import get_transactions
from app.config import settings
from app.database.crud.transaction import get_transactions_statistics
from app.database.models import (
    Base,
    PaymentMethod,
    ReferralEarning,
    Subscription,
    Transaction,
    TransactionType,
    User,
    WheelConfig,
    WheelPrize,
    WheelPrizeType,
    WheelSpin,
    WheelSpinPaymentType,
)
from app.handlers.balance.main import CREDIT_TRANSACTION_TYPES
from app.localization.texts import get_texts
from app.services.referral_withdrawal_ledger import compute_referral_ledger
from app.services.wheel_service import FortuneWheelService
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)
USER_ID, REFERRAL_ID = 42, 41
SPIN_STARS = 10
STARS_RATE_RUB = 1.3
SPIN_KOPEKS = 1_300  # 10 ⭐ × 1,3 ₽
SPIN_NOTE = 'Спин колеса удачи (10 ⭐ с баланса)'
STARS = WheelSpinPaymentType.TELEGRAM_STARS.value
WITHDRAWAL = TransactionType.WITHDRAWAL.value
BALANCE = PaymentMethod.BALANCE.value


@pytest.fixture(autouse=True)
def wheel_env(monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_STARS_RATE_RUB', STARS_RATE_RUB)
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)


async def _seed(
    db, *, balance: int, prize_type: str = WheelPrizeType.NOTHING.value, prize_value: int = 0
) -> WheelPrize:
    db.add(User(id=REFERRAL_ID, telegram_id=4141, first_name='Invited', language='ru'))
    db.add(User(id=USER_ID, telegram_id=4242, first_name='Player', language='ru', balance_kopeks=balance))
    db.add(
        WheelConfig(
            id=1,
            is_enabled=True,
            spin_cost_stars=SPIN_STARS,
            spin_cost_stars_enabled=True,
            spin_cost_days_enabled=False,
            daily_spin_limit=5,
        )
    )
    prize = WheelPrize(
        config_id=1,
        prize_type=prize_type,
        prize_value=prize_value,
        prize_value_kopeks=prize_value,
        display_name='Приз',
        sort_order=0,
    )
    db.add(prize)
    await db.commit()
    return prize


def _service(monkeypatch, prize: WheelPrize) -> FortuneWheelService:
    service = FortuneWheelService()
    monkeypatch.setattr(service, '_select_prize', lambda _probabilities: prize)
    return service


async def _user(db) -> User:
    return await db.scalar(select(User).where(User.id == USER_ID))


async def _rows(db) -> list[tuple[str, int, str | None, str]]:
    result = await db.execute(
        select(Transaction.type, Transaction.amount_kopeks, Transaction.payment_method, Transaction.description)
        .where(Transaction.user_id == USER_ID)
        .order_by(Transaction.id)
    )
    return [tuple(row) for row in result.all()]


async def _balance(db) -> int:
    return await db.scalar(select(User.balance_kopeks).where(User.id == USER_ID))


async def _spins(db) -> int:
    return await db.scalar(select(func.count(WheelSpin.id)).where(WheelSpin.user_id == USER_ID))


# --- строка списания --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_balance_paid_spin_writes_one_debit_row_in_spin_commit(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        prize = await _seed(db, balance=5_000)
        service = _service(monkeypatch, prize)
        snapshots: list[tuple[list, int, int]] = []
        real_commit = db.commit

        async def commit_spy() -> None:
            await db.flush()
            snapshots.append((await _rows(db), await _balance(db), await _spins(db)))
            await real_commit()

        monkeypatch.setattr(db, 'commit', commit_spy)

        result = await service.spin(db, await _user(db), STARS)

        assert result.success is True, result.message
        assert await _rows(db) == [(WITHDRAWAL, -SPIN_KOPEKS, BALANCE, SPIN_NOTE)]
        assert await _balance(db) == 5_000 - SPIN_KOPEKS
        spin = await db.scalar(select(WheelSpin).where(WheelSpin.user_id == USER_ID))
        assert (spin.payment_type, spin.payment_amount, spin.payment_value_kopeks) == (STARS, SPIN_STARS, SPIN_KOPEKS)
        # Списание, строка и спин — в первом же commit, вместе.
        assert snapshots[0] == ([(WITHDRAWAL, -SPIN_KOPEKS, BALANCE, SPIN_NOTE)], 5_000 - SPIN_KOPEKS, 1)


@pytest.mark.asyncio
async def test_balance_bonus_prize_is_credited_after_debit_row(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        prize = await _seed(db, balance=5_000, prize_type=WheelPrizeType.BALANCE_BONUS.value, prize_value=500)

        result = await _service(monkeypatch, prize).spin(db, await _user(db), STARS)

        assert result.success is True, result.message
        rows = await _rows(db)
        assert rows[0] == (WITHDRAWAL, -SPIN_KOPEKS, BALANCE, SPIN_NOTE)
        assert [(kind, amount) for kind, amount, _method, _note in rows[1:]] == [(TransactionType.DEPOSIT.value, 500)]
        assert await _balance(db) == 5_000 - SPIN_KOPEKS + 500


# --- неудачный спин ничего не пишет ----------------------------------------------------------


@pytest.mark.asyncio
async def test_spin_with_insufficient_balance_writes_nothing(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        prize = await _seed(db, balance=SPIN_KOPEKS - 1)

        result = await _service(monkeypatch, prize).spin(db, await _user(db), STARS)

        assert (result.success, result.error) == (False, 'insufficient_balance')
        assert await _rows(db) == []
        assert await _balance(db) == SPIN_KOPEKS - 1
        assert await _spins(db) == 0


@pytest.mark.asyncio
async def test_balance_shortfall_found_under_lock_writes_nothing(monkeypatch) -> None:
    """Предварительная проверка прошла, а под блокировкой денег уже не хватает."""
    async with memory_session(monkeypatch, TABLES) as db:
        prize = await _seed(db, balance=SPIN_KOPEKS - 1)
        service = _service(monkeypatch, prize)
        availability = SimpleNamespace(can_spin=True, can_pay_stars=True, can_pay_days=False, reason=None)
        monkeypatch.setattr(service, 'check_availability', AsyncMock(return_value=availability))

        result = await service.spin(db, await _user(db), STARS)

        assert (result.success, result.error) == (False, 'payment_error')
        assert await _rows(db) == []
        assert await _balance(db) == SPIN_KOPEKS - 1
        assert await _spins(db) == 0


@pytest.mark.asyncio
async def test_failure_after_debit_rolls_back_debit_row(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        prize = await _seed(db, balance=5_000)
        service = _service(monkeypatch, prize)
        monkeypatch.setattr(service, '_apply_prize', AsyncMock(side_effect=RuntimeError('приз не применился')))

        result = await service.spin(db, await _user(db), STARS)

        assert (result.success, result.error) == (False, 'internal_error')
        assert await _rows(db) == []
        assert await _balance(db) == 5_000
        assert await _spins(db) == 0


# --- статистика и история ----------------------------------------------------------------------


async def _topup_and_spin(db, monkeypatch) -> None:
    prize = await _seed(db, balance=5_000)
    db.add_all(
        [
            Transaction(
                user_id=USER_ID,
                type=TransactionType.DEPOSIT.value,
                amount_kopeks=5_000,
                description='Пополнение через YooKassa',
                payment_method=PaymentMethod.YOOKASSA.value,
                is_completed=True,
                created_at=datetime.now(UTC) - timedelta(hours=1),
            ),
            # Ручное списание админом — расход, как и раньше.
            Transaction(
                user_id=REFERRAL_ID,
                type=TransactionType.WITHDRAWAL.value,
                amount_kopeks=200,
                description='Списание администратором',
                payment_method=PaymentMethod.MANUAL.value,
                is_completed=True,
                created_at=datetime.now(UTC) - timedelta(hours=1),
            ),
        ]
    )
    await db.commit()
    result = await _service(monkeypatch, prize).spin(db, await _user(db), STARS)
    assert result.success is True, result.message


@pytest.mark.asyncio
async def test_spin_debit_does_not_change_income_expenses_or_sales(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _topup_and_spin(db, monkeypatch)

        stats = await get_transactions_statistics(db, datetime.now(UTC) - timedelta(days=1), datetime.now(UTC))
        summary = await get_sales_summary(days=7, start_date=None, end_date=None, admin=None, db=db)
        sales = await get_sales_stats(days=7, start_date=None, end_date=None, admin=None, db=db)
        recent = await get_recent_payments(limit=50, admin=None, db=db)

    assert stats['totals']['income_kopeks'] == 5_000
    assert stats['totals']['expenses_kopeks'] == 200  # только ручное списание
    assert stats['totals']['profit_kopeks'] == 4_800
    assert stats['totals']['subscription_income_kopeks'] == 0
    assert stats['by_payment_method'] == {PaymentMethod.YOOKASSA.value: {'count': 1, 'amount': 5_000}}
    assert summary.total_revenue_kopeks == 5_000
    assert summary.renewals_count == 0
    assert (sales.total_revenue_kopeks, sales.avg_order_kopeks, sales.daily) == (0, 0, [])
    assert [payment.type for payment in recent.payments] == [TransactionType.DEPOSIT.value]


@pytest.mark.asyncio
async def test_spin_debit_renders_as_debit_in_user_history(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _topup_and_spin(db, monkeypatch)

        history = await get_transactions(page=1, per_page=20, type=None, user=await _user(db), db=db)

    spin_row = next(item for item in history.items if item.description == SPIN_NOTE)
    assert (spin_row.type, spin_row.amount_kopeks, spin_row.payment_method) == (WITHDRAWAL, -SPIN_KOPEKS, BALANCE)
    # В истории бота — списание («💸 -13 ₽»), не начисление.
    assert WITHDRAWAL not in CREDIT_TRANSACTION_TYPES


# --- хронология реферального дохода ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_referral_ledger_sees_spin_debit_and_not_a_rollback(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        prize = await _seed(db, balance=SPIN_KOPEKS)
        db.add(
            ReferralEarning(
                user_id=USER_ID,
                referral_id=REFERRAL_ID,
                amount_kopeks=SPIN_KOPEKS,
                reason='referral_commission_topup',
                created_at=datetime.now(UTC) - timedelta(days=60),
            )
        )
        await db.commit()
        assert (await compute_referral_ledger(db, USER_ID, hold_days=0)).matured == SPIN_KOPEKS

        result = await _service(monkeypatch, prize).spin(db, await _user(db), STARS)
        assert result.success is True, result.message
        assert (await compute_referral_ledger(db, USER_ID, hold_days=0)).matured == 0

        # Возврат той же суммы за спин за настоящие Stars — свои деньги, а не откат спина с баланса.
        db.add(
            Transaction(
                user_id=USER_ID,
                type=TransactionType.REFUND.value,
                amount_kopeks=SPIN_KOPEKS,
                description=f'Возврат за спин колеса (достигнут дневной лимит, {SPIN_STARS} Stars)',
                is_completed=True,
                created_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        await db.commit()
        ledger = await compute_referral_ledger(db, USER_ID, hold_days=0)

    assert ledger.matured == 0
    assert ledger.spent_from_referral == SPIN_KOPEKS


# --- спин за настоящие Stars ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_stars_spin_does_not_touch_balance(monkeypatch) -> None:
    from app.handlers.stars_payments import _handle_wheel_spin_payment
    from app.services.wheel_service import wheel_service

    async with memory_session(monkeypatch, TABLES) as db:
        prize = await _seed(db, balance=5_000)
        now = datetime.now(UTC)
        db.add(
            Subscription(
                user_id=USER_ID,
                is_trial=False,
                status='active',
                start_date=now - timedelta(days=5),
                end_date=now + timedelta(days=25),
                traffic_limit_gb=100,
                device_limit=1,
                connected_squads=[],
            )
        )
        await db.commit()
        monkeypatch.setattr(wheel_service, '_select_prize', lambda _probabilities: prize)
        paid_from_balance = AsyncMock(side_effect=AssertionError('оплата Stars не списывает баланс'))
        monkeypatch.setattr(wheel_service, '_process_stars_payment', paid_from_balance)

        handled = await _handle_wheel_spin_payment(
            message=AsyncMock(),
            db=db,
            user=await _user(db),
            stars_amount=SPIN_STARS,
            payload=f'wheel_spin_1_{USER_ID}',
            texts=get_texts('ru'),
            charge_id='CHARGE-1',
        )

        assert handled is True
        paid_from_balance.assert_not_awaited()
        assert await _rows(db) == []
        assert await _balance(db) == 5_000
        spin = await db.scalar(select(WheelSpin).where(WheelSpin.user_id == USER_ID))
        assert spin.telegram_charge_id == 'CHARGE-1'
