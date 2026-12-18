"""What ``extend_subscription`` does with a row that changed while it waited for the lock.

The caller loads the subscription, decides, and only then ``extend_subscription``
takes ``FOR UPDATE`` and rereads the row. Meanwhile another transaction may have
disabled it, switched its tariff or added traffic. The reread keeps what the
caller changed itself and takes the rest from the row; a disable or a tariff
switch the caller never saw stops the extension instead of being undone.

With ``commit=False`` the best-effort cleanups run in a SAVEPOINT: a failed
statement there must not abort the caller's transaction, or PostgreSQL turns
its COMMIT into a silent ROLLBACK.

SQLite ignores ``FOR UPDATE``, so this runs on PostgreSQL.
"""

import asyncio
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text, update

from app.config import Settings, settings
from app.database.crud.subscription import SubscriptionChangedUnderLock, extend_subscription
from app.database.models import (
    Base,
    ContestAttempt,
    ContestRound,
    ContestTemplate,
    SentNotification,
    Subscription,
    SubscriptionStatus,
    Tariff,
    TrafficPurchase,
    User,
)
from app.services.contests.attempt_service import ContestAttemptService
from tests.fixtures.postgres_db import postgres_sessions, wait_for_lock_waiter


pytestmark = pytest.mark.postgres

TABLES = list(Base.metadata.sorted_tables)
SUBSCRIPTION_ID = 50
ROUND_ID = 1


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Settings, 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)
    monkeypatch.setattr('app.services.event_emitter.event_emitter.emit', AsyncMock())
    monkeypatch.setattr('app.services.subscription_service.SubscriptionService.update_remnawave_user', AsyncMock())
    monkeypatch.setattr('app.services.subscription_service.SubscriptionService.create_remnawave_user', AsyncMock())
    monkeypatch.setattr('app.services.payment.lava.shift_lava_next_charge_after_manual_extension', AsyncMock())


def _tariff(tariff_id: int, traffic_limit_gb: int) -> Tariff:
    return Tariff(
        id=tariff_id,
        name=f'T{tariff_id}',
        description='',
        is_active=True,
        traffic_limit_gb=traffic_limit_gb,
        device_limit=1,
        allowed_squads=[],
        period_prices={'30': 10000},
        display_order=tariff_id,
    )


async def _seed(
    db,
    *,
    status: str = SubscriptionStatus.ACTIVE.value,
    is_trial: bool = False,
    tariff_id: int | None = None,
    traffic_limit_gb: int = 0,
    tariffs: tuple[Tariff, ...] = (),
) -> datetime:
    now = datetime.now(UTC)
    end_date = now + timedelta(days=10)
    db.add(User(id=1, telegram_id=1001, first_name='U1', language='ru', status='active', balance_kopeks=0))
    db.add_all(tariffs)
    await db.flush()
    db.add(
        Subscription(
            id=SUBSCRIPTION_ID,
            user_id=1,
            status=status,
            is_trial=is_trial,
            start_date=now - timedelta(days=20),
            end_date=end_date,
            traffic_limit_gb=traffic_limit_gb,
            purchased_traffic_gb=0,
            device_limit=1,
            connected_squads=[],
            tariff_id=tariff_id,
            remnawave_short_id='short50',
        )
    )
    await db.commit()
    return end_date


async def _row(db) -> SimpleNamespace:
    """The committed row as plain values (a rollback would expire an ORM object)."""
    row = (
        await db.execute(
            select(
                Subscription.status,
                Subscription.is_trial,
                Subscription.end_date,
                Subscription.tariff_id,
                Subscription.traffic_limit_gb,
                Subscription.purchased_traffic_gb,
            ).where(Subscription.id == SUBSCRIPTION_ID)
        )
    ).one()
    await db.rollback()
    return SimpleNamespace(**row._asdict())


async def _while_held(holder, observer, change, operation: Awaitable):
    """Run ``operation`` while ``holder`` keeps the subscription locked; ``change`` commits once it waits."""
    await holder.execute(select(Subscription.id).where(Subscription.id == SUBSCRIPTION_ID).with_for_update())
    await change(holder)
    task = asyncio.ensure_future(operation)
    try:
        await wait_for_lock_waiter(observer)
        await holder.commit()
        return await asyncio.wait_for(asyncio.shield(task), 15)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _disable_like_a_killed_trial(holder) -> None:
    await holder.execute(
        update(Subscription)
        .where(Subscription.id == SUBSCRIPTION_ID)
        .values(status=SubscriptionStatus.DISABLED.value, is_trial=False)
    )


