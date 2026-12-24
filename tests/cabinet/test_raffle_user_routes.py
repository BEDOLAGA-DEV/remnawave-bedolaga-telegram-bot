"""Пользовательское API розыгрышей: раздел, карточка, «Мои билеты», анкета и правила."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.cabinet.routes import raffles as routes
from app.cabinet.schemas.raffles import UserProfileUpdateRequest
from app.database.models import LegalConsent, RaffleTicket, User
from tests.cabinet._raffle_fixtures import TABLES, add_user, make_raffle, make_request, pay
from tests.fixtures.sqlite_memory import memory_session


async def _statuses(db, raffle_id: int, user_id: int) -> set[str]:
    rows = await db.execute(
        select(RaffleTicket.status).where(RaffleTicket.raffle_id == raffle_id, RaffleTicket.user_id == user_id)
    )
    return set(rows.scalars().all())


@pytest.mark.asyncio
async def test_list_card_and_paginated_tickets(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        await add_user(db, 1)
        user = await add_user(db, 2)
        raffle = await make_raffle(db, admin_id=1, ended=False)
        raffle_id = raffle.id
        await pay(db, raffle, 2, 100000)
        await pay(db, raffle, 2, 50000)
        await pay(db, raffle, 2, 10000)  # ниже порога: билетов нет

        summary = await routes.raffles_summary(user=user, db=db)
        assert summary.enabled and summary.has_visible and summary.active_id == raffle_id

        listed = await routes.list_raffles(user=user, db=db)
        assert [item['id'] for item in listed] == [raffle_id]
        assert listed[0]['my_tickets']['total'] == 6

        card = await routes.get_raffle(raffle_id, user=user, db=db)
        assert card['thresholds'] == [
            {'min_amount_kopeks': 50000, 'tickets': 1},
            {'min_amount_kopeks': 100000, 'tickets': 5},
        ]
        assert card['profile']['required'] is False and card['snapshot_hash'] is None

        first = await routes.get_my_tickets(raffle_id, page=1, limit=4, user=user, db=db)
        second = await routes.get_my_tickets(raffle_id, page=2, limit=4, user=user, db=db)
        assert first['total'] == 6 and len(first['items']) == 4 and len(second['items']) == 2
        codes = {item['public_code'] for item in first['items'] + second['items']}
        assert len(codes) == 6
        assert all(item['live_number'] is None for item in first['items'])

        with pytest.raises(HTTPException) as error:
            await routes.get_published_numbers(raffle_id, user=user, db=db)
        assert error.value.detail['code'] == 'numbers_not_published'

        with pytest.raises(HTTPException) as error:
            await routes.get_raffle(9999, user=user, db=db)
        assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_profile_gating_before_draw(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        await add_user(db, 1)
        user = await add_user(db, 2, username='ivan_user')
        raffle = await make_raffle(db, admin_id=1, ended=False, profile_mode='before_draw')
        raffle_id = raffle.id
        await pay(db, raffle, 2, 50000)
        assert await _statuses(db, raffle_id, 2) == {'pending_profile'}

        with pytest.raises(HTTPException) as error:
            await routes.update_profile(
                UserProfileUpdateRequest(values={'last_name': 'Иванов'}, pd_consent=False),
                make_request('PUT'),
                user=user,
                db=db,
            )
        assert error.value.status_code == 422 and error.value.detail['field'] == 'pd_consent'
        user = await db.get(User, 2)

        with pytest.raises(HTTPException) as error:
            await routes.update_profile(
                UserProfileUpdateRequest(values={'phone': '12'}, pd_consent=True),
                make_request('PUT'),
                user=user,
                db=db,
            )
        assert error.value.detail == {'code': 'invalid_field', 'field': 'phone', 'reason': 'invalid'}
        # Ошибка откатила сессию; в проде у каждого запроса своя сессия.
        user = await db.get(User, 2)

        view = await routes.update_profile(
            UserProfileUpdateRequest(
                values={'last_name': 'Иванов', 'first_name': 'Иван', 'phone': '8 999 123-45-67'}, pd_consent=True
            ),
            make_request('PUT'),
            user=user,
            db=db,
        )
        assert view['values']['phone'] == '+79991234567'
        assert view['values']['telegram_username'] == 'ivan_user'
        # Поля заполнены, но правила розыгрыша ещё не приняты.
        assert await _statuses(db, raffle_id, 2) == {'pending_profile'}

        accepted = await routes.accept_rules(raffle_id, make_request(), user=user, db=db)
        assert accepted.accepted_at is not None
        assert await _statuses(db, raffle_id, 2) == {'active'}
        card = await routes.get_raffle(raffle_id, user=user, db=db)
        assert card['profile']['complete'] is True

        await routes.delete_profile(make_request('DELETE'), user=user, db=db)
        assert await _statuses(db, raffle_id, 2) == {'pending_profile'}
        profile = await routes.get_profile(user=user, db=db)
        assert profile['exists'] is False and profile['values'] == {}

        documents = (await db.execute(select(LegalConsent.document).order_by(LegalConsent.id))).scalars().all()
        assert documents == ['raffle_pd', f'raffle_rules:{raffle_id}', 'raffle_pd_withdrawn']


@pytest.mark.asyncio
async def test_disabled_module_hides_everything(monkeypatch):
    from app.config import settings

    async with memory_session(monkeypatch, TABLES) as db:
        user = await add_user(db, 2)
        monkeypatch.setattr(settings, 'RAFFLES_ENABLED', False)
        summary = await routes.raffles_summary(user=user, db=db)
        assert summary.enabled is False and summary.has_visible is False
        with pytest.raises(HTTPException) as error:
            await routes.list_raffles(user=user, db=db)
        assert error.value.detail['code'] == 'raffles_disabled'


@pytest.mark.asyncio
async def test_summary_exposes_dashboard_banner(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        await add_user(db, 1)
        user = await add_user(db, 2)
        raffle = await make_raffle(db, admin_id=1, ended=False, banner_media_path='news/banner.jpg')
        raffle_id = raffle.id
        await pay(db, raffle, 2, 100000)
        summary = await routes.raffles_summary(user=user, db=db)
        banner = summary.banner
        assert banner is not None and banner.id == raffle_id and banner.title == 'Розыгрыш'
        assert banner.banner_url == '/uploads/news/banner.jpg' and banner.my_tickets.total == 5
        assert banner.status == 'active'


@pytest.mark.asyncio
async def test_profile_save_without_key_returns_503(monkeypatch):
    from app.config import settings

    async with memory_session(monkeypatch, TABLES) as db:
        await add_user(db, 1)
        user = await add_user(db, 2)
        await make_raffle(db, admin_id=1, ended=False, profile_mode='before_draw')
        monkeypatch.setattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None)
        view = await routes.get_profile(user=user, db=db)
        assert view['storage_available'] is False
        with pytest.raises(HTTPException) as error:
            await routes.update_profile(
                UserProfileUpdateRequest(values={'last_name': 'Иванов'}, pd_consent=True),
                make_request('PUT'),
                user=user,
                db=db,
            )
        assert error.value.status_code == 503 and error.value.detail['code'] == 'profile_storage_unavailable'


@pytest.mark.asyncio
async def test_public_numbers_only_after_draw_with_toggle(monkeypatch):
    from app.database.models import Raffle, RaffleDrawEntry

    async def not_limited(*args, **kwargs):
        return False

    monkeypatch.setattr('app.utils.cache.RateLimitCache.is_ip_rate_limited', not_limited)
    async with memory_session(monkeypatch, TABLES) as db:
        await add_user(db, 1)
        await add_user(db, 2)
        raffle = await make_raffle(db, admin_id=1, ended=False)
        raffle_id = raffle.id
        db.add_all(
            [
                RaffleDrawEntry(raffle_id=raffle_id, live_number=1, user_id=2, public_code='AAAA-1111'),
                RaffleDrawEntry(raffle_id=raffle_id, live_number=2, user_id=2, public_code='BBBB-2222'),
            ]
        )
        await db.commit()
        request = make_request('GET', f'/cabinet/raffles/public/{raffle_id}/numbers')
        with pytest.raises(HTTPException) as error:
            await routes.get_public_numbers(raffle_id, request, lang=None, db=db)
        assert error.value.detail['code'] == 'numbers_not_published'

        row = await db.get(Raffle, raffle_id)
        row.status = 'completed'
        await db.commit()
        with pytest.raises(HTTPException):  # переключатель выключен по умолчанию
            await routes.get_public_numbers(raffle_id, request, lang=None, db=db)

        row.publish_numbers_after_draw = True
        await db.commit()
        result = await routes.get_public_numbers(raffle_id, request, lang='en', db=db)
        assert result.title == 'Raffle' and result.total == 2
        assert [(item.live_number, item.public_code) for item in result.items] == [(1, 'AAAA-1111'), (2, 'BBBB-2222')]
        assert 'user_id' not in result.model_dump_json()
