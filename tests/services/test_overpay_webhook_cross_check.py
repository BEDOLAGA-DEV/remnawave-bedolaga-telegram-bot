"""Overpay: «оплачено» из коллбека зачисляется только после подтверждения API.

Тело коллбека не аутентифицировано, поэтому ошибка API или ответ без статуса —
не повод верить коллбеку: оплату подтвердит авто-проверка статуса.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services.overpay_service import OverpayAPIError
from app.services.payment.overpay import OverpayPaymentMixin


def _pending_payment() -> SimpleNamespace:
    return SimpleNamespace(
        id=42,
        order_id='op777000111_abcdef',
        user_id=1,
        amount_kopeks=500_000,
        is_paid=False,
        status='pending',
        transaction_id=None,
        overpay_payment_id=None,
        callback_payload=None,
        paid_at=None,
        updated_at=None,
        metadata_json={},
    )


class _Service(OverpayPaymentMixin):
    bot = None


async def _run(monkeypatch: pytest.MonkeyPatch, get_payment_mock: AsyncMock) -> tuple[bool, AsyncMock]:
    payment = _pending_payment()
    monkeypatch.setattr('app.database.crud.overpay.get_overpay_payment_by_order_id', AsyncMock(return_value=payment))
    monkeypatch.setattr('app.database.crud.overpay.get_overpay_payment_by_overpay_id', AsyncMock(return_value=None))
    monkeypatch.setattr(
        'app.database.crud.overpay.get_overpay_payment_by_id_for_update', AsyncMock(return_value=payment)
    )
    monkeypatch.setattr('app.database.crud.overpay.update_overpay_payment_status', AsyncMock(return_value=payment))
    monkeypatch.setattr('app.services.payment.overpay.overpay_service.get_payment', get_payment_mock)

    service = _Service()
    finalize = AsyncMock(return_value=True)
    service._finalize_overpay_payment = finalize  # type: ignore[method-assign]

    db = SimpleNamespace(flush=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock())
    forged: dict[str, Any] = {
        'id': 'forged-overpay-id',
        'merchantTransactionId': payment.order_id,
        'status': 'charged',
    }
    result = await service.process_overpay_webhook(db, forged)
    return result, finalize


@pytest.mark.anyio
@pytest.mark.parametrize(
    'api_failure',
    [
        pytest.param(OverpayAPIError(429, 'Too Many Requests'), id='api-429'),
        pytest.param(OverpayAPIError(503, 'Service Unavailable'), id='api-503'),
        pytest.param(TimeoutError('read timeout'), id='api-timeout'),
        pytest.param(ValueError('Expecting value: line 1 column 1 (char 0)'), id='api-non-json'),
    ],
)
async def test_forged_charged_is_not_credited_when_api_cannot_confirm(
    monkeypatch: pytest.MonkeyPatch, api_failure: Exception
) -> None:
    result, finalize = await _run(monkeypatch, AsyncMock(side_effect=api_failure))
    finalize.assert_not_awaited()
    assert result is False


@pytest.mark.anyio
async def test_forged_charged_is_not_credited_when_api_reply_has_no_status(monkeypatch: pytest.MonkeyPatch) -> None:
    result, finalize = await _run(monkeypatch, AsyncMock(return_value={}))
    finalize.assert_not_awaited()
    assert result is False


@pytest.mark.anyio
async def test_control_api_says_unpaid_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Контроль: API отвечает 'new' — начисления нет."""
    result, finalize = await _run(monkeypatch, AsyncMock(return_value={'status': 'new'}))
    finalize.assert_not_awaited()
    assert result is False