async def test_extension_does_not_revive_subscription_disabled_while_waiting(postgres_database) -> None:
    async with postgres_sessions(postgres_database, TABLES, count=3) as (caller, holder, observer):
        end_date = await _seed(caller, status=SubscriptionStatus.TRIAL.value, is_trial=True)
        subscription = await caller.get(Subscription, SUBSCRIPTION_ID)

        with pytest.raises(SubscriptionChangedUnderLock) as error:
            await _while_held(
                holder, observer, _disable_like_a_killed_trial, extend_subscription(caller, subscription, 7)
            )
        await caller.rollback()

        assert error.value.fields == ('status',)
        row = await _row(observer)
        assert (row.status, row.is_trial) == (SubscriptionStatus.DISABLED.value, False)
        assert row.end_date == end_date


async def test_extension_revives_subscription_the_caller_saw_disabled(postgres_database) -> None:
    async with postgres_sessions(postgres_database, TABLES, count=2) as (caller, observer):
        end_date = await _seed(caller, status=SubscriptionStatus.DISABLED.value)
        subscription = await caller.get(Subscription, SUBSCRIPTION_ID)

        await extend_subscription(caller, subscription, 7)

        row = await _row(observer)
        assert row.status == SubscriptionStatus.ACTIVE.value
        assert row.end_date - end_date == timedelta(days=7)


async def test_referral_days_skip_subscription_disabled_while_waiting(postgres_database) -> None:
    from app.services.referral_reward_service import grant_reward_days

    async with postgres_sessions(postgres_database, TABLES, count=3) as (caller, holder, observer):
        end_date = await _seed(caller)
        user = await caller.get(User, 1)

        outcome = await _while_held(
            holder,
            observer,
            _disable_like_a_killed_trial,
            grant_reward_days(caller, user, 5, None),
        )
        await caller.commit()

        assert (outcome.days, outcome.failure) == (0, 'subscription_disabled')
        row = await _row(observer)
        assert row.status == SubscriptionStatus.DISABLED.value
        assert row.end_date == end_date


async def test_contest_days_prize_skips_subscription_disabled_while_waiting(postgres_database) -> None:
    async with postgres_sessions(postgres_database, TABLES, count=3) as (player, holder, observer):
        end_date = await _seed(player)
        now = datetime.now(UTC)
        player.add(
            ContestTemplate(
                id=1,
                slug='lock_hack',
                name='Game',
                prize_type='days',
                prize_value='3',
                max_winners=1,
                is_enabled=True,
                payload={},
            )
        )
        await player.flush()
        player.add(
            ContestRound(
                id=ROUND_ID,
                template_id=1,
                starts_at=now - timedelta(hours=1),
                ends_at=now + timedelta(hours=1),
                status='active',
                payload={'total': 20, 'secret_idx': 7},
                max_winners=1,
                winners_count=0,
            )
        )
        await player.commit()

        result = await _while_held(
            holder,
            observer,
            _disable_like_a_killed_trial,
            ContestAttemptService().submit_answer(
                player, round_id=ROUND_ID, user_id=1, answer='locks_7', language='ru'
            ),
        )

        assert (result.success, result.is_winner, result.prize.error) == (True, True, 'no_subscription')
        row = await _row(observer)
        assert row.status == SubscriptionStatus.DISABLED.value
        assert row.end_date == end_date
        attempts = (await observer.scalars(select(ContestAttempt))).all()
        assert [(a.user_id, a.is_winner) for a in attempts] == [(1, True)]


async def _switch_to_limited_tariff_with_package(holder) -> None:
    await holder.execute(
        update(Subscription)
        .where(Subscription.id == SUBSCRIPTION_ID)
        .values(tariff_id=2, traffic_limit_gb=70, purchased_traffic_gb=20)
    )
    holder.add(
        TrafficPurchase(
            subscription_id=SUBSCRIPTION_ID,
            traffic_gb=20,
            expires_at=datetime.now(UTC) + timedelta(days=20),
        )
    )
    await holder.flush()


