"""Returning to the required channel enables the panel only for what came back (BOT-03).

``channel_paused_at`` (#3396) already limits reactivation to the channel's own
pause. On top of that the middleware and the chat_member join handler must:

* skip users that are not ACTIVE (deleted, not only blocked);
* enable the panel account only for subscriptions ``reactivate_subscription``
  really turned ACTIVE — it refuses managed traffic accounting and panel
  disables, and the panel account must then stay disabled too;
* commit before the panel call, so a crash cannot leave the panel enabled
  while the database still says DISABLED.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import Settings, settings
from app.database.models import Subscription, SubscriptionStatus
from app.handlers import channel_member
from app.middlewares import channel_checker


def _subscription(sub_id: int, *, channel_paused: bool, is_trial: bool = True) -> Subscription:
    sub = Subscription(
        id=sub_id,
        user_id=42,
        status=SubscriptionStatus.DISABLED.value,
        is_trial=is_trial,
        end_date=datetime.now(UTC) + timedelta(days=20),
        remnawave_id=500 + sub_id,
        traffic_accounting_mode='legacy',
    )
    sub.channel_paused_at = datetime.now(UTC) - timedelta(hours=1) if channel_paused else None
    return sub


class _Session:
    def __init__(self, journal: list[str]):
        self._journal = journal

        async def _commit():
            journal.append('commit')

        self.commit = AsyncMock(side_effect=_commit)
        self.rollback = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def journal(monkeypatch):
    events: list[str] = []

    class FakeService:
        async def enable_remnawave_user(self, panel_user_id, db=None):
            events.append(f'enable:{panel_user_id}')
            return True

    monkeypatch.setattr(channel_checker, 'SubscriptionService', FakeService)
    monkeypatch.setattr(channel_member, 'SubscriptionService', FakeService)
    monkeypatch.setattr(channel_checker, 'AsyncSessionLocal', lambda: _Session(events))
    monkeypatch.setattr(channel_member, 'AsyncSessionLocal', lambda: _Session(events))
    monkeypatch.setattr(settings, 'CHANNEL_IS_REQUIRED_SUB', True)
    monkeypatch.setattr(Settings, 'is_multi_tariff_enabled', lambda self: True)
    monkeypatch.setattr(Settings, 'is_notifications_enabled', lambda self: False)
    return events


def _user(subs, status='active'):
    return SimpleNamespace(id=42, status=status, subscriptions=subs, remnawave_id=None, language='ru')


def _enabled(events):
    return [e for e in events if e.startswith('enable:')]


# -- middleware: any update from a subscribed user -----------------------------


async def _run_middleware(monkeypatch, user):
    monkeypatch.setattr(channel_checker, 'get_user_by_telegram_id', AsyncMock(return_value=user))
    await channel_checker.ChannelCheckerMiddleware()._reactivate_subscription_on_subscribe(1001, AsyncMock())


async def test_middleware_lifts_only_channel_pause_and_commits_first(monkeypatch, journal):
    admin_disabled = _subscription(1, channel_paused=False, is_trial=False)
    paused = _subscription(4, channel_paused=True)

    await _run_middleware(monkeypatch, _user([admin_disabled, paused]))

    assert admin_disabled.status == 'disabled'
    assert paused.status == 'active'
    assert _enabled(journal) == ['enable:504']
    assert journal.index('commit') < journal.index('enable:504')


async def test_middleware_skips_deleted_user(monkeypatch, journal):
    paused = _subscription(4, channel_paused=True)

    await _run_middleware(monkeypatch, _user([paused], status='deleted'))

    assert paused.status == 'disabled'
    assert _enabled(journal) == []


async def test_middleware_does_not_enable_panel_when_reactivation_refused(monkeypatch, journal):
    managed = _subscription(5, channel_paused=True)
    managed.traffic_accounting_mode = 'managed'
    panel_disabled = _subscription(6, channel_paused=True)
    panel_disabled.panel_disabled_at = datetime.now(UTC)

    await _run_middleware(monkeypatch, _user([managed, panel_disabled]))

    assert managed.status == 'disabled'
    assert panel_disabled.status == 'disabled'
    assert _enabled(journal) == []


# -- chat_member join event ------------------------------------------------------


async def _run_join(monkeypatch, user):
    monkeypatch.setattr(channel_member, 'get_user_by_telegram_id', AsyncMock(return_value=user))
    monkeypatch.setattr(channel_member, '_is_required_channel', AsyncMock(return_value=True))
    monkeypatch.setattr(channel_member.channel_subscription_service, 'on_user_joined', AsyncMock())
    monkeypatch.setattr(
        channel_member.channel_subscription_service, 'is_user_subscribed_to_all', AsyncMock(return_value=True)
    )
    event = SimpleNamespace(
        new_chat_member=SimpleNamespace(user=SimpleNamespace(id=1001)),
        chat=SimpleNamespace(id=-100123),
    )
    await channel_member.on_user_joined_channel(event, AsyncMock())


async def test_join_event_enables_only_reactivated_after_commit(monkeypatch, journal):
    admin_disabled = _subscription(1, channel_paused=False)
    paused = _subscription(2, channel_paused=True)
    managed = _subscription(3, channel_paused=True)
    managed.traffic_accounting_mode = 'managed'

    await _run_join(monkeypatch, _user([admin_disabled, paused, managed]))

    assert admin_disabled.status == 'disabled'
    assert managed.status == 'disabled'
    assert paused.status == 'active'
    assert _enabled(journal) == ['enable:502']
    assert journal.index('commit') < journal.index('enable:502')


async def test_join_event_skips_deleted_user(monkeypatch, journal):
    paused = _subscription(2, channel_paused=True)

    await _run_join(monkeypatch, _user([paused], status='deleted'))

    assert paused.status == 'disabled'
    assert _enabled(journal) == []
