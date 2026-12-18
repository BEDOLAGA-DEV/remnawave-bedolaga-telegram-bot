"""Подпись вебхука с пустым секретом не принимается (Freekassa, KassaAI, SeverPay).

MD5/HMAC по известным полям с пустым секретным словом посчитает кто угодно,
поэтому пустой секрет — отказ, а не «подпись совпала».

Эталонные MD5-подписи Freekassa/KassaAI (``shop_id:amount:secret:order_id``)
посчитаны заранее, чтобы тест не зависел от кода подписи в сервисах.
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


# MD5 строки '1:100:<секретное слово>:order-1' (shop_id=1, amount=100, order_id='order-1').
_SIGN_BY_SECRET_WORD = {
    '': 'e1f6b84621350ac3813fe08202d66984',
    '   ': 'ae526c8c82e17923a361863b3dd1b5c4',
    'word-2': '899f5d53d3a98c2887376e960ab422b2',
}


@pytest.mark.parametrize('service_cls', [FreekassaService, KassaAiService])
@pytest.mark.parametrize('blank', ['', '   '], ids=['empty', 'spaces'])
def test_md5_signature_with_blank_secret_word_is_rejected(service_cls, blank: str) -> None:
    service = service_cls()
    service._secret2 = blank

    sign = _SIGN_BY_SECRET_WORD[blank]

    assert service.verify_webhook_signature(1, 100.0, 'order-1', sign) is False


@pytest.mark.parametrize('service_cls', [FreekassaService, KassaAiService])
def test_md5_signature_with_real_secret_word_is_accepted(service_cls) -> None:
    service = service_cls()
    service._secret2 = 'word-2'

    assert service.verify_webhook_signature(1, 100.0, 'order-1', _SIGN_BY_SECRET_WORD['word-2']) is True
    assert service.verify_webhook_signature(1, 100.0, 'order-1', _SIGN_BY_SECRET_WORD['']) is False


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
