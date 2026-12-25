from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import TransactionType, User
from app.localization.texts import get_texts
from app.services.subscription_auto_purchase_service import auto_purchase_saved_cart_after_topup
from app.services.subscription_purchase_service import (
    PurchaseDevicesConfig,
    PurchaseOptionsContext,
    PurchasePeriodConfig,
    PurchasePricingResult,
    PurchaseSelection,
    PurchaseServersConfig,
    PurchaseTrafficConfig,
)


@pytest.fixture(autouse=True)
def _grant_cart_topup_intent(monkeypatch):
    """Эти тесты моделируют «пользователь пополнил баланс ради сохранённой корзины»,
    поэтому метку свежего намерения (cart_topup_intent) считаем выставленной.

    Тихая авто-покупка после пополнения теперь срабатывает только при наличии этой
    метки; тест, проверяющий ПРОПУСК без намерения, переопределяет фикстуру явно.
    """
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.has_topup_intent',
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.clear_topup_intent',
        AsyncMock(),
    )
    # Race guard (cart_sub_id path) also probes recent transactions when
    # updated_at is fresh; empty list means no SUBSCRIPTION_PAYMENT confirmation,
    # so traffic-only updated_at bumps do not block the tests.
    monkeypatch.setattr(
        'app.database.crud.transaction.get_user_transactions',
        AsyncMock(return_value=[]),
    )


class DummyTexts:
    def t(self, key: str, default: str | None = None):
        return get_texts('ru').t(key, default)

    def format_price(self, value: int) -> str:
        return f'{value / 100:.0f} ₽'


async def test_auto_purchase_saved_cart_after_topup_success(monkeypatch):
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)

    user = MagicMock(spec=User)
    user.restriction_subscription = False
    user.id = 42
    user.telegram_id = 4242
    user.balance_kopeks = 200_000
    user.language = 'ru'
    user.subscription = None
    user.get_primary_promo_group = MagicMock(return_value=None)

    cart_data = {
        'period_days': 30,
        'countries': ['ru'],
        'traffic_gb': 0,
        'devices': 1,
    }

    traffic_config = PurchaseTrafficConfig(
        selectable=False,
        mode='fixed',
        options=[],
        default_value=0,
        current_value=0,
    )
    servers_config = PurchaseServersConfig(
        options=[],
        min_selectable=0,
        max_selectable=0,
        default_selection=['ru'],
    )
    devices_config = PurchaseDevicesConfig(
        minimum=1,
        maximum=5,
        default=1,
        current=1,
        price_per_device=0,
        discounted_price_per_device=0,
        price_label='0 ₽',
    )

    period_config = PurchasePeriodConfig(
        id='days:30',
        days=30,
        months=1,
        label='30 дней',
        base_price=100_000,
        base_price_label='1000 ₽',
        base_price_original=100_000,
        base_price_original_label=None,
        discount_percent=0,
        per_month_price=100_000,
        per_month_price_label='1000 ₽',
        traffic=traffic_config,
        servers=servers_config,
        devices=devices_config,
    )

    context = PurchaseOptionsContext(
        user=user,
        subscription=None,
        currency='RUB',
        balance_kopeks=user.balance_kopeks,
        periods=[period_config],
        default_period=period_config,
        period_map={'days:30': period_config},
        server_uuid_to_id={'ru': 1},
        payload={},
    )

    base_pricing = PurchasePricingResult(
        selection=PurchaseSelection(
            period=period_config,
            traffic_value=0,
            servers=['ru'],
            devices=1,
        ),
        server_ids=[1],
        server_prices_for_period=[100_000],
        base_original_total=100_000,
        discounted_total=100_000,
        promo_discount_value=0,
        promo_discount_percent=0,
        final_total=100_000,
        months=1,
        details={'servers_individual_prices': [100_000]},
    )

    class DummyMiniAppService:
        async def build_options(self, db, user):
            return context

        async def calculate_pricing(self, db, ctx, selection):
            return PurchasePricingResult(
                selection=selection,
                server_ids=base_pricing.server_ids,
                server_prices_for_period=base_pricing.server_prices_for_period,
                base_original_total=base_pricing.base_original_total,
                discounted_total=base_pricing.discounted_total,
                promo_discount_value=base_pricing.promo_discount_value,
                promo_discount_percent=base_pricing.promo_discount_percent,
                final_total=base_pricing.final_total,
                months=base_pricing.months,
                details=base_pricing.details,
            )

        async def submit_purchase(self, db, prepared_context, pricing):
            return {
                'subscription': MagicMock(),
                'transaction': MagicMock(),
                'was_trial_conversion': False,
                'message': '🎉 Subscription purchased',
            }

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.MiniAppSubscriptionPurchaseService',
        DummyMiniAppService,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    delete_cart_mock = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_processed_cart',
        delete_cart_mock,
    )
    clear_draft_mock = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        clear_draft_mock,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_purchase_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )
    # Лочим пользователя для расчёта цены (новый сид вместо устаревшего get_user_by_id)
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Избегаем обращения к фейковому Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    bot = AsyncMock()
    db_session = AsyncMock(spec=AsyncSession)

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    assert result is True
    delete_cart_mock.assert_awaited_once_with(user.id, cart_data)
    clear_draft_mock.assert_awaited_once_with(user.id)
    bot.send_message.assert_awaited()
    admin_service_mock.send_subscription_purchase_notification.assert_awaited()


