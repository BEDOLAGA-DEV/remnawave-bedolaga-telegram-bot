"""POST /cabinet/subscription/countries keeps tariff subscriptions inside their tariff.

A tariff subscription gets its servers from the tariff. In tariffs mode the
cabinet never offers country management for it (the frontend shows the sheet
only in classic mode), so the endpoint refuses it. A tariff subscription left
over in classic mode may only pick squads its tariff allows. Classic
subscriptions keep choosing from the squads of their promo group.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import app.database.crud.server_squad as server_squad_crud
import app.database.crud.tariff as tariff_crud
import app.database.crud.user as user_crud
from app.cabinet.routes.subscription_modules import servers
from app.config import Settings


class _PassedValidation(Exception):
    """Raised by the user lock that follows validation."""


BASIC = SimpleNamespace(id=1, allowed_squads=['squad-basic'])
SQUADS = [
    SimpleNamespace(squad_uuid='squad-basic', display_name='Basic', price_kopeks=0),
    SimpleNamespace(squad_uuid='squad-premium', display_name='Premium', price_kopeks=0),
]


def _sub(**overrides) -> SimpleNamespace:
    base = dict(
        id=10,
        user_id=1,
        tariff_id=BASIC.id,
        is_trial=False,
        connected_squads=['squad-basic'],
        end_date=datetime.now(UTC) + timedelta(days=29),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(Settings, 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(server_squad_crud, 'get_available_server_squads', AsyncMock(return_value=SQUADS))
    monkeypatch.setattr(tariff_crud, 'get_tariff_by_id', AsyncMock(return_value=BASIC))
    lock = AsyncMock(side_effect=_PassedValidation)
    monkeypatch.setattr(user_crud, 'lock_user_for_pricing', lock)
    return lock


def _set_subscription(monkeypatch, sub) -> None:
    monkeypatch.setattr(servers, 'resolve_subscription', AsyncMock(return_value=sub))


async def _post(countries):
    user = SimpleNamespace(id=1, promo_group_id=1, balance_kopeks=0)
    return await servers.update_countries({'countries': countries}, user=user, db=AsyncMock(), subscription_id=None)


@pytest.mark.asyncio
async def test_tariff_subscription_cannot_manage_countries_in_tariffs_mode(monkeypatch, env):
    monkeypatch.setattr(Settings, 'is_tariffs_mode', lambda self: True)
    _set_subscription(monkeypatch, _sub())

    with pytest.raises(HTTPException) as error:
        await _post(['squad-basic', 'squad-premium'])

    assert error.value.status_code == 400
    env.assert_not_awaited()


@pytest.mark.asyncio
async def test_tariff_subscription_cannot_add_squads_outside_its_tariff(monkeypatch, env):
    monkeypatch.setattr(Settings, 'is_tariffs_mode', lambda self: False)
    _set_subscription(monkeypatch, _sub())

    with pytest.raises(HTTPException) as error:
        await _post(['squad-basic', 'squad-premium'])

    assert error.value.status_code == 400
    assert 'squad-premium' in error.value.detail
    env.assert_not_awaited()


@pytest.mark.asyncio
async def test_tariff_subscription_may_pick_its_own_squads_outside_tariffs_mode(monkeypatch, env):
    monkeypatch.setattr(Settings, 'is_tariffs_mode', lambda self: False)
    _set_subscription(monkeypatch, _sub(connected_squads=[]))

    with pytest.raises(_PassedValidation):
        await _post(['squad-basic'])


@pytest.mark.asyncio
async def test_classic_subscription_still_picks_promo_group_squads(monkeypatch, env):
    monkeypatch.setattr(Settings, 'is_tariffs_mode', lambda self: False)
    _set_subscription(monkeypatch, _sub(tariff_id=None))

    with pytest.raises(_PassedValidation):
        await _post(['squad-basic', 'squad-premium'])
