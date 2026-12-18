"""DELETE /campaigns/{id} refuses a campaign that already has registrations.

Registrations are deleted together with the campaign (ON DELETE CASCADE), and
they are what marks a user as already attributed: without them the user could
claim another campaign's bonus. The cabinet route already answers 400 for such
a campaign; the Web API follows the same rule.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException, status

from app.database.crud.campaign import count_campaign_registrations
from app.database.models import AdvertisingCampaign, AdvertisingCampaignRegistration, User
from app.webapi.routes import campaigns as campaigns_routes
from tests.fixtures.sqlite_memory import memory_session


_TABLES = (User.__table__, AdvertisingCampaign.__table__, AdvertisingCampaignRegistration.__table__)


async def _seed(db, *, registrations: int) -> int:
    campaign = AdvertisingCampaign(name='Spring', start_parameter='spring', bonus_type='balance', is_active=True)
    db.add(campaign)
    await db.flush()
    for index in range(registrations):
        user = User(telegram_id=2000 + index, username=f'user{index}', first_name='U', language='ru')
        db.add(user)
        await db.flush()
        db.add(AdvertisingCampaignRegistration(campaign_id=campaign.id, user_id=user.id, bonus_type='balance'))
    await db.commit()
    return campaign.id


@pytest.mark.asyncio
async def test_campaign_with_registrations_is_not_deleted(monkeypatch):
    async with memory_session(monkeypatch, _TABLES) as db:
        campaign_id = await _seed(db, registrations=3)

        with pytest.raises(HTTPException) as caught:
            await campaigns_routes.delete_campaign_endpoint(campaign_id, None, db)

        assert caught.value.status_code == status.HTTP_400_BAD_REQUEST
        assert caught.value.detail == 'Cannot delete campaign with 3 registrations. Deactivate it instead.'
        db.expunge_all()
        assert await db.get(AdvertisingCampaign, campaign_id) is not None
        assert await count_campaign_registrations(db, campaign_id) == 3


@pytest.mark.asyncio
async def test_campaign_without_registrations_is_deleted(monkeypatch):
    async with memory_session(monkeypatch, _TABLES) as db:
        campaign_id = await _seed(db, registrations=0)

        assert await campaigns_routes.delete_campaign_endpoint(campaign_id, None, db) is None

        db.expunge_all()
        assert await db.get(AdvertisingCampaign, campaign_id) is None


@pytest.mark.asyncio
async def test_unknown_campaign_is_not_found(monkeypatch):
    async with memory_session(monkeypatch, _TABLES) as db:
        with pytest.raises(HTTPException) as caught:
            await campaigns_routes.delete_campaign_endpoint(404, None, db)

        assert caught.value.status_code == status.HTTP_404_NOT_FOUND
