"""Pal24: Status=SUCCESS из постбэка не зачисляет без подтверждения API.

Подпись SignatureValue = MD5(OutSum:InvId:token) не покрывает Status, поэтому
подпись постбэка FAIL по тому же счёту годилась и для Status=SUCCESS, и
локальная сумма зачислялась (порт repro_pal24_status.py). Теперь оплату
подтверждает статус счёта в API, а платёж ищется по подписанному InvId,
неподписанный BillId только сверяется.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.database.models import (
    Pal24Payment,
    PromoGroup,
    Subscription,
    Tariff,
    Transaction,
    User,
    UserPromoGroup,
    tariff_promo_groups,
)
from app.external.pal24_client import Pal24APIError, Pal24Client
from app.services.pal24_service import Pal24Service
from app.services.payment.pal24 import Pal24PaymentMixin
from tests.fixtures.sqlite_memory import memory_session


TABLES = (
    User.__table__,
    Transaction.__table__,
    Pal24Payment.__table__,
    Subscription.__table__,
    Tariff.__table__,
    PromoGroup.__table__,
    UserPromoGroup.__table__,
    tariff_promo_groups,
)


class _Pal24Api:
    BILL_SUCCESS_STATES = Pal24Service.BILL_SUCCESS_STATES

    def __init__(self, result):
        self.get_bill_status = (
            AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)
        )


class _Service(Pal24PaymentMixin):
    bot = None

    def __init__(self, api):
        self.pal24_service = api


@pytest.fixture(autouse=True)
def quiet_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'PAL24_API_TOKEN', 'fake-pal24-token', raising=False)
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr('app.services.referral_service.process_referral_topup', AsyncMock())


async def _seed(db) -> int:
    user = User(telegram_id=555000111, username='payer', balance_kopeks=0, language='ru')
    db.add(user)
    await db.flush()
    for bill, order in (('BILL-1', 'pal24_1_x'), ('BILL-2', 'pal24_1_y')):
        db.add(
            Pal24Payment(
                user_id=user.id,
                bill_id=bill,
                order_id=order,
                amount_kopeks=1_000_000,
                currency='RUB',
                type='normal',
                status='NEW',
                is_paid=False,
            )
        )
    await db.commit()
    return user.id


def _postback(inv_id: str = 'pal24_1_x', **extra) -> dict:
    """Ровно то, что пропускает Pal24Service.parse_callback: подпись не зависит от Status."""
    payload = {
        'InvId': inv_id,
        'OutSum': '10000.00',
        'Status': 'SUCCESS',
        'SignatureValue': Pal24Client.calculate_signature('10000.00', inv_id),
    }
    payload.update(extra)
    return Pal24Service.parse_callback(payload)


async def _state(db, uid: int) -> tuple[int, int]:
    await db.rollback()
    balance = (await db.execute(select(User.balance_kopeks).where(User.id == uid))).scalar_one()
    count = (await db.execute(select(func.count()).select_from(Transaction))).scalar_one()
    return balance, count


@pytest.mark.parametrize(
    'api_result',
    [
        pytest.param({'success': True, 'status': 'NEW'}, id='bill-new'),
        pytest.param({'success': True, 'bill': {'status': 'FAIL'}}, id='bill-fail'),
        pytest.param({}, id='no-status'),
        pytest.param(Pal24APIError('503'), id='api-error'),
    ],
)
async def test_success_postback_not_confirmed_by_api_is_not_credited(monkeypatch, api_result):
    async with memory_session(monkeypatch, TABLES) as db:
        uid = await _seed(db)
        api = _Pal24Api(api_result)

        assert await _Service(api).process_pal24_callback(db, _postback()) is False

        api.get_bill_status.assert_awaited_once_with('BILL-1')
        assert await _state(db, uid) == (0, 0)


async def test_unsigned_bill_id_cannot_redirect_to_another_payment(monkeypatch):
    """Подписанный InvId одного счёта и BillId другого — отказ, а не оплата второго."""
    async with memory_session(monkeypatch, TABLES) as db:
        uid = await _seed(db)
        api = _Pal24Api({'success': True, 'status': 'SUCCESS'})

        assert await _Service(api).process_pal24_callback(db, _postback('pal24_1_x', BillId='BILL-2')) is False

        assert await _state(db, uid) == (0, 0)


async def test_confirmed_payment_is_credited_once(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        uid = await _seed(db)
        service = _Service(_Pal24Api({'success': True, 'status': 'SUCCESS'}))

        assert await service.process_pal24_callback(db, _postback(BillId='BILL-1')) is True
        assert await _state(db, uid) == (1_000_000, 1)

        assert await service.process_pal24_callback(db, _postback(BillId='BILL-1')) is True
        assert await _state(db, uid) == (1_000_000, 1)
