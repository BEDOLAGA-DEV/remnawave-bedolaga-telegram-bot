"""Рекуррентные подписки Lava: чистая логика, оформление, отмена, списания."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.database.models import (
    GraceAccessSessionModel,
    LavaSubscription,
    PromoGroup,
    Subscription,
    SubscriptionStatus,
    Tariff,
    TrafficPurchase,
    Transaction,
    User,
    UserPromoGroup,
    UserStatus,
    tariff_promo_groups,
)
from app.services import lava_recurrent as lr
from app.services.payment import lava as lava_module
from tests.fixtures.sqlite_memory import memory_session


TABLES = (
    User.__table__,
    Subscription.__table__,
    Tariff.__table__,
    TrafficPurchase.__table__,
    PromoGroup.__table__,
    UserPromoGroup.__table__,
    tariff_promo_groups,
    LavaSubscription.__table__,
    Transaction.__table__,
    GraceAccessSessionModel.__table__,
)

PRODUCT_ID = '6be21df9-0bcd-44ac-9c2c-3be7bc94decc'


@pytest.fixture(autouse=True)
def no_payhot_consent(monkeypatch):
    """Legacy Lava scenarios have no HOT Pay consent; its guards use PostgreSQL tests."""
    monkeypatch.setattr('app.services.payhot_recurrent_guard.require_no_payhot', AsyncMock())


# ---------------------------------------------------------------- pure logic


def test_order_id_roundtrip_marks_recurrent_charges():
    """Вебхук отличает списание по подписке от инвойса пополнения по префиксу."""
    order_id = lr.build_recurrent_order_id(42, 'deadbeef')
    assert lr.is_recurrent_order_id(order_id)
    # Обычный инвойс пополнения (lava{tg}_{uuid}) рекуррентным не считается
    assert not lr.is_recurrent_order_id('lava123456_abcdef')
    assert not lr.is_recurrent_order_id(None)


@pytest.mark.parametrize(
    ('product', 'expected'),
    [
        ({'periodDays': 90}, 90),
        ({'periodDays': 0, 'period': 'one_month'}, 30),
        ({'period': 'three_months'}, 90),
        ({'period': 'year'}, 365),
        # Внутрисуточные периоды схлопываются в 1 день: продлевать на 0 нельзя
        ({'period': 'one_hour'}, 1),
        ({'period': 'ten_minute'}, 1),
        (None, 30),
        ({'periodDays': 'мусор', 'period': 'six_months'}, 180),
    ],
)
def test_resolve_product_charge_days(product, expected):
    assert lr.resolve_product_charge_days(product) == expected


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('ACTIVE', 'active'),
        ('subscribed', 'active'),
        ('Canceled', 'cancelled'),
        ('unsubscribed', 'cancelled'),
        ('past-due', 'past_due'),
        ('failed', 'failed'),
        (None, None),
        ('', None),
        # Неизвестное значение возвращается как есть — reconciler на него не реагирует
        ('какой_то_новый', 'какой_то_новый'),
    ],
)
def test_normalize_remote_status(raw, expected):
    assert lr.normalize_remote_status(raw) == expected


def test_reconcile_transport_failure_does_not_bury_pending():
    """Транспортный сбой (remote_missing=False) откладывает решение."""
    assert lr.lava_reconcile_decision('PENDING', None, 999, remote_missing=False) is None
    # Провайдер достоверно не знает подписку и запись давно висит → FAILED
    assert lr.lava_reconcile_decision('PENDING', None, 31, remote_missing=True) == 'FAILED'
    # Свежий PENDING не хороним
    assert lr.lava_reconcile_decision('PENDING', None, 5, remote_missing=True) is None


def test_reconcile_status_rules():
    assert lr.lava_reconcile_decision('PENDING', 'active', 1) == 'ACTIVE'
    assert lr.lava_reconcile_decision('ACTIVE', 'cancelled', 1) == 'CANCELLED'
    assert lr.lava_reconcile_decision('ACTIVE', 'past_due', 1) == 'PAST_DUE'
    # Отменённую запись не воскрешаем и не переводим в FAILED
    assert lr.lava_reconcile_decision('CANCELLED', 'failed', 1) is None
    # Совпадающий статус — без изменений
    assert lr.lava_reconcile_decision('ACTIVE', 'active', 1) is None


# ------------------------------------------------------------------ фикстуры


async def _seed(db, *, autopay_enabled: bool = True, product_id: str | None = PRODUCT_ID):
    now = datetime.now(UTC)
    user = User(
        telegram_id=555,
        username='user555',
        first_name='User',
        status=UserStatus.ACTIVE.value,
        language='ru',
        balance_kopeks=0,
    )
    db.add(user)
    await db.commit()

    tariff = Tariff(
        name='Базовый',
        is_active=True,
        device_limit=1,
        traffic_limit_gb=0,
        period_prices={'30': 10000},
        lava_product_id=product_id,
    )
    db.add(tariff)
    await db.commit()

    subscription = Subscription(
        user_id=user.id,
        tariff_id=tariff.id,
        status=SubscriptionStatus.ACTIVE.value,
        is_trial=False,
        start_date=now - timedelta(days=1),
        end_date=now + timedelta(days=10),
        autopay_enabled=autopay_enabled,
        remnawave_short_id='shortlava',
    )
    db.add(subscription)
    await db.commit()
    return user, tariff, subscription


def _agent(monkeypatch, *, subscribe_response=None, unsubscribe=None):
    """Агент рекуррента с замоканным сетевым слоем Lava."""
    service = SimpleNamespace(
        list_recurrent_products=AsyncMock(return_value=[{'id': PRODUCT_ID, 'periodDays': 30, 'price': 100.0}]),
        create_recurrent_consumer=AsyncMock(return_value={'data': {}}),
        subscribe_recurrent=AsyncMock(
            return_value=subscribe_response
            or {'data': {'subscriptionId': 'lava-sub-1', 'url': 'https://pay.lava/x', 'amount': 100.0}}
        ),
        unsubscribe_recurrent=unsubscribe or AsyncMock(return_value={'data': {'unsubscribed': True}}),
        get_recurrent_subscription_status=AsyncMock(return_value={'data': {'status': 'active'}}),
    )
    monkeypatch.setattr(lava_module, 'lava_service', service)
    return lava_module._LavaRecurrentAgent(), service


# ------------------------------------------------------------------ оформление


async def test_enable_creates_binding_and_disables_balance_autopay(monkeypatch):
    """Рекуррент провайдера и balance-autopay взаимоисключающи."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db, autopay_enabled=True)
        agent, service = _agent(monkeypatch)

        result = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )

        assert result['lava_subscription_id'] == 'lava-sub-1'
        assert result['redirect_url'] == 'https://pay.lava/x'
        assert result['status'] == 'PENDING'
        assert subscription.autopay_enabled is False

        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']
        assert lr.is_recurrent_order_id(order_id)

        from app.database.crud import lava_subscription as sub_crud

        record = await sub_crud.get_active_lava_subscription_by_subscription(db, subscription.id)
        assert record is not None
        assert record.charge_days == 30
        assert record.amount_kopeks == 10000


