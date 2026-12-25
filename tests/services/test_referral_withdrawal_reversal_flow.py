"""Сторно комиссии и заявка на вывод: удержанные деньги не уходят из-под сторно.

* Сторно с нехваткой баланса отклоняет заявку в ожидании и возвращает удержание до
  списания; пользователю и админам — уведомления после commit.
* Одобрение заново сверяет сумму заявки с правом на вывод под блокировкой — и для
  заявки с удержанием, и для старой заявки без него.
* Отказ отпускает блокировки до ответа; при смене владельца заявки блокировки
  берутся заново.
* Начисление с оспоренного платежа не проходит; повторная пометка догоняет сторно
  начислений, появившихся после первой. Возврат сторно (провайдер отменил возврат)
  возвращает комиссию ровно один раз.
* Перед удалением истории пользователя удержание заявки возвращается на баланс.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import set_committed_value

from app.config import settings
from app.database.crud import transaction as transaction_crud
from app.database.models import (
    Base,
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
    WithdrawalRequest,
    WithdrawalRequestStatus,
)
from app.services import referral_service
from app.services.referral_commission_ledger import (
    REVERSAL_REASON_PAYMENT_REFUND,
    credit_referral_commission,
    mark_deposit_disputed,
    restore_external_id,
    restore_referral_commissions,
    reverse_referral_commissions,
)
from app.services.referral_withdrawal_service import (
    AUTO_CANCEL_CLEANUP_COMMENT,
    AUTO_REJECT_REVERSAL_COMMENT,
    referral_withdrawal_service,
)
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)
PARTNER, REFEREE, ADMIN = 1, 2, 10
COMMISSION = 150_000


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
    monkeypatch.setattr(settings, 'BOT_TOKEN', '')
    monkeypatch.setattr(transaction_crud, 'emit_transaction_side_effects', AsyncMock())


def _days_ago(days: float) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


async def _seed(db, *, own_deposit: int = 0, commission: int = COMMISSION, disputed: bool = False) -> Transaction:
    """Партнёр: своё пополнение (если есть) и комиссия с платежа приглашённого."""
    db.add_all(
        [
            User(id=PARTNER, telegram_id=1001, first_name='Partner', language='ru', balance_kopeks=0),
            User(id=REFEREE, telegram_id=1002, first_name='Referee', language='ru', referred_by_id=PARTNER),
            User(id=ADMIN, telegram_id=10, first_name='Admin', language='ru'),
        ]
    )
    source = Transaction(
        user_id=REFEREE,
        type=TransactionType.DEPOSIT.value,
        amount_kopeks=1_500_000,
        payment_method='cloudpayments',
        is_completed=True,
        created_at=_days_ago(61),
        disputed_at=_days_ago(1) if disputed else None,
    )
    db.add(source)
    await db.flush()
    balance = 0
    if own_deposit:
        db.add(
            Transaction(
                user_id=PARTNER,
                type=TransactionType.DEPOSIT.value,
                amount_kopeks=own_deposit,
                payment_method='yookassa',
                is_completed=True,
                created_at=_days_ago(62),
            )
        )
        balance += own_deposit
    if commission:
        db.add(
            ReferralEarning(
                user_id=PARTNER,
                referral_id=REFEREE,
                amount_kopeks=commission,
                reason='referral_commission_topup',
                source_transaction_id=source.id,
                created_at=_days_ago(60),
            )
        )
        balance += commission
    (await db.get(User, PARTNER)).balance_kopeks = balance
    await db.commit()
    return source


async def _balance(db) -> int:
    return await db.scalar(select(User.balance_kopeks).where(User.id == PARTNER))


async def _create(db, amount: int = COMMISSION) -> int:
    request, error = await referral_withdrawal_service.create_withdrawal_request(
        db, user_id=PARTNER, amount_kopeks=amount, payment_details='SBP'
    )
    assert request is not None, error
    return request.id


async def _request(db, request_id: int) -> WithdrawalRequest:
    return await db.get(WithdrawalRequest, request_id, populate_existing=True)


# --- сторно и заявка в ожидании -------------------------------------------------------


@pytest.mark.asyncio
async def test_reversal_rejects_pending_request_and_takes_the_held_amount(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        source = await _seed(db)
        request_id = await _create(db)
        assert await _balance(db) == 0  # всё удержано

        reversal = await reverse_referral_commissions(db, source.id, reason=REVERSAL_REASON_PAYMENT_REFUND)
        await db.commit()

        assert reversal.rejected_request_ids == [request_id]
        assert (reversal.debited_kopeks, reversal.shortfall_kopeks) == (COMMISSION, 0)
        request = await _request(db, request_id)
        assert (request.status, request.admin_comment) == (
            WithdrawalRequestStatus.REJECTED.value,
            AUTO_REJECT_REVERSAL_COMMENT,
        )
        assert request.release_transaction_id is not None
        assert await _balance(db) == 0  # удержание вернулось и ушло в сторно
        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert (stats['available_total'], stats['pending']) == (0, 0)

        # Уведомления — после commit, по запомненным в сессии заявкам.
        notify = AsyncMock()
        monkeypatch.setattr(referral_withdrawal_service, 'notify_auto_rejected', notify)
        await referral_withdrawal_service.notify_remembered_auto_rejections(db)
        notify.assert_awaited_once_with(db, [request_id], source_transaction_id=source.id)
        await referral_withdrawal_service.notify_remembered_auto_rejections(db)
        notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_auto_reject_notifies_user_and_admins(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        source = await _seed(db)
        request_id = await _create(db)
        await reverse_referral_commissions(db, source.id, reason=REVERSAL_REASON_PAYMENT_REFUND)
        await db.commit()

        monkeypatch.setattr(settings, 'BOT_TOKEN', '123:abc')
        bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
        monkeypatch.setattr('app.bot_factory.create_bot', lambda: bot)
        notify_user = AsyncMock()
        monkeypatch.setattr(
            'app.services.notification_delivery_service.notification_delivery_service.notify_withdrawal_rejected',
            notify_user,
        )
        notify_admins = AsyncMock()
        monkeypatch.setattr(
            'app.services.admin_notification_service.AdminNotificationService.send_withdrawal_auto_rejected_notification',
            notify_admins,
        )

        await referral_withdrawal_service.notify_remembered_auto_rejections(db)

        notify_user.assert_awaited_once()
        message = notify_user.await_args.kwargs['telegram_message']
        assert f'#{request_id}' in message
        assert 'возвращена на баланс' in message
        assert notify_admins.await_args.kwargs['source_transaction_id'] == source.id
        bot.session.close.assert_awaited_once()

        # Заявка не отклонена сторно (например, после отката) — молчим.
        notify_user.reset_mock()
        other = WithdrawalRequest(user_id=PARTNER, amount_kopeks=1, status='cancelled', payment_details='x')
        db.add(other)
        await db.commit()
        await referral_withdrawal_service.notify_auto_rejected(db, [other.id], source_transaction_id=source.id)
        notify_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_reversal_covered_by_balance_keeps_request_but_approve_refuses_it(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        source = await _seed(db, own_deposit=200_000)
        request_id = await _create(db)
        assert await _balance(db) == 200_000

        reversal = await reverse_referral_commissions(db, source.id, reason=REVERSAL_REASON_PAYMENT_REFUND)
        await db.commit()
        assert (reversal.rejected_request_ids, reversal.debited_kopeks) == ([], COMMISSION)
        assert (await _request(db, request_id)).status == WithdrawalRequestStatus.PENDING.value

        ok, error = await referral_withdrawal_service.approve_request(db, request_id, ADMIN)

        assert (ok, error) == (False, 'Сумма заявки больше доступного к выводу: 0₽. Отклоните заявку')
        assert not db.in_transaction(), 'отказ отпускает блокировки до ответа'
        assert (await _request(db, request_id)).status == WithdrawalRequestStatus.PENDING.value
        assert await referral_withdrawal_service.reject_request(db, request_id, ADMIN) == (True, '')
        assert await _balance(db) == 200_000  # свои деньги остались, комиссия ушла в сторно


@pytest.mark.asyncio
async def test_approve_rechecks_a_legacy_request_after_reversal(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        source = await _seed(db, own_deposit=200_000)
        legacy = WithdrawalRequest(user_id=PARTNER, amount_kopeks=COMMISSION, payment_details='card')
        db.add(legacy)
        await db.commit()
        request_id = legacy.id

        await reverse_referral_commissions(db, source.id, reason=REVERSAL_REASON_PAYMENT_REFUND)
        await db.commit()

        ok, error = await referral_withdrawal_service.approve_request(db, request_id, ADMIN)
        assert not ok
        assert error.startswith('Сумма заявки больше доступного к выводу')
        assert await _balance(db) == 200_000


@pytest.mark.asyncio
async def test_any_pending_request_blocks_a_new_one(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        db.add_all(
            [
                WithdrawalRequest(
                    user_id=PARTNER, amount_kopeks=100_000, payment_details='a', created_at=_days_ago(40)
                ),
                WithdrawalRequest(
                    user_id=PARTNER,
                    amount_kopeks=100_000,
                    payment_details='b',
                    status=WithdrawalRequestStatus.REJECTED.value,
                    created_at=_days_ago(35),
                ),
            ]
        )
        await db.commit()

        can_request, reason, _stats = await referral_withdrawal_service.can_request_withdrawal(db, PARTNER)

        assert (can_request, reason) == (False, 'У вас уже есть активная заявка на рассмотрении')


# --- оспоренный платёж ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_commission_from_disputed_payment_is_not_credited(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        source = await _seed(db, commission=0, disputed=True)
        source_id = source.id  # отказ откатывает сессию и просрочивает объекты
        partner = await db.get(User, PARTNER)

        credited = await credit_referral_commission(
            db,
            recipient=partner,
            referral_id=REFEREE,
            amount_kopeks=50_000,
            description='Комиссия',
            reason='referral_commission_topup',
            campaign_id=None,
            source_transaction_id=source_id,
        )

        assert not credited and credited.refused == 'disputed'
        assert await _balance(db) == 0
        assert await db.scalar(select(func.count(ReferralEarning.id))) == 0
        # Пополнение приглашённого с оспоренного платежа наград не даёт вовсе.
        assert await referral_service.process_referral_topup(db, REFEREE, 1_500_000, source_transaction_id=source_id)
        assert await db.scalar(select(func.count(ReferralEarning.id))) == 0


@pytest.mark.asyncio
async def test_repeated_dispute_reverses_commission_credited_after_the_first(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        source = await _seed(db, commission=0)
        first = await mark_deposit_disputed(db, source.id, user_id=REFEREE, reason='bank')
        assert (first.already_disputed, first.reversal.earnings_reversed) == (False, 0)

        # Начисление, успевшее записаться в обход проверки (гонка до пометки).
        db.add(
            ReferralEarning(
                user_id=PARTNER,
                referral_id=REFEREE,
                amount_kopeks=50_000,
                reason='referral_commission_topup',
                source_transaction_id=source.id,
            )
        )
        (await db.get(User, PARTNER)).balance_kopeks = 50_000
        await db.commit()

        again = await mark_deposit_disputed(db, source.id, user_id=REFEREE)

        assert again.already_disputed is True
        assert (again.reversal.earnings_reversed, again.reversal.debited_kopeks) == (1, 50_000)
        assert await _balance(db) == 0
        assert (await db.get(Transaction, source.id)).dispute_reason == 'bank'


# --- возврат сторно -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restore_returns_clawed_back_commission_once(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        source = await _seed(db)
        await reverse_referral_commissions(db, source.id, reason=REVERSAL_REASON_PAYMENT_REFUND)
        await db.commit()
        assert await _balance(db) == 0

        restored = await restore_referral_commissions(db, source.id)
        await db.commit()

        assert (restored.earnings_restored, restored.credited_kopeks) == (1, COMMISSION)
        assert await _balance(db) == COMMISSION
        earning = await db.scalar(select(ReferralEarning).execution_options(populate_existing=True))
        assert (earning.reversed_at, earning.reversal_reason) == (None, None)
        restore_tx = await db.scalar(
            select(Transaction).where(Transaction.external_id == restore_external_id(source.id))
        )
        assert (restore_tx.type, restore_tx.amount_kopeks) == (TransactionType.REFERRAL_REWARD.value, COMMISSION)
        stats = await referral_withdrawal_service.get_referral_balance_stats(db, PARTNER)
        assert stats['available_total'] == COMMISSION  # пара «сторно + возврат» не учитывается

        again = await restore_referral_commissions(db, source.id)
        await db.commit()
        assert (again.earnings_restored, again.credited_kopeks) == (0, 0)
        assert await _balance(db) == COMMISSION


@pytest.mark.asyncio
async def test_disputed_payment_keeps_its_reversal(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        source = await _seed(db)
        await reverse_referral_commissions(db, source.id, reason=REVERSAL_REASON_PAYMENT_REFUND)
        (await db.get(Transaction, source.id)).disputed_at = datetime.now(UTC)
        await db.commit()

        restored = await restore_referral_commissions(db, source.id)

        assert restored.earnings_restored == 0
        assert await _balance(db) == 0


# --- очистка данных пользователя --------------------------------------------------------


@pytest.mark.asyncio
async def test_force_cleanup_cancels_held_request_before_deleting_history(monkeypatch) -> None:
    from app.services.remnawave_service import RemnaWaveService

    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        request_id = await _create(db)
        partner = await db.get(User, PARTNER)
        set_committed_value(partner, 'subscriptions', [])

        assert await RemnaWaveService().force_cleanup_user_data(db, partner) is True

        request = await _request(db, request_id)
        assert (request.status, request.admin_comment) == (
            WithdrawalRequestStatus.CANCELLED.value,
            AUTO_CANCEL_CLEANUP_COMMENT,
        )
        assert await _balance(db) == COMMISSION  # удержание вернулось, баланс сохраняется
        assert await db.scalar(select(func.count(Transaction.id)).where(Transaction.user_id == PARTNER)) == 0
        assert await referral_withdrawal_service.approve_request(db, request_id, ADMIN) == (
            False,
            'Заявка уже обработана',
        )


@pytest.mark.asyncio
async def test_release_pending_holds_skips_requests_without_hold(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        legacy = WithdrawalRequest(user_id=PARTNER, amount_kopeks=100_000, payment_details='card')
        db.add(legacy)
        await db.commit()

        assert await referral_withdrawal_service.release_pending_holds(db, PARTNER, comment='x') == []
        assert (await _request(db, legacy.id)).status == WithdrawalRequestStatus.PENDING.value
