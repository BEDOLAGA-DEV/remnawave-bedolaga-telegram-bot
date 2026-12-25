"""Продление через CryptoBot с доплатой с баланса: обе части видны строками транзакций.

Мини-приложение выставляет счёт CryptoBot только на недостающую сумму, остальное
``finalize`` списывает с баланса. Раньше доплата списывалась без строки, а строка
``SUBSCRIPTION_PAYMENT`` с методом ``cryptobot`` писалась на всю цену: списание с
кошелька не видела хронология реферального дохода, а доход CryptoBot в статистике
включал доплату, уже учтённую при пополнении баланса. Теперь доплата — своя строка
с методом «баланс», строка CryptoBot — только внешняя часть; всё одним commit.

Остальные вызовы ``finalize`` (оплата с баланса) пишут одну строку, как раньше.
Событие о транзакции и уведомление админу — одно на всё продление, на полную сумму.

Проверяется на SQLite: реальные строки пользователя, подписки и транзакций.
"""

from __future__ import annotations

import dataclasses
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.cabinet.routes.admin_sales_stats import get_sales_stats, get_sales_summary
from app.config import settings
from app.database.crud import cryptobot as cryptobot_crud, transaction as transaction_crud
from app.database.crud.transaction import get_transactions_statistics
from app.database.models import (
    Base,
    CryptoBotPayment,
    PaymentMethod,
    ReferralEarning,
    Subscription,
    Tariff,
    Transaction,
    TransactionType,
    User,
)
from app.services import (
    admin_notification_service as notifications,
    nalogo_service,
    subscription_renewal_service as renewal,
)
from app.services.payment.cryptobot import CryptoBotPaymentMixin
from app.services.pricing_engine import RenewalPricing
from app.services.referral_withdrawal_ledger import compute_referral_ledger
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)
USER_ID, SUB_ID, TARIFF_ID, REFERRAL_ID = 42, 7, 1, 41
PRICE = 10_000  # 100 ₽ за 30 дней
FROM_BALANCE = 7_000  # доплата с баланса
FROM_CRYPTO = PRICE - FROM_BALANCE  # счёт CryptoBot
DESCRIPTION = 'Продление подписки на 30 дней'
SP = TransactionType.SUBSCRIPTION_PAYMENT.value
BALANCE = PaymentMethod.BALANCE.value
CRYPTOBOT = PaymentMethod.CRYPTOBOT.value


@pytest.fixture(autouse=True)
def renewal_env(monkeypatch):
    """Панель, уведомление админу и побочки после commit — заглушки, которые всё записывают."""
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'TRAFFIC_SELECTION_MODE', 'fixed_with_topup')
    monkeypatch.setattr(settings, 'FIXED_TRAFFIC_LIMIT_GB', 100)
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)
    monkeypatch.setattr(settings, 'RESET_DEVICES_ON_RENEWAL', False)
    panel = SimpleNamespace(
        create_remnawave_user=AsyncMock(return_value=object()),
        update_remnawave_user=AsyncMock(return_value=object()),
    )
    monkeypatch.setattr(renewal, 'SubscriptionService', lambda: panel)

    env = SimpleNamespace(events=[], notifications=[], commits=0)

    async def emit(db, transaction, **kwargs):
        env.events.append({'transaction_id': transaction.id, 'commits_before': env.commits, **kwargs})

    monkeypatch.setattr(transaction_crud, 'emit_transaction_side_effects', emit)

    async def notify(handler):
        service = SimpleNamespace(send_subscription_extension_notification=AsyncMock(return_value=True))
        await handler(service)
        call = service.send_subscription_extension_notification.await_args
        env.notifications.append({'transaction_id': call.args[3].id, **call.kwargs})

    monkeypatch.setattr(renewal, 'with_admin_notification_service', notify)

    # Чеки NaloGO создаёт только адаптер YooKassa; продление через CryptoBot их не создавало и не создаёт.
    env.receipts = AsyncMock()
    monkeypatch.setattr(nalogo_service.NaloGoService, 'create_receipt', env.receipts)
    return env


