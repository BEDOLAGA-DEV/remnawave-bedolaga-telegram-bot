"""Возврат HOT Pay: баланс, комиссия пригласившего и билеты (PostgreSQL).

HOT Pay сообщает накопленную сумму возврата в платеже (``refunded_amount_minor``,
``status = partially_refunded | refunded``). Пополнение баланса списывается как у
остальных провайдеров; период, оплаченный напрямую, баланс не трогает — сторнируются
только доля комиссии и билеты. Повтор уведомления ничего не меняет.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from app.database.models import (
    Base,
    PayHotAgreement,
    PayHotChargeAttempt,
    PayHotPayment,
    RaffleAnnulRequest,
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
)
from app.services.payment.payhot import PayHotPaymentMixin
from tests.database.test_payhot_payments_postgres import remote as topup_remote, seed as seed_topup
from tests.database.test_payhot_recurrent_acceptance_postgres import (
    MANDATE_ID,
    remote as enrollment_remote,
    seed as seed_recurring,
)
from tests.fixtures.postgres_db import postgres_sessions


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
COMMISSION = 1_000
CHARGE_PAYMENT = '00000000-0000-4000-8000-000000000091'


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr('app.services.payment.provider_refunds.alert_logger', MagicMock())
    monkeypatch.setattr('app.services.payment.payhot_refunds.alert_logger', MagicMock())
    monkeypatch.setattr('app.services.raffle.annul._kick', AsyncMock())


@pytest.fixture
def service(monkeypatch):
    service = PayHotPaymentMixin()
    monkeypatch.setattr(service, '_fulfill_payhot', AsyncMock())
    return service


async def _add_commission(db, source_transaction_id: int) -> None:
    db.add(User(id=2, telegram_id=2, status='active', balance_kopeks=COMMISSION))
    await db.flush()
    db.add(
        ReferralEarning(
            user_id=2,
            referral_id=1,
            amount_kopeks=COMMISSION,
            reason='referral_commission_topup',
            source_transaction_id=source_transaction_id,
        )
    )
    await db.commit()


async def _state(db):
    await db.rollback()
    refunds = (
        (
            await db.execute(
                select(Transaction.amount_kopeks)
                .where(Transaction.type == TransactionType.REFUND.value)
                .order_by(Transaction.id)
            )
        )
        .scalars()
        .all()
    )
    earnings = (await db.execute(select(ReferralEarning.amount_kopeks, ReferralEarning.reversed_at))).all()
    requests = (await db.execute(select(RaffleAnnulRequest.transaction_id, RaffleAnnulRequest.reason))).all()
    return {
        'payer': await db.scalar(select(User.balance_kopeks).where(User.id == 1)),
        'inviter': await db.scalar(select(User.balance_kopeks).where(User.id == 2)),
        'refunds': list(refunds),
        'reversed': sum(amount for amount, at in earnings if at is not None),
        'annul_requests': [tuple(row) for row in requests],
    }


async def _paid_topup(db, service) -> tuple[int, int]:
    local_id = await seed_topup(db)
    await service._accept_payhot_state(db, local_id, topup_remote())
    tx_id = await db.scalar(select(PayHotPayment.transaction_id).where(PayHotPayment.id == local_id))
    await _add_commission(db, tx_id)
    return local_id, tx_id


async def test_topup_full_refund_debits_and_reverses_once(postgres_database, service):
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        local_id, tx_id = await _paid_topup(db, service)
        refunded = topup_remote(status='refunded', refunded_amount_minor='10000')
        await service._accept_payhot_state(db, local_id, refunded)
        await service._accept_payhot_state(db, local_id, refunded)  # повтор события

        state = await _state(db)
        assert state['payer'] == 500 and state['refunds'] == [-10_000]
        assert state['reversed'] == COMMISSION and state['inviter'] == 0
        assert state['annul_requests'] == [(tx_id, 'payment_refund')]
        payment = await db.get(PayHotPayment, local_id, populate_existing=True)
        assert payment.status == 'refunded' and payment.fulfillment_state['reason'] == 'refund_review'
        service._fulfill_payhot.assert_awaited_once()  # только за оплату, не за возврат


async def test_topup_partial_then_full_refund_takes_the_increments(postgres_database, service):
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        local_id, tx_id = await _paid_topup(db, service)
        await service._accept_payhot_state(
            db, local_id, topup_remote(status='partially_refunded', refunded_amount_minor='4000')
        )
        state = await _state(db)
        assert state['refunds'] == [-4_000] and state['reversed'] == 400

        await service._accept_payhot_state(db, local_id, topup_remote(status='refunded', refunded_amount_minor='10000'))
        state = await _state(db)
        assert state['payer'] == 500 and state['refunds'] == [-4_000, -6_000]
        assert state['reversed'] == COMMISSION
        assert await db.scalar(select(Transaction.refunded_kopeks).where(Transaction.id == tx_id)) == 10_000


async def test_topup_partial_refund_without_amount_changes_no_money(postgres_database, service):
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        local_id, _ = await _paid_topup(db, service)
        await service._accept_payhot_state(db, local_id, topup_remote(status='partially_refunded'))
        state = await _state(db)
        assert state['payer'] == 10_500 and state['refunds'] == [] and state['reversed'] == 0
        payment = await db.get(PayHotPayment, local_id, populate_existing=True)
        assert payment.fulfillment_state['reason'] == 'refund_review'


async def test_topup_refund_after_balance_was_spent_never_goes_negative(postgres_database, service):
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        local_id, _ = await _paid_topup(db, service)
        payer = await db.get(User, 1)
        payer.balance_kopeks = 3_000
        await db.commit()
        await service._accept_payhot_state(db, local_id, topup_remote(status='refunded', refunded_amount_minor='10000'))
        state = await _state(db)
        assert state['payer'] == 0 and state['refunds'] == [-3_000]
        assert state['reversed'] == COMMISSION  # доля — по сумме возврата у провайдера, не по списанному


async def test_enrollment_refund_of_a_directly_paid_period_keeps_the_balance(postgres_database, monkeypatch):
    from app.config import settings
    from app.services import payhot_recurrent_service as svc

    monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)
    monkeypatch.setattr(svc, 'terms_match', AsyncMock(return_value=True))
    monkeypatch.setattr(svc, 'deliver_payhot_renewal', AsyncMock())
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        pid, _, _ = await seed_recurring(db)
        await svc.accept_enrollment_payment(db, pid, enrollment_remote())
        tx_id = await db.scalar(select(PayHotPayment.transaction_id).where(PayHotPayment.id == pid))
        assert (await db.get(Transaction, tx_id)).type == TransactionType.SUBSCRIPTION_PAYMENT.value
        await _add_commission(db, tx_id)

        refunded = {**enrollment_remote(), 'status': 'partially_refunded', 'refunded_amount_minor': '5000'}
        await svc.accept_enrollment_payment(db, pid, refunded)
        await svc.accept_enrollment_payment(db, pid, refunded)

        state = await _state(db)
        assert state['payer'] == 500 and state['refunds'] == []  # деньги на баланс не приходили
        assert state['reversed'] == 500
        assert state['annul_requests'] == [(tx_id, 'payment_refund')]
        assert await db.scalar(select(Transaction.refunded_kopeks).where(Transaction.id == tx_id)) == 5_000


async def _accepted_charge(db, svc, aid, end):
    agreement = await db.get(PayHotAgreement, aid)
    agreement.status, agreement.mandate_id, agreement.next_charge_at = 'ACTIVE', MANDATE_ID, end
    payload = dict(
        mandate_id=MANDATE_ID,
        merchant_recurring_charge_reference='renew-example',
        amount_minor='10000',
        currency='RUB',
        payment_method='card',
    )
    attempt = PayHotChargeAttempt(
        agreement_id=aid,
        cycle_key='cycle-example',
        expected_end_date=end,
        idempotency_key='example-idempotency-key',
        merchant_reference='renew-example',
        request_payload=payload,
        amount_kopeks=10000,
        currency='RUB',
        status='UNKNOWN',
    )
    db.add(attempt)
    await db.commit()
    data = dict(payload, id='00000000-0000-4000-8000-000000000083', status='succeeded')
    await svc.accept_recurring_charge(db, attempt.id, data)
    return attempt.id, data


@pytest.mark.parametrize('matched', [True, False])
async def test_recurring_charge_refund(postgres_database, monkeypatch, matched):
    """Период продлён напрямую — баланс не трогается; подписка сменилась и деньги ушли на баланс — списываются."""
    from app.config import settings
    from app.services import payhot_recurrent_service as svc

    monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)
    monkeypatch.setattr(svc, '_target_matches', AsyncMock(return_value=matched))
    monkeypatch.setattr(svc, 'deliver_payhot_renewal', AsyncMock())
    async with postgres_sessions(postgres_database, TABLES) as (db, _):
        _, aid, end = await seed_recurring(db)
        attempt_id, data = await _accepted_charge(db, svc, aid, end)
        tx_id = await db.scalar(select(PayHotChargeAttempt.transaction_id).where(PayHotChargeAttempt.id == attempt_id))
        tx = await db.get(Transaction, tx_id)
        assert tx.type == (TransactionType.SUBSCRIPTION_PAYMENT if matched else TransactionType.DEPOSIT).value
        await _add_commission(db, tx_id)
        balance_before = await db.scalar(select(User.balance_kopeks).where(User.id == 1))

        refund_payment = {
            'id': CHARGE_PAYMENT,
            'recurring_charge_id': data['id'],
            'amount_minor': '10000',
            'currency': 'RUB',
            'status': 'refunded',
            'refunded_amount_minor': '10000',
        }
        for _ in range(2):  # повтор уведомления
            await svc.accept_recurring_charge(db, attempt_id, data, refunded=True, refund_payment=refund_payment)

        state = await _state(db)
        assert state['reversed'] == COMMISSION
        assert state['annul_requests'] == [(tx_id, 'payment_refund')]
        if matched:
            assert state['payer'] == balance_before and state['refunds'] == []
        else:
            assert state['payer'] == balance_before - 10_000 and state['refunds'] == [-10_000]
        assert (await db.get(PayHotChargeAttempt, attempt_id, populate_existing=True)).status == 'REFUND_REVIEW'


def test_refund_payment_is_bound_by_the_signed_event_not_by_an_undocumented_field():
    """GET /payments/{id} is not documented to return recurring_charge_id: the binding is the event's payment id."""
    from app.services.payhot_recurrent_service import PayHotRefundNotVerified, _verified_refund_payment

    payment = {'id': CHARGE_PAYMENT, 'amount_minor': '10000', 'currency': 'RUB', 'status': 'refunded'}
    assert _verified_refund_payment(payment, CHARGE_PAYMENT, attempt_amount=10000)
    with pytest.raises(ValueError):
        _verified_refund_payment({**payment, 'id': 'other'}, CHARGE_PAYMENT, attempt_amount=10000)
    with pytest.raises(ValueError):
        _verified_refund_payment({**payment, 'amount_minor': '1'}, CHARGE_PAYMENT, attempt_amount=10000)
    with pytest.raises(PayHotRefundNotVerified):  # GET still says succeeded: retry, not acknowledge
        _verified_refund_payment({**payment, 'status': 'succeeded'}, CHARGE_PAYMENT, attempt_amount=10000)


def test_reported_refund_amount_parsing():
    from app.services.payment.payhot_refunds import reported_refund_kopeks

    assert reported_refund_kopeks({'status': 'refunded'}, 10000) == 10000
    assert reported_refund_kopeks({'status': 'partially_refunded'}, 10000) is None
    assert reported_refund_kopeks({'status': 'partially_refunded', 'refunded_amount_minor': '2500'}, 10000) == 2500
    assert reported_refund_kopeks({'status': 'refunded', 'refunded_amount_minor': '99999'}, 10000) == 10000
    with pytest.raises(ValueError):
        reported_refund_kopeks({'status': 'refunded', 'refunded_amount_minor': '-1'}, 10000)
