"""Снятие грейса у managed-подписки обязано снимать и внешний сквад.

``restore_managed_grace`` отдавал в панель общий PanelPayload, а тот при
``external_squad_uuid=None`` поля не шлёт вовсе — внешний грейс-сквад оставался
на оплатившем пользователе, хотя сессия закрывалась как оплаченная.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.external.remnawave_api import TrafficLimitStrategy, UserStatus
from app.services import traffic_accounting_service as service
from app.services.panel_sync.payload import PanelPayload


@pytest.mark.parametrize('tariff_squad', [None, '11111111-1111-1111-1111-111111111111'])
async def test_managed_grace_restore_writes_external_squad_explicitly(monkeypatch, tariff_squad):
    end_date = datetime.now(UTC) + timedelta(days=30)
    payload = PanelPayload(
        username='user_1',
        status=UserStatus.ACTIVE,
        traffic_limit_bytes=1024,
        traffic_limit_strategy=TrafficLimitStrategy.NO_RESET,
        telegram_id=1,
        email=None,
        description='',
        active_internal_squads=('squad',),
        hwid_device_limit=None,
        external_squad_uuid=tariff_squad,
        tag=None,
        end_date=end_date,
        is_live=True,
    )
    subscription = SimpleNamespace(user=SimpleNamespace())
    account = SimpleNamespace(remaining_bytes=lambda _moment: 1024)
    state = SimpleNamespace(phase='ready', quota_disabled=False)
    monkeypatch.setattr(service, 'lock_accounting_subscription', AsyncMock(return_value=(subscription, None)))
    monkeypatch.setattr(service, '_fresh_panel', AsyncMock(return_value=SimpleNamespace(id=7, expire_at=end_date)))
    monkeypatch.setattr(service, 'reconcile_account_locked', AsyncMock(return_value=account))
    monkeypatch.setattr('app.services.traffic_accounting_store.load_account', AsyncMock(return_value=(account, state)))
    monkeypatch.setattr('app.services.panel_sync.payload.build_panel_payload', lambda *a, **k: payload)
    api = SimpleNamespace(update_user=AsyncMock(return_value=SimpleNamespace(id=7)))
    db = SimpleNamespace(scalar=AsyncMock(return_value='managed'))

    await service.restore_managed_grace(db, 1, api)

    sent = api.update_user.await_args.kwargs
    assert 'external_squad_uuid' in sent
    assert sent['external_squad_uuid'] == tariff_squad