def _pricing() -> RenewalPricing:
    return RenewalPricing(
        base_price=PRICE,
        servers_price=0,
        traffic_price=0,
        devices_price=0,
        promo_group_discount=0,
        promo_offer_discount=0,
        final_total=PRICE,
        period_days=30,
        is_tariff_mode=True,
        breakdown={},
    )


async def _seed(db, *, balance: int) -> tuple[User, Subscription]:
    now = datetime.now(UTC)
    user = User(
        id=USER_ID,
        telegram_id=4242,
        first_name='Payer',
        language='ru',
        status='active',
        balance_kopeks=balance,
        remnawave_id=123,
    )
    tariff = Tariff(
        id=TARIFF_ID, name='Base', is_active=True, traffic_limit_gb=500, device_limit=2, period_prices={'30': PRICE}
    )
    subscription = Subscription(
        id=SUB_ID,
        user_id=USER_ID,
        tariff_id=TARIFF_ID,
        is_trial=False,
        status='active',
        start_date=now - timedelta(days=25),
        end_date=now + timedelta(days=5),
        traffic_limit_gb=500,
        traffic_used_gb=1.0,
        device_limit=2,
        connected_squads=[],
        remnawave_id=123,
    )
    db.add_all([user, tariff, subscription])
    await db.commit()
    return user, subscription


async def _finalize(db, user, subscription, *, charge: int | None, method: PaymentMethod | None):
    return await renewal.SubscriptionRenewalService().finalize(
        db,
        user,
        subscription,
        _pricing(),
        charge_balance_amount=charge,
        description=DESCRIPTION,
        payment_method=method,
    )


async def _rows(db) -> list[tuple[str, int, str | None, str]]:
    result = await db.execute(
        select(Transaction.type, Transaction.amount_kopeks, Transaction.payment_method, Transaction.description)
        .where(Transaction.user_id == USER_ID)
        .order_by(Transaction.id)
    )
    return [tuple(row) for row in result.all()]


async def _balance(db) -> int:
    return await db.scalar(select(User.balance_kopeks).where(User.id == USER_ID))


async def _end_date(db) -> datetime:
    return await db.scalar(select(Subscription.end_date).where(Subscription.id == SUB_ID))


# --- какие строки пишет finalize -------------------------------------------------------


@pytest.mark.asyncio
async def test_mixed_renewal_writes_balance_row_and_provider_row(monkeypatch, renewal_env) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user, subscription = await _seed(db, balance=FROM_BALANCE)

        result = await _finalize(db, user, subscription, charge=FROM_BALANCE, method=PaymentMethod.CRYPTOBOT)

        assert await _rows(db) == [
            (SP, -FROM_BALANCE, BALANCE, f'{DESCRIPTION} (с баланса)'),
            (SP, -FROM_CRYPTO, CRYPTOBOT, DESCRIPTION),
        ]
        assert await _balance(db) == 0
        # Основная строка — строка провайдера: с ней связывается счёт CryptoBot.
        assert result.transaction.payment_method == CRYPTOBOT
        assert result.transaction.amount_kopeks == -FROM_CRYPTO
        assert result.total_amount_kopeks == PRICE
        assert result.charged_from_balance_kopeks == FROM_BALANCE


@pytest.mark.asyncio
async def test_provider_only_renewal_keeps_single_provider_row(monkeypatch, renewal_env) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user, subscription = await _seed(db, balance=500)

        result = await _finalize(db, user, subscription, charge=0, method=PaymentMethod.CRYPTOBOT)

        assert await _rows(db) == [(SP, -PRICE, CRYPTOBOT, DESCRIPTION)]
        assert await _balance(db) == 500
        assert result.transaction.payment_method == CRYPTOBOT


@pytest.mark.asyncio
async def test_provider_renewal_fully_covered_by_balance_writes_single_balance_row(monkeypatch, renewal_env) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user, subscription = await _seed(db, balance=PRICE)

        result = await _finalize(db, user, subscription, charge=PRICE, method=PaymentMethod.CRYPTOBOT)

        assert await _rows(db) == [(SP, -PRICE, BALANCE, DESCRIPTION)]
        assert await _balance(db) == 0
        assert result.transaction.payment_method == BALANCE


