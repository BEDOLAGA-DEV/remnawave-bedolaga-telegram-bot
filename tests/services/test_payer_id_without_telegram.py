"""Номер заказа и customer id у аккаунтов без Telegram (#3381).

Почтовые аккаунты не имеют ``telegram_id``. Раньше шлюзы строили из него номер
заказа (``rpNone_…``) и customer id (``"None"``): у всех таких аккаунтов был
один покупатель у провайдера и 6 hex на всех, а совпадение номера роняло вставку
уже после создания счёта у провайдера.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.config import settings
from app.services import payment_service as payment_service_module
from app.services.payment import common as payment_common
from app.services.payment.payer_identity import (
    GUEST_PAYER_REF,
    ORDER_ID_MAX_LENGTH,
    account_payer_ref,
    build_order_id,
    provider_customer_id,
)
from app.services.payment_service import PaymentService


@pytest.fixture
def anyio_backend() -> str:
    return 'asyncio'


PAY_URL = 'https://pay.example/checkout/1'

#: Ответ, в котором каждый шлюз находит свои поля: ссылку и id у провайдера.
UNIVERSAL_RESPONSE: dict[str, Any] = {
    'pay_url': PAY_URL,
    'payment_id': 'prov-1',
    'id': 'prov-1',
    'uuid': 'prov-1',
    'url': PAY_URL,
    'payment_url': PAY_URL,
    'paymentLink': PAY_URL,
    'resultUrl': PAY_URL,
    'payUrl': PAY_URL,
    'link': PAY_URL,
    'location': PAY_URL,
    'redirect_url': PAY_URL,
    'transaction_id': 'prov-1',
    'payment_data': {'url': PAY_URL},
    'status': 'pending',
}


@dataclass(frozen=True)
class Gateway:
    name: str
    #: Номер заказа без пользовательской части.
    prefix: str
    #: Ключ, под которым customer id уходит в API (``None`` — шлюз его не шлёт).
    customer_kwarg: str | None = None
    #: Лимит номера заказа: колонка VARCHAR(64), у TabPay/ParityPay — и API.
    order_id_limit: int = ORDER_ID_MAX_LENGTH
    #: Модуль CRUD и имя функции создания записи.
    crud_module: str = ''
    crud_create: str = ''
    #: Для шлюзов, импортирующих CRUD по имени в модуль миксина.
    crud_patch_on_mixin: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


GATEWAYS = [
    Gateway('rollypay', 'rp', customer_kwarg='customer_id'),
    Gateway('aurapay', 'ap'),
    Gateway('donut', 'dnt', customer_kwarg='customer_id'),
    Gateway('jupiter', 'jup', customer_kwarg='customer_id'),
    Gateway('lava', 'lava'),
    Gateway('overpay', 'op'),
    Gateway('paritypay', 'pp'),
    Gateway('riopay', 'rp', crud_patch_on_mixin=True, crud_create='crud_create_riopay_payment'),
    Gateway('severpay', 'sp', customer_kwarg='client_id'),
    Gateway('tabpay', 'tp'),
    Gateway('kassa_ai', 'k'),
    Gateway('cashera', 'cas'),
]


class RecordingApi:
    """Клиент API шлюза: любой вызов записывается и получает универсальный ответ."""

    API_MIN_AMOUNT_KOPEKS = 1
    API_MAX_AMOUNT_KOPEKS = 10**9

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith('_'):
            raise AttributeError(name)

        async def _call(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            self.calls.append((name, kwargs))
            return dict(UNIVERSAL_RESPONSE)

        return _call


class DummySession:
    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None

    async def refresh(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(rowcount=1, scalar_one_or_none=lambda: None)


def _email_user(user_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        telegram_id=None,
        email=f'user{user_id}@example.com',
        email_verified=True,
        username=None,
        first_name=None,
        last_name=None,
        language='ru',
        balance_kopeks=0,
        has_made_first_topup=True,
        referred_by_id=None,
        subscription=None,
        user_promo_groups=[],
        get_primary_promo_group=lambda: None,
    )


class Harness:
    """Подменяет зависимости создания платежа для одного шлюза."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, gateway: Gateway, users: dict[int, Any]) -> None:
        self.gateway = gateway
        self.api = RecordingApi()
        self.created: list[dict[str, Any]] = []
        self.mixin = importlib.import_module(f'app.services.payment.{gateway.name}')
        upper = gateway.name.upper()

        monkeypatch.setattr(type(settings), f'is_{gateway.name}_enabled', lambda _self: True, raising=False)
        monkeypatch.setattr(settings, f'{upper}_MIN_AMOUNT_KOPEKS', 1, raising=False)
        monkeypatch.setattr(settings, f'{upper}_MAX_AMOUNT_KOPEKS', 10**9, raising=False)
        monkeypatch.setattr(self.mixin, f'{gateway.name}_service', self.api)

        async def fake_get_user(_db: Any, user_id: int) -> Any:
            return users.get(user_id)

        monkeypatch.setattr(payment_service_module, 'get_user_by_id', fake_get_user, raising=False)
        if hasattr(self.mixin, 'get_user_by_id'):
            monkeypatch.setattr(self.mixin, 'get_user_by_id', fake_get_user)

        async def fake_create(*_args: Any, **kwargs: Any) -> Any:
            self.created.append(kwargs)
            return SimpleNamespace(id=len(self.created), created_at=datetime.now(UTC), **kwargs)

        if gateway.crud_patch_on_mixin:
            monkeypatch.setattr(self.mixin, gateway.crud_create, fake_create)
        else:
            crud = importlib.import_module(f'app.database.crud.{gateway.name}')
            monkeypatch.setattr(crud, f'create_{gateway.name}_payment', fake_create)

        if gateway.name == 'cashera':
            monkeypatch.setattr(type(settings), 'get_cashera_active_methods', lambda _self: [], raising=False)

    async def create(self, user_id: int | None) -> dict[str, Any]:
        service = PaymentService.__new__(PaymentService)  # type: ignore[call-arg]
        service.bot = None
        method = getattr(service, f'create_{self.gateway.name}_payment')
        before = len(self.created)
        result = await method(DummySession(), user_id=user_id, amount_kopeks=10000)
        assert result is not None, f'{self.gateway.name}: платёж не создан'
        assert len(self.created) == before + 1
        return self.created[-1]

    def last_customer_id(self) -> str:
        assert self.gateway.customer_kwarg
        create_calls = [kwargs for name, kwargs in self.api.calls if self.gateway.customer_kwarg in kwargs]
        return str(create_calls[-1][self.gateway.customer_kwarg])


