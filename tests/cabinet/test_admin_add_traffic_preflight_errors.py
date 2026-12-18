"""Cabinet admin add_traffic answers 409 when the accounting preflight refuses.

prepare_traffic_purchase stops before any grant: an accounting conflict (open
grace, unresolved paid reset, missing panel account) or a failed panel request
leaves the subscription unchanged. The route rolls back and says so instead of
answering 500, the same way the user top-up route does.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.cabinet.routes import admin_users
from app.cabinet.schemas.users import UpdateSubscriptionRequest
from app.external.remnawave_api import RemnaWaveTransientError
from app.external.remnawave_errors import RemnaWaveAPIError
from app.services import cispay_recurrent_guard, traffic_purchase_service
from app.services.traffic_accounting import AccountingConflict
from app.services.traffic_accounting_service import AccountingAccountMissing


OWNER_ID = 10
SUBSCRIPTION_ID = 101


@pytest.fixture
def route(monkeypatch):
    subscription = SimpleNamespace(id=SUBSCRIPTION_ID, user_id=OWNER_ID, is_active=True, traffic_limit_gb=10)
    user = SimpleNamespace(id=OWNER_ID, subscriptions=[subscription])
    monkeypatch.setattr(admin_users, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(cispay_recurrent_guard, 'require_no_cispay', AsyncMock())
    add_traffic = AsyncMock()
    monkeypatch.setattr(traffic_purchase_service, 'add_subscription_traffic', add_traffic)
    return SimpleNamespace(add_traffic=add_traffic)


def _call(db):
    return admin_users.update_user_subscription(
        OWNER_ID,
        UpdateSubscriptionRequest(action='add_traffic', traffic_gb=5),
        SimpleNamespace(id=999),
        db,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'error',
    [
        AccountingConflict('Cannot migrate an open grace overlay'),
        AccountingAccountMissing('Recorded panel account no longer exists'),
    ],
)
async def test_accounting_conflict_is_reported_as_conflict(route, monkeypatch, error):
    monkeypatch.setattr(traffic_purchase_service, 'prepare_traffic_purchase', AsyncMock(side_effect=error))
    db = AsyncMock()

    with pytest.raises(HTTPException) as caught:
        await _call(db)

    assert caught.value.status_code == 409
    assert caught.value.detail == f'Traffic was not added: {error}. Nothing was changed.'
    db.rollback.assert_awaited_once()
    route.add_traffic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'error',
    [
        RemnaWaveAPIError('Internal server error', 500),
        RemnaWaveTransientError('Request failed: timeout'),
        TimeoutError(),
    ],
)
async def test_panel_failure_is_reported_as_conflict(route, monkeypatch, error):
    monkeypatch.setattr(traffic_purchase_service, 'prepare_traffic_purchase', AsyncMock(side_effect=error))
    db = AsyncMock()

    with pytest.raises(HTTPException) as caught:
        await _call(db)

    assert caught.value.status_code == 409
    assert caught.value.detail == 'Traffic was not added: the panel request failed. Nothing was changed. Try again.'
    db.rollback.assert_awaited_once()
    route.add_traffic.assert_not_awaited()


@pytest.mark.asyncio
async def test_unexpected_preflight_error_is_not_masked(route, monkeypatch):
    monkeypatch.setattr(
        traffic_purchase_service, 'prepare_traffic_purchase', AsyncMock(side_effect=RuntimeError('boom'))
    )

    with pytest.raises(RuntimeError, match='boom'):
        await _call(AsyncMock())

    route.add_traffic.assert_not_awaited()