@pytest.mark.asyncio
@pytest.mark.parametrize('method', [PaymentMethod.BALANCE, None])
async def test_balance_renewal_keeps_single_row(monkeypatch, renewal_env, method) -> None:
    """Кабинет, мини-приложение и бот передают BALANCE — одна строка на всю цену, как раньше."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, subscription = await _seed(db, balance=PRICE + 100)

        await _finalize(db, user, subscription, charge=None, method=method)

        assert await _rows(db) == [(SP, -PRICE, BALANCE, DESCRIPTION)]
        assert await _balance(db) == 100
        assert renewal_env.events[0]['payment_method'] == PaymentMethod.BALANCE
        assert renewal_env.notifications[0]['amount_kopeks'] == PRICE


# --- один commit ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_debit_extension_and_both_rows_share_one_commit(monkeypatch, renewal_env) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user, subscription = await _seed(db, balance=FROM_BALANCE)
        old_end = await _end_date(db)
        snapshots: list[tuple[list, int, datetime]] = []
        real_commit = db.commit

        async def commit_spy() -> None:
            await db.flush()
            snapshots.append((await _rows(db), await _balance(db), await _end_date(db)))
            renewal_env.commits += 1
            await real_commit()

        monkeypatch.setattr(db, 'commit', commit_spy)

        await _finalize(db, user, subscription, charge=FROM_BALANCE, method=PaymentMethod.CRYPTOBOT)

        rows, balance, end_date = snapshots[0]
        assert [(amount, method) for _type, amount, method, _note in rows] == [
            (-FROM_BALANCE, BALANCE),
            (-FROM_CRYPTO, CRYPTOBOT),
        ]
        assert balance == 0
        assert end_date == old_end + timedelta(days=30)
        # Событие о транзакции — только после commit.
        assert renewal_env.events[0]['commits_before'] >= 1


@pytest.mark.asyncio
async def test_failure_after_debit_leaves_nothing(monkeypatch, renewal_env) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        user, subscription = await _seed(db, balance=FROM_BALANCE)
        old_end = await _end_date(db)
        real_create = renewal.create_transaction
        calls = 0

        async def fail_on_provider_row(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError('строка провайдера не записалась')
            return await real_create(*args, **kwargs)

        monkeypatch.setattr(renewal, 'create_transaction', fail_on_provider_row)

        with pytest.raises(RuntimeError):
            await _finalize(db, user, subscription, charge=FROM_BALANCE, method=PaymentMethod.CRYPTOBOT)

        assert await _rows(db) == []
        assert await _balance(db) == FROM_BALANCE
        assert await _end_date(db) == old_end
        assert renewal_env.events == []


# --- событие, уведомление админу, счёт CryptoBot ---------------------------------------------


@pytest.mark.asyncio
async def test_side_effects_and_admin_notification_carry_full_amount_once(monkeypatch, renewal_env) -> None:
    """Одно событие на продление: конкурс, конверсия и вебхуки видят полную сумму, как раньше."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, subscription = await _seed(db, balance=FROM_BALANCE)

        result = await _finalize(db, user, subscription, charge=FROM_BALANCE, method=PaymentMethod.CRYPTOBOT)

        assert len(renewal_env.events) == 1
        event = renewal_env.events[0]
        assert event['transaction_id'] == result.transaction.id
        assert event['type'] == TransactionType.SUBSCRIPTION_PAYMENT
        assert event['amount_kopeks'] == PRICE
        assert event['payment_method'] == PaymentMethod.CRYPTOBOT
        assert event['description'] == DESCRIPTION

        assert len(renewal_env.notifications) == 1
        notification = renewal_env.notifications[0]
        assert notification['transaction_id'] == result.transaction.id
        assert notification['amount_kopeks'] == PRICE
        assert notification['balance_after'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(('passed_amount', 'shown_amount'), [(PRICE, PRICE), (None, FROM_CRYPTO)])
async def test_admin_renewal_message_shows_renewal_amount(monkeypatch, passed_amount, shown_amount) -> None:
    """Уведомление о продлении показывает сумму продления; без неё — сумму строки, как раньше."""
    monkeypatch.setattr(settings, 'DEFAULT_LANGUAGE', 'ru')
    service = notifications.AdminNotificationService(SimpleNamespace(send_message=AsyncMock()))
    service.enabled = True
    service.chat_id = -100123
    service.topic_id = None
    service.ticket_topic_id = None
    service.category_topics = dict.fromkeys(notifications.NotificationCategory)
    monkeypatch.setattr(notifications, 'try_send_rich_admin_message', AsyncMock(return_value=False))
    record_event = AsyncMock(return_value=True)
    monkeypatch.setattr(service, '_record_subscription_event', record_event)
    monkeypatch.setattr(service, '_get_user_promo_group', AsyncMock(return_value=None))
    now = datetime(2026, 1, 1, tzinfo=UTC)
    user = SimpleNamespace(
        id=USER_ID,
        telegram_id=4242,
        language='ru',
        full_name='Payer',
        first_name='Payer',
        last_name=None,
        username=None,
        email=None,
        balance_kopeks=0,
    )
    subscription = SimpleNamespace(
        id=SUB_ID, end_date=now + timedelta(days=30), traffic_limit_gb=500, device_limit=2, connected_squads=[]
    )
    provider_row = SimpleNamespace(
        id=9, amount_kopeks=-FROM_CRYPTO, completed_at=now, created_at=now, payment_method=CRYPTOBOT
    )
    extra = {} if passed_amount is None else {'amount_kopeks': passed_amount}

    sent = await service.send_subscription_extension_notification(
        SimpleNamespace(scalar=AsyncMock(return_value=None), no_autoflush=nullcontext()),
        user,
        subscription,
        provider_row,
        30,
        now,
        **extra,
    )

    assert sent is True
    text = service.bot.send_message.await_args.kwargs['text']
    assert f'Сумма: {settings.format_price(shown_amount)}' in text
    assert record_event.await_args.kwargs['amount_kopeks'] == shown_amount


@pytest.mark.asyncio
async def test_cryptobot_webhook_links_invoice_to_provider_row(monkeypatch, renewal_env) -> None:
    """Полный путь вебхука: счёт CryptoBot на недостающую сумму, остальное — с баланса."""
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db, balance=FROM_BALANCE)
        descriptor = renewal.build_payment_descriptor(
            USER_ID, SUB_ID, 30, PRICE, FROM_CRYPTO, pricing_snapshot=dataclasses.asdict(_pricing())
        )
        payment = CryptoBotPayment(
            user_id=USER_ID,
            invoice_id='INV-MIXED',
            amount='0.35',
            asset='USDT',
            status='paid',
            payload=renewal.encode_payment_payload(descriptor),
        )
        db.add(payment)
        await db.commit()

        handled = await CryptoBotPaymentMixin()._process_subscription_renewal_payment(
            db, payment, descriptor, cryptobot_crud
        )
        await db.commit()

        assert handled is True
        assert await _rows(db) == [
            (SP, -FROM_BALANCE, BALANCE, f'{DESCRIPTION} (с баланса)'),
            (SP, -FROM_CRYPTO, CRYPTOBOT, DESCRIPTION),
        ]
        provider_row_id = await db.scalar(select(Transaction.id).where(Transaction.payment_method == CRYPTOBOT))
        linked = await db.scalar(select(CryptoBotPayment.transaction_id).where(CryptoBotPayment.id == payment.id))
        assert linked == provider_row_id
        assert await _balance(db) == 0
        renewal_env.receipts.assert_not_awaited()