@pytest.mark.anyio('asyncio')
@pytest.mark.parametrize('gateway', GATEWAYS, ids=lambda g: g.name)
async def test_email_only_users_get_distinct_payer_ids(monkeypatch: pytest.MonkeyPatch, gateway: Gateway) -> None:
    users = {101: _email_user(101), 202: _email_user(202)}
    harness = Harness(monkeypatch, gateway, users)

    first = await harness.create(101)
    first_customer = harness.last_customer_id() if gateway.customer_kwarg else None
    second = await harness.create(202)
    second_customer = harness.last_customer_id() if gateway.customer_kwarg else None

    for record, user_id in ((first, 101), (second, 202)):
        order_id = record['order_id']
        assert 'None' not in order_id
        assert order_id.startswith(f'{gateway.prefix}u{user_id}_')
        assert len(order_id) <= gateway.order_id_limit
        assert record['user_id'] == user_id

    if gateway.customer_kwarg:
        assert first_customer == 'u101'
        assert second_customer == 'u202'


@pytest.mark.anyio('asyncio')
@pytest.mark.parametrize('gateway', GATEWAYS, ids=lambda g: g.name)
async def test_guest_purchases_get_unique_ids(monkeypatch: pytest.MonkeyPatch, gateway: Gateway) -> None:
    harness = Harness(monkeypatch, gateway, {})

    order_ids = []
    customers = []
    for _ in range(3):
        record = await harness.create(None)
        order_ids.append(record['order_id'])
        if gateway.customer_kwarg:
            customers.append(harness.last_customer_id())

    assert len(set(order_ids)) == 3
    for order_id in order_ids:
        assert order_id.startswith(f'{gateway.prefix}guest_')
        assert 'None' not in order_id
        assert len(order_id) <= gateway.order_id_limit
    if gateway.customer_kwarg:
        assert len(set(customers)) == 3
        assert all(customer.startswith('guest-') for customer in customers)


@pytest.mark.anyio('asyncio')
@pytest.mark.parametrize('gateway', GATEWAYS, ids=lambda g: g.name)
async def test_telegram_users_keep_their_telegram_id(monkeypatch: pytest.MonkeyPatch, gateway: Gateway) -> None:
    # Самый длинный Telegram ID (52 бита) тоже укладывается в лимит номера заказа.
    user = _email_user(7)
    user.telegram_id = 2**52
    harness = Harness(monkeypatch, gateway, {7: user})

    record = await harness.create(7)

    assert record['order_id'].startswith(f'{gateway.prefix}{2**52}_')
    assert len(record['order_id']) <= gateway.order_id_limit
    if gateway.customer_kwarg:
        assert harness.last_customer_id() == str(2**52)