async def test_enable_is_idempotent_and_restores_mutual_exclusion(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)

        first = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )
        # Balance-autopay успели включить обратно — повтор обязан снова его снять
        subscription.autopay_enabled = True
        await db.commit()

        second = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )

        assert second['local_id'] == first['local_id']
        assert subscription.autopay_enabled is False
        # Повторного обращения к Lava не было
        assert service.subscribe_recurrent.await_count == 1


async def test_enable_without_product_id_is_rejected(monkeypatch):
    """У тарифа нет продукта Lava — понятная ошибка, а не молчаливый успех."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db, product_id=None)
        agent, service = _agent(monkeypatch)

        with pytest.raises(ValueError, match='продукт Lava'):
            await agent.create_lava_recurrent_subscription(
                db, user_id=user.id, subscription=subscription, tariff=tariff
            )
        service.subscribe_recurrent.assert_not_awaited()


async def test_enable_rejects_zero_price_product(monkeypatch):
    """Продукт без цены дал бы пустые регулярные «списания»."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, _ = _agent(
            monkeypatch,
            subscribe_response={'data': {'subscriptionId': 'lava-sub-1', 'url': 'u', 'amount': 0}},
        )
        # и продукт тоже без цены
        lava_module.lava_service.list_recurrent_products = AsyncMock(
            return_value=[{'id': PRODUCT_ID, 'periodDays': 30, 'price': 0}]
        )

        with pytest.raises(ValueError, match='цены'):
            await agent.create_lava_recurrent_subscription(
                db, user_id=user.id, subscription=subscription, tariff=tariff
            )