# --- кто читает эти строки -----------------------------------------------------------------


async def _topup_then_mixed_renewal(db) -> None:
    """Баланс пополнен через YooKassa заранее, продление доплачено через CryptoBot."""
    user, subscription = await _seed(db, balance=FROM_BALANCE)
    db.add(
        Transaction(
            user_id=USER_ID,
            type=TransactionType.DEPOSIT.value,
            amount_kopeks=FROM_BALANCE,
            description='Пополнение через YooKassa',
            payment_method=PaymentMethod.YOOKASSA.value,
            is_completed=True,
            created_at=datetime.now(UTC) - timedelta(days=1),
        )
    )
    await db.commit()
    await _finalize(db, user, subscription, charge=FROM_BALANCE, method=PaymentMethod.CRYPTOBOT)


@pytest.mark.asyncio
async def test_income_counts_only_money_received_by_cryptobot(monkeypatch, renewal_env) -> None:
    """Доход: пополнение 70 ₽ + 30 ₽ через CryptoBot. Раньше было 70 + 100: доплата считалась дважды."""
    async with memory_session(monkeypatch, TABLES) as db:
        await _topup_then_mixed_renewal(db)

        stats = await get_transactions_statistics(db, datetime.now(UTC) - timedelta(days=2), datetime.now(UTC))

    assert stats['totals']['income_kopeks'] == FROM_BALANCE + FROM_CRYPTO
    assert stats['by_payment_method'][CRYPTOBOT] == {'count': 1, 'amount': FROM_CRYPTO}
    assert stats['by_payment_method'][PaymentMethod.YOOKASSA.value] == {'count': 1, 'amount': FROM_BALANCE}
    # Выручка от подписок — по-прежнему полная цена продления, расходов нет.
    assert stats['totals']['subscription_income_kopeks'] == PRICE
    assert stats['totals']['expenses_kopeks'] == 0
    assert stats['totals']['profit_kopeks'] == FROM_BALANCE + FROM_CRYPTO


