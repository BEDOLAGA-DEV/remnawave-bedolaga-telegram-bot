"""Heleket: неверная подпись вебхука не раскрывает верную.

Раньше на несовпадении в лог уровня error уходила `expected` — правильная
подпись присланного тела. Error-лог попадает в админ-чат и system_errors,
и любой, кто их читает, переигрывал бы тело «paid» с этой подписью.
"""

from __future__ import annotations

import json

import pytest
from structlog.testing import capture_logs

from app.config import settings
from app.external.heleket import HeleketService
from app.logging_safety import safe_event


@pytest.fixture
def heleket(monkeypatch: pytest.MonkeyPatch) -> HeleketService:
    monkeypatch.setattr(settings, 'HELEKET_MERCHANT_ID', 'merchant-1', raising=False)
    monkeypatch.setattr(settings, 'HELEKET_API_KEY', 'heleket-test-key', raising=False)
    return HeleketService()


def test_signature_mismatch_logs_no_signature_at_warning(heleket: HeleketService) -> None:
    payload = {'uuid': 'inv-1', 'order_id': 'hel_1', 'status': 'paid', 'amount': '10.00', 'sign': 'garbage'}
    unsigned = {key: value for key, value in payload.items() if key != 'sign'}
    expected = heleket._generate_signature(heleket._prepare_body(unsigned, ignore_none=False, sort_keys=False))

    with capture_logs() as records:
        assert heleket.verify_webhook_signature(payload) is False

    mismatch = [record for record in records if record['event'] == 'Неверная подпись Heleket webhook']
    assert len(mismatch) == 1
    assert mismatch[0]['log_level'] == 'warning'
    rendered = json.dumps(records, ensure_ascii=False, default=str)
    assert expected not in rendered
    assert 'garbage' not in rendered


def test_valid_signature_still_passes(heleket: HeleketService) -> None:
    payload = {'uuid': 'inv-1', 'order_id': 'hel_1', 'status': 'paid', 'amount': '10.00'}
    payload['sign'] = heleket._generate_signature(heleket._prepare_body(payload, ignore_none=False, sort_keys=False))

    assert heleket.verify_webhook_signature(payload) is True


@pytest.mark.parametrize('key', ['expected', 'sign', 'signature', 'received_signature', 'payload'])
def test_signature_and_payload_keys_are_redacted_at_output(key: str) -> None:
    event = safe_event({'event': 'x', key: 'a1b2c3d4e5f6', 'order_id': 'keep-me'})

    assert event[key] == '[REDACTED]'
    assert event['order_id'] == 'keep-me'
