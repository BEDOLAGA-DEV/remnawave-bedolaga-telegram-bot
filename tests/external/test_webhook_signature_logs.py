"""Неверная подпись вебхука: в журнале нет ни верной подписи, ни частей ключа."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest
from structlog.testing import capture_logs

from app.config import settings


BODY = b'{"invoice_id":"1"}'
KEY = 'provider-test-key'


def _assert_clean(records: list[dict], *forbidden: str) -> None:
    rendered = json.dumps(records, ensure_ascii=False, default=str)
    assert records
    for value in forbidden:
        assert value[:8] not in rendered


def test_cryptobot_logs_neither_signature_nor_token(monkeypatch):
    from app.external.cryptobot import CryptoBotService

    monkeypatch.setattr(settings, 'CRYPTOBOT_API_TOKEN', KEY)
    expected = hmac.new(hashlib.sha256(KEY.encode()).digest(), BODY, hashlib.sha256).hexdigest()

    with capture_logs() as records:
        assert CryptoBotService().verify_webhook_signature(BODY.decode(), 'deadbeefcafe') is False

    _assert_clean(records, expected, 'deadbeefcafe')
    assert KEY[:4] not in str(records)


def test_cloudpayments_logs_no_signature():
    from app.services.cloudpayments_service import CloudPaymentsService

    expected = base64.b64encode(hmac.new(KEY.encode(), BODY, hashlib.sha256).digest()).decode()

    with capture_logs() as records:
        assert CloudPaymentsService.verify_webhook_signature(BODY, 'deadbeefcafe', KEY) is False

    _assert_clean(records, expected, 'deadbeefcafe')


@pytest.mark.parametrize('body', [BODY, b'not json'])
def test_lava_logs_no_signature(monkeypatch, body):
    from app.services.lava_service import LavaService

    service = LavaService()
    monkeypatch.setattr(LavaService, 'webhook_secret', property(lambda self: KEY))
    expected = hmac.new(KEY.encode(), body, hashlib.sha256).hexdigest()

    with capture_logs() as records:
        assert service.verify_webhook_signature(body, 'deadbeefcafe') is False

    _assert_clean(records, expected, 'deadbeefcafe')
