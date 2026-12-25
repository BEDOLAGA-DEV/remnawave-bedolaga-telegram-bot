"""Остановленная суточная подписка возобновляется, только когда баланса хватает на сутки.

Выборка для возобновления берёт всех с положительным балансом. Раньше цикл
сначала включал такую подписку, а списание тут же снова её выключало: при
балансе 29,55 ₽ и цене 30 ₽ это повторялось на каждом цикле планировщика.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.database.models import Base, PromoGroup, Subscription, SubscriptionStatus, Tariff, User
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)


class _SessionHandle:
    def __init__(self, db) -> None:
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *exc_info) -> bool:
        return False


def _rows(
    *, balance_kopeks: int, promo_group_id: int | None = None, paid_until_hours: int = -1, status: str = 'disabled'
) -> list:
    now = datetime.now(UTC)
    return [
        User(
            id=1,
            telegram_id=1001,
            first_name='U',
            language='ru',
            status='active',
            balance_kopeks=balance_kopeks,
            promo_group_id=promo_group_id,
        ),
        Tariff(
            id=1,
            name='Суточный',
            description='',
            is_active=True,
            is_daily=True,
            daily_price_kopeks=3000,
            traffic_limit_gb=0,
            device_limit=1,
            allowed_squads=['squad-1'],
            display_order=1,
        ),
        Subscription(
            id=10,
            remnawave_short_id='day1',
            user_id=1,
            status=status,
            is_trial=False,
            is_daily_paused=False,
            start_date=now - timedelta(days=5),
            end_date=now + timedelta(hours=paid_until_hours),
            last_daily_charge_at=now - timedelta(hours=25),
            traffic_limit_gb=0,
            device_limit=1,
            tariff_id=1,
            connected_squads=['squad-1'],
        ),
    ]


async def _run(db, monkeypatch, rows):
    import app.services.daily_subscription_service as daily_module

    monkeypatch.setattr(daily_module, 'AsyncSessionLocal', lambda: _SessionHandle(db))
    suspend = AsyncMock(wraps=daily_module.suspend_daily_subscription_insufficient_balance)
    monkeypatch.setattr(daily_module, 'suspend_daily_subscription_insufficient_balance', suspend)
    charge = AsyncMock(return_value='charged')

    db.add_all(rows)
    await db.commit()

    service = daily_module.DailySubscriptionService()
    service._bot = None
    monkeypatch.setattr(service, '_process_single_charge', charge)
    stats = await service.process_auto_resume()
    return stats, charge, await db.get(Subscription, 10)


@pytest.mark.asyncio
async def test_balance_below_daily_price_leaves_the_subscription_stopped(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        stats, charge, subscription = await _run(db, monkeypatch, _rows(balance_kopeks=2955))

    assert subscription.status == SubscriptionStatus.DISABLED.value
    charge.assert_not_awaited()
    assert stats['resumed'] == 0


@pytest.mark.asyncio
async def test_balance_covering_the_day_resumes_and_charges(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        stats, charge, subscription = await _run(db, monkeypatch, _rows(balance_kopeks=3000))

    assert subscription.status == SubscriptionStatus.ACTIVE.value
    charge.assert_awaited_once()
    assert stats['resumed'] == 1


@pytest.mark.asyncio
async def test_group_discount_counts_when_checking_the_balance(monkeypatch):
    """Цена — та же, что у списания: со скидкой группы 10 % 27 ₽ хватает."""
    rows = [
        PromoGroup(id=5, name='Свои', period_discounts={'1': 10}),
        *_rows(balance_kopeks=2700, promo_group_id=5),
    ]
    async with memory_session(monkeypatch, TABLES) as db:
        stats, charge, subscription = await _run(db, monkeypatch, rows)

    assert subscription.status == SubscriptionStatus.ACTIVE.value
    charge.assert_awaited_once()


@pytest.mark.asyncio
async def test_paid_day_still_running_resumes_without_balance(monkeypatch):
    """Оплаченные сутки ещё идут: возобновление не требует денег."""
    async with memory_session(monkeypatch, TABLES) as db:
        _stats, charge, subscription = await _run(db, monkeypatch, _rows(balance_kopeks=100, paid_until_hours=5))

    assert subscription.status == SubscriptionStatus.ACTIVE.value
    charge.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('balance_kopeks', 'status', 'charges'),
    [(2600, SubscriptionStatus.DISABLED.value, 0), (3000, SubscriptionStatus.ACTIVE.value, 1)],
)
async def test_expired_by_the_panel_sync_is_not_switched_on_without_money(monkeypatch, balance_kopeks, status, charges):
    """Синхронизация помечает остановленную подписку истёкшей: без денег она остаётся остановленной."""
    async with memory_session(monkeypatch, TABLES) as db:
        rows = _rows(balance_kopeks=balance_kopeks, status=SubscriptionStatus.EXPIRED.value)
        stats, charge, subscription = await _run(db, monkeypatch, rows)

    assert subscription.status == status
    assert charge.await_count == charges
    assert stats['recovered'] == charges
