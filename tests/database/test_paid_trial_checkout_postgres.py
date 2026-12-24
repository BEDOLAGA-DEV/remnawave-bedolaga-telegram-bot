"""Paid trial bought with an external payment: activation, admin notice and status recovery."""

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from app.config import settings
from app.database.crud.subscription import create_pending_trial_subscription
from app.database.crud.user import get_user_by_id
from app.database.models import Base, PaymentMethod, Subscription, Transaction, User, YooKassaPayment
from app.handlers import stars_payments
from app.handlers.subscription import purchase
from app.localization.texts import get_texts
from app.services.admin_notification_service import AdminNotificationService
from app.services.payment_service import PaymentService
from app.services.payment_verification_service import list_recent_pending_payments, run_manual_check
from tests.fixtures.postgres_db import postgres_session


pytestmark = pytest.mark.postgres

TRIAL_PRICE_KOPEKS = 10000


@pytest.fixture
def paid_trial(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'TRIAL_PAYMENT_ENABLED', True)
    monkeypatch.setattr(settings, 'TRIAL_ACTIVATION_PRICE', TRIAL_PRICE_KOPEKS)
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 3)
    monkeypatch.setattr(settings, 'TRIAL_TARIFF_ID', 0)
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'none')
    monkeypatch.setattr(
        'app.services.subscription_service.SubscriptionService.create_remnawave_user', AsyncMock(return_value=object())
    )


@pytest.fixture
def admin_notices(monkeypatch):
    """Records trial notices only when the call matches the real method signature."""
    real = AdminNotificationService.send_trial_activation_notification
    calls = []

    async def spy(self, *args, **kwargs):
        calls.append(inspect.signature(real).bind(self, *args, **kwargs).arguments)
        return True

    monkeypatch.setattr(AdminNotificationService, 'send_trial_activation_notification', spy)
    return calls


def _yookassa_service(paid: bool):
    async def create_payment(**kwargs):
        # Ответ ЮKassa несёт сумму и валюту: платёж принимается, только если они совпали с заказом.
        return {
            'id': 'masked-yk',
            'status': 'pending',
            'confirmation_url': 'https://invalid.example/pay',
            'amount_value': kwargs['amount'],
            'amount_currency': kwargs['currency'],
        }

    remote = {'id': 'masked-yk', 'status': 'succeeded' if paid else 'pending', 'paid': paid}
    return SimpleNamespace(
        create_payment=create_payment,
        get_payment_info=AsyncMock(return_value={**remote, 'amount_value': 100, 'amount_currency': 'RUB'}),
    )


def _payment_service(bot, yookassa):
    service = PaymentService.__new__(PaymentService)
    service.bot = bot
    service.yookassa_service = yookassa
    service.nalogo_service = None
    return service


async def _start_yookassa_trial(db, monkeypatch, bot):
    monkeypatch.setattr(
        'app.services.payment_service.PaymentService', lambda bot: _payment_service(bot, _yookassa_service(False))
    )
    db.add(User(id=1, telegram_id=101, first_name='Test', status='active', language='ru', balance_kopeks=0))
    await db.commit()
    callback = SimpleNamespace(
        data='trial_payment_yookassa',
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
        from_user=SimpleNamespace(id=101),
        bot=bot,
    )
    await purchase.handle_trial_payment_method(callback, await get_user_by_id(db, 1), db)
    draft = (await db.scalars(select(Subscription))).one()
    assert draft.is_pending_trial
    return draft


async def test_yookassa_paid_trial_webhook_notifies_admins(postgres_database, monkeypatch, paid_trial, admin_notices):
    bot = SimpleNamespace(send_message=AsyncMock())
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        draft = await _start_yookassa_trial(db, monkeypatch, bot)

        service = _payment_service(bot, _yookassa_service(True))
        event = {'event': 'payment.succeeded', 'object': {'id': 'masked-yk', 'status': 'succeeded', 'paid': True}}
        assert await service.process_yookassa_webhook(db, event) is True

        await db.refresh(draft)
        assert draft.status == 'active'
        assert len(admin_notices) == 1
        assert admin_notices[0]['subscription'].id == draft.id
        assert admin_notices[0]['charged_amount_kopeks'] == TRIAL_PRICE_KOPEKS


