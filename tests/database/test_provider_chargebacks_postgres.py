"""Возврат и чарджбэк у шлюзов после оплаты (PostgreSQL).

По каждому провайдеру: окончательный возврат списывает баланс (не ниже нуля), сторнирует
долю комиссии пригласившего и ставит пересчёт билетов; повтор не меняет ничего; поздний
«оплачен» после возврата не зачисляет. Статусы, сумма которых не подтверждена документацией
или API, только сохраняются и тревожат админов.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select

from app.database.models import (
    AntilopayPayment,
    Base,
    EtoplatezhiPayment,
    OverpayPayment,
    ParityPayPayment,
    PlategaPayment,
    RaffleAnnulRequest,
    ReferralEarning,
    RollyPayPayment,
    TabPayPayment,
    Transaction,
    TransactionType,
    User,
)
from tests.fixtures.postgres_db import postgres_sessions


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
AMOUNT = 20_000
COMMISSION = 2_000


@pytest.fixture(autouse=True)
def alerts(monkeypatch):
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr('app.services.raffle.annul._kick', AsyncMock())
    monkeypatch.setattr('app.services.payment.provider_refunds.alert_logger', MagicMock())
    alert = MagicMock()
    monkeypatch.setattr('app.services.payment.provider_reversals.alert_logger', alert)
    return alert


async def _seed(db, model, method: str, **fields):
    """Пополнение на AMOUNT зачислено на баланс; пригласивший получил комиссию с него."""
    db.add_all(
        [
            User(id=1, telegram_id=1, first_name='Payer', balance_kopeks=AMOUNT),
            User(id=2, telegram_id=2, first_name='Inviter', balance_kopeks=COMMISSION),
        ]
    )
    await db.flush()
    deposit = Transaction(
        user_id=1,
        type=TransactionType.DEPOSIT.value,
        amount_kopeks=AMOUNT,
        description='deposit',
        payment_method=method,
        external_id=f'{method}-deposit',
        is_completed=True,
    )
    db.add(deposit)
    await db.flush()
    db.add(
        ReferralEarning(
            user_id=2,
            referral_id=1,
            amount_kopeks=COMMISSION,
            reason='referral_commission_topup',
            source_transaction_id=deposit.id,
        )
    )
    payment = model(user_id=1, amount_kopeks=AMOUNT, is_paid=True, transaction_id=deposit.id, **fields)
    db.add(payment)
    await db.commit()
    return SimpleNamespace(payment_id=payment.id, deposit_id=deposit.id)


async def _state(db, seed):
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
    reversed_ = await db.scalar(
        select(func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0)).where(
            ReferralEarning.reversed_at.is_not(None)
        )
    )
    requests = (await db.execute(select(RaffleAnnulRequest.transaction_id))).scalars().all()
    return SimpleNamespace(
        payer=await db.scalar(select(User.balance_kopeks).where(User.id == 1)),
        inviter=await db.scalar(select(User.balance_kopeks).where(User.id == 2)),
        refunds=list(refunds),
        reversed=int(reversed_),
        annul_requests=list(requests),
        refunded=await db.scalar(select(Transaction.refunded_kopeks).where(Transaction.id == seed.deposit_id)),
    )


def _untouched(state):
    return (state.payer, state.inviter, state.refunds, state.reversed, state.annul_requests) == (
        AMOUNT,
        COMMISSION,
        [],
        0,
        [],
    )


# --- TabPay: REFUNDED — окончательный и только полный -----------------------------------


async def test_tabpay_refund_debits_reverses_and_ignores_repeats_and_late_success(postgres_database):
    from app.services.payment.tabpay import TabPayPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db, TabPayPayment, 'tabpay', order_id='tp-1', status='success', tabpay_payment_id='tp')
        service = TabPayPaymentMixin()
        refund = {'id': 'tp', 'orderId': 'tp-1', 'status': 'REFUNDED', 'amountKopecks': AMOUNT}
        assert await service.process_tabpay_callback(db, dict(refund)) is True
        assert await service.process_tabpay_callback(db, dict(refund)) is True
        assert await service.process_tabpay_callback(
            db, {'id': 'tp', 'orderId': 'tp-1', 'status': 'SUCCESS', 'amountKopecks': AMOUNT}
        )

        state = await _state(db, seed)
        assert (state.payer, state.refunds, state.reversed, state.inviter) == (0, [-AMOUNT], COMMISSION, 0)
        assert state.annul_requests == [seed.deposit_id] and state.refunded == AMOUNT


async def test_tabpay_refund_with_other_amount_changes_no_money(postgres_database, alerts):
    from app.services.payment.tabpay import TabPayPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db, TabPayPayment, 'tabpay', order_id='tp-1', status='success', tabpay_payment_id='tp')
        refund = {'id': 'tp', 'orderId': 'tp-1', 'status': 'REFUNDED', 'amountKopecks': 1}
        assert await TabPayPaymentMixin().process_tabpay_callback(db, refund) is True
        assert _untouched(await _state(db, seed))
        assert alerts.error.call_count == 1


async def test_tabpay_refund_before_success_blocks_the_late_credit(postgres_database):
    from app.services.payment.tabpay import TabPayPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        db.add(User(id=1, telegram_id=1, balance_kopeks=0))
        await db.flush()
        db.add(
            TabPayPayment(user_id=1, order_id='tp-2', amount_kopeks=AMOUNT, status='pending', tabpay_payment_id='tq')
        )
        await db.commit()
        service = TabPayPaymentMixin()
        assert await service.process_tabpay_callback(
            db, {'id': 'tq', 'orderId': 'tp-2', 'status': 'REFUNDED', 'amountKopecks': AMOUNT}
        )
        await service.process_tabpay_callback(
            db, {'id': 'tq', 'orderId': 'tp-2', 'status': 'SUCCESS', 'amountKopecks': AMOUNT}
        )
        await db.rollback()
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == 0
        assert await db.scalar(select(func.count(Transaction.id))) == 0


# --- Antilopay: CHARGEBACK/REVERSED — весь платёж; callback refund — его сумма ----------


async def test_antilopay_chargeback_reverses_the_whole_payment_once(postgres_database):
    from app.services.payment.antilopay import AntilopayPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(
            db, AntilopayPayment, 'antilopay', order_id='ap-1', status='success', antilopay_payment_id='AP1'
        )
        callback = {'type': 'payment', 'payment_id': 'AP1', 'order_id': 'ap-1', 'status': 'CHARGEBACK'}
        service = AntilopayPaymentMixin()
        assert await service.process_antilopay_callback(db, dict(callback)) is True
        assert await service.process_antilopay_callback(db, dict(callback)) is True

        state = await _state(db, seed)
        assert (state.payer, state.refunds, state.reversed) == (0, [-AMOUNT], COMMISSION)
        assert (await db.get(AntilopayPayment, seed.payment_id)).status == 'chargeback'


async def test_antilopay_partial_refund_callbacks_reverse_their_share(postgres_database):
    from app.services.payment.antilopay import AntilopayPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(
            db, AntilopayPayment, 'antilopay', order_id='ap-1', status='success', antilopay_payment_id='AP1'
        )
        service = AntilopayPaymentMixin()
        first = {'type': 'refund', 'payment_id': 'AP1', 'refund_id': 'R1', 'status': 'COMPLETE', 'amount': '50.00'}
        assert await service.process_antilopay_callback(db, dict(first))
        assert await service.process_antilopay_callback(db, dict(first))  # повтор
        assert await service.process_antilopay_callback(db, {**first, 'refund_id': 'R2', 'status': 'FAIL'})

        state = await _state(db, seed)
        assert (state.refunds, state.reversed, state.refunded) == ([-5_000], 500, 5_000)


# --- Etoplatezhi: операция возврата с суммой и id ---------------------------------------


async def test_etoplatezhi_partial_refund_operations(postgres_database):
    from app.services.payment.etoplatezhi import EtoplatezhiPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db, EtoplatezhiPayment, 'etoplatezhi', order_id='ep-1', status='success')
        service = EtoplatezhiPaymentMixin()

        def callback(op_id, amount, payment_status='partially refunded', op_status='success'):
            return {
                'payment': {'id': 'ep-1', 'status': payment_status, 'sum': {'amount': AMOUNT - amount}},
                'operation': {
                    'id': op_id,
                    'type': 'refund',
                    'status': op_status,
                    'sum_initial': {'amount': amount, 'currency': 'RUB'},
                },
            }

        assert await service.process_etoplatezhi_callback(db, callback(1, 4_000))
        assert await service.process_etoplatezhi_callback(db, callback(1, 4_000))  # повтор
        assert await service.process_etoplatezhi_callback(db, callback(2, 1_000, op_status='decline'))
        assert await service.process_etoplatezhi_callback(db, callback(3, 16_000, payment_status='refunded'))

        state = await _state(db, seed)
        assert (state.refunds, state.reversed, state.refunded) == ([-4_000, -16_000], COMMISSION, AMOUNT)


# --- Overpay: тело не аутентифицировано — только подтверждение API ----------------------


@pytest.mark.parametrize('api', ['still_charged', 'unreachable'])
async def test_overpay_refund_claim_not_confirmed_by_the_api_changes_nothing(
    postgres_database, monkeypatch, alerts, api
):
    from app.services.payment import overpay as overpay_module

    remote = (
        AsyncMock(return_value={'status': 'charged', 'amount_refunded': '0'})
        if api == 'still_charged'
        else AsyncMock(side_effect=TimeoutError('timeout'))
    )
    monkeypatch.setattr(overpay_module.overpay_service, 'get_payment', remote)
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db, OverpayPayment, 'overpay', order_id='op-1', status='success', overpay_payment_id='o1')
        forged = {'id': 'o1', 'merchantTransactionId': 'op-1', 'status': 'refunded'}
        assert await overpay_module.OverpayPaymentMixin().process_overpay_webhook(db, forged) is False
        assert _untouched(await _state(db, seed))
        assert (await db.get(OverpayPayment, seed.payment_id)).status == 'success'
        assert alerts.error.call_count == 1


async def test_overpay_refund_confirmed_by_the_api_uses_the_cumulative_amount(postgres_database, monkeypatch):
    from app.services.payment import overpay as overpay_module

    remote = AsyncMock(return_value={'status': 'refunded', 'amount_refunded': '50.00', 'currency': 'RUB'})
    monkeypatch.setattr(overpay_module.overpay_service, 'get_payment', remote)
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db, OverpayPayment, 'overpay', order_id='op-1', status='success', overpay_payment_id='o1')
        webhook = {'id': 'o1', 'merchantTransactionId': 'op-1', 'status': 'refunded'}
        service = overpay_module.OverpayPaymentMixin()
        assert await service.process_overpay_webhook(db, dict(webhook)) is True
        assert await service.process_overpay_webhook(db, dict(webhook)) is True

        state = await _state(db, seed)
        assert (state.refunds, state.reversed, state.refunded) == ([-5_000], 500, 5_000)


async def test_overpay_open_chargeback_reverses_nothing(postgres_database, monkeypatch, alerts):
    from app.services.payment import overpay as overpay_module

    monkeypatch.setattr(overpay_module.overpay_service, 'get_payment', AsyncMock(return_value={'status': 'chargeback'}))
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db, OverpayPayment, 'overpay', order_id='op-1', status='success', overpay_payment_id='o1')
        webhook = {'id': 'o1', 'merchantTransactionId': 'op-1', 'status': 'chargeback'}
        service = overpay_module.OverpayPaymentMixin()
        assert await service.process_overpay_webhook(db, dict(webhook)) is True
        assert await service.process_overpay_webhook(db, dict(webhook)) is True
        assert _untouched(await _state(db, seed))
        assert (await db.get(OverpayPayment, seed.payment_id)).status == 'chargeback'
        assert alerts.error.call_count == 1  # одна тревога на статус


# --- RollyPay: чарджбэк — весь платёж; возврат — только статус и тревога -----------------


async def test_rollypay_chargeback_reverses_refund_only_alerts(postgres_database, alerts):
    from app.services.payment.rollypay import RollyPayPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(
            db, RollyPayPayment, 'rollypay', order_id='rp-1', status='success', rollypay_payment_id='pay_1'
        )
        service = RollyPayPaymentMixin()
        refund = {'event_type': 'payment.refunded', 'payment_id': 'pay_1', 'order_id': 'rp-1', 'status': 'refunded'}
        assert await service.process_rollypay_webhook(db, dict(refund))
        assert _untouched(await _state(db, seed))
        assert alerts.error.call_count == 1

        chargeback = {**refund, 'event_type': 'payment.chargeback', 'status': 'chargeback'}
        assert await service.process_rollypay_webhook(db, dict(chargeback))
        assert await service.process_rollypay_webhook(db, dict(chargeback))
        state = await _state(db, seed)
        assert (state.payer, state.refunds, state.reversed) == (0, [-AMOUNT], COMMISSION)


# --- ParityPay: REFUNDED — сумма не документирована ------------------------------------


async def test_paritypay_refund_only_stores_and_alerts(postgres_database, alerts):
    from app.services.payment.paritypay import ParityPayPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(
            db, ParityPayPayment, 'paritypay', order_id='pp-1', status='success', paritypay_payment_id='i1'
        )
        refund = {'id': 'i1', 'order_id': 'pp-1', 'status': 'REFUNDED', 'amount': '200.00'}
        service = ParityPayPaymentMixin()
        assert await service.process_paritypay_callback(db, dict(refund))
        assert await service.process_paritypay_callback(db, dict(refund))
        assert _untouched(await _state(db, seed))
        assert (await db.get(ParityPayPayment, seed.payment_id)).status == 'refunded'
        assert alerts.error.call_count == 1


# --- Platega: проигранный чарджбэк — комиссия и билеты, баланс остаётся админу ---------


def _platega(**fields):
    return dict(
        correlation_id='corr-1', payment_method_code=2, status='CONFIRMED', platega_transaction_id='tx-1', **fields
    )


async def test_platega_chargeback_keeps_balance_and_reverses_rewards(postgres_database, monkeypatch):
    from app.services.payment.platega import PlategaPaymentMixin

    platega_alert = MagicMock()
    monkeypatch.setattr('app.services.payment.platega.alert_logger', platega_alert)
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db, PlategaPayment, 'platega', **_platega())
        service = PlategaPaymentMixin()
        assert await service.process_platega_webhook(db, {'id': 'tx-1', 'status': 'DISPUTED'})
        assert _untouched(await _state(db, seed))  # спор открыт — ничего не сторнируется

        for _ in range(2):
            assert await service.process_platega_webhook(db, {'id': 'tx-1', 'status': 'CHARGEBACKED'})
        state = await _state(db, seed)
        assert (state.payer, state.refunds) == (AMOUNT, [])  # баланс решает админ
        assert (state.reversed, state.inviter, state.annul_requests) == (COMMISSION, 0, [seed.deposit_id])
        assert platega_alert.error.call_count == 2  # DISPUTED и CHARGEBACKED, без повтора


async def test_platega_partial_refunds_use_the_cumulative_refunded_amount(postgres_database, monkeypatch):
    from app.services.payment.platega import PlategaPaymentMixin

    monkeypatch.setattr('app.services.payment.platega.alert_logger', MagicMock())
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db, PlategaPayment, 'platega', **_platega())
        service = PlategaPaymentMixin()

        def partial(refund_id, refunded, refund_status='Succeeded'):
            return {
                'id': 'tx-1',
                'status': 'PARTIALLY_REFUNDED',
                'amount': AMOUNT / 100,
                'refundId': refund_id,
                'refundedAmount': refunded,
                'refundStatus': refund_status,
            }

        assert await service.process_platega_webhook(db, partial('r1', 50))
        assert await service.process_platega_webhook(db, partial('r1', 50))  # повтор
        assert await service.process_platega_webhook(db, partial('r2', 150, 'Declined'))  # деньги не двигались
        assert await service.process_platega_webhook(db, partial('r3', 100))

        state = await _state(db, seed)
        assert (state.payer, state.refunds) == (AMOUNT, [])
        assert (state.reversed, state.refunded) == (1_000, 10_000)  # 2000 × 10000/20000


# --- Гостевая покупка: билеты за неё аннулируются ---------------------------------------


async def test_guest_purchase_refund_annuls_its_raffle_tickets(postgres_database):
    from datetime import UTC, datetime, timedelta

    from app.database.models import GuestPurchase, RafflePaymentAward, RaffleTicket
    from app.services.payment.tabpay import TabPayPaymentMixin
    from tests.services.raffle._support import make_raffle

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        db.add(User(id=1, telegram_id=1, balance_kopeks=0))
        await db.commit()
        raffle = await make_raffle(db, thresholds=((10_000, 1),))
        paid_at = datetime.now(UTC) - timedelta(days=2)
        purchase = GuestPurchase(
            token='guest-token',
            contact_type='email',
            contact_value='buyer@example.com',
            period_days=30,
            amount_kopeks=AMOUNT,
            is_gift=True,
            buyer_user_id=1,
            status='delivered',
            paid_at=paid_at,
            payment_method='tabpay',
        )
        db.add(purchase)
        await db.flush()
        award = RafflePaymentAward(
            raffle_id=raffle.id,
            user_id=1,
            source_kind='guest_gift',
            source_key=f'gpid:{purchase.id}',
            guest_purchase_id=purchase.id,
            amount_kopeks=AMOUNT,
            paid_at=paid_at,
            tickets_count=1,
            status='active',
        )
        db.add(award)
        await db.flush()
        db.add(RaffleTicket(public_code='GUEST1', raffle_id=raffle.id, award_id=award.id, user_id=1, status='active'))
        db.add(
            TabPayPayment(
                user_id=None,
                order_id='tp-g',
                amount_kopeks=AMOUNT,
                status='success',
                is_paid=True,
                tabpay_payment_id='tg',
                metadata_json={'purpose': 'guest_purchase', 'purchase_token': 'guest-token'},
            )
        )
        await db.commit()

        refund = {'id': 'tg', 'orderId': 'tp-g', 'status': 'REFUNDED', 'amountKopecks': AMOUNT}
        assert await TabPayPaymentMixin().process_tabpay_callback(db, refund)
        await db.rollback()
        assert await db.scalar(select(RaffleTicket.status)) == 'annulled'
        assert await db.scalar(select(RafflePaymentAward.status)) == 'annulled'


# --- CisPay: REFUNDED без суммы возврата — статус и тревога -----------------------------


async def test_cispay_refund_after_credit_stores_status_and_alerts_once(postgres_database, monkeypatch, alerts):
    from app.database.models import CisPayPayment
    from app.services.payment.cispay import CisPayPaymentMixin
    from tests.database.test_cispay_payments_postgres import payload, seed

    service = CisPayPaymentMixin()
    monkeypatch.setattr(service, '_after_cispay_payment', AsyncMock(), raising=False)
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await seed(db)
        assert await service.process_cispay_callback(db, payload())
        for _ in range(2):
            assert await service.process_cispay_callback(db, payload(status='REFUNDED'))
        await db.rollback()
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == 10_501
        assert await db.scalar(select(func.count(Transaction.id))) == 1
        payment = await db.scalar(select(CisPayPayment))
        assert (payment.status, payment.is_paid) == ('refunded', True)
        assert alerts.error.call_count == 1


# --- Две оплаты одного провайдера с одинаковой суммой: обе списываются -----------------


def _refund_cases():
    from app.services.payment import overpay as overpay_module

    async def tabpay(db, service, order, remote_id):
        return await service.process_tabpay_callback(
            db, {'id': remote_id, 'orderId': order, 'status': 'REFUNDED', 'amountKopecks': AMOUNT}
        )

    async def antilopay(db, service, order, remote_id):
        return await service.process_antilopay_callback(
            db, {'type': 'payment', 'payment_id': remote_id, 'order_id': order, 'status': 'CHARGEBACK'}
        )

    async def etoplatezhi(db, service, order, remote_id):
        return await service.process_etoplatezhi_callback(
            db,
            {
                'payment': {'id': order, 'status': 'refunded'},
                'operation': {
                    'id': 1,  # одинаковый id операции у разных платежей
                    'type': 'refund',
                    'status': 'success',
                    'sum_initial': {'amount': AMOUNT, 'currency': 'RUB'},
                },
            },
        )

    async def overpay(db, service, order, remote_id):
        return await service.process_overpay_webhook(
            db, {'id': remote_id, 'merchantTransactionId': order, 'status': 'refunded'}
        )

    async def rollypay(db, service, order, remote_id):
        return await service.process_rollypay_webhook(
            db, {'event_type': 'payment.chargeback', 'payment_id': remote_id, 'order_id': order, 'status': 'chargeback'}
        )

    from app.services.payment.antilopay import AntilopayPaymentMixin
    from app.services.payment.etoplatezhi import EtoplatezhiPaymentMixin
    from app.services.payment.rollypay import RollyPayPaymentMixin
    from app.services.payment.tabpay import TabPayPaymentMixin

    return {
        'tabpay': (TabPayPayment, 'tabpay', 'tabpay_payment_id', TabPayPaymentMixin, tabpay),
        'antilopay': (AntilopayPayment, 'antilopay', 'antilopay_payment_id', AntilopayPaymentMixin, antilopay),
        'etoplatezhi': (EtoplatezhiPayment, 'etoplatezhi', None, EtoplatezhiPaymentMixin, etoplatezhi),
        'overpay': (OverpayPayment, 'overpay', 'overpay_payment_id', overpay_module.OverpayPaymentMixin, overpay),
        'rollypay': (RollyPayPayment, 'rollypay', 'rollypay_payment_id', RollyPayPaymentMixin, rollypay),
    }


@pytest.mark.parametrize('provider', ['tabpay', 'antilopay', 'etoplatezhi', 'overpay', 'rollypay'])
async def test_two_payments_of_one_provider_with_the_same_amount_are_both_reversed(
    postgres_database, monkeypatch, alerts, provider
):
    from app.services.payment import overpay as overpay_module

    monkeypatch.setattr(
        overpay_module.overpay_service,
        'get_payment',
        AsyncMock(return_value={'status': 'refunded', 'amount_refunded': f'{AMOUNT / 100:.2f}', 'currency': 'RUB'}),
    )
    model, method, remote_field, mixin, fire = _refund_cases()[provider]
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        db.add(User(id=1, telegram_id=1, first_name='Payer', balance_kopeks=2 * AMOUNT))
        await db.flush()
        for index in (1, 2):
            deposit = Transaction(
                user_id=1,
                type=TransactionType.DEPOSIT.value,
                amount_kopeks=AMOUNT,
                description='deposit',
                payment_method=method,
                external_id=f'{method}-deposit-{index}',
                is_completed=True,
            )
            db.add(deposit)
            await db.flush()
            fields = {'order_id': f'o-{index}', 'status': 'success'}
            if remote_field:
                fields[remote_field] = f'r-{index}'
            db.add(model(user_id=1, amount_kopeks=AMOUNT, is_paid=True, transaction_id=deposit.id, **fields))
        await db.commit()

        service = mixin()
        for index in (1, 2):
            assert await fire(db, service, f'o-{index}', f'r-{index}') is True
        await db.rollback()
        refunds = (
            (
                await db.execute(
                    select(Transaction.amount_kopeks).where(Transaction.type == TransactionType.REFUND.value)
                )
            )
            .scalars()
            .all()
        )
        assert sorted(refunds) == [-AMOUNT, -AMOUNT]
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == 0
        kinds = [call.kwargs.get('alert_kind') for call in alerts.error.call_args_list]
        assert kinds == ['debited', 'debited']


async def test_refund_already_recorded_without_the_payment_mark_is_an_anomaly(postgres_database, alerts):
    """Запись возврата этой операции уже есть, а отметки в платеже нет: ничего не списано — тревога-аномалия."""
    from app.services.payment.tabpay import TabPayPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db, TabPayPayment, 'tabpay', order_id='tp-1', status='success', tabpay_payment_id='tp')
        db.add(
            Transaction(
                user_id=1,
                type=TransactionType.REFUND.value,
                amount_kopeks=-1,
                description='earlier',
                payment_method='tabpay',
                external_id=f'tabpay_refund:{seed.payment_id}:tp:REFUNDED',
                is_completed=True,
            )
        )
        await db.commit()
        refund = {'id': 'tp', 'orderId': 'tp-1', 'status': 'REFUNDED', 'amountKopecks': AMOUNT}
        assert await TabPayPaymentMixin().process_tabpay_callback(db, refund)
        await db.rollback()
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 1)) == AMOUNT
        assert [call.kwargs.get('alert_kind') for call in alerts.error.call_args_list] == ['anomaly']


# --- Покупка на лендинге (не подарок): своя SUBSCRIPTION_PAYMENT ------------------------


async def test_landing_purchase_refund_reverses_rewards_of_its_subscription_payment(postgres_database, alerts):
    from app.database.models import GuestPurchase
    from app.services.payment.tabpay import TabPayPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        db.add_all([User(id=1, telegram_id=1, balance_kopeks=0), User(id=2, telegram_id=2, balance_kopeks=COMMISSION)])
        await db.flush()
        purchase = GuestPurchase(
            token='landing-token',
            contact_type='email',
            contact_value='buyer@example.com',
            period_days=30,
            amount_kopeks=AMOUNT,
            is_gift=False,
            status='delivered',
            payment_method='tabpay',
            payment_id='tp-l',
        )
        subscription_payment = Transaction(
            user_id=1,
            type=TransactionType.SUBSCRIPTION_PAYMENT.value,
            amount_kopeks=-AMOUNT,
            description='landing',
            payment_method='tabpay',
            external_id='tp-l',
            is_completed=True,
        )
        db.add_all([purchase, subscription_payment])
        await db.flush()
        db.add(
            ReferralEarning(
                user_id=2,
                referral_id=1,
                amount_kopeks=COMMISSION,
                reason='referral_commission_topup',
                source_transaction_id=subscription_payment.id,
            )
        )
        db.add(
            TabPayPayment(
                order_id='tp-l',
                amount_kopeks=AMOUNT,
                status='success',
                is_paid=True,
                tabpay_payment_id='tl',
                metadata_json={'purpose': 'guest_purchase', 'purchase_token': 'landing-token'},
            )
        )
        await db.commit()
        subscription_payment_id = subscription_payment.id
        refund = {'id': 'tl', 'orderId': 'tp-l', 'status': 'REFUNDED', 'amountKopecks': AMOUNT}
        assert await TabPayPaymentMixin().process_tabpay_callback(db, refund)
        await db.rollback()
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 2)) == 0
        assert (await db.execute(select(RaffleAnnulRequest.transaction_id))).scalars().all() == [
            subscription_payment_id
        ]
        assert [call.kwargs.get('alert_kind') for call in alerts.error.call_args_list] == ['direct_purchase']


# --- Platega: CHARGEBACKED до CONFIRMED -------------------------------------------------


async def test_platega_chargeback_before_confirmed_blocks_credit_and_reverses_after_a_credit(
    postgres_database, monkeypatch
):
    from app.services.payment.platega import PlategaPaymentMixin

    monkeypatch.setattr('app.services.payment.platega.alert_logger', MagicMock())
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        db.add_all([User(id=1, telegram_id=1, balance_kopeks=0), User(id=2, telegram_id=2, balance_kopeks=COMMISSION)])
        await db.flush()
        db.add(
            PlategaPayment(
                user_id=1,
                amount_kopeks=AMOUNT,
                correlation_id='corr-1',
                payment_method_code=2,
                status='PENDING',
                platega_transaction_id='tx-1',
            )
        )
        await db.commit()
        service = PlategaPaymentMixin()
        assert await service.process_platega_webhook(db, {'id': 'tx-1', 'status': 'CHARGEBACKED'})
        assert await service.process_platega_webhook(db, {'id': 'tx-1', 'status': 'CONFIRMED'})
        await db.rollback()
        assert await db.scalar(select(func.count(Transaction.id))) == 0  # не зачислено

        # Если зачисление всё же случилось раньше (старый код, ручное), повтор сторнирует награды.
        deposit = Transaction(
            user_id=1,
            type=TransactionType.DEPOSIT.value,
            amount_kopeks=AMOUNT,
            description='deposit',
            payment_method='platega',
            is_completed=True,
        )
        db.add(deposit)
        await db.flush()
        db.add(
            ReferralEarning(
                user_id=2,
                referral_id=1,
                amount_kopeks=COMMISSION,
                reason='referral_commission_topup',
                source_transaction_id=deposit.id,
            )
        )
        payment = await db.scalar(select(PlategaPayment))
        payment.transaction_id = deposit.id
        payment.is_paid = True
        await db.commit()
        assert await service.process_platega_webhook(db, {'id': 'tx-1', 'status': 'CHARGEBACKED'})
        await db.rollback()
        assert await db.scalar(select(User.balance_kopeks).where(User.id == 2)) == 0


# --- Частичный возврат до оплаты; частичный возврат подарка -----------------------------


async def test_partial_refund_before_paid_blocks_credit_and_says_so(postgres_database, alerts):
    from app.services.payment.etoplatezhi import EtoplatezhiPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        db.add(User(id=1, telegram_id=1, balance_kopeks=0))
        await db.flush()
        db.add(EtoplatezhiPayment(user_id=1, order_id='ep-b', amount_kopeks=AMOUNT, status='pending'))
        await db.commit()
        service = EtoplatezhiPaymentMixin()
        refund = {
            'payment': {'id': 'ep-b', 'status': 'partially refunded'},
            'operation': {
                'id': 9,
                'type': 'refund',
                'status': 'success',
                'sum_initial': {'amount': 5_000, 'currency': 'RUB'},
            },
        }
        assert await service.process_etoplatezhi_callback(db, refund)
        call = alerts.error.call_args
        assert call.kwargs['alert_kind'] == 'before_paid' and call.kwargs['partial'] is True
        await service.process_etoplatezhi_callback(
            db, {'payment': {'id': 'ep-b', 'status': 'success', 'sum': {'amount': AMOUNT}}}
        )
        await db.rollback()
        assert await db.scalar(select(func.count(Transaction.id))) == 0


async def test_partial_refund_of_a_gift_keeps_the_tickets_the_remainder_earns(postgres_database):
    from datetime import UTC, datetime, timedelta

    from app.database.models import GuestPurchase, RafflePaymentAward, RaffleTicket
    from app.services.payment.etoplatezhi import EtoplatezhiPaymentMixin
    from tests.services.raffle._support import make_raffle

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        db.add(User(id=1, telegram_id=1, balance_kopeks=0))
        await db.commit()
        raffle = await make_raffle(db, thresholds=((5_000, 1), (15_000, 3)))
        paid_at = datetime.now(UTC) - timedelta(days=2)
        purchase = GuestPurchase(
            token='gift-token',
            contact_type='email',
            contact_value='buyer@example.com',
            period_days=30,
            amount_kopeks=AMOUNT,
            is_gift=True,
            buyer_user_id=1,
            status='delivered',
            paid_at=paid_at,
            payment_method='etoplatezhi',
        )
        db.add(purchase)
        await db.flush()
        award = RafflePaymentAward(
            raffle_id=raffle.id,
            user_id=1,
            source_kind='guest_gift',
            source_key=f'gpid:{purchase.id}',
            guest_purchase_id=purchase.id,
            amount_kopeks=AMOUNT,
            paid_at=paid_at,
            thresholds_snapshot=[[5_000, 1], [15_000, 3]],
            tickets_count=3,
            status='active',
        )
        db.add(award)
        await db.flush()
        for code in ('GA', 'GB', 'GC'):
            db.add(RaffleTicket(public_code=code, raffle_id=raffle.id, award_id=award.id, user_id=1, status='active'))
        db.add(
            EtoplatezhiPayment(
                order_id='ep-g',
                amount_kopeks=AMOUNT,
                status='success',
                is_paid=True,
                metadata_json={'purpose': 'guest_purchase', 'purchase_token': 'gift-token'},
            )
        )
        await db.commit()
        refund = {
            'payment': {'id': 'ep-g', 'status': 'partially refunded'},
            'operation': {
                'id': 5,
                'type': 'refund',
                'status': 'success',
                'sum_initial': {'amount': 10_000, 'currency': 'RUB'},
            },
        }
        assert await EtoplatezhiPaymentMixin().process_etoplatezhi_callback(db, refund)
        await db.rollback()
        statuses = (await db.execute(select(RaffleTicket.status).order_by(RaffleTicket.id))).scalars().all()
        assert statuses == ['active', 'annulled', 'annulled']  # остаток 10 000 → 1 билет, новые — первыми


# --- RollyPay: чарджбэк после сообщённого возврата -------------------------------------


async def test_rollypay_chargeback_after_reported_refund_warns_not_to_debit_twice(postgres_database, alerts):
    from app.services.payment.rollypay import RollyPayPaymentMixin

    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        await _seed(db, RollyPayPayment, 'rollypay', order_id='rp-1', status='success', rollypay_payment_id='pay_1')
        service = RollyPayPaymentMixin()
        base = {'payment_id': 'pay_1', 'order_id': 'rp-1'}
        assert await service.process_rollypay_webhook(
            db, {**base, 'event_type': 'payment.refunded', 'status': 'refunded'}
        )
        assert await service.process_rollypay_webhook(
            db, {**base, 'event_type': 'payment.chargeback', 'status': 'chargeback'}
        )
        kinds = [call.kwargs.get('alert_kind') for call in alerts.error.call_args_list]
        assert kinds == ['review', 'after_reported_refund']


# --- Overpay: повторы неподтверждённого возврата ограничены и перепроверяются ботом ------


async def test_overpay_unconfirmed_refund_is_rechecked_locally_with_limited_calls_and_alerts(
    postgres_database, monkeypatch, alerts
):
    from datetime import UTC, datetime, timedelta

    from app.services.payment import overpay as overpay_module

    remote = AsyncMock(return_value={'status': 'charged'})
    monkeypatch.setattr(overpay_module.overpay_service, 'get_payment', remote)
    async with postgres_sessions(postgres_database, TABLES, count=1) as (db,):
        seed = await _seed(db, OverpayPayment, 'overpay', order_id='op-1', status='success', overpay_payment_id='o1')
        service = overpay_module.OverpayPaymentMixin()
        webhook = {'id': 'o1', 'merchantTransactionId': 'op-1', 'status': 'refunded'}
        for _ in range(3):
            assert await service.process_overpay_webhook(db, dict(webhook)) is False
        assert remote.await_count == 1 and alerts.error.call_count == 1  # повторы не дёргают API и админов

        # Подошло время — автопроверка спрашивает API сама; теперь он подтверждает возврат.
        payment = await db.get(OverpayPayment, seed.payment_id)
        check = dict(payment.metadata_json[overpay_module.REVERSAL_CHECK_KEY])
        check['next_at'] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        payment.metadata_json = {**payment.metadata_json, overpay_module.REVERSAL_CHECK_KEY: check}
        await db.commit()
        remote.return_value = {'status': 'refunded', 'amount_refunded': f'{AMOUNT / 100:.2f}', 'currency': 'RUB'}
        assert await overpay_module.retry_overpay_reversal_checks(db, service) == 1

        state = await _state(db, seed)
        assert (state.payer, state.refunds, state.reversed) == (0, [-AMOUNT], COMMISSION)
        payment = await db.get(OverpayPayment, seed.payment_id, populate_existing=True)
        assert overpay_module.REVERSAL_CHECK_KEY not in (payment.metadata_json or {})