async def test_auto_purchase_saved_cart_after_topup_extension(monkeypatch):
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    # Классический режим: продление подписки без тарифа не блокируется tariffs-гардом
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    subscription = MagicMock()
    subscription.id = 99
    subscription.is_trial = False
    subscription.status = 'active'
    subscription.end_date = datetime.now(UTC)
    subscription.updated_at = None  # обходим 60-секундный race-guard
    subscription.tariff_id = None
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 100
    subscription.purchased_traffic_gb = 0
    subscription.connected_squads = ['squad-a']

    user = MagicMock(spec=User)
    user.restriction_subscription = False
    user.id = 7
    user.telegram_id = 7007
    user.balance_kopeks = 200_000
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 25
    user.promo_offer_discount_source = 'offer-7'
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 30,
        'total_price': 31_000,
        'description': 'Продление подписки на 30 дней',
        'device_limit': 2,
        'traffic_limit_gb': 500,
        'squad_uuid': 'squad-b',
        'consume_promo_offer': True,
    }

    subtract_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    async def extend_stub(db, current_subscription, days, **kwargs):
        current_subscription.end_date = current_subscription.end_date + timedelta(days=days)
        return current_subscription

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.extend_subscription',
        extend_stub,
    )

    create_transaction_mock = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.create_transaction',
        create_transaction_mock,
    )

    service_mock = MagicMock()
    service_mock.update_remnawave_user = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.SubscriptionService',
        lambda: service_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    # Корзина продления привязана к подписке -> удаляется per-subscription ключ
    delete_cart_mock = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_processed_cart',
        delete_cart_mock,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_global_cart_only',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_user_cart',
        AsyncMock(),
    )
    clear_draft_mock = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        clear_draft_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    # Продление форматирует новую дату окончания
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt) if dt else '',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    # Продление теперь уведомляет админов через with_admin_notification_service
    # (отдельный модуль). Подменяем его, чтобы обработчик отработал на нашем мок-сервисе.
    async def fake_with_admin(handler):
        await handler(admin_service_mock)

    monkeypatch.setattr(
        'app.services.subscription_renewal_service.with_admin_notification_service',
        fake_with_admin,
    )

    # Мок для get_subscription_by_user_id
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    # Подписка ищется по id для гардов DISABLED/race и для контекста продления
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    # Лочим пользователя перед свежим расчётом цены
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Свежий расчёт продления через PricingEngine (вместо устаревшей цены из корзины)
    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 31_000
    fresh_pricing.original_total = 31_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    # Активный промо-оффер -> consume_promo_offer=True исходит из состояния промо.
    # Патчим в исходном модуле, т.к. внутри _prepare_auto_extend_context импорт ленивый.
    monkeypatch.setattr(
        'app.utils.promo_offer.get_user_active_promo_discount_percent',
        lambda _user: 25,
    )
    # Избегаем фейкового Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    bot = AsyncMock()
    db_session = AsyncMock(spec=AsyncSession)
    db_session.scalar.return_value = subscription

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    assert result is True
    subtract_mock.assert_awaited_once_with(
        db_session,
        user,
        31_000,
        cart_data['description'],
        consume_promo_offer=True,
        mark_as_paid_subscription=True,
        commit=False,
    )
    assert subscription.device_limit == 2
    assert subscription.traffic_limit_gb == 500
    assert 'squad-b' in subscription.connected_squads
    delete_cart_mock.assert_awaited_once_with(user.id, cart_data)
    clear_draft_mock.assert_awaited_once_with(user.id)
    admin_service_mock.send_subscription_extension_notification.assert_awaited()
    bot.send_message.assert_awaited()
    service_mock.update_remnawave_user.assert_awaited()
    create_transaction_mock.assert_awaited()


