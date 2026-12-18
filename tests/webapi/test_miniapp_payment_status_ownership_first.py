"""/miniapp/payments/status: владелец проверяется до синхронизации с провайдером.

Раньше один запрос с тысячами чужих localPaymentId (mulenpay/wata/pal24)
порождал по запросу к API кассы на каждый id ещё до сравнения payment.user_id —
усиление нагрузки на мерчант-аккаунт. Теперь список ограничен, повторы
схлопываются, а чужой платёж отвечает «не найден» без обращения к провайдеру.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.webapi.routes import miniapp
from app.webapi.schemas.miniapp import (
    MAX_PAYMENT_STATUS_QUERIES,
    MiniAppPaymentStatusQuery,
    MiniAppPaymentStatusRequest,
)


OWNER = SimpleNamespace(id=7)


def _payment(user_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=101,
        user_id=user_id,
        amount_kopeks=10_000,
        currency='RUB',
        status='pending',
        is_paid=False,
        paid_at=None,
        updated_at=None,
        created_at=None,
        transaction_id=None,
        payment_link_id='link-101',
        order_id='order-101',
        bill_id='bill-101',
        mulen_payment_id=5,
        uuid='uuid-101',
        payment_method=None,
    )


def _service(payment: SimpleNamespace) -> SimpleNamespace:
    status = {'payment': payment, 'status': 'pending'}
    return SimpleNamespace(
        get_mulenpay_payment_status=AsyncMock(return_value=status),
        get_wata_payment_status=AsyncMock(return_value=status),
        get_pal24_payment_status=AsyncMock(return_value=status),
    )


def _patch_lookups(monkeypatch: pytest.MonkeyPatch, payment: SimpleNamespace) -> None:
    for name in ('get_mulenpay_payment_by_local_id', 'get_wata_payment_by_id', 'get_pal24_payment_by_id'):
        monkeypatch.setattr(miniapp, name, AsyncMock(return_value=payment))
    monkeypatch.setattr(miniapp, 'get_wata_payment_by_link_id', AsyncMock(return_value=payment))


@pytest.mark.parametrize('method', ['mulenpay', 'wata', 'pal24'])
async def test_foreign_payment_is_not_synced_with_provider(monkeypatch, method):
    foreign = _payment(user_id=99)
    _patch_lookups(monkeypatch, foreign)
    service = _service(foreign)

    result = await miniapp._resolve_payment_status_entry(
        payment_service=service,
        db=None,
        user=OWNER,
        query=MiniAppPaymentStatusQuery(method=method, localPaymentId=101),
    )

    assert result.message == 'Payment not found'
    assert result.is_paid is False
    getattr(service, f'get_{method}_payment_status').assert_not_awaited()


async def test_foreign_wata_link_id_is_not_synced(monkeypatch):
    foreign = _payment(user_id=99)
    _patch_lookups(monkeypatch, foreign)
    service = _service(foreign)

    result = await miniapp._resolve_payment_status_entry(
        payment_service=service,
        db=None,
        user=OWNER,
        query=MiniAppPaymentStatusQuery(method='wata', paymentLinkId='link-101'),
    )

    assert result.message == 'Missing payment identifier'
    service.get_wata_payment_status.assert_not_awaited()


@pytest.mark.parametrize('method', ['mulenpay', 'wata', 'pal24'])
async def test_own_payment_is_synced(monkeypatch, method):
    own = _payment(user_id=OWNER.id)
    _patch_lookups(monkeypatch, own)
    service = _service(own)

    result = await miniapp._resolve_payment_status_entry(
        payment_service=service,
        db=None,
        user=OWNER,
        query=MiniAppPaymentStatusQuery(method=method, localPaymentId=101),
    )

    assert result.message != 'Payment not found'
    getattr(service, f'get_{method}_payment_status').assert_awaited_once()


def test_request_is_capped() -> None:
    entries = [{'method': 'pal24', 'localPaymentId': i} for i in range(MAX_PAYMENT_STATUS_QUERIES + 1)]

    with pytest.raises(ValidationError):
        MiniAppPaymentStatusRequest(initData='x', payments=entries)

    assert MAX_PAYMENT_STATUS_QUERIES == 10


async def test_duplicate_entries_are_resolved_once(monkeypatch):
    own = _payment(user_id=OWNER.id)
    _patch_lookups(monkeypatch, own)
    service = _service(own)
    monkeypatch.setattr(miniapp, '_resolve_user_from_init_data', AsyncMock(return_value=(OWNER, {})))
    monkeypatch.setattr(miniapp, 'PaymentService', lambda *_args: service)

    request = MiniAppPaymentStatusRequest(
        initData='x', payments=[{'method': 'pal24', 'localPaymentId': 101} for _ in range(MAX_PAYMENT_STATUS_QUERIES)]
    )
    response = await miniapp.get_payment_statuses(request, db=None)

    assert len(response.results) == 1
    service.get_pal24_payment_status.assert_awaited_once()
