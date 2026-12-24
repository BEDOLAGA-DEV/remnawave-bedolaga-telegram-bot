"""WATA: подписанное «Paid» засчитывается только своему платежу.

Ключ подписи WATA общий для всех мерчантов, а orderId выбирает создатель
ссылки. Уведомление об оплате 10 ₽ на чужом терминале с нашим orderId
проходило подпись и зачисляло локальную сумму счёта (порт repro_wata.py).
Теперь сумма, валюта, терминал и платёжная ссылка должны совпасть.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.database.models import (
    PromoGroup,
    Subscription,
    Tariff,
    Transaction,
    User,
    UserPromoGroup,
    WataPayment,
    tariff_promo_groups,
)
from app.services.payment.wata import WataPaymentMixin
from tests.fixtures.sqlite_memory import memory_session


TABLES = (
    User.__table__,
    Transaction.__table__,
    WataPayment.__table__,
    Subscription.__table__,
    Tariff.__table__,
    PromoGroup.__table__,
    UserPromoGroup.__table__,
    tariff_promo_groups,
)
ORDER_ID = 'wata_1_aaaaaaaaaaaa'


class _Service(WataPaymentMixin):
    bot = None


@pytest.fixture(autouse=True)
def quiet_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'WATA_TERMINAL_PUBLIC_ID', None, raising=False)
    monkeypatch.setattr('app.database.crud.transaction.emit_transaction_side_effects', AsyncMock())
    monkeypatch.setattr('app.services.referral_service.process_referral_topup', AsyncMock())


async def _seed(db) -> int:
    user = User(telegram_id=555000111, username='payer', balance_kopeks=0, language='ru')
    db.add(user)
    await db.flush()
    db.add(
        WataPayment(
            user_id=user.id,
            payment_link_id='bot-link-1',
            order_id=ORDER_ID,
            amount_kopeks=5_000_000,
            currency='RUB',
            status='Opened',
            is_paid=False,
            terminal_public_id='BOT-TERMINAL',
        )
    )
    await db.commit()
    return user.id


def _paid(**overrides) -> dict:
    payload = {
        'transactionType': 'CardCrypto',
        'transactionId': '3a0b5c1e-0000-4000-8000-000000000001',
        'transactionStatus': 'Paid',
        'amount': 50000.0,
        'currency': 'RUB',
        'orderId': ORDER_ID,
        'paymentLinkId': 'bot-link-1',
        'terminalPublicId': 'BOT-TERMINAL',
    }
    payload.update(overrides)
    return payload


async def _state(db, uid: int) -> tuple[int, int]:
    await db.rollback()
    balance = (await db.execute(select(User.balance_kopeks).where(User.id == uid))).scalar_one()
    count = (await db.execute(select(func.count()).select_from(Transaction))).scalar_one()
    return balance, count


@pytest.mark.parametrize(
    'overrides',
    [
        pytest.param(
            {'amount': 10.0, 'paymentLinkId': 'attacker-link-9', 'terminalPublicId': 'ATTACKER-TERMINAL'},
            id='repro-foreign-terminal',
        ),
        pytest.param({'amount': 10.0}, id='amount'),
        pytest.param({'amount': None}, id='no-amount'),
        pytest.param({'currency': 'USD'}, id='currency'),
        pytest.param({'terminalPublicId': 'ATTACKER-TERMINAL'}, id='terminal'),
        pytest.param({'paymentLinkId': 'attacker-link-9'}, id='payment-link'),
    ],
)
async def test_foreign_paid_notification_is_not_credited(monkeypatch, overrides):
    async with memory_session(monkeypatch, TABLES) as db:
        uid = await _seed(db)

        assert await _Service().process_wata_webhook(db, _paid(**overrides)) is False

        assert await _state(db, uid) == (0, 0)
        payment = (await db.execute(select(WataPayment))).scalar_one()
        assert payment.is_paid is False


async def test_matching_paid_notification_is_credited_once(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        uid = await _seed(db)
        service = _Service()

        assert await service.process_wata_webhook(db, _paid()) is True
        assert await _state(db, uid) == (5_000_000, 1)

        # Повторная доставка того же уведомления ничего не добавляет.
        assert await service.process_wata_webhook(db, _paid()) is True
        assert await _state(db, uid) == (5_000_000, 1)
