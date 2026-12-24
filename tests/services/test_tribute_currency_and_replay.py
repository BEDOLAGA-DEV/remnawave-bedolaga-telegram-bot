"""Tribute: донат не в рублях не зачисляется, повтор события без id не зачисляется никогда.

Валюта доната не сверялась: amount в минорных единицах EUR зачислялся как копейки.
У события без created_at ключ был tribute_<tg>_<amount>: неуникальный, поэтому
дубликат ловился только окном в 24 ч, а повтор подписанного тела через сутки
зачислялся второй раз.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select, update

from app.database.models import (
    PromoGroup,
    Subscription,
    Tariff,
    Transaction,
    User,
    UserPromoGroup,
    tariff_promo_groups,
)
from app.services.tribute_service import TributeService
from tests.fixtures.sqlite_memory import memory_session


TABLES = (
    User.__table__,
    Transaction.__table__,
    Subscription.__table__,
    Tariff.__table__,
    PromoGroup.__table__,
    UserPromoGroup.__table__,
    tariff_promo_groups,
)
TG_ID = 5551234


@pytest.fixture
def service_on(monkeypatch):
    def make(db):
        async def fake_get_db():
            yield db

        monkeypatch.setattr('app.services.tribute_service.get_db', fake_get_db)
        monkeypatch.setattr('app.services.tribute_service.emit_transaction_side_effects', AsyncMock())
        monkeypatch.setattr('app.services.referral_service.process_referral_topup', AsyncMock())
        monkeypatch.setattr(
            'app.services.admin_notification_service.AdminNotificationService', MagicMock(return_value=AsyncMock())
        )
        alert = MagicMock()
        monkeypatch.setattr('app.services.tribute_service.alert_logger', alert)
        service = TributeService(bot=AsyncMock())
        monkeypatch.setattr(service, '_cleanup_invoice_message', AsyncMock())
        monkeypatch.setattr(service, '_send_success_notification', AsyncMock())
        return service, alert

    return make


def _donation(*, currency: str | None = 'rub', created_at: str | None = None, sent_at: str = 'x', amount=15000):
    envelope: dict = {
        'name': 'new_donation',
        'sent_at': sent_at,
        'payload': {'donation_request_id': 777, 'amount': amount, 'telegram_user_id': TG_ID},
    }
    if created_at:
        envelope['created_at'] = created_at
    if currency:
        envelope['payload']['currency'] = currency
    return json.dumps(envelope)


async def _state(db) -> tuple[int, int]:
    await db.rollback()
    balance = (await db.execute(select(User.balance_kopeks).where(User.telegram_id == TG_ID))).scalar_one()
    count = (await db.execute(select(func.count()).select_from(Transaction))).scalar_one()
    return balance, count


async def _seed(db) -> None:
    db.add(User(telegram_id=TG_ID, username='payer', balance_kopeks=0, language='ru'))
    await db.commit()


async def test_non_rub_donation_is_not_credited(monkeypatch, service_on):
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        service, alert = service_on(db)

        result = await service.process_webhook(_donation(currency='eur', created_at='2026-12-01T10:00:00Z'))

        assert result == {'status': 'ignored', 'reason': 'unsupported_currency'}
        assert await _state(db) == (0, 0)
        alert.error.assert_called_once()

        # Рубли — как и раньше, ровно один раз.
        assert (await service.process_webhook(_donation(created_at='2026-12-01T10:00:00Z')))['status'] == 'ok'
        assert (await service.process_webhook(_donation(created_at='2026-12-01T10:00:00Z')))['status'] == 'ok'
        assert await _state(db) == (15000, 1)


async def test_event_without_id_is_not_credited_again_after_a_day(monkeypatch, service_on):
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        service, _ = service_on(db)

        assert (await service.process_webhook(_donation(sent_at='2026-12-01T10:00:01Z')))['status'] == 'ok'
        assert await _state(db) == (15000, 1)

        # Сутки спустя — окно старой проверки дубликатов позади.
        await db.execute(update(Transaction).values(created_at=datetime.now(UTC) - timedelta(days=2)))
        await db.commit()

        # Повторная доставка того же события (sent_at у повторов свой).
        assert (await service.process_webhook(_donation(sent_at='2026-12-02T10:00:01Z')))['status'] == 'ok'
        assert await _state(db) == (15000, 1)

        # Другое событие без id (другая сумма) — по-прежнему зачисляется.
        assert (await service.process_webhook(_donation(amount=20000)))['status'] == 'ok'
        assert await _state(db) == (35000, 2)
