"""Списки устройств в админке и в личном кабинете отдают приложение и обе даты."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.cabinet.routes import admin_users
from app.cabinet.routes.subscription_modules import devices as user_devices


PANEL_ID = 5001
PANEL_DEVICES = [
    {
        'hwid': 'hwid-1',
        'platform': 'iOS',
        'deviceModel': 'iPhone 15',
        'userAgent': 'Happ/4.12.0/ios/2601010101010',
        'createdAt': '2026-11-29T10:00:00.000Z',
        'updatedAt': '2027-01-02T10:00:00.000Z',
    },
    {'hwid': 'hwid-2', 'platform': 'Android', 'userAgent': None, 'updatedAt': '2027-01-01T10:00:00.000Z'},
]


class _Service:
    is_configured = True

    def get_api_client(self):
        return self

    async def __aenter__(self):
        return SimpleNamespace(
            get_user_devices_all=AsyncMock(return_value={'devices': PANEL_DEVICES, 'total': len(PANEL_DEVICES)})
        )

    async def __aexit__(self, *_):
        return False


@pytest.fixture(autouse=True)
def panel(monkeypatch):
    monkeypatch.setattr('app.services.remnawave_service.RemnaWaveService', _Service)


async def _admin_rows(monkeypatch):
    user = SimpleNamespace(id=10, remnawave_id=PANEL_ID, subscriptions=[])
    monkeypatch.setattr(admin_users, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(admin_users, 'get_aliases_for_user', AsyncMock(return_value={}))
    response = await admin_users.get_user_devices(
        user_id=10, admin=SimpleNamespace(id=1), db=AsyncMock(), subscription_id=None
    )
    return [device.model_dump() for device in response.devices]


async def _user_rows(monkeypatch):
    subscription = SimpleNamespace(id=1, device_limit=5)
    monkeypatch.setattr(user_devices, 'resolve_subscription', AsyncMock(return_value=subscription))
    monkeypatch.setattr(user_devices, '_resolve_panel_user_id', lambda *_: PANEL_ID)
    monkeypatch.setattr(user_devices, 'get_aliases_for_user', AsyncMock(return_value={}))
    response = await user_devices.get_devices(subscription_id=None, user=SimpleNamespace(id=10), db=AsyncMock())
    return response['devices']


@pytest.mark.parametrize('load_rows', [_admin_rows, _user_rows], ids=['admin', 'user'])
async def test_device_rows_carry_app_and_both_dates(monkeypatch, load_rows):
    first, second = await load_rows(monkeypatch)

    assert first['client_app'] == 'Happ 4.12.0'
    assert first['created_at'] == '2026-11-29T10:00:00.000Z'
    assert first['updated_at'] == '2027-01-02T10:00:00.000Z'
    # Идентификатор установки из User-Agent наружу не уходит.
    assert '2601010101010' not in str(first)

    # Старое устройство без даты добавления: не выдаём за неё дату обновления.
    assert second['client_app'] is None
    assert second['created_at'] is None
    assert second['updated_at'] == '2027-01-01T10:00:00.000Z'