@pytest.mark.asyncio
async def test_sales_dashboard_revenue_matches_real_payments(monkeypatch, renewal_env) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _topup_then_mixed_renewal(db)

        summary = await get_sales_summary(days=7, start_date=None, end_date=None, admin=None, db=db)
        sales = await get_sales_stats(days=7, start_date=None, end_date=None, admin=None, db=db)

    # Доход по шлюзам: 70 ₽ YooKassa + 30 ₽ CryptoBot (раньше 70 + 100).
    assert summary.total_revenue_kopeks == FROM_BALANCE + FROM_CRYPTO
    # Сумма продаж подписок не изменилась: обе части продления — оплата подписки.
    assert sales.total_revenue_kopeks == PRICE


@pytest.mark.asyncio
async def test_referral_ledger_sees_balance_part_of_mixed_renewal(monkeypatch, renewal_env) -> None:
    """Доплата из реферального дохода видна хронологии: свои деньги после неё к выводу не открываются."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(User(id=REFERRAL_ID, telegram_id=4141, first_name='Invited', language='ru'))
        await db.commit()
        user, subscription = await _seed(db, balance=FROM_BALANCE)
        db.add(
            ReferralEarning(
                user_id=USER_ID,
                referral_id=REFERRAL_ID,
                amount_kopeks=FROM_BALANCE,
                reason='referral_commission_topup',
                created_at=datetime.now(UTC) - timedelta(days=60),
            )
        )
        await db.commit()
        assert (await compute_referral_ledger(db, USER_ID, hold_days=0)).matured == FROM_BALANCE

        await _finalize(db, user, subscription, charge=FROM_BALANCE, method=PaymentMethod.CRYPTOBOT)
        db.add(
            Transaction(
                user_id=USER_ID,
                type=TransactionType.DEPOSIT.value,
                amount_kopeks=FROM_BALANCE,
                description='Пополнение через YooKassa',
                payment_method=PaymentMethod.YOOKASSA.value,
                is_completed=True,
                created_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
        await db.commit()

        ledger = await compute_referral_ledger(db, USER_ID, hold_days=0)

    # Реферальный доход ушёл на продление; пополнение своими деньгами выводом не становится.
    assert ledger.matured == 0
    assert ledger.spent_from_referral == FROM_BALANCE
