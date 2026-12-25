"""Кампанию с регистрациями бот не удаляет, а предлагает выключить.

Регистрации удаляются вместе с кампанией (ON DELETE CASCADE), а только по ним
видно, что пользователь уже получил бонус кампании: без них ему снова доступен
бонус другой кампании. Кабинет такую кампанию не удаляет, бот ведёт себя так же.
"""

from __future__ import annotations

import html
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.database.models import AdvertisingCampaign, AdvertisingCampaignRegistration, User
from app.handlers.admin import campaigns
from app.localization.texts import get_texts
from tests.fixtures.sqlite_memory import memory_session


LANGUAGES = ['ru', 'en', 'ua', 'zh', 'fa']
_TABLES = (User.__table__, AdvertisingCampaign.__table__, AdvertisingCampaignRegistration.__table__)


def _unwrap(handler):
    while hasattr(handler, '__wrapped__'):
        handler = handler.__wrapped__
    return handler


async def _seed(db, *, registrations: int, is_active: bool = True) -> int:
    campaign = AdvertisingCampaign(
        name='Spring <promo>',
        start_parameter='spring',
        bonus_type='balance',
        balance_bonus_kopeks=10000,
        is_active=is_active,
    )
    db.add(campaign)
    await db.flush()
    for index in range(registrations):
        user = User(telegram_id=1000 + index, username=f'user{index}', first_name='U', language='ru')
        db.add(user)
        await db.flush()
        db.add(
            AdvertisingCampaignRegistration(
                campaign_id=campaign.id,
                user_id=user.id,
                bonus_type='balance',
                balance_bonus_kopeks=10000,
            )
        )
    await db.commit()
    return campaign.id


def _callback(data: str):
    return SimpleNamespace(data=data, message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())


def _callback_data(callback) -> list[str]:
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    return [button.callback_data for row in markup.inline_keyboard for button in row]


@pytest.mark.asyncio
@pytest.mark.parametrize('language', LANGUAGES)
async def test_delete_prompt_for_campaign_with_registrations_offers_to_disable(monkeypatch, language):
    async with memory_session(monkeypatch, _TABLES) as db:
        campaign_id = await _seed(db, registrations=2)
        callback = _callback(f'admin_campaign_delete_{campaign_id}')

        await _unwrap(campaigns.confirm_delete_campaign)(callback, SimpleNamespace(language=language), db)

        text = callback.message.edit_text.await_args.args[0]
        expected = (
            get_texts(language)
            .t('ADMIN_CAMPAIGN_DELETE_HAS_REGISTRATIONS')
            .format(name=html.escape('Spring <promo>'), count=2)
        )
        assert text == expected
        assert 'Spring &lt;promo&gt;' in text
        assert _callback_data(callback) == [
            f'admin_campaign_toggle_{campaign_id}',
            f'admin_campaign_manage_{campaign_id}',
        ]
        assert await db.get(AdvertisingCampaign, campaign_id) is not None


@pytest.mark.asyncio
async def test_inactive_campaign_with_registrations_gets_only_back_button(monkeypatch):
    async with memory_session(monkeypatch, _TABLES) as db:
        campaign_id = await _seed(db, registrations=1, is_active=False)
        callback = _callback(f'admin_campaign_delete_{campaign_id}')

        await _unwrap(campaigns.confirm_delete_campaign)(callback, SimpleNamespace(language='ru'), db)

        assert _callback_data(callback) == [f'admin_campaign_manage_{campaign_id}']


@pytest.mark.asyncio
async def test_confirmed_delete_keeps_campaign_with_registrations(monkeypatch):
    """Кнопка подтверждения могла быть открыта до первой регистрации."""
    async with memory_session(monkeypatch, _TABLES) as db:
        campaign_id = await _seed(db, registrations=1)
        delete = AsyncMock()
        monkeypatch.setattr(campaigns, 'delete_campaign', delete)
        callback = _callback(f'admin_campaign_delete_confirm_{campaign_id}')

        await _unwrap(campaigns.delete_campaign_confirmed)(callback, SimpleNamespace(language='en'), db)

        delete.assert_not_awaited()
        text = callback.message.edit_text.await_args.args[0]
        assert text == get_texts('en').t('ADMIN_CAMPAIGN_DELETE_HAS_REGISTRATIONS').format(
            name=html.escape('Spring <promo>'), count=1
        )
        assert await db.get(AdvertisingCampaign, campaign_id) is not None


@pytest.mark.asyncio
async def test_campaign_without_registrations_is_deleted(monkeypatch):
    async with memory_session(monkeypatch, _TABLES) as db:
        campaign_id = await _seed(db, registrations=0)
        prompt = _callback(f'admin_campaign_delete_{campaign_id}')

        await _unwrap(campaigns.confirm_delete_campaign)(prompt, SimpleNamespace(language='ru'), db)

        assert f'admin_campaign_delete_confirm_{campaign_id}' in _callback_data(prompt)

        confirm = _callback(f'admin_campaign_delete_confirm_{campaign_id}')
        await _unwrap(campaigns.delete_campaign_confirmed)(confirm, SimpleNamespace(language='ru'), db)

        assert confirm.message.edit_text.await_args.args[0] == get_texts('ru').t('ADMIN_CAMPAIGN_UI_056')
        db.expunge_all()
        assert await db.get(AdvertisingCampaign, campaign_id) is None
