"""Вступивший в канал проходит проверку кабинета сразу, а не когда устареет сохранённое «не подписан»."""

from unittest.mock import AsyncMock

import pytest

import app.services.channel_subscription_service as module
from app.services.channel_subscription_service import ChannelSubscriptionService


CHANNELS = [{'channel_id': '-1001'}, {'channel_id': '-1002'}]


@pytest.fixture
def make_service(monkeypatch):
    def make(stored: dict, telegram):
        service = ChannelSubscriptionService(bot=AsyncMock())
        monkeypatch.setattr(service, 'get_required_channels', AsyncMock(return_value=CHANNELS))
        monkeypatch.setattr(service, '_rate_limited_check', AsyncMock(return_value=telegram))
        monkeypatch.setattr(service, 'on_user_joined', AsyncMock())
        monkeypatch.setattr(module.ChannelSubCache, 'get_sub_statuses', AsyncMock(return_value=stored))
        return service

    return make


async def _statuses(service) -> list[bool]:
    return [c['is_subscribed'] for c in await service.get_channels_with_status(5, recheck_missing=True)]


async def test_fresh_join_is_seen_and_saved(make_service):
    service = make_service({'-1001': True, '-1002': False}, telegram=True)

    assert await _statuses(service) == [True, True]
    service._rate_limited_check.assert_awaited_once_with(5, '-1002')
    service.on_user_joined.assert_awaited_once_with(5, '-1002')


async def test_member_costs_no_telegram_calls(make_service):
    service = make_service({'-1001': True, '-1002': True}, telegram=True)

    assert await _statuses(service) == [True, True]
    service._rate_limited_check.assert_not_awaited()


@pytest.mark.parametrize('telegram', [False, None])
async def test_unconfirmed_join_stays_blocked_and_is_not_asked_on_every_request(make_service, telegram):
    service = make_service({'-1001': True, '-1002': False}, telegram=telegram)

    assert [await _statuses(service) for _ in range(3)] == [[True, False]] * 3
    assert service._rate_limited_check.await_count == 1
    service.on_user_joined.assert_not_awaited()


async def test_button_after_its_pause_is_asked_again(make_service, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    service = make_service({'-1001': True, '-1002': False}, telegram=False)
    await _statuses(service)
    clock[0] += 5  # пауза кнопки в кабинете
    service._rate_limited_check.return_value = True

    assert await _statuses(service) == [True, True]


async def test_mini_app_lets_in_someone_who_has_just_joined(make_service, monkeypatch):
    from app.webapi.routes import miniapp

    service = make_service({'-1001': True, '-1002': False}, telegram=True)
    monkeypatch.setattr(module, 'channel_subscription_service', service)
    monkeypatch.setattr(miniapp.settings, 'CHANNEL_IS_REQUIRED_SUB', True)

    await miniapp._ensure_required_channels(5)  # раньше — 403 до истечения сохранённого ответа
