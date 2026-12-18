"""RollyPay: подписанный вебхук принимается только со свежей меткой X-Timestamp.

Метка входила в подпись, но её возраст не проверялся: перехваченное подписанное
уведомление можно было переиграть в любой момент.
"""

from __future__ import annotations

import hashlib
import hmac
import time

import pytest

from app.config import settings
from app.services.rollypay_service import ROLLYPAY_WEBHOOK_MAX_AGE_SECONDS, RollyPayService


SECRET = 'rollypay-test-secret'
BODY = b'{"event_type":"payment.paid","payment_id":"rp_1","order_id":"rp1_abcdef","status":"paid"}'


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> RollyPayService:
    monkeypatch.setattr(settings, 'ROLLYPAY_SIGNING_SECRET', SECRET, raising=False)
    return RollyPayService()


def _sign(timestamp: str) -> str:
    return hmac.new(SECRET.encode(), f'{timestamp}.{BODY.decode()}'.encode(), hashlib.sha256).hexdigest()


def test_fresh_signed_webhook_is_accepted(service: RollyPayService) -> None:
    ts = str(int(time.time()))
    assert service.verify_webhook_signature(BODY, _sign(ts), ts) is True


def test_millisecond_timestamp_is_accepted(service: RollyPayService) -> None:
    ts = str(int(time.time() * 1000))
    assert service.verify_webhook_signature(BODY, _sign(ts), ts) is True


@pytest.mark.parametrize('shift', [-(ROLLYPAY_WEBHOOK_MAX_AGE_SECONDS + 60), ROLLYPAY_WEBHOOK_MAX_AGE_SECONDS + 60])
def test_replayed_or_future_webhook_is_rejected(service: RollyPayService, shift: int) -> None:
    ts = str(int(time.time()) + shift)
    assert service.verify_webhook_signature(BODY, _sign(ts), ts) is False


def test_non_numeric_timestamp_is_rejected(service: RollyPayService) -> None:
    ts = '2026-12-18T10:00:00Z'
    assert service.verify_webhook_signature(BODY, _sign(ts), ts) is False