def _prepare_extend_race_guard_scenario(monkeypatch, *, recent_transactions: list):
    """Общий сетап продления с свежим updated_at для тестов race-guard."""
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    subscription = MagicMock()
    subscription.id = 82
    subscription.is_trial = False
    subscription.status = 'active'
    subscription.end_date = datetime.now(UTC) + timedelta(days=5)
    subscription.updated_at = datetime.now(UTC) - timedelta(seconds=10)  # свежий updated_at
    subscription.tariff_id = None
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 100
    subscription.connected_squads = ['squad-a']

    user = MagicMock(spec=User)
    user.restriction_subscription = False
    user.id = 820
    user.telegram_id = 820820
    user.balance_kopeks = 200_000
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 0
    user.promo_offer_discount_source = None
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 90,
        'total_price': 50_000,
        'description': 'Продление подписки на 90 дней',
    }

    # Переопределяем autouse-фикстуру: нужны конкретные транзакции, не []
    monkeypatch.setattr(
        'app.database.crud.transaction.get_user_transactions',
        AsyncMock(return_value=recent_transactions),
    )

    subtract_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    async def extend_stub(db, current_subscription, days, **kwargs):
        current_subscription.end_date = current_subscription.end_date + timedelta(days=days)
        return current_subscription

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.extend_subscription',
        extend_stub,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.create_transaction',
        AsyncMock(return_value=MagicMock()),
    )

    service_mock = MagicMock()
    service_mock.update_remnawave_user = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.SubscriptionService',
        lambda: service_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_subscription_cart',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_global_cart_only',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_user_cart',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt) if dt else '',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    async def fake_with_admin(handler):
        await handler(admin_service_mock)

    monkeypatch.setattr(
        'app.services.subscription_renewal_service.with_admin_notification_service',
        fake_with_admin,
    )
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )

    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 50_000
    fresh_pricing.original_total = 50_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    monkeypatch.setattr(
        'app.utils.promo_offer.get_user_active_promo_discount_percent',
        lambda _user: 0,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    return user, subscription, subtract_mock


async def test_race_guard_fresh_updated_at_without_subscription_payment_allows_purchase(monkeypatch):
    """Свежий updated_at без SUBSCRIPTION_PAYMENT (только deposit) не блокирует автопокупку."""
    deposit = MagicMock()
    deposit.type = TransactionType.DEPOSIT.value
    deposit.created_at = datetime.now(UTC) - timedelta(seconds=5)

    user, _subscription, subtract_mock = _prepare_extend_race_guard_scenario(
        monkeypatch,
        recent_transactions=[deposit],
    )

    result = await auto_purchase_saved_cart_after_topup(
        AsyncMock(spec=AsyncSession, scalar=AsyncMock(return_value=_subscription)),
        user,
        bot=AsyncMock(),
    )

    assert result is True
    subtract_mock.assert_awaited()


async def test_race_guard_fresh_updated_at_with_subscription_payment_skips_purchase(monkeypatch):
    """Свежий updated_at + свежий SUBSCRIPTION_PAYMENT → пропуск автопокупки (защита от двойного списания)."""
    deposit = MagicMock()
    deposit.type = TransactionType.DEPOSIT.value
    deposit.created_at = datetime.now(UTC) - timedelta(seconds=2)

    payment = MagicMock()
    payment.type = TransactionType.SUBSCRIPTION_PAYMENT.value
    payment.created_at = datetime.now(UTC) - timedelta(seconds=15)

    user, _subscription, subtract_mock = _prepare_extend_race_guard_scenario(
        monkeypatch,
        recent_transactions=[deposit, payment],
    )

    result = await auto_purchase_saved_cart_after_topup(
        AsyncMock(spec=AsyncSession, scalar=AsyncMock(return_value=_subscription)),
        user,
        bot=AsyncMock(),
    )

    assert result is False
    subtract_mock.assert_not_awaited()


async def test_auto_purchase_trial_preserved_on_insufficient_balance(monkeypatch):
    """Тест: триал сохраняется, если не хватает денег для автопокупки"""
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    # Классический режим: триал без тарифа не блокируется tariffs-гардом
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    subscription = MagicMock()
    subscription.id = 123
    subscription.is_trial = True  # Триальная подписка!
    subscription.status = 'active'
    subscription.end_date = datetime.now(UTC) + timedelta(days=2)  # Осталось 2 дня
    subscription.updated_at = None  # обходим 60-секундный race-guard
    subscription.tariff_id = None
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 10
    subscription.connected_squads = []

    user = MagicMock(spec=User)
    user.restriction_subscription = False
    user.id = 99
    user.telegram_id = 9999
    # ИСПРАВЛЕНО: Баланс достаточный для первой проверки (строка 243),
    # но subtract_user_balance вернёт False (симуляция неудачи списания)
    user.balance_kopeks = 60_000
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 0
    user.promo_offer_discount_source = None
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 30,
        'total_price': 50_000,
        'description': 'Продление на 30 дней',
        'device_limit': 1,
        'traffic_limit_gb': 100,
        'squad_uuid': None,
        'consume_promo_offer': False,
    }

    # Mock: недостаточно денег, списание не удалось
    subtract_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt) if dt else '',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    # Мок для get_subscription_by_user_id
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    # Подписка ищется по id для гардов DISABLED/race и для контекста продления
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    # Лочим пользователя перед свежим расчётом цены
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Свежая цена 50_000 <= баланс 60_000: проверка средств проходит,
    # а точкой отказа становится subtract_user_balance (мок возвращает False)
    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 50_000
    fresh_pricing.original_total = 50_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    # Избегаем фейкового Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    db_session = AsyncMock(spec=AsyncSession)
    db_session.scalar.return_value = subscription
    bot = AsyncMock()

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    # Проверки
    assert result is False  # Автопокупка не удалась
    assert subscription.is_trial is True  # ТРИАЛ СОХРАНЁН!
    subtract_mock.assert_awaited_once()