# --------------------------------------------------------------------- отмена


async def test_cancel_marks_local_even_when_provider_fails(monkeypatch):
    """Недоступность Lava не должна блокировать отмену навсегда."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, _ = _agent(monkeypatch, unsubscribe=AsyncMock(side_effect=RuntimeError('network')))

        created = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )
        ok = await agent.cancel_lava_recurrent_subscription(db, local_id=created['local_id'])

        assert ok is True
        from app.database.crud import lava_subscription as sub_crud

        record = await sub_crud.get_lava_subscription_by_id(db, created['local_id'])
        assert record.status == 'CANCELLED'
        # Повторная отмена идемпотентна
        assert await agent.cancel_lava_recurrent_subscription(db, local_id=created['local_id']) is True


# ------------------------------------------------------------------- списания


def _charge(order_id: str, invoice_id: str, status: str = 'success') -> dict:
    return {'order_id': order_id, 'invoice_id': invoice_id, 'status': status}


async def test_charge_extends_subscription_without_touching_balance(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)

        created = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']
        end_before = subscription.end_date
        balance_before = user.balance_kopeks

        assert await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-1')) is True

        await db.refresh(subscription)
        await db.refresh(user)
        assert subscription.end_date > end_before
        # Продление — не начисление на баланс
        assert user.balance_kopeks == balance_before

        from app.database.crud import lava_subscription as sub_crud

        record = await sub_crud.get_lava_subscription_by_id(db, created['local_id'])
        assert record.status == 'ACTIVE'
        assert record.charges_success == 1
        assert record.last_charge_external_id == 'inv-1'


async def test_repeated_charge_callback_does_not_extend_twice(monkeypatch):
    """Ретрай вебхука Lava (до 5 раз) не должен продлевать дважды."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)

        await agent.create_lava_recurrent_subscription(db, user_id=user.id, subscription=subscription, tariff=tariff)
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']

        await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-1'))
        await db.refresh(subscription)
        end_after_first = subscription.end_date

        await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-1'))
        await db.refresh(subscription)

        assert subscription.end_date == end_after_first


async def test_late_redelivery_of_older_charge_is_ignored(monkeypatch):
    """last_charge_external_id хранит только последний id — сверяемся с транзакциями."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)

        await agent.create_lava_recurrent_subscription(db, user_id=user.id, subscription=subscription, tariff=tariff)
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']

        await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-1'))
        await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-2'))
        await db.refresh(subscription)
        end_after_two = subscription.end_date

        # Поздний ределивери ПЕРВОГО списания
        await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-1'))
        await db.refresh(subscription)

        assert subscription.end_date == end_after_two


async def test_success_without_invoice_id_does_not_extend(monkeypatch):
    """Без invoice_id идемпотентность не работает — продлевать нельзя."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)

        await agent.create_lava_recurrent_subscription(db, user_id=user.id, subscription=subscription, tariff=tariff)
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']
        end_before = subscription.end_date

        ok = await agent.process_lava_subscription_callback(
            db, {'order_id': order_id, 'status': 'success', 'invoice_id': None}
        )

        await db.refresh(subscription)
        assert ok is False
        assert subscription.end_date == end_before


