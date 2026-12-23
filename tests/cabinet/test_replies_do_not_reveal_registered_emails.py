"""Публичные ответы не говорят, зарегистрирован ли адрес и как устроен аккаунт.

* Вход по почте: неизвестный адрес и аккаунт без пароля отвечают так же, как
  неверный пароль, и тратят столько же времени (проверка bcrypt идёт всегда).
* Оформление покупки с лендинга: адрес аккаунта с неподтверждённой почтой
  оформляется так же, как новый, — без отказа до оплаты.
* Приём подарка по ссылке: аккаунт с подтверждённой и с неподтверждённой почтой
  отвечают одинаково, а попыток ввести адрес на один подарок немного.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.cabinet.auth import login_throttle
from app.cabinet.routes import auth as auth_routes, landing
from app.config import settings
from app.database.models import GuestPurchaseStatus
from app.services.registration_access_service import RegistrationAccessDecision, RegistrationAccessReason


ALLOWED = RegistrationAccessDecision(True, RegistrationAccessReason.EXISTING_ACTIVE)


class _RowResult:
    def __init__(self, value) -> None:
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return SimpleNamespace(first=lambda: self._value)


# --------------------------------------------------------------------------- вход по почте


async def _login(monkeypatch, found, verify: AsyncMock):
    monkeypatch.setattr(settings, 'TEST_EMAIL', '', raising=False)
    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.9'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    # Сверка пароля одна и та же в маршруте и в учёте неудачного входа.
    monkeypatch.setattr(auth_routes, 'verify_password_async', verify)
    monkeypatch.setattr(login_throttle, 'verify_password_async', verify)
    db = MagicMock()
    db.execute = AsyncMock(return_value=_RowResult(found))
    with pytest.raises(HTTPException) as refused:
        await auth_routes.login_email(
            request=auth_routes.EmailLoginRequest(email='someone@example.com', password='secret-password'),
            raw_request=MagicMock(),
            db=db,
        )
    return refused.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'found',
    [
        None,
        SimpleNamespace(id=7, email='someone@example.com', password_hash=None, status='active'),
        SimpleNamespace(id=8, email='someone@example.com', password_hash='$2b$12$hash', status='active'),
    ],
    ids=['unknown-address', 'account-without-password', 'wrong-password'],
)
async def test_failed_email_login_reads_the_same_whatever_the_account(monkeypatch, found) -> None:
    verify = AsyncMock(return_value=False)

    refused = await _login(monkeypatch, found, verify)

    assert refused.status_code == 401
    assert refused.detail == 'Invalid email or password'
    # Пароль проверяется всегда: время ответа не выдаёт, есть ли такой аккаунт.
    verify.assert_awaited_once()


# --------------------------------------------------------------------------- оформление покупки


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'recipient',
    [
        None,
        SimpleNamespace(id=1, email='owner@example.com', email_verified=True, email_verification_source='cabinet'),
        SimpleNamespace(id=2, email='owner@example.com', email_verified=True, email_verification_source=None),
        SimpleNamespace(
            id=3, email='owner@example.com', email_verified=True, email_verification_source='guest_purchase'
        ),
    ],
    ids=['new-address', 'confirmed-account', 'unconfirmed-account', 'purchase-account'],
)
async def test_purchase_goes_to_payment_whatever_account_holds_the_address(monkeypatch, recipient) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(landing, 'get_client_ip', lambda _request: '203.0.113.7')
    monkeypatch.setattr(landing.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    landing_page = SimpleNamespace(gift_enabled=True, payment_methods=[{'method_id': 'yookassa'}])
    create = AsyncMock(side_effect=RuntimeError('purchase record created'))
    with (
        patch.object(landing, 'get_active_landing_by_slug', AsyncMock(return_value=landing_page)),
        patch.object(landing, '_get_method_defaults', MagicMock(return_value={})),
        patch.object(
            landing,
            'validate_and_calculate',
            AsyncMock(return_value=(SimpleNamespace(show_in_gift=True, name='T'), 100)),
        ),
        patch.object(landing, 'evaluate_guest_purchase_registration', AsyncMock(return_value=(recipient, ALLOWED))),
        patch.object(landing, 'create_purchase', create),
    ):
        request = landing.PurchaseRequest(
            tariff_id=1,
            period_days=30,
            payment_method='yookassa',
            contact_type='email',
            contact_value='Owner@Example.com',
        )
        with pytest.raises(RuntimeError):
            await landing.create_landing_purchase('main', request, MagicMock(cookies={}), AsyncMock())

    create.assert_awaited_once()


# --------------------------------------------------------------------------- приём подарка


def _gift() -> SimpleNamespace:
    return SimpleNamespace(
        id=8,
        token='G' * 64,
        is_gift=True,
        status=GuestPurchaseStatus.PAID.value,
        buyer_user_id=None,
        user_id=None,
        tariff_id=1,
        period_days=30,
        subscription_url=None,
        subscription_crypto_link=None,
        cabinet_password=None,
    )


async def _claim(gift, *, existing=None, created_meanwhile=None, attempts_exhausted: bool = False):
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_RowResult(gift))
    find_or_create = (
        AsyncMock(return_value=(created_meanwhile, False))
        if created_meanwhile is not None
        else AsyncMock(side_effect=AssertionError('no account work for an existing address'))
    )
    with (
        patch.object(landing.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False)),
        patch.object(
            landing.RateLimitCache, 'is_subject_rate_limited', AsyncMock(return_value=attempts_exhausted)
        ) as per_gift,
        patch.multiple(
            landing,
            get_client_ip=MagicMock(return_value='203.0.113.9'),
            get_tariff_by_id=AsyncMock(return_value=SimpleNamespace(name='Gift')),
            evaluate_public_registration=AsyncMock(return_value=ALLOWED),
            raise_for_registration_decision=MagicMock(),
            get_user_by_email=AsyncMock(return_value=existing),
            _find_or_create_user=find_or_create,
            claim_gift_for_user=AsyncMock(side_effect=AssertionError('the gift must not be claimed here')),
        ),
    ):
        response = await landing.claim_gift(
            gift.token, landing.GiftClaimRequest(email='owner@example.com'), MagicMock(), db
        )
    return response, per_gift


def _owner(source):
    return SimpleNamespace(id=42, email='owner@example.com', email_verified=True, email_verification_source=source)


@pytest.mark.asyncio
async def test_gift_claim_reads_the_same_for_confirmed_and_unconfirmed_accounts(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)

    replies = []
    for source in ('cabinet', None, 'guest_purchase', 'oauth_vk'):
        gift = _gift()
        response, _ = await _claim(gift, existing=_owner(source))
        replies.append(response.model_dump())
        assert gift.user_id is None and gift.status == GuestPurchaseStatus.PAID.value

    assert all(reply == replies[0] for reply in replies)
    assert replies[0]['account_login_required'] is True


@pytest.mark.asyncio
async def test_gift_claim_racing_an_unconfirmed_account_reads_like_any_existing_account(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)

    confirmed, _ = await _claim(_gift(), existing=_owner('cabinet'))
    raced, _ = await _claim(_gift(), created_meanwhile=_owner(None))

    assert raced.model_dump() == confirmed.model_dump()


@pytest.mark.asyncio
async def test_gift_link_allows_only_a_few_addresses(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)

    with pytest.raises(HTTPException) as refused:
        await _claim(_gift(), existing=_owner('cabinet'), attempts_exhausted=True)

    assert refused.value.status_code == 429


@pytest.mark.asyncio
async def test_gift_attempts_are_counted_per_gift_link(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    gift = _gift()

    _, per_gift = await _claim(gift, existing=_owner('cabinet'))

    subject = per_gift.await_args.args[0]
    assert gift.token not in subject  # в Redis — не сам токен подарка
    assert per_gift.await_args.kwargs.get('fail_closed') is True