def test_account_payer_ref_formats() -> None:
    assert account_payer_ref(SimpleNamespace(id=5, telegram_id=123), 5) == '123'
    assert account_payer_ref(SimpleNamespace(id=5, telegram_id=None), 5) == 'u5'
    # Пользователь не нашёлся — внутренний номер всё равно с префиксом, не голым числом.
    assert account_payer_ref(None, 5) == 'u5'
    assert account_payer_ref(None, None) == GUEST_PAYER_REF


def test_build_order_id_suffix_and_limit() -> None:
    order_id, suffix = build_order_id('rp', 'u1')
    assert len(suffix) == 12
    assert order_id == f'rpu1_{suffix}'
    assert provider_customer_id(GUEST_PAYER_REF, suffix) == f'guest-{suffix}'
    assert provider_customer_id('u1', suffix) == 'u1'
    with pytest.raises(ValueError):
        build_order_id('x' * 60, 'u1')


# ---------------------------------------------------------------------------
# Вебхук находит платёж по сохранённому order_id и зачисляет нужному аккаунту
# ---------------------------------------------------------------------------


WEBHOOK_GATEWAYS = {
    'rollypay': lambda record: {
        'event_type': 'payment.paid',
        'payment_id': 'prov-1',
        'order_id': record.order_id,
        'status': 'paid',
        'amount': f'{record.amount_kopeks / 100:.2f}',
    },
    'severpay': lambda record: {
        'type': 'payin',
        'data': {
            'id': 'prov-1',
            'order_id': record.order_id,
            'status': 'success',
            'amount': f'{record.amount_kopeks / 100:.2f}',
        },
    },
}


@pytest.mark.anyio('asyncio')
@pytest.mark.parametrize('name', sorted(WEBHOOK_GATEWAYS))
async def test_webhook_credits_the_paying_email_user(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    gateway = next(g for g in GATEWAYS if g.name == name)
    users = {101: _email_user(101), 202: _email_user(202)}
    harness = Harness(monkeypatch, gateway, users)

    await harness.create(101)
    await harness.create(202)
    by_order: dict[str, Any] = {}
    for index, kwargs in enumerate(harness.created, start=1):
        record = SimpleNamespace(
            id=index,
            is_paid=False,
            transaction_id=None,
            status='pending',
            created_at=datetime.now(UTC),
            **kwargs,
        )
        by_order[record.order_id] = record
    by_id = {record.id: record for record in by_order.values()}
    paid = next(record for record in by_order.values() if record.user_id == 202)

    crud = importlib.import_module(f'app.database.crud.{name}')

    async def get_by_order_id(_db: Any, order_id: str) -> Any:
        return by_order.get(order_id)

    async def get_by_provider_id(_db: Any, _provider_id: str) -> Any:
        return None

    async def get_for_update(_db: Any, payment_id: int) -> Any:
        return by_id.get(payment_id)

    async def link(_db: Any, *, payment: Any, transaction_id: int) -> Any:
        payment.transaction_id = transaction_id
        return payment

    monkeypatch.setattr(crud, f'get_{name}_payment_by_order_id', get_by_order_id)
    monkeypatch.setattr(crud, f'get_{name}_payment_by_{name}_id', get_by_provider_id, raising=False)
    monkeypatch.setattr(crud, f'get_{name}_payment_by_id_for_update', get_for_update)
    monkeypatch.setattr(crud, f'link_{name}_payment_to_transaction', link)

    transactions: list[dict[str, Any]] = []

    async def fake_create_transaction(_db: Any, **kwargs: Any) -> Any:
        transactions.append(kwargs)
        return SimpleNamespace(id=900 + len(transactions), **kwargs)

    async def no_transaction(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def not_guest(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def lock_user(_db: Any, user: Any) -> Any:
        return user

    monkeypatch.setattr(payment_service_module, 'create_transaction', fake_create_transaction, raising=False)
    monkeypatch.setattr(payment_service_module, 'get_transaction_by_external_id', no_transaction, raising=False)
    monkeypatch.setattr(payment_common, 'try_fulfill_guest_purchase', not_guest)
    monkeypatch.setattr(payment_common, 'send_cart_notification_after_topup', no_transaction)
    monkeypatch.setattr('app.database.crud.user.lock_user_for_update', lock_user)
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', no_transaction)
    monkeypatch.setattr('app.services.referral_service.process_referral_topup', no_transaction)
    monkeypatch.setattr(harness.mixin, 'format_referrer_info', lambda _user: '')

    service = PaymentService.__new__(PaymentService)  # type: ignore[call-arg]
    service.bot = None
    processed = await getattr(service, f'process_{name}_webhook')(DummySession(), WEBHOOK_GATEWAYS[name](paid))

    assert processed is True
    assert paid.is_paid is True
    assert users[202].balance_kopeks == paid.amount_kopeks
    assert users[101].balance_kopeks == 0
    assert [t['user_id'] for t in transactions] == [202]