async def test_yookassa_paid_trial_is_completed_by_status_check(
    postgres_database, monkeypatch, paid_trial, admin_notices
):
    bot = SimpleNamespace(send_message=AsyncMock())
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        draft = await _start_yookassa_trial(db, monkeypatch, bot)

        # No notification reached the bot: the shared pending-payment check must still see the order.
        pending = [
            record for record in await list_recent_pending_payments(db) if record.method == PaymentMethod.YOOKASSA
        ]
        assert [record.identifier for record in pending] == ['masked-yk']

        service = _payment_service(bot, _yookassa_service(True))
        refreshed = await run_manual_check(db, PaymentMethod.YOOKASSA, pending[0].local_id, service)
        assert refreshed is not None and refreshed.is_paid

        await db.refresh(draft)
        assert draft.status == 'active'
        assert len(admin_notices) == 1
        user = await get_user_by_id(db, 1)
        assert user.balance_kopeks == 0


async def test_stars_paid_trial_notifies_admins(postgres_database, paid_trial, admin_notices):
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        db.add(User(id=1, telegram_id=101, first_name='Test', status='active', language='ru', balance_kopeks=0))
        await db.commit()
        draft = await create_pending_trial_subscription(
            db, user_id=1, duration_days=3, payment_method='trial_stars', total_price_kopeks=TRIAL_PRICE_KOPEKS
        )
        message = SimpleNamespace(answer=AsyncMock(), bot=SimpleNamespace())
        user = await get_user_by_id(db, 1)

        assert await stars_payments._handle_trial_payment(message, db, user, 50, f'trial_{draft.id}', get_texts('ru'))

        await db.refresh(draft)
        assert draft.status == 'active'
        assert len(admin_notices) == 1
        assert admin_notices[0]['subscription'].id == draft.id
        assert admin_notices[0]['charged_amount_kopeks'] > 0


_PAID_EVENT = {'event': 'payment.succeeded', 'object': {'id': 'masked-yk', 'status': 'succeeded', 'paid': True}}


async def test_yookassa_payment_for_trial_that_no_longer_waits_is_credited_to_balance(
    postgres_database, monkeypatch, paid_trial, admin_notices
):
    """The draft was settled another way before the card payment arrived: the money goes to the balance."""
    bot = SimpleNamespace(send_message=AsyncMock())
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        draft = await _start_yookassa_trial(db, monkeypatch, bot)
        await db.execute(update(Subscription).where(Subscription.id == draft.id).values(status='active'))
        await db.commit()

        service = _payment_service(bot, _yookassa_service(True))
        assert await service.process_yookassa_webhook(db, _PAID_EVENT) is True
        # A repeated notification does not credit the payment twice.
        assert await service.process_yookassa_webhook(db, _PAID_EVENT) is True

        user = await get_user_by_id(db, 1)
        assert user.balance_kopeks == TRIAL_PRICE_KOPEKS
        transactions = (await db.scalars(select(Transaction).where(Transaction.user_id == 1))).all()
        assert [(t.type, t.amount_kopeks) for t in transactions] == [('deposit', TRIAL_PRICE_KOPEKS)]
        payment = (await db.scalars(select(YooKassaPayment))).one()
        assert payment.transaction_id == transactions[0].id
        assert payment.metadata_json['processing_completed'] is True
        assert admin_notices == []
        notice = (
            get_texts('ru')
            .t('PAYMENT_TRIAL_NOT_ACTIVATED_CREDITED')
            .format(amount=settings.format_price(TRIAL_PRICE_KOPEKS))
        )
        assert any(call.kwargs.get('text') == notice for call in bot.send_message.await_args_list)


async def test_yookassa_trial_activated_before_interruption_is_not_credited_again(
    postgres_database, monkeypatch, paid_trial, admin_notices
):
    """Activation and its payment were committed, but the processing mark was not: no balance credit on retry."""
    bot = SimpleNamespace(send_message=AsyncMock())
    async with postgres_session(postgres_database, list(Base.metadata.sorted_tables)) as db:
        draft = await _start_yookassa_trial(db, monkeypatch, bot)
        service = _payment_service(bot, _yookassa_service(True))
        assert await service.process_yookassa_webhook(db, _PAID_EVENT) is True

        payment = (await db.scalars(select(YooKassaPayment))).one()
        metadata = {key: value for key, value in payment.metadata_json.items() if key != 'processing_completed'}
        await db.execute(update(YooKassaPayment).where(YooKassaPayment.id == payment.id).values(metadata_json=metadata))
        await db.commit()
        await db.refresh(payment)

        assert await service._process_successful_yookassa_payment(db, payment) is True

        await db.refresh(draft)
        assert draft.status == 'active'
        user = await get_user_by_id(db, 1)
        assert user.balance_kopeks == 0
        transactions = (await db.scalars(select(Transaction).where(Transaction.user_id == 1))).all()
        assert [(t.type, t.amount_kopeks) for t in transactions] == [('subscription_payment', -TRIAL_PRICE_KOPEKS)]
