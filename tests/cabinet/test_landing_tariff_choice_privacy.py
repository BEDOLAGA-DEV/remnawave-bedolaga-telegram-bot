"""Public landing endpoints ask about tariff copies without revealing the account.

``/landing/activate/{token}`` and ``/landing/gift/{token}/claim`` work without
authentication: the token holder (buyer or recipient) or whoever typed the email
is not proven to own the account. The 409 ``tariff_choice_required`` there must
not carry subscription ids or end dates, and the body cannot pick a specific
subscription: only "add to the existing one" (the server picks the latest live
row) or "separate copy".
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.cabinet.routes import landing
from app.database.models import GuestPurchaseStatus
from app.services.guest_purchase_service import TariffChoiceRequiredError


def _choice_error() -> TariffChoiceRequiredError:
    owned = SimpleNamespace(id=5, end_date=datetime.now(UTC) + timedelta(days=10))
    return TariffChoiceRequiredError(purchase_id=1, subscriptions=[owned])


@pytest.fixture
def open_gate(monkeypatch):
    monkeypatch.setattr(landing, 'get_client_ip', lambda _request: '203.0.113.7')
    monkeypatch.setattr(landing.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))


def _request():
    return SimpleNamespace(headers={}, client=SimpleNamespace(host='203.0.113.7'))


def test_public_request_models_do_not_accept_a_subscription_id():
    assert 'target_subscription_id' not in landing.ActivatePurchaseRequest.model_fields
    assert 'target_subscription_id' not in landing.GiftClaimRequest.model_fields


@pytest.mark.asyncio
async def test_activate_choice_409_hides_the_subscription_list(monkeypatch, open_gate):
    async def fake_activate(_db, _token, **_kwargs):
        raise _choice_error()

    monkeypatch.setattr(landing, 'activate_guest_purchase', fake_activate)

    with pytest.raises(HTTPException) as excinfo:
        await landing.activate_purchase(
            't' * 64,
            raw_request=_request(),
            body=landing.ActivatePurchaseRequest(ask_tariff_choice=True),
            db=AsyncMock(),
        )

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail['code'] == 'tariff_choice_required'
    assert excinfo.value.detail['subscriptions'] == []


@pytest.mark.asyncio
async def test_activate_extend_existing_uses_the_server_default(monkeypatch, open_gate):
    seen: dict = {}

    async def fake_activate(_db, _token, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(auto_login_token=None)

    monkeypatch.setattr(landing, 'activate_guest_purchase', fake_activate)
    monkeypatch.setattr(landing, '_build_purchase_status_response', lambda p: p)

    await landing.activate_purchase(
        't' * 64,
        raw_request=_request(),
        body=landing.ActivatePurchaseRequest(ask_tariff_choice=True, extend_existing=True),
        db=AsyncMock(),
    )

    assert seen['ask_tariff_choice'] is False
    assert seen['as_copy'] is False
    assert seen.get('target_subscription_id') is None


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalars(self):
        return self

    def first(self):
        return self._value


async def _claim(body, claim_mock):
    purchase = SimpleNamespace(
        id=1,
        token='T' * 64,
        is_gift=True,
        status=GuestPurchaseStatus.PAID.value,
        buyer_user_id=None,
        user_id=None,
        tariff_id=1,
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult(purchase))
    allowed = SimpleNamespace(allowed=True)
    with (
        patch.object(landing, 'get_client_ip', return_value='127.0.0.1'),
        patch.object(landing.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False)),
        patch.object(landing.RateLimitCache, 'is_subject_rate_limited', AsyncMock(return_value=False)),
        patch.object(landing, 'get_user_by_email', AsyncMock(return_value=None)),
        patch.object(landing, 'evaluate_public_registration', AsyncMock(return_value=allowed)),
        patch.object(landing, 'raise_for_registration_decision', lambda _decision: None),
        patch.object(
            landing,
            '_find_or_create_user',
            AsyncMock(return_value=(SimpleNamespace(id=20, cabinet_auth_version=0), True)),
        ),
        patch.object(landing, 'claim_gift_for_user', claim_mock),
        patch.object(landing, 'get_tariff_by_id', AsyncMock(return_value=None)),
    ):
        return await landing.claim_gift(purchase.token, body, MagicMock(), db)


@pytest.mark.asyncio
async def test_claim_choice_409_hides_the_subscription_list():
    claim_mock = AsyncMock(side_effect=_choice_error())

    with pytest.raises(HTTPException) as excinfo:
        await _claim(landing.GiftClaimRequest(email='gift@example.com', ask_tariff_choice=True), claim_mock)

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail['code'] == 'tariff_choice_required'
    assert excinfo.value.detail['subscriptions'] == []


@pytest.mark.asyncio
async def test_claim_extend_existing_uses_the_server_default():
    delivered = SimpleNamespace(
        status=GuestPurchaseStatus.DELIVERED.value,
        tariff_id=1,
        period_days=30,
        subscription_url=None,
        subscription_crypto_link=None,
        auto_login_token=None,
    )
    claim_mock = AsyncMock(return_value=delivered)

    await _claim(
        landing.GiftClaimRequest(email='gift@example.com', ask_tariff_choice=True, extend_existing=True),
        claim_mock,
    )

    kwargs = claim_mock.await_args.kwargs
    assert kwargs['ask_tariff_choice'] is False
    assert kwargs['as_copy'] is False
    assert kwargs.get('target_subscription_id') is None
