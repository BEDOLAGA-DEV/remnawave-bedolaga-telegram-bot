"""Бот: пользователь отменяет свою заявку на вывод в ожидании.

Экран вывода показывает кнопку «Отменить заявку» для своей заявки в ожидании;
подтверждение отменяет её через сервис, и удержанная сумма возвращается на
баланс. Чужой номер заявки не отменяет ничего.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

import app.handlers.referral as referral_handlers
from app.config import settings
from app.database.models import Base, ReferralEarning, User, WithdrawalRequest, WithdrawalRequestStatus
from app.handlers.referral import (
    REVOKE_ASK_CALLBACK_PREFIX,
    REVOKE_CONFIRM_CALLBACK_PREFIX,
    ask_revoke_withdrawal_request,
    revoke_withdrawal_request,
    show_withdrawal_info,
)
from app.services.referral_withdrawal_service import referral_withdrawal_service
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)
PARTNER, REFEREE, STRANGER = 1, 2, 3
EARNED = 150_000


@pytest.fixture(autouse=True)
def withdrawal_on(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS', 100_000)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_COOLDOWN_DAYS', 30)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_TEST_MODE', False)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE', True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD', 0)


@pytest.fixture
def screen(monkeypatch) -> AsyncMock:
    render = AsyncMock()
    monkeypatch.setattr(referral_handlers, 'edit_or_answer_photo', render)
    return render


def _callback(data: str) -> MagicMock:
    callback = MagicMock()
    callback.data = data
    callback.answer = AsyncMock()
    return callback


def _callbacks(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row if button.callback_data]


async def _seed_held_request(db) -> int:
    db.add_all(
        [
            User(id=PARTNER, telegram_id=1001, first_name='Partner', language='ru', balance_kopeks=EARNED),
            User(id=REFEREE, telegram_id=1002, first_name='Referee', language='ru', referred_by_id=PARTNER),
            User(id=STRANGER, telegram_id=1003, first_name='Stranger', language='ru'),
        ]
    )
    await db.flush()
    db.add(
        ReferralEarning(
            user_id=PARTNER,
            referral_id=REFEREE,
            amount_kopeks=EARNED,
            reason='referral_commission_topup',
            created_at=datetime.now(UTC) - timedelta(days=60),
        )
    )
    await db.commit()
    request, error = await referral_withdrawal_service.create_withdrawal_request(
        db, user_id=PARTNER, amount_kopeks=EARNED, payment_details='SBP'
    )
    assert request is not None, error
    return request.id


async def _balance(db, user_id: int = PARTNER) -> int:
    return await db.scalar(select(User.balance_kopeks).where(User.id == user_id))


@pytest.mark.asyncio
async def test_owner_revokes_pending_request_and_gets_the_hold_back(monkeypatch, screen) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        request_id = await _seed_held_request(db)
        assert await _balance(db) == 0
        partner = await db.get(User, PARTNER)

        await show_withdrawal_info(_callback('referral_withdrawal'), partner, db, AsyncMock())
        ask_data = f'{REVOKE_ASK_CALLBACK_PREFIX}{request_id}'
        assert ask_data in _callbacks(screen.await_args.args[2])

        await ask_revoke_withdrawal_request(_callback(ask_data), partner, db)
        confirm_data = f'{REVOKE_CONFIRM_CALLBACK_PREFIX}{request_id}'
        assert confirm_data in _callbacks(screen.await_args.args[2])

        done = _callback(confirm_data)
        await revoke_withdrawal_request(done, partner, db, AsyncMock())

        request = await db.get(WithdrawalRequest, request_id, populate_existing=True)
        assert request.status == WithdrawalRequestStatus.CANCELLED.value
        assert request.is_hold_released
        assert await _balance(db) == EARNED
        assert done.answer.await_args.kwargs['show_alert'] is True
        # Экран перерисован без кнопки отмены.
        assert confirm_data not in _callbacks(screen.await_args.args[2])
        assert ask_data not in _callbacks(screen.await_args.args[2])


@pytest.mark.asyncio
async def test_foreign_request_cannot_be_revoked(monkeypatch, screen) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        request_id = await _seed_held_request(db)
        stranger = await db.get(User, STRANGER)

        asking = _callback(f'{REVOKE_ASK_CALLBACK_PREFIX}{request_id}')
        await ask_revoke_withdrawal_request(asking, stranger, db)
        assert asking.answer.await_args.kwargs['show_alert'] is True

        confirming = _callback(f'{REVOKE_CONFIRM_CALLBACK_PREFIX}{request_id}')
        await revoke_withdrawal_request(confirming, stranger, db, AsyncMock())
        assert confirming.answer.await_args.kwargs['show_alert'] is True

        request = await db.get(WithdrawalRequest, request_id, populate_existing=True)
        assert request.status == WithdrawalRequestStatus.PENDING.value
        assert await _balance(db) == 0
        screen.assert_not_awaited()


def test_revoke_callbacks_fit_the_limit_and_do_not_collide() -> None:
    import re

    biggest = 2**31 - 1
    ask = f'{REVOKE_ASK_CALLBACK_PREFIX}{biggest}'
    confirm = f'{REVOKE_CONFIRM_CALLBACK_PREFIX}{biggest}'
    assert len(confirm.encode()) <= 64
    assert re.match(referral_handlers._REVOKE_ASK_PATTERN, ask)
    assert not re.match(referral_handlers._REVOKE_ASK_PATTERN, confirm)
    assert re.match(referral_handlers._REVOKE_CONFIRM_PATTERN, confirm)
    for data in (ask, confirm):
        assert data != 'referral_withdrawal_cancel'
        assert not data.startswith('referral_withdrawal_amount_')
