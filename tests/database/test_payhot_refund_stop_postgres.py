"""HOT Pay: возврат автоплатежа останавливает автоплатёж до проверки суммы; непроверенный
возврат не подтверждается молча; слияние аккаунтов не встаёт в цикл с возвратом (PostgreSQL).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, text

from app.database.models import (
    Base,
    PayHotAgreement,
    PayHotChargeAttempt,
    PaymentMethod,
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
)
from app.services.payment.payhot import PayHotPaymentMixin
from tests.database.test_payhot_payments_postgres import remote as topup_remote, seed as seed_topup
from tests.database.test_payhot_recurrent_acceptance_postgres import seed as seed_recurring
from tests.database.test_payhot_refunds_postgres import CHARGE_PAYMENT, _accepted_charge
from tests.fixtures.postgres_db import postgres_sessions


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
TIMEOUT = 20


@pytest.fixture
def alerts(monkeypatch):
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr('app.services.raffle.annul._kick', AsyncMock())
    monkeypatch.setattr('app.services.payment.provider_refunds.alert_logger', MagicMock())
    refunds = MagicMock()
    recurring = MagicMock()
    monkeypatch.setattr('app.services.payment.payhot_refunds.alert_logger', refunds)
    monkeypatch.setattr('app.services.payhot_recurrent_service.refund_alert_logger', recurring)
    return refunds, recurring


async def _charge(db, monkeypatch, *, matched=True):
    from app.config import settings
    from app.services import payhot_recurrent_service as svc

    monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)
    monkeypatch.setattr(svc, '_target_matches', AsyncMock(return_value=matched))
    monkeypatch.setattr(svc, 'deliver_payhot_renewal', AsyncMock())
    _, aid, end = await seed_recurring(db)
    attempt_id, data = await _accepted_charge(db, svc, aid, end)
    event = {
        'event_type': 'payment.refunded',
        'data': {
            'object': 'payment',
            'id': CHARGE_PAYMENT,
            'recurring_charge_id': data['id'],
            'merchant_recurring_charge_reference': 'renew-example',
            'amount_minor': '10000',
            'currency': 'RUB',
            'status': 'refunded',
        },
    }
    return svc, aid, attempt_id, data, event


async def _stopped(db, aid, attempt_id) -> tuple[str, str, object]:
    await db.rollback()
    agreement = await db.get(PayHotAgreement, aid, populate_existing=True)
    attempt = await db.get(PayHotChargeAttempt, attempt_id, populate_existing=True)
    return attempt.status, agreement.status, agreement.next_charge_at


@pytest.mark.parametrize('failure', ['network', 'still_succeeded'])
async def test_recurring_refund_stops_the_agreement_even_when_the_amount_cannot_be_verified(
    postgres_database, monkeypatch, alerts, failure
):
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        svc, aid, attempt_id, _, event = await _charge(db, monkeypatch)
        if failure == 'network':
            get_payment = AsyncMock(side_effect=TimeoutError('timeout'))
        else:
            get_payment = AsyncMock(
                return_value={
                    'payment': {'id': CHARGE_PAYMENT, 'amount_minor': '10000', 'currency': 'RUB', 'status': 'succeeded'}
                }
            )
        monkeypatch.setattr(svc.payhot_service, 'get_payment', get_payment)

        with pytest.raises(svc.PayHotRefundNotVerified):  # не ValueError: маршрут ответит 500, HOT Pay повторит
            await svc.process_payhot_recurring_callback(db, event)

        assert await _stopped(db, aid, attempt_id) == ('REFUND_REVIEW', 'REVIEW', None)
        assert alerts[1].error.call_count == 1  # админы знают: сумма возврата не проверена
        assert await db.scalar(select(Transaction).where(Transaction.type == TransactionType.REFUND.value)) is None


async def test_recurring_refund_with_verified_amount_reverses_rewards_without_recurring_charge_id(
    postgres_database, monkeypatch, alerts
):
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        svc, aid, attempt_id, data, event = await _charge(db, monkeypatch)
        tx_id = await db.scalar(select(PayHotChargeAttempt.transaction_id).where(PayHotChargeAttempt.id == attempt_id))
        db.add(User(id=2, telegram_id=2, balance_kopeks=1_000))
        await db.flush()
        db.add(
            ReferralEarning(
                user_id=2,
                referral_id=1,
                amount_kopeks=1_000,
                reason='referral_commission_topup',
                source_transaction_id=tx_id,
            )
        )
        await db.commit()
        monkeypatch.setattr(
            svc.payhot_service,
            'get_payment',
            AsyncMock(
                return_value={
                    # GET /payments/{id}: recurring_charge_id не документирован и здесь не нужен.
                    'payment': {
                        'id': CHARGE_PAYMENT,
                        'amount_minor': '10000',
                        'currency': 'RUB',
                        'status': 'partially_refunded',
                        'refunded_amount_minor': '4000',
                    }
                }
            ),
        )
        monkeypatch.setattr(
            svc.recurrent_api, 'get_recurring_charge', AsyncMock(return_value={'recurring_charge': data})
        )
        for _ in range(2):
            assert await svc.process_payhot_recurring_callback(db, event) is True

        assert await _stopped(db, aid, attempt_id) == ('REFUND_REVIEW', 'REVIEW', None)
        reversed_ = await db.scalar(
            select(ReferralEarning.amount_kopeks).where(ReferralEarning.reversed_at.is_not(None))
        )
        assert reversed_ == 400
        assert await db.scalar(select(Transaction.refunded_kopeks).where(Transaction.id == tx_id)) == 4_000


async def test_topup_refund_event_while_payment_is_still_succeeded_is_retried(postgres_database, monkeypatch, alerts):
    from app.services.payment.payhot_refunds import PayHotRefundNotConfirmed

    service = PayHotPaymentMixin()
    monkeypatch.setattr(service, '_fulfill_payhot', AsyncMock())
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        local_id = await seed_topup(db)
        await service._accept_payhot_state(db, local_id, topup_remote())
        from app.services.payment import payhot as payhot_module

        monkeypatch.setattr(
            payhot_module.payhot_service, 'get_payment', AsyncMock(return_value={'payment': topup_remote()})
        )
        event = {'event_type': 'payment.refunded', 'data': topup_remote(status='refunded')}

        with pytest.raises(PayHotRefundNotConfirmed):
            await service.process_payhot_callback(db, event)
        await db.rollback()
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == 10_500


async def test_topup_partial_refund_without_amount_alerts_admins(postgres_database, monkeypatch, alerts):
    service = PayHotPaymentMixin()
    monkeypatch.setattr(service, '_fulfill_payhot', AsyncMock())
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        local_id = await seed_topup(db)
        await service._accept_payhot_state(db, local_id, topup_remote())
        await service._accept_payhot_state(db, local_id, topup_remote(status='partially_refunded'))
        assert alerts[0].error.call_count == 1
        await db.rollback()
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == 10_500


async def test_merge_takes_the_secondary_transactions_before_the_users(postgres_database):
    """Возврат держит платёж вторичного аккаунта и ждёт его пользователя; слияние не должно
    держать пользователей и ждать этот платёж — иначе взаимоблокировка."""
    from app.services.account_merge_service import execute_merge

    async with postgres_sessions(postgres_database, TABLES, count=4) as (db, refund, merge, observer):
        db.add_all([User(id=1, telegram_id=1, balance_kopeks=1_000), User(id=2, email='p@example.com')])
        await db.flush()
        deposit = Transaction(
            user_id=1,
            type=TransactionType.DEPOSIT.value,
            amount_kopeks=1_000,
            description='d',
            payment_method=PaymentMethod.YOOKASSA.value,
            is_completed=True,
        )
        db.add(deposit)
        await db.commit()

        await refund.execute(select(Transaction.id).where(Transaction.id == deposit.id).with_for_update(key_share=True))

        async def do_merge():
            await execute_merge(merge, primary_user_id=2, secondary_user_id=1)
            await merge.commit()

        merging = asyncio.create_task(do_merge())
        query = text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
        for _ in range(250):
            waiting = (await observer.execute(query)).scalar()
            await observer.rollback()
            if waiting:
                break
            await asyncio.sleep(0.02)
        # Возврат берёт плательщика после платежа — слияние его ещё не держит.
        await asyncio.wait_for(refund.execute(select(User.id).where(User.id == 1).with_for_update()), TIMEOUT)
        await refund.commit()
        await asyncio.wait_for(merging, TIMEOUT)

        await db.rollback()
        assert await db.scalar(select(Transaction.user_id).where(Transaction.id == deposit.id)) == 2


@pytest.mark.parametrize('failure', ['network', 'still_succeeded'])
async def test_enrollment_refund_stops_the_agreement_before_the_amount_step(
    postgres_database, monkeypatch, alerts, failure
):
    from app.services import payhot_recurrent_service as svc
    from app.services.payment.payhot_refunds import PayHotRefundNotConfirmed
    from tests.database.test_payhot_recurrent_acceptance_postgres import remote as enrollment_remote

    monkeypatch.setattr(svc, 'terms_match', AsyncMock(return_value=True))
    monkeypatch.setattr(svc, 'deliver_payhot_renewal', AsyncMock())
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        pid, aid, _ = await seed_recurring(db)
        await svc.accept_enrollment_payment(db, pid, enrollment_remote())
        if failure == 'network':
            get_payment = AsyncMock(side_effect=TimeoutError('timeout'))
            expected = TimeoutError
        else:
            get_payment = AsyncMock(return_value={'payment': enrollment_remote()})
            expected = PayHotRefundNotConfirmed
        monkeypatch.setattr(svc.payhot_service, 'get_payment', get_payment)

        with pytest.raises(expected):
            await svc.refresh_payhot_enrollment(db, aid, event_type='payment.refunded')

        await db.rollback()
        agreement = await db.get(PayHotAgreement, aid, populate_existing=True)
        assert (agreement.status, agreement.reason, agreement.next_charge_at) == ('REVIEW', 'refund_review', None)
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == 500
        if failure == 'still_succeeded':
            assert alerts[0].error.call_count == 1  # не просто предупреждение — тревога админам
