"""Дневные графики статистики кончаются сегодняшним днём.

Окно строилось от «сегодня минус N» и N точек: последней на графике была
вчерашняя дата, хотя сегодняшние регистрации и выручка уже попадали в выборку.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.database.models import (
    AdvertisingCampaign,
    AdvertisingCampaignRegistration,
    Base,
    User,
)
from app.services.partner_stats_service import DAILY_STATS_DAYS, PartnerStatsService
from app.utils.timezone import local_date
from tests.fixtures.local_day import reset_local_timezone_cache, use_timezone  # noqa: F401
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)


@pytest.mark.asyncio
async def test_campaign_chart_ends_today_and_counts_todays_registration(monkeypatch, reset_local_timezone_cache):
    use_timezone(monkeypatch, 'Europe/Moscow')
    now = datetime.now(UTC)
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(User(id=1, telegram_id=1001, created_at=now))
        db.add(AdvertisingCampaign(id=7, name='Осень', start_parameter='autumn', bonus_type='balance', created_by=None))
        await db.flush()
        db.add(AdvertisingCampaignRegistration(campaign_id=7, user_id=1, bonus_type='balance', created_at=now))
        await db.commit()

        chart = await PartnerStatsService.get_admin_campaign_chart_data(db, 7)

    days = chart['daily_stats']
    assert len(days) == DAILY_STATS_DAYS
    assert days[-1]['date'] == str(local_date(now))
    assert days[-1]['referrals_count'] == 1
    assert days[0]['date'] == str(local_date(now) - timedelta(days=DAILY_STATS_DAYS - 1))


@pytest.mark.asyncio
async def test_global_daily_stats_end_today(monkeypatch, reset_local_timezone_cache):
    use_timezone(monkeypatch, 'Europe/Moscow')
    now = datetime.now(UTC)
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(User(id=1, telegram_id=1001, created_at=now))
        db.add(User(id=2, telegram_id=1002, referred_by_id=1, created_at=now))
        await db.commit()

        days = await PartnerStatsService.get_global_daily_stats(db, days=7)

    assert len(days) == 7
    assert days[-1]['date'] == str(local_date(now))
    assert days[-1]['referrals_count'] == 1
