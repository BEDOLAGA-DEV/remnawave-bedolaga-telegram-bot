"""Уведомление админам об активации персональной скидки из промо-предложения.

Раньше о том, что пользователь активировал выданную ему скидку, в админ-чат не
приходило ничего: проверить это можно было только запросом в базу. Выдача
предложений по-прежнему не уведомляется — автоматика рассылает их десятками в
сутки. Здесь закреплены текст уведомления и то, что его шлют все три места
активации: бот, кабинет и мини-приложение. Тестовый доступ — не скидка, и
истёкшее предложение ничего не активирует: в этих случаях уведомления нет.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.localization.texts import get_texts
from app.services.admin_notification_service import AdminNotificationService, NotificationCategory
from app.utils.timezone import format_local_datetime


def _user(**overrides) -> SimpleNamespace:
    base = dict(
        id=7,
        telegram_id=555,
        email=None,
        username='durov',
        first_name='Егор',
        language='ru',
        promo_offer_discount_percent=0,
        promo_offer_discount_source=None,
        promo_offer_discount_expires_at=None,
        updated_at=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _offer(**overrides) -> SimpleNamespace:
    base = dict(
        id=42,
        user_id=7,
        claimed_at=None,
        is_active=True,
        expires_at=datetime.now(UTC) + timedelta(hours=5),
        effect_type='percent_discount',
        discount_percent=20,
        bonus_amount_kopeks=0,
        notification_type='expired_discount_wave3',
        extra_data=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _db() -> SimpleNamespace:
    return SimpleNamespace(commit=AsyncMock(), refresh=AsyncMock())


def _service(monkeypatch, sent: list) -> AdminNotificationService:
    service = AdminNotificationService(bot=SimpleNamespace())
    service.enabled = True
    service.chat_id = -1001

    async def fake_texts(db=None):
        return get_texts('ru')

    async def fake_send(text, reply_markup=None, *, category=None, thread_id=None):
        sent.append((text, category))
        return True

    monkeypatch.setattr(service, '_notification_texts', fake_texts)
    monkeypatch.setattr(service, '_send_message', fake_send)
    return service


class _RecordingService:
    """Подмена AdminNotificationService: запоминает вызовы, ничего не шлёт."""

    def __init__(self, calls: list) -> None:
        self.calls = calls

    async def send_discount_offer_claim_notification(self, db, user, offer, discount_percent, discount_expires_at):
        self.calls.append((user, offer, discount_percent, discount_expires_at))
        return True


# --- текст уведомления -------------------------------------------------------


async def test_text_names_user_discount_source_and_deadline(monkeypatch):
    sent: list = []
    service = _service(monkeypatch, sent)
    expires = datetime(2026, 12, 12, 17, 23, tzinfo=UTC)

    ok = await service.send_discount_offer_claim_notification(None, _user(), _offer(), 20, expires)

    assert ok is True
    [(text, category)] = sent
    assert category is NotificationCategory.PROMO
    assert '🎁 <b>АКТИВАЦИЯ ПЕРСОНАЛЬНОЙ СКИДКИ</b>' in text
    assert '👤 <b>Пользователь:</b> Егор' in text
    assert '<code>555</code>' in text
    assert 'https://t.me/durov' in text
    assert '💸 Скидка: 20%' in text
    assert '🏷 Источник: expired_discount_wave3' in text
    assert f'⏳ Срок действия скидки: до {format_local_datetime(expires, "%d.%m.%Y %H:%M")}' in text


async def test_discount_without_deadline_lasts_until_first_purchase(monkeypatch):
    sent: list = []
    service = _service(monkeypatch, sent)

    await service.send_discount_offer_claim_notification(None, _user(), _offer(), 20, None)

    [(text, _)] = sent
    assert '⏳ Срок действия скидки: до первой покупки' in text


async def test_source_is_html_escaped(monkeypatch):
    sent: list = []
    service = _service(monkeypatch, sent)

    await service.send_discount_offer_claim_notification(None, _user(), _offer(notification_type='<b>x</b>'), 20, None)

    [(text, _)] = sent
    assert '🏷 Источник: &lt;b&gt;x&lt;/b&gt;' in text


async def test_nothing_is_sent_when_notifications_are_off(monkeypatch):
    sent: list = []
    service = _service(monkeypatch, sent)
    service.enabled = False

    ok = await service.send_discount_offer_claim_notification(None, _user(), _offer(), 20, None)

    assert ok is False
    assert sent == []


async def test_send_failure_does_not_raise(monkeypatch):
    service = _service(monkeypatch, [])

    async def broken_send(*args, **kwargs):
        raise RuntimeError('telegram is down')

    monkeypatch.setattr(service, '_send_message', broken_send)

    assert await service.send_discount_offer_claim_notification(None, _user(), _offer(), 20, None) is False


# --- бот -----------------------------------------------------------------------


def _patch_bot_handler(monkeypatch, offer, calls: list):
    from app.handlers.subscription import promo

    monkeypatch.setattr(promo, 'AdminNotificationService', lambda bot: _RecordingService(calls))
    monkeypatch.setattr(promo, 'get_offer_by_id', AsyncMock(return_value=offer))
    monkeypatch.setattr(promo, 'mark_offer_claimed', AsyncMock(return_value=offer))
    return promo


def _callback(offer_id: int = 42) -> SimpleNamespace:
    return SimpleNamespace(
        data=f'claim_discount_{offer_id}',
        bot=SimpleNamespace(),
        answer=AsyncMock(),
        message=SimpleNamespace(answer=AsyncMock()),
    )


async def test_bot_discount_claim_notifies_admins(monkeypatch):
    calls: list = []
    offer = _offer()
    user = _user()
    promo = _patch_bot_handler(monkeypatch, offer, calls)

    await promo.claim_discount_offer(_callback(), user, _db())

    assert len(calls) == 1
    notified_user, notified_offer, percent, expires_at = calls[0]
    assert notified_user is user
    assert notified_offer is offer
    assert percent == 20
    assert expires_at is None
    assert user.promo_offer_discount_percent == 20


async def test_bot_test_access_claim_does_not_notify(monkeypatch):
    calls: list = []
    offer = _offer(effect_type='test_access')
    promo = _patch_bot_handler(monkeypatch, offer, calls)
    monkeypatch.setattr(
        promo.promo_offer_service,
        'grant_test_access',
        AsyncMock(return_value=(True, ['squad'], datetime.now(UTC) + timedelta(hours=1), None)),
    )

    await promo.claim_discount_offer(_callback(), _user(), _db())

    assert calls == []


async def test_bot_expired_offer_does_not_notify(monkeypatch):
    calls: list = []
    offer = _offer(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    promo = _patch_bot_handler(monkeypatch, offer, calls)

    await promo.claim_discount_offer(_callback(), _user(), _db())

    assert calls == []


# --- кабинет -------------------------------------------------------------------


def _with_recording(calls: list):
    async def fake_with_admin_notification_service(handler):
        await handler(_RecordingService(calls))

    return fake_with_admin_notification_service


def _patch_cabinet(monkeypatch, offer, calls: list):
    from app.cabinet.routes import promo as cabinet_promo

    monkeypatch.setattr(cabinet_promo, 'with_admin_notification_service', _with_recording(calls))
    monkeypatch.setattr(cabinet_promo, 'get_offer_by_id', AsyncMock(return_value=offer))
    monkeypatch.setattr(cabinet_promo, 'mark_offer_claimed', AsyncMock(return_value=offer))
    return cabinet_promo


async def test_cabinet_discount_claim_notifies_admins(monkeypatch):
    calls: list = []
    offer = _offer()
    user = _user()
    cabinet_promo = _patch_cabinet(monkeypatch, offer, calls)

    response = await cabinet_promo.claim_promo_offer(
        cabinet_promo.ClaimOfferRequest(offer_id=offer.id), user=user, db=_db()
    )

    assert response.discount_percent == 20
    assert [(c[0], c[1], c[2]) for c in calls] == [(user, offer, 20)]


async def test_cabinet_test_access_claim_does_not_notify(monkeypatch):
    calls: list = []
    offer = _offer(effect_type='test_access')
    cabinet_promo = _patch_cabinet(monkeypatch, offer, calls)
    monkeypatch.setattr(
        cabinet_promo.promo_offer_service,
        'grant_test_access',
        AsyncMock(return_value=(True, ['squad'], datetime.now(UTC) + timedelta(hours=1), None)),
    )

    await cabinet_promo.claim_promo_offer(cabinet_promo.ClaimOfferRequest(offer_id=offer.id), user=_user(), db=_db())

    assert calls == []


async def test_cabinet_expired_offer_does_not_notify(monkeypatch):
    calls: list = []
    offer = _offer(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    cabinet_promo = _patch_cabinet(monkeypatch, offer, calls)

    with pytest.raises(HTTPException):
        await cabinet_promo.claim_promo_offer(
            cabinet_promo.ClaimOfferRequest(offer_id=offer.id), user=_user(), db=_db()
        )

    assert calls == []


# --- мини-приложение -----------------------------------------------------------


def _patch_miniapp(monkeypatch, offer, user, calls: list):
    from app.webapi.routes import miniapp

    monkeypatch.setattr(miniapp, 'parse_webapp_init_data', lambda init_data, token: {'user': {'id': user.telegram_id}})
    monkeypatch.setattr(miniapp, 'get_user_by_telegram_id', AsyncMock(return_value=user))
    monkeypatch.setattr(miniapp, 'with_admin_notification_service', _with_recording(calls))
    monkeypatch.setattr(miniapp, 'get_offer_by_id', AsyncMock(return_value=offer))
    monkeypatch.setattr(miniapp, 'mark_offer_claimed', AsyncMock(return_value=offer))
    return miniapp


async def test_miniapp_discount_claim_notifies_admins(monkeypatch):
    calls: list = []
    offer = _offer()
    user = _user()
    miniapp = _patch_miniapp(monkeypatch, offer, user, calls)

    response = await miniapp.claim_promo_offer(
        offer.id, miniapp.MiniAppPromoOfferClaimRequest(initData='signed'), db=_db()
    )

    assert response.code == 'discount_claimed'
    assert [(c[0], c[1], c[2]) for c in calls] == [(user, offer, 20)]


async def test_miniapp_test_access_claim_does_not_notify(monkeypatch):
    calls: list = []
    offer = _offer(effect_type='test_access')
    user = _user()
    miniapp = _patch_miniapp(monkeypatch, offer, user, calls)
    monkeypatch.setattr(
        miniapp.promo_offer_service,
        'grant_test_access',
        AsyncMock(return_value=(True, ['squad'], datetime.now(UTC) + timedelta(hours=1), None)),
    )

    response = await miniapp.claim_promo_offer(
        offer.id, miniapp.MiniAppPromoOfferClaimRequest(initData='signed'), db=_db()
    )

    assert response.code == 'test_access_claimed'
    assert calls == []


async def test_miniapp_expired_offer_does_not_notify(monkeypatch):
    calls: list = []
    offer = _offer(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    user = _user()
    miniapp = _patch_miniapp(monkeypatch, offer, user, calls)

    with pytest.raises(HTTPException):
        await miniapp.claim_promo_offer(offer.id, miniapp.MiniAppPromoOfferClaimRequest(initData='signed'), db=_db())

    assert calls == []