async def test_auto_purchase_trial_converted_after_successful_extension(monkeypatch):
    """Тест: триал конвертируется в платную подписку ТОЛЬКО после успешного продления"""
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    # Классический режим: триал без тарифа не блокируется tariffs-гардом
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    subscription = MagicMock()
    subscription.id = 456
    subscription.is_trial = True  # Триальная подписка!
    subscription.status = 'active'
    subscription.end_date = datetime.now(UTC) + timedelta(days=1)
    subscription.updated_at = None  # обходим 60-секундный race-guard
    subscription.tariff_id = None
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 10
    subscription.connected_squads = []

    user = MagicMock(spec=User)
    user.restriction_subscription = False
    user.id = 88
    user.telegram_id = 8888
    user.balance_kopeks = 200_000  # Достаточно денег
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 0
    user.promo_offer_discount_source = None
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 30,
        'total_price': 100_000,
        'description': 'Продление на 30 дней',
        'device_limit': 2,
        'traffic_limit_gb': 500,
        'squad_uuid': None,
        'consume_promo_offer': False,
    }

    # Mock: деньги списались успешно
    subtract_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    # Mock: продление успешно
    async def extend_stub(db, current_subscription, days, **kwargs):
        current_subscription.end_date = current_subscription.end_date + timedelta(days=days)
        return current_subscription

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.extend_subscription',
        extend_stub,
    )

    create_transaction_mock = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.create_transaction',
        create_transaction_mock,
    )

    service_mock = MagicMock()
    service_mock.update_remnawave_user = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.SubscriptionService',
        lambda: service_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_user_cart',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    # ИСПРАВЛЕНО: Добавлен мок для format_local_datetime
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt) if dt else '',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    # Мок для get_subscription_by_user_id
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    # Подписка ищется по id для гардов DISABLED/race и для контекста продления
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    # Лочим пользователя перед свежим расчётом цены
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Свежий расчёт цены: 100_000 <= баланс 200_000 и > 0
    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 100_000
    fresh_pricing.original_total = 100_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    # Избегаем фейкового Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    db_session = AsyncMock(spec=AsyncSession)
    db_session.scalar.return_value = subscription
    db_session.commit = AsyncMock()  # Важно! Отслеживаем commit
    db_session.refresh = AsyncMock()  # ИСПРАВЛЕНО: Добавлен мок для refresh
    bot = AsyncMock()

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    # Проверки
    assert result is True  # Автопокупка успешна
    assert subscription.is_trial is False  # ТРИАЛ КОНВЕРТИРОВАН!
    assert subscription.status == 'active'
    db_session.commit.assert_awaited()  # Commit был вызван


