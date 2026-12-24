"""Перепроверка возвратов Overpay работает и при выключенной автопроверке пополнений."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.services import payment_verification_service as module


@pytest.mark.anyio
async def test_overpay_reversal_recheck_runs_with_auto_check_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), 'is_payment_verification_auto_check_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_overpay_enabled', lambda self: True)
    retry = AsyncMock(return_value=0)
    monkeypatch.setattr('app.services.payment.overpay.retry_overpay_reversal_checks', retry)

    class _Session:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(module, 'AsyncSessionLocal', lambda: _Session())
    service = module.AutoPaymentVerificationService()
    service.set_payment_service(object())

    await service.start()
    try:
        await asyncio.sleep(0.05)
        assert not service.is_running()  # автопроверка пополнений выключена
        retry.assert_awaited()  # а перепроверка возвратов идёт
    finally:
        await service.stop()
