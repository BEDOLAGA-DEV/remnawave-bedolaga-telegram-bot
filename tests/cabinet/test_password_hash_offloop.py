"""bcrypt runs off the event loop, a few at a time, on input it can actually hash.

The bot, webhooks and the cabinet share one event loop; a cost-12 bcrypt call
takes ~200 ms of CPU and would stall all of them.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.cabinet.auth import password_utils
from app.cabinet.schemas import auth as auth_schemas


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_password_check_does_not_block_the_event_loop(monkeypatch):
    def slow_verify(_password: str, _hash: str) -> bool:
        time.sleep(0.3)
        return True

    monkeypatch.setattr(password_utils, 'verify_password', slow_verify)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticking = asyncio.create_task(ticker())
    try:
        assert await password_utils.verify_password_async('secret', 'stored-hash') is True
    finally:
        ticking.cancel()

    assert ticks >= 10, f'event loop was blocked during the password check ({ticks} ticks)'


@pytest.mark.asyncio
async def test_concurrent_hashes_are_bounded(monkeypatch):
    running = 0
    peak = 0
    lock = threading.Lock()

    def slow_hash(_password: str) -> str:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1
        return 'hashed'

    monkeypatch.setattr(password_utils, 'hash_password', slow_hash)

    results = await asyncio.gather(*(password_utils.hash_password_async('pw') for _ in range(12)))

    assert results == ['hashed'] * 12
    assert peak <= password_utils.MAX_CONCURRENT_HASHES


@pytest.mark.asyncio
async def test_missing_hash_still_costs_a_bcrypt_check(monkeypatch):
    calls: list[str] = []
    real_verify = password_utils.verify_password

    def counting_verify(password: str, password_hash: str) -> bool:
        calls.append(password_hash)
        return real_verify(password, password_hash)

    monkeypatch.setattr(password_utils, 'verify_password', counting_verify)

    assert await password_utils.verify_password_async('x' * 200, None) is False
    assert len(calls) == 1 and calls[0].startswith('$2')


@pytest.mark.parametrize(
    ('schema', 'extra'),
    [
        (auth_schemas.EmailRegisterRequest, {'email': 'a@example.org'}),
        (auth_schemas.EmailLoginRequest, {'email': 'a@example.org'}),
        (auth_schemas.PasswordResetRequest, {'token': 't'}),
        (auth_schemas.EmailRegisterStandaloneRequest, {'email': 'a@example.org'}),
    ],
)
def test_passwords_longer_than_72_bytes_are_rejected_by_the_schema(schema, extra):
    schema(password='a' * 72, **extra)
    with pytest.raises(ValidationError):
        schema(password='a' * 73, **extra)
    # 40 Cyrillic letters are 80 bytes: the limit is in bytes, not characters.
    with pytest.raises(ValidationError):
        schema(password='ж' * 40, **extra)


@pytest.mark.parametrize('relative', ['app/cabinet/routes/auth.py', 'app/services/guest_purchase_service.py'])
def test_request_paths_use_the_async_password_helpers(relative):
    source = (ROOT / relative).read_text('utf-8')

    assert not re.search(r'(?<![\w.])(hash_password|verify_password)\(', source), (
        f'{relative} calls bcrypt synchronously on the event loop'
    )