async def test_auto_purchase_trial_preserved_on_extension_failure(monkeypatch):
    """Тест: триал НЕ конвертируется и вызывается rollback при ошибке в extend_subscription"""
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    # Классический режим: триал без тарифа не блокируется tariffs-гардом
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    subscription = MagicMock()
    subscription.id = 789
    subscription.is_trial = True  # Триальная подписка!
    subscription.status = 'active'
    subscription.end_date = datetime.now(UTC) + timedelta(days=3)
    subscription.updated_at = None  # обходим 60-секундный race-guard
    subscription.tariff_id = None
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 10
    subscription.connected_squads = []

    user = MagicMock(spec=User)
    user.restriction_subscription = False
    user.id = 77
    user.telegram_id = 7777
    user.balance_kopeks = 200_000  # Достаточно денег
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 0
    user.promo_offer_discount_source = None
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 30,
        'total_price': 100_000,
        'description': 'Продление на 30 дней',
        'device_limit': 1,
        'traffic_limit_gb': 100,
        'squad_uuid': None,
        'consume_promo_offer': False,
    }

    # Mock: деньги списались успешно
    subtract_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    # Mock: extend_subscription выбрасывает ошибку!
    async def extend_error(db, current_subscription, days, **kwargs):
        raise Exception('Database connection error')

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.extend_subscription',
        extend_error,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )

    # ИСПРАВЛЕНО: Добавлены недостающие моки
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt) if dt else '',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    # Мок для get_subscription_by_user_id
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    # Подписка ищется по id для гардов DISABLED/race и для контекста продления
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    # Лочим пользователя перед свежим расчётом цены
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Свежий расчёт цены: 100_000 <= баланс 200_000 и > 0
    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 100_000
    fresh_pricing.original_total = 100_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    # Избегаем фейкового Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )
    # Debit and extension now share a transaction; rollback must not create a refund.
    refund_mock = AsyncMock()
    monkeypatch.setattr(
        'app.database.crud.user.add_user_balance',
        refund_mock,
    )

    db_session = AsyncMock(spec=AsyncSession)
    db_session.scalar.return_value = subscription
    db_session.rollback = AsyncMock()  # Важно! Отслеживаем rollback
    db_session.refresh = AsyncMock()  # ИСПРАВЛЕНО: Добавлен мок для refresh
    bot = AsyncMock()

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    # Проверки
    assert result is False  # Автопокупка не удалась
    assert subscription.is_trial is True  # ТРИАЛ СОХРАНЁН!
    db_session.rollback.assert_awaited()  # ROLLBACK БЫЛ ВЫЗВАН!
    refund_mock.assert_not_awaited()
    db_session.commit.assert_not_awaited()


