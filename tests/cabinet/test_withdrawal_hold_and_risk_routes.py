"""Кабинет: удержание по заявке, подтверждение риска и оспоренный платёж.

Маршруты вызываются напрямую с SQLite-сессией: проверяются коды ответа и поля,
на которые опирается фронтенд кабинета (контракт в .claude/execution).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select

from app.cabinet.dependencies import get_cabinet_db
from app.cabinet.routes import admin_users, admin_withdrawals, referral as referral_routes, withdrawal
from app.cabinet.schemas.users import DisputeDepositRequest
from app.cabinet.schemas.withdrawals import AdminApproveWithdrawalRequest
from app.config import settings
from app.database.crud import transaction as transaction_crud
from app.database.models import (
    Base,
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
    WithdrawalRequest,
    WithdrawalRequestStatus,
)
from app.services.referral_withdrawal_service import referral_withdrawal_service
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)
PARTNER, REFEREE, ADMIN = 1, 2, 10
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
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD', 70)
    monkeypatch.setattr(settings, 'BOT_TOKEN', '')  # без уведомлений в Telegram
    monkeypatch.setattr(transaction_crud, 'emit_transaction_side_effects', AsyncMock())


async def _seed(db) -> tuple[User, User, User]:
    partner = User(id=PARTNER, telegram_id=1001, first_name='Partner', language='ru', balance_kopeks=EARNED)
    referee = User(id=REFEREE, telegram_id=1002, first_name='Referee', language='ru', referred_by_id=PARTNER)
    admin = User(id=ADMIN, telegram_id=10, first_name='Admin', language='ru')
    db.add_all([partner, referee, admin])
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
    return partner, referee, admin


async def _held_request(db, *, risk_score: int = 0) -> WithdrawalRequest:
    request, error = await referral_withdrawal_service.create_withdrawal_request(
        db, user_id=PARTNER, amount_kopeks=EARNED, payment_details='SBP'
    )
    assert request is not None, error
    request.risk_score = risk_score
    await db.commit()
    return request


# --- пользователь: баланс, история, отмена ------------------------------------------


@pytest.mark.asyncio
async def test_balance_and_history_show_the_hold(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        partner, _referee, _admin = await _seed(db)
        request = await _held_request(db)

        balance = await withdrawal.get_withdrawal_balance(user=partner, db=db)
        assert (balance.pending, balance.pending_held, balance.available_total) == (EARNED, EARNED, 0)
        assert (balance.maturing_kopeks, balance.earning_hold_days) == (0, 0)

        history = await withdrawal.get_withdrawal_history(user=partner, db=db)
        item = history.items[0]
        assert (item.id, item.is_amount_held, item.is_hold_released) == (request.id, True, False)


@pytest.mark.asyncio
async def test_cancel_returns_hold_and_reports_status_codes(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        partner, referee, _admin = await _seed(db)
        request = await _held_request(db)

        with pytest.raises(HTTPException) as foreign:
            await withdrawal.cancel_withdrawal(request_id=request.id, user=referee, db=db)
        assert foreign.value.status_code == 404

        assert await withdrawal.cancel_withdrawal(request_id=request.id, user=partner, db=db) == {'success': True}
        assert await db.scalar(select(User.balance_kopeks).where(User.id == PARTNER)) == EARNED

        with pytest.raises(HTTPException) as again:
            await withdrawal.cancel_withdrawal(request_id=request.id, user=partner, db=db)
        assert again.value.status_code == 400

        history = await withdrawal.get_withdrawal_history(user=partner, db=db)
        assert history.items[0].status == WithdrawalRequestStatus.CANCELLED.value
        assert history.items[0].is_hold_released is True


@pytest.mark.asyncio
async def test_referral_info_uses_the_withdrawal_formula(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        partner, _referee, _admin = await _seed(db)
        await _held_request(db)

        info = await referral_routes.get_referral_info(user=partner, db=db)

        assert info.available_balance_kopeks == 0  # всё удержано под заявку
        assert info.maturing_kopeks == 0


# --- админ: подтверждение риска -------------------------------------------------------


@pytest.mark.asyncio
async def test_risky_approve_needs_confirm_risk(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        _partner, _referee, admin = await _seed(db)
        request = await _held_request(db, risk_score=85)

        detail = await admin_withdrawals.get_withdrawal_detail(withdrawal_id=request.id, admin=admin, db=db)
        assert (detail.requires_risk_confirmation, detail.risk_confirm_threshold) == (True, 70)
        assert (detail.is_amount_held, detail.is_hold_released) == (True, False)
        listed = await admin_withdrawals.list_withdrawals(
            withdrawal_status=None, offset=0, limit=50, admin=admin, db=db
        )
        assert listed.items[0].requires_risk_confirmation is True

        with pytest.raises(HTTPException) as conflict:
            await admin_withdrawals.approve_withdrawal(
                withdrawal_id=request.id, request=AdminApproveWithdrawalRequest(), admin=admin, db=db
            )
        assert conflict.value.status_code == 409
        assert conflict.value.detail['code'] == 'risk_confirmation_required'
        assert (conflict.value.detail['risk_score'], conflict.value.detail['threshold']) == (85, 70)
        assert (
            conflict.value.detail['message'] == 'Высокий риск (85). Подтвердите одобрение в боте или обновите кабинет'
        )
        assert (await db.get(WithdrawalRequest, request.id)).status == WithdrawalRequestStatus.PENDING.value

        result = await admin_withdrawals.approve_withdrawal(
            withdrawal_id=request.id,
            request=AdminApproveWithdrawalRequest(comment='checked', confirm_risk=True),
            admin=admin,
            db=db,
        )
        assert result == {'success': True}
        stored = await db.get(WithdrawalRequest, request.id)
        assert stored.status == WithdrawalRequestStatus.APPROVED.value
        assert 'Одобрено с подтверждением риска 85/100' in stored.admin_comment


# --- админ: оспоренный платёж -----------------------------------------------------------


@pytest.mark.asyncio
async def test_dispute_route_reverses_commission_and_is_idempotent(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        _partner, _referee, admin = await _seed(db)
        deposit = Transaction(
            user_id=REFEREE,
            type=TransactionType.DEPOSIT.value,
            amount_kopeks=500_000,
            payment_method='cloudpayments',
            is_completed=True,
        )
        db.add(deposit)
        await db.commit()
        db.add(
            ReferralEarning(
                user_id=PARTNER,
                referral_id=REFEREE,
                amount_kopeks=20_000,
                reason='referral_commission_topup',
                source_transaction_id=deposit.id,
            )
        )
        await db.commit()

        response = await admin_users.dispute_user_deposit(
            user_id=REFEREE,
            transaction_id=deposit.id,
            request=DisputeDepositRequest(reason='bank dispute'),
            admin=admin,
            db=db,
        )
        assert response.already_disputed is False
        assert (response.earnings_reversed, response.reversed_kopeks, response.debited_kopeks) == (1, 20_000, 20_000)
        assert response.shortfall_kopeks == 0
        assert await db.scalar(select(User.balance_kopeks).where(User.id == PARTNER)) == EARNED - 20_000

        repeat = await admin_users.dispute_user_deposit(
            user_id=REFEREE, transaction_id=deposit.id, request=DisputeDepositRequest(), admin=admin, db=db
        )
        assert repeat.already_disputed is True
        assert repeat.debited_kopeks == 0

        transactions = await admin_users.get_user_transactions(
            user_id=REFEREE, offset=0, limit=50, transaction_type=None, admin=admin, db=db
        )
        disputed = next(t for t in transactions['transactions'] if t.id == deposit.id)
        assert disputed.disputed_at is not None
        assert disputed.dispute_reason == 'bank dispute'


@pytest.mark.asyncio
async def test_dispute_route_errors(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        _partner, _referee, admin = await _seed(db)
        reward = Transaction(user_id=PARTNER, type=TransactionType.REFERRAL_REWARD.value, amount_kopeks=100)
        db.add(reward)
        await db.commit()

        with pytest.raises(HTTPException) as missing:
            await admin_users.dispute_user_deposit(
                user_id=REFEREE, transaction_id=999, request=DisputeDepositRequest(), admin=admin, db=db
            )
        assert missing.value.status_code == 404

        with pytest.raises(HTTPException) as foreign:
            await admin_users.dispute_user_deposit(
                user_id=REFEREE, transaction_id=reward.id, request=DisputeDepositRequest(), admin=admin, db=db
            )
        assert foreign.value.status_code == 404

        with pytest.raises(HTTPException) as not_payment:
            await admin_users.dispute_user_deposit(
                user_id=PARTNER, transaction_id=reward.id, request=DisputeDepositRequest(), admin=admin, db=db
            )
        assert not_payment.value.status_code == 400
        assert not_payment.value.detail['code'] == 'not_disputable'


@pytest.mark.asyncio
async def test_dispute_without_body_over_http(monkeypatch) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        deposit = Transaction(
            user_id=REFEREE,
            type=TransactionType.DEPOSIT.value,
            amount_kopeks=500_000,
            payment_method='cloudpayments',
            is_completed=True,
        )
        db.add(deposit)
        await db.commit()
        db.add(
            ReferralEarning(
                user_id=PARTNER,
                referral_id=REFEREE,
                amount_kopeks=20_000,
                reason='referral_commission_topup',
                source_transaction_id=deposit.id,
            )
        )
        await db.commit()

        app = FastAPI()
        app.include_router(admin_users.router, prefix='/cabinet')
        app.dependency_overrides[get_cabinet_db] = lambda: db
        route = next(r for r in admin_users.router.routes if r.path.endswith('/dispute'))
        for dependency in route.dependant.dependencies:
            if dependency.name == 'admin':
                app.dependency_overrides[dependency.call] = lambda: SimpleNamespace(id=ADMIN)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://cabinet.example'
        ) as client:
            # Причина не указана — кабинет шлёт POST без тела.
            response = await client.post(f'/cabinet/admin/users/{REFEREE}/transactions/{deposit.id}/dispute')

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body['already_disputed'], body['earnings_reversed'], body['debited_kopeks']) == (False, 1, 20_000)
        stored = await db.get(Transaction, deposit.id)
        assert stored.disputed_at is not None
        assert stored.dispute_reason is None
