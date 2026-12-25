"""DELETE /cabinet/admin/campaigns/{id} keeps a campaign that already has registrations.

The cabinet page relies on this contract: it shows the delete action only for
campaigns without registrations and offers deactivation for the rest. The bot and
the Web API follow the same rule.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException, status

from app.cabinet.routes import admin_campaigns
from app.database.crud.campaign import count_campaign_registrations
from app.database.models import AdvertisingCampaign, AdvertisingCampaignRegistration, User
from tests.fixtures.sqlite_memory import memory_session


_TABLES = (User.__table__, AdvertisingCampaign.__table__, AdvertisingCampaignRegistration.__table__)
_ADMIN = SimpleNamespace(id=1)


async def _seed(db, *, registrations: int) -> int:
    campaign = AdvertisingCampaign(name='Spring', start_parameter='spring', bonus_type='balance', is_active=True)
    db.add(campaign)
    await db.flush()
    for index in range(registrations):
        user = User(telegram_id=3000 + index, username=f'user{index}', first_name='U', language='ru')
        db.add(user)
        await db.flush()
        db.add(AdvertisingCampaignRegistration(campaign_id=campaign.id, user_id=user.id, bonus_type='balance'))
    await db.commit()
    return campaign.id


@pytest.mark.asyncio
async def test_campaign_with_registrations_is_kept(monkeypatch):
    async with memory_session(monkeypatch, _TABLES) as db:
        campaign_id = await _seed(db, registrations=2)

        with pytest.raises(HTTPException) as caught:
            await admin_campaigns.delete_existing_campaign(campaign_id, admin=_ADMIN, db=db)

        assert caught.value.status_code == status.HTTP_400_BAD_REQUEST
        assert caught.value.detail == 'Cannot delete campaign with 2 registrations. Deactivate it instead.'
        db.expunge_all()
        assert await db.get(AdvertisingCampaign, campaign_id) is not None
        assert await count_campaign_registrations(db, campaign_id) == 2


@pytest.mark.asyncio
async def test_campaign_without_registrations_is_deleted(monkeypatch):
    async with memory_session(monkeypatch, _TABLES) as db:
        campaign_id = await _seed(db, registrations=0)

        result = await admin_campaigns.delete_existing_campaign(campaign_id, admin=_ADMIN, db=db)

        assert result == {'message': 'Campaign deleted successfully'}
        db.expunge_all()
        assert await db.get(AdvertisingCampaign, campaign_id) is None


@pytest.mark.asyncio
async def test_unknown_campaign_is_not_found(monkeypatch):
    async with memory_session(monkeypatch, _TABLES) as db:
        with pytest.raises(HTTPException) as caught:
            await admin_campaigns.delete_existing_campaign(404, admin=_ADMIN, db=db)

        assert caught.value.status_code == status.HTTP_404_NOT_FOUND
