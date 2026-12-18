"""Подпись вебхука с пустым секретом не принимается (Freekassa, KassaAI, SeverPay).

MD5/HMAC по известным полям с пустым секретным словом посчитает кто угодно,
поэтому пустой секрет — отказ, а не «подпись совпала».
"""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest

from app.config import settings
from app.services.freekassa_service import FreekassaService
from app.services.kassa_ai_service import KassaAiService
from app.services.severpay_service import SeverPayService


def _md5_sign(shop_id: int, amount: int, secret: str, order_id: str) -> str:
    return hashlib.md5(f'{shop_id}:{amount}:{secret}:{order_id}'.encode()).hexdigest()


@pytest.mark.parametrize('service_cls', [FreekassaService, KassaAiService])
@pytest.mark.parametrize('blank', ['', '   '], ids=['empty', 'spaces'])
def test_md5_signature_with_blank_secret_word_is_rejected(service_cls, blank: str) -> None:
    service = service_cls()
    service._secret2 = blank

    sign = _md5_sign(1, 100, blank, 'order-1')

    assert service.verify_webhook_signature(1, 100.0, 'order-1', sign) is False


@pytest.mark.parametrize('service_cls', [FreekassaService, KassaAiService])
def test_md5_signature_with_real_secret_word_is_accepted(service_cls) -> None:
    service = service_cls()
    service._secret2 = 'word-2'

    assert service.verify_webhook_signature(1, 100.0, 'order-1', _md5_sign(1, 100, 'word-2', 'order-1')) is True
    assert service.verify_webhook_signature(1, 100.0, 'order-1', _md5_sign(1, 100, '', 'order-1')) is False


def _severpay_body(token: str) -> bytes:
    body = {'id': 77, 'status': 'success', 'order_id': 'sp_1'}
    sorted_body = dict(sorted(body.items()))
    sign = hmac.new(
        token.encode('utf-8'),
        json.dumps(sorted_body, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()
    return json.dumps({**body, 'sign': sign}).encode()


@pytest.mark.parametrize('blank', ['', '   '], ids=['empty', 'spaces'])
def test_severpay_signature_with_blank_token_is_rejected(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    monkeypatch.setattr(settings, 'SEVERPAY_TOKEN', blank, raising=False)

    assert SeverPayService().verify_webhook_signature(_severpay_body(blank)) is False


def test_severpay_signature_with_real_token_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'SEVERPAY_TOKEN', 'token-x', raising=False)

    assert SeverPayService().verify_webhook_signature(_severpay_body('token-x')) is True
    assert SeverPayService().verify_webhook_signature(_severpay_body('')) is False
