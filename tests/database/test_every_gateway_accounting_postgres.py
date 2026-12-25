"""Every payment gateway: its own callback, repeated and simultaneous, buys the saved order exactly once."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import models
from app.database.models import PaymentMethod, Subscription, Tariff, TrafficPurchase, Transaction, User
from app.services import subscription_auto_purchase_service as auto
from app.services.payment import common
from app.services.payment_service import PaymentService
from tests.database.test_managed_traffic_paid_access_postgres import _row, _shop
from tests.database.test_topup_classic_cart_postgres import cart_service  # noqa: F401


pytestmark = pytest.mark.postgres
PRICE = 20_000
RUB = 200.0
MODES = [('ready', 'managed'), ('prepared', 'migrating'), (None, 'legacy')]


def _by_payload(method, payload):
    async def call(service, db, _payment):
        return await getattr(service, method)(db, dict(payload))

    return call


def _by_keyword(method, payload):
    async def call(service, db, _payment):
        return await getattr(service, method)(db, payload=dict(payload))

    return call


async def _form(service, db, _payment, *, method):
    extra = {'client_ip': '127.0.0.1'} if method == 'freekassa' else {}
    return await getattr(service, f'process_{method}_webhook')(
        db, merchant_id=1, amount=RUB, order_id='o-1', sign='s', intid='i-1', cur_id=1, **extra
    )


async def _yookassa(service, db, payment):
    return await service._process_successful_yookassa_payment(db, payment)


async def _stars(service, db, _payment):
    return await service.process_stars_payment(db, 1, 200, f'balance_1_{PRICE}', 'charge-1')


async def _tribute(_service, _db, _payment):
    from app.services.tribute_service import TributeService

    try:
        await TributeService(AsyncMock())._handle_successful_payment(
            {'user_id': 101, 'amount_kopeks': PRICE, 'payment_id': 'donation-1', 'trb_user_id': 9}
        )
    except IntegrityError as error:
        # A copy delivered at the same instant is answered with 5xx and Tribute sends it again later.
        assert 'uq_transaction_external_id_method' in str(error)


ORDER = {'order_id': 'o-1'}
CIS = {'store_id': 'shop', 'payment_method': 'CARD', 'currency': 'RUB', 'is_sandbox': False}
HOT_ID = '11111111-1111-4111-8111-111111111111'
HOT = {
    'id': HOT_ID,
    'merchant_order_reference': 'o-1',
    'amount_minor': str(PRICE),
    'currency': 'RUB',
    'payment_method': 'sbp',
    'status': 'succeeded',
}
TYPED = {**ORDER, 'transaction_id': 'p-1', 'status': {'type': 'success'}, 'amount': {'value': RUB, 'currency': 'RUB'}}
# gateway -> (payment model, its own fields, delivery of one "paid" callback)
GATEWAYS = {
    'telegram_stars': (None, {}, _stars),
    'tribute': (None, {}, _tribute),
    'yookassa': ('YooKassaPayment', {'yookassa_payment_id': 'p-1', 'status': 'succeeded', 'is_paid': True}, _yookassa),
    'cryptobot': (
        'CryptoBotPayment',
        {'invoice_id': 'p-1', 'amount': '2', 'asset': 'USDT', 'status': 'active', 'payload': f'balance_1_{PRICE}'},
        _by_payload('process_cryptobot_webhook', {'update_type': 'invoice_paid', 'payload': {'invoice_id': 'p-1'}}),
    ),
    'heleket': (
        'HeleketPayment',
        {'uuid': 'p-1', **ORDER, 'amount': '200.00', 'currency': 'RUB', 'status': 'check'},
        _by_payload('process_heleket_webhook', {'uuid': 'p-1', **ORDER, 'status': 'paid'}),
    ),
    'mulenpay': (
        'MulenPayPayment',
        {'uuid': 'p-1'},
        _by_payload('process_mulenpay_callback', {'uuid': 'p-1', 'payment_status': 'success', 'id': 5, 'amount': RUB}),
    ),
    'pal24': (
        'Pal24Payment',
        {'bill_id': 'p-1', **ORDER},
        _by_payload(
            'process_pal24_callback', {'TrsId': 'p-1', 'InvId': 'o-1', 'Status': 'SUCCESS', 'OutSum': '200.00'}
        ),
    ),
    'wata': (
        'WataPayment',
        {'payment_link_id': 'p-1', **ORDER},
        _by_payload(
            'process_wata_webhook',
            {
                **ORDER,
                'orderId': 'o-1',
                'paymentLinkId': 'p-1',
                'transactionStatus': 'Paid',
                'amount': RUB,
                'currency': 'RUB',
            },
        ),
    ),
    'platega': (
        'PlategaPayment',
        {'correlation_id': 'o-1', 'payment_method_code': 2, 'platega_transaction_id': 'p-1'},
        _by_payload('process_platega_webhook', {'id': 'p-1', 'status': 'CONFIRMED', 'amount': RUB, 'currency': 'RUB'}),
    ),
    'cloudpayments': (
        'CloudPaymentsPayment',
        {'invoice_id': 'o-1'},
        _by_payload(
            'process_cloudpayments_pay_webhook',
            {
                'invoice_id': 'o-1',
                'transaction_id': 5,
                'amount': RUB,
                'currency': 'RUB',
                'account_id': '1',
                'status': 'Completed',
            },
        ),
    ),
    'freekassa': ('FreekassaPayment', ORDER, lambda s, d, p: _form(s, d, p, method='freekassa')),
    'kassa_ai': ('KassaAiPayment', ORDER, lambda s, d, p: _form(s, d, p, method='kassa_ai')),
    'riopay': (
        'RioPayPayment',
        ORDER,
        _by_keyword('process_riopay_webhook', {'id': 'p-1', 'externalId': 'o-1', 'status': 'COMPLETED', 'amount': RUB}),
    ),
    'severpay': (
        'SeverPayPayment',
        ORDER,
        _by_payload(
            'process_severpay_webhook',
            {'type': 'payin', 'data': {'id': 5, **ORDER, 'status': 'success', 'amount': RUB, 'currency': 'RUB'}},
        ),
    ),
    'rollypay': (
        'RollyPayPayment',
        ORDER,
        _by_payload(
            'process_rollypay_webhook',
            {
                'event_type': 'payment.paid',
                'payment_id': 'p-1',
                **ORDER,
                'status': 'paid',
                'amount': '200.00',
                'currency': 'RUB',
            },
        ),
    ),
    'overpay': (
        'OverpayPayment',
        ORDER,
        _by_payload('process_overpay_webhook', {'id': 'p-1', 'merchantTransactionId': 'o-1', 'status': 'charged'}),
    ),
    'aurapay': (
        'AuraPayPayment',
        ORDER,
        _by_payload('process_aurapay_webhook', {'id': 'p-1', **ORDER, 'status': 'PAID', 'amount': '200.00'}),
    ),
    'etoplatezhi': (
        'EtoplatezhiPayment',
        ORDER,
        _by_payload(
            'process_etoplatezhi_callback',
            {'payment': {'id': 'o-1', 'status': 'success', 'sum': {'amount': PRICE, 'currency': 'RUB'}}},
        ),
    ),
    'antilopay': (
        'AntilopayPayment',
        ORDER,
        _by_payload(
            'process_antilopay_callback',
            {
                'type': 'payment',
                'payment_id': 'p-1',
                **ORDER,
                'status': 'SUCCESS',
                'original_amount': RUB,
                'amount': RUB,
                'currency': 'RUB',
            },
        ),
    ),
    'jupiter': ('JupiterPayment', ORDER, _by_payload('process_jupiter_callback', TYPED)),
    'donut': ('DonutPayment', ORDER, _by_payload('process_donut_callback', TYPED)),
    'lava': (
        'LavaPayment',
        ORDER,
        _by_payload('process_lava_callback', {'invoice_id': 'p-1', **ORDER, 'status': 'success', 'amount': RUB}),
    ),
    'cispay': (
        'CisPayPayment',
        {**ORDER, 'cispay_payment_id': 'p-1', 'payment_method': 'CARD', 'metadata_json': {'store_id': 'shop'}},
        _by_payload('process_cispay_callback', {**CIS, 'id': 'p-1', **ORDER, 'status': 'PAID', 'amount': PRICE}),
    ),
    'tabpay': (
        'TabPayPayment',
        {**ORDER, 'tabpay_payment_id': 'p-1'},
        _by_payload(
            'process_tabpay_callback', {'id': 'p-1', 'orderId': 'o-1', 'status': 'SUCCESS', 'amountKopecks': PRICE}
        ),
    ),
    'anore': (
        'AnorePayment',
        {**ORDER, 'anore_payment_id': 'p-1'},
        _by_payload(
            'process_anore_callback',
            {
                'event': 'payment.succeeded',
                'id': 'p-1',
                'orderId': 'o-1',
                'status': 'paid',
                'amount': '200.00',
                'currency': 'RUB',
            },
        ),
    ),
    'payhot': (
        'PayHotPayment',
        {**ORDER, 'payhot_payment_id': HOT_ID, 'payment_method': 'sbp'},
        _by_payload('process_payhot_callback', {'event_type': 'payment.succeeded', 'event_id': 'e-1', 'data': HOT}),
    ),
    'paritypay': (
        'ParityPayPayment',
        {**ORDER, 'paritypay_payment_id': 'p-1'},
        _by_payload('process_paritypay_callback', {'id': 'p-1', **ORDER, 'status': 'PAID', 'amount': RUB}),
    ),
    'cashera': (
        'CasheraPayment',
        ORDER,
        _by_payload(
            'process_cashera_webhook',
            {
                'event': 'transaction.status_updated',
                'transaction': {
                    'uuid': 'p-1',
                    'external_id': 'o-1',
                    'status': 'paid',
                    'amount': PRICE,
                    'currency': 'RUB',
                },
            },
        ),
    ),
}
# Not a balance top-up through a payment row of its own.
OTHER = {'manual', 'balance', 'platega_recurrent', 'apple_iap'}


def test_every_gateway_is_listed():
    assert set(GATEWAYS) | OTHER == {method.value for method in PaymentMethod}


@pytest.fixture
def service(monkeypatch, cart_service):
    from app.services.freekassa_service import freekassa_service
    from app.services.kassa_ai_service import kassa_ai_service
    from app.services.overpay_service import overpay_service
    from app.services.payhot_service import payhot_service
    from app.utils.currency_converter import currency_converter

    for module in (common, auto):
        monkeypatch.setattr(module, 'user_cart_service', cart_service)
    monkeypatch.setattr(auto, 'clear_subscription_checkout_draft', AsyncMock())
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    monkeypatch.setattr(settings, 'TELEGRAM_STARS_RATE_RUB', 1.0)
    monkeypatch.setattr(settings, 'CISPAY_SHOP_ID', 'shop')
    monkeypatch.setattr(settings, 'CISPAY_API_KEY', 'cis_sec_example')
    monkeypatch.setattr(settings, 'CISPAY_ENABLED', True)
    for gateway in (freekassa_service, kassa_ai_service):
        monkeypatch.setattr(gateway, 'verify_webhook_signature', lambda *a, **k: True)
    monkeypatch.setattr(freekassa_service, 'verify_webhook_ip', lambda *a: True)
    monkeypatch.setattr(overpay_service, 'get_payment', AsyncMock(return_value={'status': 'charged'}))
    monkeypatch.setattr(payhot_service, 'snapshot', lambda: SimpleNamespace())
    monkeypatch.setattr(payhot_service, 'get_payment', AsyncMock(return_value={'payment': HOT}))
    monkeypatch.setattr(currency_converter, 'usd_to_rub', AsyncMock(return_value=RUB))
    actor = PaymentService(None)
    monkeypatch.setattr(actor, '_pal24_bill_confirmed_paid', AsyncMock(return_value=True))
    monkeypatch.setattr(actor, 'carts', cart_service, raising=False)
    return actor


async def _seed(shop, service, gateway, cart):
    model_name, fields, _ = GATEWAYS[gateway]
    async with shop.maker() as db:
        (await db.get(User, 1)).balance_kopeks = 0
        tariff = await db.get(Tariff, 7)
        tariff.period_prices = {'30': PRICE}
        tariff.traffic_topup_enabled = True
        tariff.traffic_topup_packages = {'5': PRICE}
        if model_name:
            model = getattr(models, model_name)
            columns = model.__table__.columns
            common_fields = {'user_id': 1, 'amount_kopeks': PRICE, 'currency': 'RUB'}
            values = {key: value for key, value in common_fields.items() if key in columns} | fields
            db.add(model(**values))
        await db.commit()
    assert await service.carts.save_user_cart(1, cart)


async def _callback(shop, service, gateway):
    model_name, _, deliver = GATEWAYS[gateway]
    async with shop.maker() as db:
        payment = await db.scalar(select(getattr(models, model_name))) if model_name else None
        return await deliver(service, db, payment)


async def _outcome(shop, service):
    async with shop.maker() as db:
        rows = (await db.scalars(select(Transaction).where(Transaction.user_id == 1))).all()
        return SimpleNamespace(
            balance=(await db.get(User, 1)).balance_kopeks,
            kinds=sorted(row.type for row in rows),
            packages=sorted(row.traffic_gb for row in await db.scalars(select(TrafficPurchase))),
            cart=await service.carts.get_user_cart(1) is not None,
        )


RENEWAL = {
    'cart_mode': 'extend',
    'tariff_id': 7,
    'subscription_id': 1,
    'period_days': 30,
    'total_price': PRICE,
    'user_id': 1,
    'return_to_cart': True,
    'traffic_limit_gb': 1,
    'device_limit': 1,
    'allowed_squads': ['a'],
}
PACKAGE = {
    'cart_mode': 'add_traffic',
    'subscription_id': 1,
    'traffic_gb': 5,
    'price_kopeks': PRICE,
    'base_price_kopeks': PRICE,
    'return_to_cart': True,
}


@pytest.mark.parametrize(('phase', 'mode'), MODES)
@pytest.mark.parametrize('gateway', GATEWAYS)
async def test_repeated_callbacks_renew_once(postgres_database, monkeypatch, service, gateway, phase, mode):
    async with _shop(postgres_database, monkeypatch, phase=phase, mode=mode) as shop:
        await _seed(shop, service, gateway, RENEWAL)
        await asyncio.gather(_callback(shop, service, gateway), _callback(shop, service, gateway))
        await _callback(shop, service, gateway)

        result = await _outcome(shop, service)
        subscription, _ = await _row(shop)
        days = round((subscription.end_date - shop.now).total_seconds() / 86400)
        if result.balance:  # nothing was sold: the money waits on the balance and the order is kept
            assert mode == 'migrating'
            assert (result.balance, result.kinds, result.cart, days) == (PRICE, ['deposit'], True, 30)
        else:
            assert (result.kinds, result.cart, days) == (['deposit', 'subscription_payment'], False, 60)
            assert (subscription.traffic_limit_gb, subscription.purchased_traffic_gb) == (2, 1)


@pytest.mark.parametrize(('phase', 'mode'), MODES)
@pytest.mark.parametrize('gateway', GATEWAYS)
async def test_repeated_callbacks_add_one_package(postgres_database, monkeypatch, service, gateway, phase, mode):
    async with _shop(postgres_database, monkeypatch, phase=phase, mode=mode) as shop:
        await _seed(shop, service, gateway, PACKAGE)
        await asyncio.gather(_callback(shop, service, gateway), _callback(shop, service, gateway))
        await _callback(shop, service, gateway)

        result = await _outcome(shop, service)
        if result.balance:
            assert (result.balance, result.kinds, result.packages, result.cart) == (PRICE, ['deposit'], [1], True)
        else:
            assert (result.kinds, result.packages, result.cart) == (['deposit', 'subscription_payment'], [1, 5], False)
            async with shop.maker() as db:
                assert (await db.get(Subscription, 1)).traffic_limit_gb == 7
