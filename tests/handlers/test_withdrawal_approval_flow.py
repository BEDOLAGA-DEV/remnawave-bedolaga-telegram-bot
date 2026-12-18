"""Одобрение заявки на вывод в боте: ровно один раз и с подтверждением риска.

* Два «Одобрить» по одной заявке (два админа в общем чате или двойное нажатие)
  одобряют её один раз: хендлер не читает заявку заранее, сервис берёт её под
  блокировкой со свежим статусом и переводит статус условным UPDATE.
* Заявку с риском не ниже порога первая кнопка не одобряет: админ видит alert
  с оценкой, а на карточке появляется «Одобрить несмотря на риск» — та же
  групповая префиксная кнопка, которая передаёт confirm_risk=True.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import types
from aiogram.enums import ChatType
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.handlers.admin.referrals as admin_referrals
from app.config import Settings, settings
from app.database.models import (
    Base,
    ReferralEarning,
    Transaction,
    TransactionType,
    User,
    WithdrawalRequest,
    WithdrawalRequestStatus,
)
from app.keyboards.group_callbacks import is_group_safe_callback
from app.keyboards.withdrawal import RISK_APPROVE_CALLBACK_PREFIX, get_withdrawal_request_keyboard
from app.localization.texts import get_texts
from app.services.referral_withdrawal_service import RISK_CONFIRMATION_REQUIRED, referral_withdrawal_service
from tests.fixtures.sqlite_memory import ensure_real_aiosqlite


START_BALANCE = 300_000
AMOUNT = 150_000


def _callback(data: str, chat_type: str = ChatType.SUPERGROUP) -> MagicMock:
    callback = MagicMock()
    callback.__class__ = types.CallbackQuery  # @admin_required проверяет isinstance
    callback.data = data
    callback.from_user.id = 10
    callback.from_user.username = 'admin'
    callback.answer = AsyncMock()
    callback.bot.send_message = AsyncMock()
    callback.message.chat.type = chat_type
    callback.message.edit_text = AsyncMock()
    callback.message.edit_reply_markup = AsyncMock()
    return callback


def _callbacks(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


# --- одобрение ровно один раз ---------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_bot_approve_debits_once(monkeypatch, tmp_path) -> None:
    ensure_real_aiosqlite(monkeypatch)
    monkeypatch.setattr(Settings, 'is_admin', lambda self, user_id: True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD', 0)
    # Перерисовка карточки и уведомление пользователю к деньгам отношения не имеют.
    monkeypatch.setattr(admin_referrals, 'view_withdrawal_request', AsyncMock())
    monkeypatch.setattr(admin_referrals, 'get_user_by_id', AsyncMock(return_value=None))

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "withdrawals.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)  # как AsyncSessionLocal

    try:
        async with maker() as seed:
            seed.add_all(
                [
                    User(id=1, telegram_id=1001, first_name='Partner', language='ru', balance_kopeks=START_BALANCE),
                    User(id=10, telegram_id=10, first_name='Admin A', language='ru'),
                    User(id=11, telegram_id=11, first_name='Admin B', language='ru'),
                ]
            )
            # Реферальный доход покрывает заявку: одобрение заново сверяет право на вывод.
            seed.add(
                ReferralEarning(
                    user_id=1,
                    referral_id=11,
                    amount_kopeks=START_BALANCE,
                    reason='referral_commission_topup',
                    created_at=datetime.now(UTC) - timedelta(days=60),
                )
            )
            # Заявка без удержания (создана до него): одобрение списывает сумму.
            seed.add(WithdrawalRequest(id=7, user_id=1, amount_kopeks=AMOUNT, payment_details='SBP +7 900'))
            await seed.commit()

        original_approve = referral_withdrawal_service.approve_request
        first_results: list[tuple[bool, str]] = []

        async def approve_with_concurrent_admin(db, request_id, admin_id, comment=None, **kwargs):
            # Админ A в другой сессии успевает одобрить заявку раньше хендлера B.
            async with maker() as other:
                first_results.append(await original_approve(other, request_id, 11))
            return await original_approve(db, request_id, admin_id, comment, **kwargs)

        monkeypatch.setattr(referral_withdrawal_service, 'approve_request', approve_with_concurrent_admin)

        admin_b = MagicMock(id=10, language='ru')
        callback = _callback('admin_withdrawal_approve_7')
        async with maker() as handler_session:
            # Хендлеру прошлой версии заявка уже лежала в identity map со статусом pending.
            await handler_session.get(WithdrawalRequest, 7)
            await admin_referrals.approve_withdrawal_request(callback, admin_b, handler_session)

        async with maker() as check:
            balance = (await check.get(User, 1)).balance_kopeks
            status = (await check.get(WithdrawalRequest, 7)).status
            debits = await check.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.user_id == 1, Transaction.type == TransactionType.WITHDRAWAL.value
                )
            )
    finally:
        await engine.dispose()

    assert first_results == [(True, '')]
    assert status == WithdrawalRequestStatus.APPROVED.value
    assert (balance, debits) == (START_BALANCE - AMOUNT, 1)
    alert = callback.answer.await_args
    assert alert.kwargs.get('show_alert') is True
    assert 'обработана' in alert.args[0]


@pytest.mark.asyncio
async def test_handlers_do_not_preload_the_request(monkeypatch) -> None:
    """Предварительное чтение заявки оседало в identity map и маскировало конкурентное решение."""
    monkeypatch.setattr(Settings, 'is_admin', lambda self, user_id: True)
    monkeypatch.setattr(
        admin_referrals.referral_withdrawal_service, 'reject_request', AsyncMock(return_value=(False, 'x'))
    )
    monkeypatch.setattr(
        admin_referrals.referral_withdrawal_service, 'complete_request', AsyncMock(return_value=(False, 'x'))
    )
    db = AsyncMock()
    admin = MagicMock(id=10, language='ru')

    await admin_referrals.reject_withdrawal_request(_callback('admin_withdrawal_reject_7'), admin, db)
    await admin_referrals.complete_withdrawal_request(_callback('admin_withdrawal_complete_7'), admin, db)

    db.execute.assert_not_awaited()
    db.get.assert_not_awaited()


# --- подтверждение риска ----------------------------------------------------------------


def _pending_request(score: int = 85) -> MagicMock:
    request = MagicMock()
    request.id = 7
    request.user_id = 42
    request.status = WithdrawalRequestStatus.PENDING.value
    request.risk_score = score
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize('chat_type', [ChatType.SUPERGROUP, ChatType.PRIVATE])
async def test_risky_request_shows_confirmation_button_instead_of_approving(monkeypatch, chat_type) -> None:
    monkeypatch.setattr(Settings, 'is_admin', lambda self, user_id: True)
    monkeypatch.setattr(settings, 'REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD', 70)
    approve = AsyncMock(return_value=(False, RISK_CONFIRMATION_REQUIRED))
    monkeypatch.setattr(admin_referrals.referral_withdrawal_service, 'approve_request', approve)
    view = AsyncMock()
    monkeypatch.setattr(admin_referrals, 'view_withdrawal_request', view)
    db = AsyncMock()
    db.get = AsyncMock(return_value=_pending_request())
    callback = _callback('admin_withdrawal_approve_7', chat_type)

    await admin_referrals.approve_withdrawal_request(callback, MagicMock(id=10, language='ru'), db)

    approve.assert_awaited_once_with(db, 7, 10, confirm_risk=False)
    alert = callback.answer.await_args
    assert alert.kwargs['show_alert'] is True
    assert '85/100' in alert.args[0]
    assert '70' in alert.args[0]
    callbacks = _callbacks(callback.message.edit_reply_markup.await_args.kwargs['reply_markup'])
    assert callbacks[0] == f'{RISK_APPROVE_CALLBACK_PREFIX}7'
    assert 'admin_withdrawal_approve_7' not in callbacks
    view.assert_not_awaited()
    callback.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmation_button_approves_with_confirm_risk(monkeypatch) -> None:
    monkeypatch.setattr(Settings, 'is_admin', lambda self, user_id: True)
    approve = AsyncMock(return_value=(True, ''))
    monkeypatch.setattr(admin_referrals.referral_withdrawal_service, 'approve_request', approve)
    monkeypatch.setattr(admin_referrals, 'view_withdrawal_request', AsyncMock())
    monkeypatch.setattr(admin_referrals, 'get_user_by_id', AsyncMock(return_value=None))
    db = AsyncMock()
    db.get = AsyncMock(return_value=_pending_request())

    await admin_referrals.approve_withdrawal_request(
        _callback(f'{RISK_APPROVE_CALLBACK_PREFIX}7'), MagicMock(id=10, language='ru'), db
    )

    approve.assert_awaited_once_with(db, 7, 10, confirm_risk=True)


def test_risk_button_fits_callback_limit_and_works_in_group_chat() -> None:
    callback_data = f'{RISK_APPROVE_CALLBACK_PREFIX}{2**31 - 1}'
    assert len(callback_data.encode()) <= 64
    assert is_group_safe_callback(callback_data)

    markup = get_withdrawal_request_keyboard(
        2**31 - 1, WithdrawalRequestStatus.PENDING.value, role='group', confirm_risk=True
    )
    assert _callbacks(markup) == [callback_data, f'admin_withdrawal_reject_{2**31 - 1}']


@pytest.mark.parametrize('language', ['ru', 'en', 'ua', 'zh', 'fa'])
def test_risk_alert_fits_telegram_alert_limit(language) -> None:
    text = get_texts(language).t('ADMIN_WITHDRAWAL_RISK_CONFIRM_ALERT', '').format(score=100, threshold=100)
    assert text
    assert len(text) <= 200