async def test_charge_on_locally_cancelled_record_extends_but_keeps_cancelled(monkeypatch):
    """Деньги взяты — продлеваем честно, но отмену пользователя не стираем."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        unsubscribe = AsyncMock(return_value={'data': {'unsubscribed': True}})
        agent, service = _agent(monkeypatch, unsubscribe=unsubscribe)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)

        created = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']
        await agent.cancel_lava_recurrent_subscription(db, local_id=created['local_id'])
        end_before = subscription.end_date
        unsubscribe.reset_mock()

        await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-late'))

        await db.refresh(subscription)
        from app.database.crud import lava_subscription as sub_crud

        record = await sub_crud.get_lava_subscription_by_id(db, created['local_id'])
        assert subscription.end_date > end_before  # продлили
        assert record.status == 'CANCELLED'  # но не воскресили
        unsubscribe.assert_awaited()  # и повторили удалённую отмену


async def test_failed_charge_moves_record_to_past_due(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)

        created = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']

        assert await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-x', 'failed')) is True

        from app.database.crud import lava_subscription as sub_crud

        record = await sub_crud.get_lava_subscription_by_id(db, created['local_id'])
        assert record.status == 'PAST_DUE'
        assert record.charges_failed == 1


async def test_callback_for_unknown_order_is_reported(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        agent, _ = _agent(monkeypatch)

        assert await agent.process_lava_subscription_callback(db, _charge('lavarec999_nope', 'inv-1')) is False


async def test_enabling_lava_cancels_live_platega_binding(monkeypatch):
    """Два push-провайдера на одной подписке списывали бы дважды за цикл."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, _ = _agent(monkeypatch)

        cancelled: list[int] = []

        async def fake_cancel_platega(db_, subscription_id, *, commit: bool = True):
            cancelled.append(subscription_id)

        import app.services.payment.platega as platega_module

        monkeypatch.setattr(platega_module, 'cancel_platega_recurring_for_subscription_safe', fake_cancel_platega)

        await agent.create_lava_recurrent_subscription(db, user_id=user.id, subscription=subscription, tariff=tariff)

        assert cancelled == [subscription.id]
        # И balance-autopay тоже снят
        assert subscription.autopay_enabled is False


async def test_manual_extension_shifts_next_charge(monkeypatch):
    """Ручное продление при живой привязке двигает автосписание Lava."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        offset = AsyncMock(return_value={'data': {'next_pay_time': '2026-09-01'}})
        service.offset_recurrent_next_pay_time = offset

        created = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )

        from app.database.crud import lava_subscription as sub_crud
        from app.services.payment.lava import shift_lava_next_charge_after_manual_extension

        record = await sub_crud.get_lava_subscription_by_id(db, created['local_id'])

        # PENDING (первый счёт ещё не оплачен) — двигать нечего
        await shift_lava_next_charge_after_manual_extension(db, subscription.id, 30)
        offset.assert_not_awaited()

        await sub_crud.update_lava_subscription(db, record, status='ACTIVE')
        await shift_lava_next_charge_after_manual_extension(db, subscription.id, 30)

        offset.assert_awaited_once()
        assert offset.await_args.kwargs['days'] == 30

        # Нулевое/отрицательное продление ничего не двигает
        offset.reset_mock()
        await shift_lava_next_charge_after_manual_extension(db, subscription.id, 0)
        offset.assert_not_awaited()


async def test_shift_next_charge_swallows_provider_errors(monkeypatch):
    """Продление уже закоммичено — сбой Lava не должен всплывать."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        service.offset_recurrent_next_pay_time = AsyncMock(side_effect=RuntimeError('network'))

        created = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )
        from app.database.crud import lava_subscription as sub_crud
        from app.services.payment.lava import shift_lava_next_charge_after_manual_extension

        record = await sub_crud.get_lava_subscription_by_id(db, created['local_id'])
        await sub_crud.update_lava_subscription(db, record, status='ACTIVE')

        await shift_lava_next_charge_after_manual_extension(db, subscription.id, 30)  # не бросает


# ------------------------------------------------- фиксы адверсариального ревью


async def test_zero_price_product_rejected_before_remote_subscribe(monkeypatch):
    """Вся валидация — ДО subscribe: иначе остаётся живая привязка без локальной
    записи, которая списывает вечно и которую нечем отменить."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        service.list_recurrent_products = AsyncMock(return_value=[{'id': PRODUCT_ID, 'periodDays': 30, 'price': 0}])

        with pytest.raises(ValueError, match='цены'):
            await agent.create_lava_recurrent_subscription(
                db, user_id=user.id, subscription=subscription, tariff=tariff
            )

        service.subscribe_recurrent.assert_not_awaited()


async def test_unavailable_product_list_does_not_guess_cadence(monkeypatch):
    """Догадка «30 дней» навсегда исказила бы каденс годового продукта."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        service.list_recurrent_products = AsyncMock(side_effect=RuntimeError('5xx'))

        with pytest.raises(ValueError, match='недоступен'):
            await agent.create_lava_recurrent_subscription(
                db, user_id=user.id, subscription=subscription, tariff=tariff
            )
        service.subscribe_recurrent.assert_not_awaited()


