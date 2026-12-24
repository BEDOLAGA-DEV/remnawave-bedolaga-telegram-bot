"""Per-referrer daily cap on first-top-up referral bonuses (BOT-07).

With the default legacy economics every sockpuppet that tops up 100 RUB earns
100 RUB to itself plus 100 RUB + 25% to the referrer. The cap (off by default)
limits how many referees per rolling day trigger the fixed bonuses; above it
only the proportional commission is paid.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import Settings, settings
from app.database.models import ReferralEarning, User
from app.services import referral_service
from tests.fixtures.sqlite_memory import memory_session


@pytest.fixture
def legacy_scheme(monkeypatch):
    monkeypatch.setattr(Settings, 'is_referral_levels_scheme', lambda self: False)
    monkeypatch.setattr(settings, 'REFERRAL_MINIMUM_TOPUP_KOPEKS', 10000)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_TOPUP_BONUS_KOPEKS', 10000)
    monkeypatch.setattr(settings, 'REFERRAL_INVITER_BONUS_KOPEKS', 10000)
    monkeypatch.setattr(settings, 'REFERRAL_MAX_COMMISSION_PAYMENTS', 0)


def _people():
    referrer = SimpleNamespace(id=1, telegram_id=1001, email=None, language='ru', full_name='Referrer')
    referee = SimpleNamespace(
        id=2, telegram_id=1002, referred_by_id=1, has_made_first_topup=False, language='ru', full_name='Puppet'
    )
    return referrer, referee


async def _run_topup(monkeypatch, *, cap: int, awarded_last_day: int):
    referrer, referee = _people()
    monkeypatch.setattr(settings, 'REFERRAL_DAILY_FIRST_TOPUP_BONUS_CAP', cap)
    monkeypatch.setattr(
        referral_service, 'get_user_by_id', AsyncMock(side_effect=lambda _db, uid: referee if uid == 2 else referrer)
    )
    monkeypatch.setattr(referral_service, 'get_user_campaign_id', AsyncMock(return_value=None))
    monkeypatch.setattr(referral_service, 'get_referral_reward_payment_count', AsyncMock(return_value=0))
    monkeypatch.setattr(referral_service, 'calculate_referral_commission_percent', AsyncMock(return_value=25))
    # Бонус рефералу — на его баланс; награда рефереру — деньгами вместе со строкой ledger'а.
    referee_bonus = AsyncMock(return_value=True)
    monkeypatch.setattr(referral_service, 'add_user_balance', referee_bonus)
    referrer_reward = AsyncMock(return_value=True)
    monkeypatch.setattr(referral_service, 'credit_referral_commission', referrer_reward)
    db = SimpleNamespace(commit=AsyncMock(), execute=AsyncMock(), scalar=AsyncMock(return_value=awarded_last_day))

    assert await referral_service.process_referral_topup(db, referee.id, 10000, bot=None) is True
    return referee_bonus, referrer_reward, referee


@pytest.mark.usefixtures('legacy_scheme')
async def test_cap_off_by_default_keeps_bonuses(monkeypatch):
    assert Settings.model_fields['REFERRAL_DAILY_FIRST_TOPUP_BONUS_CAP'].default == 0
    referee_bonus, referrer_reward, referee = await _run_topup(monkeypatch, cap=0, awarded_last_day=50)

    assert [call.args[2] for call in referee_bonus.await_args_list] == [10000]
    # Рефереру — фиксированный бонус + 25% комиссии одной наградой.
    assert referrer_reward.await_args.kwargs['amount_kopeks'] == 10000 + 2500
    assert referrer_reward.await_args.kwargs['reason'] == 'referral_first_topup'
    assert referee.has_made_first_topup


@pytest.mark.usefixtures('legacy_scheme')
async def test_under_cap_pays_bonuses(monkeypatch):
    referee_bonus, referrer_reward, _ = await _run_topup(monkeypatch, cap=3, awarded_last_day=2)

    assert [call.args[2] for call in referee_bonus.await_args_list] == [10000]
    assert referrer_reward.await_args.kwargs['amount_kopeks'] == 12500
    assert referrer_reward.await_args.kwargs['reason'] == 'referral_first_topup'


@pytest.mark.usefixtures('legacy_scheme')
async def test_over_cap_pays_commission_only(monkeypatch):
    referee_bonus, referrer_reward, referee = await _run_topup(monkeypatch, cap=3, awarded_last_day=3)

    # No referee bonus, no fixed inviter bonus: only 25% of the real deposit.
    referee_bonus.assert_not_awaited()
    referrer_reward.assert_awaited_once()
    assert referrer_reward.await_args.kwargs['recipient'].id == 1
    assert referrer_reward.await_args.kwargs['amount_kopeks'] == 2500
    assert referrer_reward.await_args.kwargs['reason'] == 'referral_commission_topup'
    # Still the referee's first top-up: the next one is not treated as first again.
    assert referee.has_made_first_topup


async def test_cap_counts_distinct_referees_in_last_day(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_DAILY_FIRST_TOPUP_BONUS_CAP', 2)
    now = datetime.now(UTC)
    async with memory_session(monkeypatch, [User.__table__, ReferralEarning.__table__]) as db:
        db.add_all([User(id=i, telegram_id=1000 + i) for i in range(1, 6)])
        await db.flush()

        def earning(referral_id, reason='referral_first_topup', age=timedelta(hours=1), level=1):
            return ReferralEarning(
                user_id=1,
                referral_id=referral_id,
                amount_kopeks=100,
                reason=reason,
                created_at=now - age,
                level=level,
            )

        db.add_all(
            [
                earning(2),
                earning(3, reason='referral_commission_topup'),
                earning(4, age=timedelta(days=2)),
                earning(3, level=2),  # a referee of a referee: not this referrer's direct referral
            ]
        )
        await db.commit()
        assert not await referral_service._is_daily_first_topup_bonus_cap_reached(db, 1)

        db.add(earning(5))
        await db.commit()
        assert await referral_service._is_daily_first_topup_bonus_cap_reached(db, 1)
