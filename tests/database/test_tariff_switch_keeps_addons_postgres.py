"""Смена тарифа: докупленный трафик живёт до своего срока, переходят только докупленные устройства.

Решение владельца 24.12.2026. Трафик и строки ``TrafficPurchase``, лимит подписки и остатки
учёта (managed) обязаны сходиться и на безлимитном тарифе, и после возврата с него.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.config import settings
from app.database.crud.subscription import extend_subscription, replace_subscription
from app.database.models import (
    Base,
    Subscription,
    Tariff,
    TrafficBaseGrantIntent,
    TrafficPurchase,
    Transaction,
    User,
)
from app.handlers.subscription import tariff_purchase as tp
from app.localization.texts import get_texts
from app.services.daily_subscription_service import DailySubscriptionService
from app.services.pricing_engine import PricingEngine
from app.services.tariff_switch_policy import apply_tariff_traffic_limit, tariff_switch_limits
from app.services.traffic_accounting import Allowance, TrafficAccount
from app.services.traffic_accounting_service import (
    change_managed_tariff_locked,
    lock_accounting_subscription,
    read_counters,
)
from app.services.traffic_accounting_store import initialize_account, load_account
from tests.fixtures.postgres_db import postgres_session


pytestmark = [pytest.mark.asyncio, pytest.mark.postgres]
GIB = 1024**3


def _tariff(tariff_id: int, *, traffic: int, devices: int = 1, **kwargs) -> Tariff:
    return Tariff(
        id=tariff_id,
        name=f'T{tariff_id}',
        is_active=True,
        traffic_limit_gb=traffic,
        device_limit=devices,
        period_prices=kwargs.pop('period_prices', {'30': 30000}),
        device_price_kopeks=kwargs.pop('device_price_kopeks', 3000),
        allowed_squads=['squad'],
        **kwargs,
    )


@asynccontextmanager
async def stand(dsn, monkeypatch, *, device_limit: int = 3):
    """Тариф 1 (100 ГБ) с пакетом 50 ГБ на 20 дней и истёкшим пакетом 10 ГБ; цели — 2, безлимит 3, суточный 4."""
    for name, value in {
        'SALES_MODE': 'tariffs',
        'MULTI_TARIFF_ENABLED': False,
        'ADMIN_NOTIFICATIONS_ENABLED': False,
        'TARIFF_SWITCH_UPGRADE_ENABLED': True,
        'TARIFF_SWITCH_DOWNGRADE_ENABLED': True,
        'TARIFF_SWITCH_RESET_FREE_DAYS': False,
        'RESET_TRAFFIC_ON_TARIFF_SWITCH': True,
        'MAX_DEVICES_LIMIT': 20,
    }.items():
        monkeypatch.setattr(settings, name, value)
    now = datetime.now(UTC)
    async with postgres_session(dsn, list(Base.metadata.sorted_tables)) as db:
        db.add_all(
            [
                User(id=1, telegram_id=101, language='ru', status='active', balance_kopeks=100000),
                _tariff(1, traffic=100, devices=1),
                _tariff(2, traffic=200, devices=2, period_prices={'30': 60000}),
                _tariff(3, traffic=0, devices=1),
                _tariff(4, traffic=30, devices=1, is_daily=True, daily_price_kopeks=1000, period_prices={}),
            ]
        )
        await db.flush()
        db.add(
            Subscription(
                id=10,
                user_id=1,
                tariff_id=1,
                remnawave_short_id='t-10',
                status='active',
                is_trial=False,
                start_date=now - timedelta(days=10),
                end_date=now + timedelta(days=20),
                traffic_limit_gb=160,
                purchased_traffic_gb=60,
                traffic_used_gb=5,
                device_limit=device_limit,
                connected_squads=['squad'],
            )
        )
        await db.flush()
        db.add_all(
            [
                TrafficPurchase(id=1, subscription_id=10, traffic_gb=50, expires_at=now + timedelta(days=20)),
                TrafficPurchase(id=2, subscription_id=10, traffic_gb=10, expires_at=now - timedelta(hours=1)),
            ]
        )
        await db.commit()
        yield db, now


async def _rights(db) -> tuple[int, int, list[int]]:
    sub = await db.get(Subscription, 10, populate_existing=True)
    rows = list(await db.scalars(select(TrafficPurchase.id).order_by(TrafficPurchase.id)))
    return sub.traffic_limit_gb, sub.purchased_traffic_gb, rows


async def test_unlimited_tariff_keeps_the_package_for_the_way_back(postgres_database, monkeypatch):
    # Сброс базы раньше срока пакета: расход идёт из тарифа. С MONTH это зависело бы от числа месяца.
    monkeypatch.setattr(settings, 'DEFAULT_TRAFFIC_RESET_STRATEGY', 'WEEK')
    async with stand(postgres_database, monkeypatch) as (db, _now):
        sub = await db.get(Subscription, 10)
        for tariff_id, expected in ((2, (250, 50, [1])), (3, (0, 0, [1])), (1, (150, 50, [1]))):
            tariff = await db.get(Tariff, tariff_id)
            await db.refresh(sub, ['tariff'])  # обработчики получают подписку уже с тарифом
            limits = await tariff_switch_limits(db, sub, tariff)
            sub.tariff_id = tariff_id
            await apply_tariff_traffic_limit(db, sub, tariff)
            await db.commit()

            assert await _rights(db) == expected
            # Экран подтверждения обещал ровно это.
            assert (limits.traffic_limit_gb, limits.kept_traffic_gb) == (expected[0], 50)


async def test_package_expiring_on_unlimited_leaves_no_trace(postgres_database, monkeypatch):
    async with stand(postgres_database, monkeypatch) as (db, now):
        sub = await db.get(Subscription, 10)
        sub.tariff_id = 3
        await apply_tariff_traffic_limit(db, sub, await db.get(Tariff, 3))
        package = await db.get(TrafficPurchase, 1)
        package.expires_at = now - timedelta(minutes=1)
        await db.commit()
        panel = AsyncMock()
        monkeypatch.setattr('app.services.subscription_service.SubscriptionService.update_remnawave_user', panel)

        assert await DailySubscriptionService()._reset_subscription_traffic(db, 10, [1]) == 1

        assert await _rights(db) == (0, 0, [])
        panel.assert_not_awaited()


@pytest.mark.parametrize('days_left', [20, -5])
async def test_buying_another_tariff_keeps_the_package(postgres_database, monkeypatch, days_left):
    """Живая подписка меняет тариф через extend, истёкшая — через replace."""
    async with stand(postgres_database, monkeypatch) as (db, now):
        sub = await db.get(Subscription, 10)
        sub.end_date = now + timedelta(days=days_left)
        await db.commit()
        terms = {'traffic_limit_gb': 200, 'device_limit': 2, 'connected_squads': ['squad'], 'tariff_id': 2}
        if days_left > 0:
            await extend_subscription(db, sub, 30, **terms)
        else:
            await replace_subscription(db, sub, duration_days=30, is_trial=False, **terms)

        assert await _rights(db) == (250, 50, [1])


async def test_managed_account_agrees_with_the_rows(postgres_database, monkeypatch):
    async with stand(postgres_database, monkeypatch) as (db, now):
        panel = SimpleNamespace(
            id=77,
            created_at=now - timedelta(days=10),
            traffic_limit_strategy='NO_RESET',
            user_traffic=SimpleNamespace(used_traffic_bytes=0, lifetime_used_traffic_bytes=0),
        )
        sub = await db.get(Subscription, 10)
        sub.traffic_accounting_mode = 'managed'
        state = await initialize_account(
            db,
            10,
            TrafficAccount(
                read_counters(panel).identity,
                0,
                0,
                (
                    Allowance('base:initial', 60 * GIB, now + timedelta(days=20), 100 * GIB),
                    Allowance('purchase:1', 35 * GIB, now + timedelta(days=20), 50 * GIB),
                ),
            ),
            strategy='NO_RESET',
            timezone='UTC',
            anchor=now,
            next_refresh_at=None,
        )
        state.phase = 'ready'
        state.base_budget_bytes = 100 * GIB
        await db.commit()

        async def switch(tariff_id: int, *, reset: bool):
            sub, _ = await lock_accounting_subscription(db, 10)
            tariff = await db.get(Tariff, tariff_id)
            sub.tariff_id = tariff_id
            sub.tariff = tariff
            await apply_tariff_traffic_limit(db, sub, tariff)
            await change_managed_tariff_locked(db, sub, panel, operation_key=f'step-{tariff_id}', reset_base=reset)
            await db.commit()
            account, state = await load_account(db, 10)
            left = {'base': 0, 'purchase': 0}
            for item in account.allowances:
                left[item.key.split(':')[0]] += item.remaining_bytes
            return state.phase, left['base'] // GIB, left['purchase'] // GIB

        # Израсходованные 40 ГБ базы переносятся без сброса; остаток пакета не меняется.
        assert await switch(2, reset=False) == ('ready', 160, 35)
        assert await switch(3, reset=True) == ('unlimited', 0, 35)
        # Трафик на безлимите пакет не расходует.
        panel.user_traffic.used_traffic_bytes = panel.user_traffic.lifetime_used_traffic_bytes = 500 * GIB
        assert await switch(1, reset=True) == ('ready', 100, 35)
        assert await _rights(db) == (150, 50, [1])


def _callback(data: str) -> SimpleNamespace:
    return SimpleNamespace(
        data=data, answer=AsyncMock(), bot=None, message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock())
    )


def _quiet_panel(monkeypatch):
    service = SimpleNamespace(
        create_remnawave_user=AsyncMock(return_value=object()), update_remnawave_user=AsyncMock(return_value=object())
    )
    monkeypatch.setattr(tp, 'SubscriptionService', lambda: service)
    monkeypatch.setattr(tp, 'should_create_panel_account', AsyncMock(return_value=False))
    monkeypatch.setattr(tp, 'finish_paid_sync', AsyncMock())
    monkeypatch.setattr(tp, '_reject_unavailable_checkout_squads', AsyncMock(return_value=False))
    monkeypatch.setattr(
        tp, 'AdminNotificationService', lambda bot: SimpleNamespace(send_subscription_purchase_notification=AsyncMock())
    )
    monkeypatch.setattr(tp, 'user_cart_service', AsyncMock())
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())


def _state() -> AsyncMock:
    state = AsyncMock()
    state.get_data.return_value = {'active_subscription_id': 10, 'current_tariff_id': 1, 'remaining_days': 20}
    return state


@pytest.mark.parametrize('managed', [False, True])
async def test_switch_to_daily_charges_and_shows_the_kept_devices(postgres_database, monkeypatch, managed):
    async with stand(postgres_database, monkeypatch) as (db, now):
        _quiet_panel(monkeypatch)
        user = await db.get(User, 1)
        sub = await db.get(Subscription, 10)
        if managed:
            sub.traffic_accounting_mode = 'managed'
            state = await initialize_account(
                db,
                10,
                TrafficAccount('77@x', 0, 0, (Allowance('purchase:1', 50 * GIB, now + timedelta(days=20)),)),
                strategy='NO_RESET',
                timezone='UTC',
                anchor=now,
                next_refresh_at=None,
            )
            state.phase = 'ready'
        await db.commit()
        monkeypatch.setattr(tp, '_resolve_switch_subscription', AsyncMock(return_value=(sub, 10)))

        # 2 доп. устройства по 30 ₽ в месяц — 2 ₽ в день сверх 10 ₽ тарифа.
        preview = _callback('tariff_sw_select:4')
        await tp.select_tariff_switch(preview, user, db, _state())
        shown = preview.message.edit_text.await_args.args[0]
        assert '12 ₽' in shown and '80' in shown
        assert get_texts('ru').t('TARIFF_SWITCH_DEVICES_EXTRA_PRICED').format(total=3, extra=2, price='2 ₽') in shown

        button = preview.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
        await tp.confirm_daily_tariff_switch(_callback(button), user, db, _state())

        assert await _rights(db) == (80, 50, [1])
        sub = await db.get(Subscription, 10, populate_existing=True)
        assert (sub.tariff_id, sub.device_limit, sub.daily_devices_billing_version) == (4, 3, 1)
        assert (await db.get(User, 1, populate_existing=True)).balance_kopeks == 100000 - 1200
        # Следующее суточное списание — та же сумма.
        assert PricingEngine.daily_subscription_price(sub, await db.get(Tariff, 4), None) == 1200
        intents = list(await db.scalars(select(TrafficBaseGrantIntent)))
        assert [(i.base_bytes, i.reset_base) for i in intents] == ([(30 * GIB, True)] if managed else [])


async def test_switch_with_a_new_period_charges_what_it_shows(postgres_database, monkeypatch):
    async with stand(postgres_database, monkeypatch, device_limit=4) as (db, _now):
        _quiet_panel(monkeypatch)
        user = await db.get(User, 1)
        sub = await db.get(Subscription, 10)
        monkeypatch.setattr(tp, '_resolve_switch_subscription', AsyncMock(return_value=(sub, 10)))

        # 600 ₽ за период и 2 устройства сверх двух включённых по 30 ₽.
        periods = _callback('tariff_sw_select:2')
        await tp.select_tariff_switch(periods, user, db, _state())
        markup = periods.message.edit_text.await_args.kwargs['reply_markup']
        assert '660 ₽' in markup.inline_keyboard[0][0].text

        preview = _callback('tariff_sw_period:2:30')
        await tp.select_tariff_switch_period(preview, user, db, _state())
        assert '660 ₽' in preview.message.edit_text.await_args.args[0]
        confirm = preview.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data

        await tp.confirm_tariff_switch(_callback(confirm), user, db, _state())

        sub = await db.get(Subscription, 10, populate_existing=True)
        assert (sub.tariff_id, sub.device_limit) == (2, 4)
        assert await _rights(db) == (250, 50, [1])
        assert (await db.get(User, 1, populate_existing=True)).balance_kopeks == 100000 - 66000
        payment = await db.scalar(select(Transaction.amount_kopeks))
        assert payment == -66000