async def test_days_only_extension_follows_tariff_switched_while_waiting(postgres_database, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    async with postgres_sessions(postgres_database, TABLES, count=3) as (caller, holder, observer):
        await _seed(caller, tariff_id=1, tariffs=(_tariff(1, 0), _tariff(2, 50)))
        subscription = await caller.get(Subscription, SUBSCRIPTION_ID)
        assert subscription.tariff_id == 1

        await _while_held(
            holder, observer, _switch_to_limited_tariff_with_package, extend_subscription(caller, subscription, 7)
        )

        row = await _row(observer)
        assert row.tariff_id == 2
        assert (row.traffic_limit_gb, row.purchased_traffic_gb) == (70, 20), (
            'the traffic was rebuilt from the tariff the caller saw'
        )
        packages = (await observer.scalars(select(TrafficPurchase))).all()
        assert [p.traffic_gb for p in packages] == [20], 'the paid package was dropped'


async def test_extension_priced_against_old_tariff_is_refused(postgres_database, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    async with postgres_sessions(postgres_database, TABLES, count=3) as (caller, holder, observer):
        end_date = await _seed(caller, tariff_id=1, tariffs=(_tariff(1, 0), _tariff(2, 50)))
        subscription = await caller.get(Subscription, SUBSCRIPTION_ID)

        with pytest.raises(SubscriptionChangedUnderLock) as error:
            await _while_held(
                holder,
                observer,
                _switch_to_limited_tariff_with_package,
                extend_subscription(caller, subscription, 30, tariff_id=1, traffic_limit_gb=0),
            )
        await caller.rollback()

        assert error.value.fields == ('tariff_id',)
        row = await _row(observer)
        assert (row.tariff_id, row.traffic_limit_gb, row.purchased_traffic_gb) == (2, 70, 20)
        assert row.end_date == end_date


async def test_failed_cleanup_does_not_abort_the_callers_transaction(postgres_database) -> None:
    async with postgres_sessions(postgres_database, TABLES, count=3) as (caller, holder, observer):
        end_date = await _seed(caller)
        caller.add(SentNotification(user_id=1, subscription_id=SUBSCRIPTION_ID, notification_type='expiring'))
        await caller.commit()
        subscription = await caller.get(Subscription, SUBSCRIPTION_ID)
        # Another transaction holds the notification row: the cleanup DELETE times out.
        await holder.execute(select(SentNotification.id).with_for_update())
        await caller.execute(text("SET LOCAL lock_timeout = '300ms'"))

        await extend_subscription(caller, subscription, 3, commit=False)
        await caller.commit()
        await holder.rollback()

        row = await _row(observer)
        assert row.end_date - end_date == timedelta(days=3), 'COMMIT of an aborted transaction rolled the days back'
        notifications = (await observer.scalars(select(SentNotification))).all()
        assert len(notifications) == 1, 'only the cleanup was rolled back'


async def test_platega_charge_keeps_renewal_committed_while_waiting(postgres_database, monkeypatch) -> None:
    from app.database.crud import platega_subscription as sub_crud
    from app.services.payment.platega import PlategaPaymentMixin

    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr(PlategaPaymentMixin, '_notify_sbp_recurring', AsyncMock())
    async with postgres_sessions(postgres_database, TABLES, count=3) as (webhook, holder, observer):
        end_date = await _seed(webhook)
        await sub_crud.create_platega_subscription(
            webhook,
            user_id=1,
            subscription_id=SUBSCRIPTION_ID,
            tariff_id=None,
            interval=3,
            charge_days=30,
            amount_kopeks=19900,
            redirect_url=None,
            platega_subscription_id='ps-race',
            status='ACTIVE',
        )
        callback = {
            'Status': 'CONFIRMED',
            'Id': 'charge-race',
            'Amount': 199,
            'Currency': 'RUB',
            'PaymentMethod': 6,
            'SubscriptionId': 'ps-race',
        }

        async def renew_for_30_days(session) -> None:
            await session.execute(
                update(Subscription)
                .where(Subscription.id == SUBSCRIPTION_ID)
                .values(end_date=end_date + timedelta(days=30))
            )

        await _while_held(
            holder,
            observer,
            renew_for_30_days,
            PlategaPaymentMixin().process_platega_subscription_callback(webhook, callback),
        )

        row = await _row(observer)
        assert row.end_date - end_date == timedelta(days=60), 'the renewal +30 was overwritten by the charge'