async def test_subscribe_without_subscription_id_is_cancelled_and_raises(monkeypatch):
    """Без subscriptionId отключаются обе страховки — отменяем по orderId."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        unsubscribe = AsyncMock(return_value={'data': {'unsubscribed': True}})
        agent, service = _agent(
            monkeypatch,
            subscribe_response={'data': {'url': 'https://pay.lava/x', 'amount': 100.0}},
            unsubscribe=unsubscribe,
        )

        with pytest.raises(RuntimeError, match='subscriptionId'):
            await agent.create_lava_recurrent_subscription(
                db, user_id=user.id, subscription=subscription, tariff=tariff
            )

        assert unsubscribe.await_args.kwargs['order_id'] is not None


async def test_failed_charge_does_not_resurrect_cancelled_binding(monkeypatch):
    """Протухший счёт по отменённой привязке не должен стирать отмену."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)

        created = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']
        await agent.cancel_lava_recurrent_subscription(db, local_id=created['local_id'])

        await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-exp', 'expired'))

        from app.database.crud import lava_subscription as sub_crud

        record = await sub_crud.get_lava_subscription_by_id(db, created['local_id'])
        assert record.status == 'CANCELLED'
        assert record.charges_failed == 1


async def test_successful_charge_sets_next_charge_at(monkeypatch):
    """Без этого колонка и строка «следующее списание» в кабинете мертвы."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)

        created = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']
        await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-1'))

        from app.database.crud import lava_subscription as sub_crud

        record = await sub_crud.get_lava_subscription_by_id(db, created['local_id'])
        assert record.next_charge_at is not None
        delta_days = (record.next_charge_at - record.last_charge_at).days
        assert delta_days == record.charge_days


async def test_charge_for_deleted_subscription_stops_further_charges(monkeypatch):
    """Продлевать нечего и ретраев не будет — единственное полезное действие:
    остановить дальнейшие списания."""
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        unsubscribe = AsyncMock(return_value={'data': {'unsubscribed': True}})
        agent, service = _agent(monkeypatch, unsubscribe=unsubscribe)

        created = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']

        # Подписка исчезла (удалена админом), запись рекуррента осталась
        from app.database.crud import lava_subscription as sub_crud

        record = await sub_crud.get_lava_subscription_by_id(db, created['local_id'])
        await sub_crud.update_lava_subscription(db, record, subscription_id=999999)
        unsubscribe.reset_mock()

        ok = await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-orphan'))

        assert ok is False
        unsubscribe.assert_awaited()
        refreshed = await sub_crud.get_lava_subscription_by_id(db, created['local_id'])
        assert refreshed.status == 'CANCELLED'


def test_real_lava_status_values_are_normalized():
    """Фактические значения Lava — activated/deactivated (примеры из спеки)."""
    assert lr.normalize_remote_status('activated') == 'active'
    assert lr.normalize_remote_status('deactivated') == 'cancelled'
    # И решения reconciler'а на них срабатывают
    assert lr.lava_reconcile_decision('PENDING', lr.normalize_remote_status('activated'), 1) == 'ACTIVE'
    assert lr.lava_reconcile_decision('ACTIVE', lr.normalize_remote_status('deactivated'), 1) == 'CANCELLED'


async def test_purchase_rejects_trial_and_foreign_tariff(monkeypatch):
    """Привязкой нельзя конвертировать триал и оплачивать чужой тариф."""
    from app.services.payment.lava import purchase_tariff_with_lava_recurring

    monkeypatch.setattr(type(settings), 'is_lava_recurrent_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)

    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        _agent(monkeypatch)

        from app.database.crud import subscription as sub_module

        monkeypatch.setattr(sub_module, 'get_subscription_by_user_and_tariff', AsyncMock(return_value=subscription))

        subscription.is_trial = True
        await db.commit()
        with pytest.raises(ValueError, match='триальной'):
            await purchase_tariff_with_lava_recurring(db, user=user, tariff=tariff)

        subscription.is_trial = False
        subscription.status = 'disabled'
        await db.commit()
        with pytest.raises(ValueError, match='недоступно'):
            await purchase_tariff_with_lava_recurring(db, user=user, tariff=tariff)


async def test_charge_returns_a_zeroed_tariff_subscription_to_the_tariff_limit(monkeypatch):
    """Продление Lava идёт мимо extend_subscription — условия тарифа обязаны примениться и здесь.

    Подписка, которой прежняя ошибка продления выдала безлимит (ноль в базе при
    тарифе с лимитом), на рекуррентном списании возвращается к лимиту тарифа.
    """
    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        tariff.traffic_limit_gb = 50
        subscription.traffic_limit_gb = 0
        await db.commit()
        agent, service = _agent(monkeypatch)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)

        await agent.create_lava_recurrent_subscription(db, user_id=user.id, subscription=subscription, tariff=tariff)
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']

        assert await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-heal')) is True

        await db.refresh(subscription)
        assert subscription.traffic_limit_gb == 50


async def test_signed_webhook_lifecycle_and_invoice_ledger_are_separate(monkeypatch):
    """TG-096: activated is lifecycle; only a confirmed invoice grants paid days.

    Official SDK README documents type=4 as lifecycle, type=1 success is
    demonstrated in its WebhookTest. No invoice is invented for activation.
    Exercise the mounted HTTP route, signature, dispatch, real CRUD and ledger.
    """
    import hashlib
    import hmac
    import json

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select

    from app.database.crud import transaction as transaction_crud
    from app.services.subscription_service import SubscriptionService
    from app.webserver import payments

    # Isolate network/notifications; retain payment validation, locks and ledger.
    monkeypatch.setattr(SubscriptionService, 'update_remnawave_user', AsyncMock())
    monkeypatch.setattr(transaction_crud, 'emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr(lava_module.LavaPaymentMixin, '_notify_lava_recurring', AsyncMock())
    for name in dir(type(settings)):
        if name.startswith('is_') and name.endswith('_configured'):
            monkeypatch.setattr(type(settings), name, lambda self: False)
    monkeypatch.setattr(type(settings), 'is_lava_configured', lambda self: True)
    monkeypatch.setattr(settings, 'LAVA_WEBHOOK_SECRET', 'synthetic-webhook-secret')
    monkeypatch.setattr(settings, 'LAVA_WEBHOOK_PATH', '/lava-webhook')
    monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)

    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        created = await agent.create_lava_recurrent_subscription(
            db, user_id=user.id, subscription=subscription, tariff=tariff
        )
        record = await db.get(LavaSubscription, created['local_id'])
        order_id = record.order_id
        await db.refresh(subscription)
        original_end = subscription.end_date

        async def get_db():
            yield db

        monkeypatch.setattr(payments, 'get_db', get_db)
        application = FastAPI()
        application.include_router(payments.create_payment_router(SimpleNamespace(), agent))
        async with AsyncClient(transport=ASGITransport(app=application), base_url='https://bot.example') as client:

            async def send(payload, *, valid_signature=True):
                body = json.dumps(payload).encode()
                signature = hmac.new(b'synthetic-webhook-secret', body, hashlib.sha256).hexdigest()
                response = await client.post(
                    '/lava-webhook',
                    content=body,
                    headers={'Authorization': signature if valid_signature else 'invalid-signature'},
                )
                assert response.status_code == (200 if valid_signature else 400)
                await db.refresh(subscription)
                await db.refresh(record)
                await db.refresh(user)

            activation = {'type': 4, 'status': 'activated', 'order_id': order_id}
            charge = {
                'type': 1,
                'invoice_id': 'masked-charge-1',
                'status': 'success',
                'order_id': order_id,
                'amount': '100.00',
                'credited': '97.00',
                'pay_time': '2026-10-24 12:00:00',
                'pay_service': 'card',
                'payer_details': None,
                'custom_fields': None,
            }
            await send(activation)
            await send(activation)
            # Even an invoice-shaped lifecycle event is not payment evidence.
            await send({**charge, **activation})
            await send(charge, valid_signature=False)
            await send({**charge, 'invoice_id': None})
            assert subscription.end_date == original_end
            assert record.charges_success == 0
            assert list((await db.scalars(select(Transaction))).all()) == []

            await send(charge)
            await send(charge)
            await send(activation)
            assert subscription.end_date == original_end + timedelta(days=30)
            assert record.status == 'ACTIVE'
            assert record.charges_success == 1
            rows = list((await db.scalars(select(Transaction))).all())
            assert [(row.external_id, row.amount_kopeks) for row in rows] == [('masked-charge-1', -10000)]

            # A later charge has its own invoice and may have a changed price.
            await send({**charge, 'invoice_id': 'masked-charge-2', 'amount': '125.00'})
            await send(charge)  # late redelivery must consult the entire ledger
            assert subscription.end_date == original_end + timedelta(days=60)
            assert record.charges_success == 2
            assert record.amount_kopeks == 12500
            rows = list((await db.scalars(select(Transaction).order_by(Transaction.id))).all())
            assert [(row.external_id, row.amount_kopeks) for row in rows] == [
                ('masked-charge-1', -10000),
                ('masked-charge-2', -12500),
            ]

            await agent.cancel_lava_recurrent_subscription(db, local_id=record.id)
            await send(activation)
            await send({**charge, 'invoice_id': 'masked-charge-3'})
            await send({**charge, 'invoice_id': 'masked-charge-3'})
            assert record.status == 'CANCELLED'
            assert record.charges_success == 3
            assert subscription.end_date == original_end + timedelta(days=90)
            assert user.balance_kopeks == 0
            rows = list((await db.scalars(select(Transaction).order_by(Transaction.id))).all())
            assert [(row.external_id, row.amount_kopeks) for row in rows] == [
                ('masked-charge-1', -10000),
                ('masked-charge-2', -12500),
                ('masked-charge-3', -10000),
            ]


@pytest.mark.parametrize('reset_base', [True, False])
@pytest.mark.parametrize('phase', ['ready', 'suspended'])
async def test_managed_charge_persists_base_intent_even_if_panel_delivery_fails(monkeypatch, reset_base, phase):
    from sqlalchemy import select

    from app.database.models import Base, TrafficBaseGrantIntent
    from app.services.traffic_accounting import TrafficAccount
    from app.services.traffic_accounting_store import initialize_account

    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', reset_base)
        await agent.create_lava_recurrent_subscription(db, user_id=user.id, subscription=subscription, tariff=tariff)
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']
        now = datetime.now(UTC)
        state = await initialize_account(
            db,
            subscription.id,
            TrafficAccount('1@local-test', 0, 0, ()),
            strategy='MONTH',
            timezone='UTC',
            anchor=now,
            next_refresh_at=None,
        )
        state.phase = phase
        subscription.traffic_accounting_mode = 'managed'
        await db.commit()
        monkeypatch.setattr(
            'app.services.subscription_service.SubscriptionService.update_remnawave_user',
            AsyncMock(side_effect=TimeoutError('local panel failure')),
        )
        assert await agent.process_lava_subscription_callback(db, _charge(order_id, 'managed-charge')) is True
        intents = list((await db.scalars(select(TrafficBaseGrantIntent))).all())
        assert len(intents) == 1
        assert intents[0].state == 'pending'
        assert intents[0].reset_base is reset_base
        assert intents[0].base_bytes == tariff.traffic_limit_gb * 1024**3
        assert intents[0].operation_key.startswith('lava:payment:')
        assert await agent.process_lava_subscription_callback(db, _charge(order_id, 'managed-charge')) is True
        assert len(list((await db.scalars(select(TrafficBaseGrantIntent))).all())) == 1


async def test_first_charge_and_auto_charges_are_labelled_for_raffles(monkeypatch):
    """Первое списание подписки — платёж пользователя, следующие — автосписания (count_recurrent_payments)."""
    from sqlalchemy import select

    from app.services.raffle.classifier import LAVA_FIRST_CHARGE_DESCRIPTION, LAVA_RECURRENT_DESCRIPTION

    async with memory_session(monkeypatch, TABLES) as db:
        user, tariff, subscription = await _seed(db)
        agent, service = _agent(monkeypatch)
        monkeypatch.setattr(settings, 'RESET_TRAFFIC_ON_PAYMENT', False)
        await agent.create_lava_recurrent_subscription(db, user_id=user.id, subscription=subscription, tariff=tariff)
        order_id = service.subscribe_recurrent.await_args.kwargs['order_id']
        await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-1'))
        await agent.process_lava_subscription_callback(db, _charge(order_id, 'inv-2'))
        rows = dict(
            (
                await db.execute(
                    select(Transaction.external_id, Transaction.description).where(
                        Transaction.external_id.in_(('inv-1', 'inv-2'))
                    )
                )
            ).all()
        )
    assert rows == {'inv-1': LAVA_FIRST_CHARGE_DESCRIPTION, 'inv-2': LAVA_RECURRENT_DESCRIPTION}