async def test_auto_purchase_trial_remaining_days_transferred(monkeypatch):
    """Тест: остаток триала переносится на платную подписку при TRIAL_ADD_REMAINING_DAYS_TO_PAID=True"""
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    monkeypatch.setattr(settings, 'TRIAL_ADD_REMAINING_DAYS_TO_PAID', True)  # Включено!
    # Классический режим: триал без тарифа не блокируется tariffs-гардом
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    now = datetime.now(UTC)
    trial_end = now + timedelta(days=2)  # Осталось 2 дня триала

    subscription = MagicMock()
    subscription.id = 321
    subscription.is_trial = True
    subscription.status = 'active'
    subscription.end_date = trial_end
    subscription.start_date = now - timedelta(days=1)  # Триал начался вчера
    subscription.updated_at = None  # обходим 60-секундный race-guard
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 10
    subscription.connected_squads = []
    subscription.tariff_id = None  # Триал без тарифа

    user = MagicMock(spec=User)
    user.restriction_subscription = False
    user.id = 66
    user.telegram_id = 6666
    user.balance_kopeks = 200_000
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 0
    user.promo_offer_discount_source = None
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 30,  # Покупает 30 дней
        'total_price': 100_000,
        'description': 'Продление на 30 дней',
        'device_limit': 1,
        'traffic_limit_gb': 100,
        'squad_uuid': None,
        'consume_promo_offer': False,
    }

    subtract_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    # Mock: extend_subscription с логикой сохранения остатка подписки
    # Имитируем логику из extend_subscription() — ветка is_tariff_change
    async def extend_with_bonus(db, current_subscription, days, **kwargs):
        tariff_id = kwargs.get('tariff_id')
        is_tariff_change = tariff_id is not None and (
            current_subscription.tariff_id is None or tariff_id != current_subscription.tariff_id
        )

        if is_tariff_change:
            remaining_seconds = 0
            if current_subscription.end_date and current_subscription.end_date > now:
                if not current_subscription.is_trial or settings.TRIAL_ADD_REMAINING_DAYS_TO_PAID:
                    remaining = current_subscription.end_date - now
                    remaining_seconds = max(0, remaining.total_seconds())
            current_subscription.end_date = now + timedelta(days=days, seconds=remaining_seconds)
            current_subscription.start_date = now
        elif current_subscription.end_date and current_subscription.end_date > now:
            current_subscription.end_date = current_subscription.end_date + timedelta(days=days)
        else:
            current_subscription.end_date = now + timedelta(days=days)

        if tariff_id is not None:
            current_subscription.tariff_id = tariff_id
        return current_subscription

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.extend_subscription',
        extend_with_bonus,
    )

    create_transaction_mock = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.create_transaction',
        create_transaction_mock,
    )

    service_mock = MagicMock()
    service_mock.update_remnawave_user = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.SubscriptionService',
        lambda: service_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_user_cart',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt),
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    # Мок для get_subscription_by_user_id
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    # Подписка ищется по id для гардов DISABLED/race и для контекста продления
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    # Лочим пользователя перед свежим расчётом цены
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Свежий расчёт цены: 100_000 <= баланс 200_000 и > 0
    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 100_000
    fresh_pricing.original_total = 100_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    # Избегаем фейкового Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    db_session = AsyncMock(spec=AsyncSession)
    db_session.scalar.return_value = subscription
    db_session.commit = AsyncMock()
    db_session.refresh = AsyncMock()  # ИСПРАВЛЕНО: Добавлен мок для refresh
    bot = AsyncMock()

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    # Проверки
    assert result is True
    assert subscription.is_trial is False  # Триал конвертирован

    # Проверяем, что подписка продлена на 30 дней + 2 оставшихся дня триала = 32 от now
    # end_date = trial_end + 30 = (now + 2) + 30 = now + 32
    actual_total_days = (subscription.end_date - now).days
    assert actual_total_days == 32, (
        f'Expected 32 days from now (30 purchased + 2 remaining trial), got {actual_total_days}'
    )


async def test_auto_purchase_skipped_without_topup_intent(monkeypatch):
    """Без свежего намерения корзина НЕ покупается, даже если она сохранена и
    авто-покупка включена.

    Это и есть фикс «захвата средств подарка»: пополнил ради другого → метки
    нет → старая/сохранённая корзина не трогается.
    """
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)

    # Переопределяем autouse-фикстуру: свежего намерения НЕТ
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.has_topup_intent',
        AsyncMock(return_value=False),
    )

    cart_data = {
        'period_days': 30,
        'countries': ['ru'],
        'traffic_gb': 0,
        'devices': 1,
        'total_price': 100_000,
    }
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    # Если бы дошло до покупки — эта замена поймала бы попытку (и упала бы тест)
    def _boom(*_args, **_kwargs):
        raise AssertionError('submit_purchase must NOT be called without fresh intent')

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.MiniAppSubscriptionPurchaseService',
        _boom,
    )

    user = MagicMock(spec=User)
    user.restriction_subscription = False
    user.id = 555
    user.balance_kopeks = 500_000

    db_session = AsyncMock(spec=AsyncSession)
    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=AsyncMock())

    assert result is False


@pytest.fixture(autouse=True)
def _no_existing_cispay_agreement(monkeypatch):
    # These legacy fake-DB scenarios have no bank recurring agreement.
    monkeypatch.setattr('app.services.cispay_recurrent_guard.has_conflicting_cispay', AsyncMock(return_value=False))
    monkeypatch.setattr('app.services.payhot_recurrent_guard.has_conflicting_payhot', AsyncMock(return_value=False))
    monkeypatch.setattr(
        'app.services.cispay_recurrent_guard._has_conflicting_cispay_only', AsyncMock(return_value=False)
    )
