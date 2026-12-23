"""Регистрация по email: подписка из панели и бонусы — только подтверждённому адресу.

Пока владение ящиком не подтверждено, аккаунт может входить (при выключенной
верификации), но не получает то, что выдаётся по адресу, а не по аккаунту:

* аккаунт Remnawave с тем же email (``_sync_subscription_from_panel_by_email``);
* бонус рекламной кампании — ``pending_campaign_slug`` ждёт ``/email/verify``;
* реферальную регистрацию (награды за регистрацию, реферальный конкурс,
  уведомление пригласившему). Сам пригласивший записывается в ``referred_by_id``
  сразу, чтобы комиссии с оплат реферала шли как обычно.

Верификация включена, а SMTP нет — регистрация отвечает 503 до создания аккаунта:
иначе он навсегда остался бы неподтверждённым и занял адрес.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.cabinet.routes import auth as auth_routes
from app.cabinet.schemas.auth import EmailLoginRequest, EmailRegisterRequest, EmailRegisterStandaloneRequest
from app.config import Settings, settings
from app.services.rbac_bootstrap_service import has_proven_email


REFERRER_ID = 77
SIGN_UP_PASSWORD = 'strong-pass-123'


class _NoRowResult:
    def scalar_one_or_none(self) -> None:
        return None


class _RowResult:
    def __init__(self, row) -> None:
        self._row = row

    def scalar_one_or_none(self):
        return self._row


def _raw_request() -> SimpleNamespace:
    return SimpleNamespace(client=SimpleNamespace(host='203.0.113.7'), headers={})


@asynccontextmanager
async def _no_bot():
    yield None


def _new_email_user(email: str, referred_by_id: int | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=9001,
        telegram_id=None,
        auth_type='email',
        email=email,
        email_verified=False,
        email_verified_at=None,
        email_verification_source=None,
        first_name=None,
        language='ru',
        pending_campaign_slug=None,
        referred_by_id=referred_by_id,
    )


@pytest.fixture
def registration(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Боевой register_email_standalone; всё вокруг — болванки, которые считают вызовы."""
    monkeypatch.setattr(settings, 'TEST_EMAIL', '', raising=False)
    monkeypatch.setattr(settings, 'TEST_EMAIL_PASSWORD', '', raising=False)
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)

    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'enforce_email_registration_throttle', AsyncMock())
    monkeypatch.setattr(
        auth_routes, 'evaluate_public_registration', AsyncMock(return_value=SimpleNamespace(allowed=True))
    )
    monkeypatch.setattr(auth_routes, 'raise_for_registration_decision', MagicMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.7'))
    monkeypatch.setattr(auth_routes.disposable_email_service, 'is_disposable', MagicMock(return_value=False))
    monkeypatch.setattr(auth_routes, 'get_user_by_email_alias', AsyncMock(return_value=None))
    monkeypatch.setattr(auth_routes, '_require_legal_consent', AsyncMock(return_value=[]))
    monkeypatch.setattr(auth_routes.legal_consent_service, 'record_consent', AsyncMock())
    monkeypatch.setattr(
        auth_routes,
        'get_user_by_referral_code',
        AsyncMock(return_value=SimpleNamespace(id=REFERRER_ID, email='partner@example.com')),
    )

    created: list[SimpleNamespace] = []

    async def create_user_by_email(db, *, email, referred_by_id=None, **_kwargs):
        user = _new_email_user(email, referred_by_id)
        created.append(user)
        return user

    create_user = AsyncMock(side_effect=create_user_by_email)
    monkeypatch.setattr(auth_routes, 'create_user_by_email', create_user)

    issue_mail = AsyncMock(return_value=True)
    monkeypatch.setattr(auth_routes, '_issue_verification_email', issue_mail)
    panel_adoption = AsyncMock()
    monkeypatch.setattr(auth_routes, '_sync_subscription_from_panel_by_email', panel_adoption)
    campaign_bonus = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_routes, '_process_campaign_bonus', campaign_bonus)
    referral_registration = AsyncMock(return_value=True)
    monkeypatch.setattr(auth_routes, 'process_referral_registration', referral_registration)
    from app import bot_factory

    monkeypatch.setattr(bot_factory, 'create_bot', lambda *a, **k: _no_bot())

    db = MagicMock()
    db.execute = AsyncMock(return_value=_NoRowResult())
    db.commit = AsyncMock()

    async def register(email: str, *, password: str = SIGN_UP_PASSWORD, **extra):
        return await auth_routes.register_email_standalone(
            request=EmailRegisterStandaloneRequest(email=email, password=password, **extra),
            raw_request=_raw_request(),  # type: ignore[arg-type]
            db=db,
        )

    return SimpleNamespace(
        register=register,
        created=created,
        create_user=create_user,
        issue_mail=issue_mail,
        panel_adoption=panel_adoption,
        campaign_bonus=campaign_bonus,
        referral_registration=referral_registration,
    )


def _smtp(monkeypatch: pytest.MonkeyPatch, configured: bool) -> None:
    monkeypatch.setattr(auth_routes.email_service, 'is_configured', MagicMock(return_value=configured))


# --------------------------------------------------------------------------- верификация выключена


@pytest.mark.asyncio
async def test_registration_without_verification_does_not_take_panel_subscription(
    monkeypatch: pytest.MonkeyPatch, registration: SimpleNamespace
) -> None:
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', False, raising=False)
    _smtp(monkeypatch, configured=False)

    response = await registration.register('owner@example.com')

    assert registration.panel_adoption.await_count == 0, (
        'аккаунт панели с этой почтой не наш, пока адрес не подтверждён'
    )
    user = registration.created[0]
    assert response.requires_verification is False
    assert user.email_verified is True, 'вход без подтверждения при выключенной верификации сохраняется'
    assert not has_proven_email(user)
    assert registration.issue_mail.await_count == 0


@pytest.mark.asyncio
async def test_registration_without_verification_grants_no_signup_rewards(
    monkeypatch: pytest.MonkeyPatch, registration: SimpleNamespace
) -> None:
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', False, raising=False)
    _smtp(monkeypatch, configured=True)

    await registration.register('invited@example.com', referral_code='PARTNERCODE', campaign_slug='spring')

    user = registration.created[0]
    assert registration.referral_registration.await_count == 0, 'реферальная регистрация — только после подтверждения'
    assert registration.campaign_bonus.await_count == 0, 'бонус кампании — только после подтверждения'
    assert registration.panel_adoption.await_count == 0
    assert registration.create_user.await_args.kwargs['referred_by_id'] == REFERRER_ID, (
        'пригласивший записан сразу: комиссии с оплат реферала идут как обычно'
    )
    assert user.referred_by_id == REFERRER_ID
    assert user.pending_campaign_slug == 'spring', 'кампания ждёт подтверждения адреса'


# --------------------------------------------------------------------------- верификация включена


@pytest.mark.asyncio
async def test_referral_registration_waits_for_email_confirmation(
    monkeypatch: pytest.MonkeyPatch, registration: SimpleNamespace
) -> None:
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', True, raising=False)
    _smtp(monkeypatch, configured=True)

    response = await registration.register(
        'nonexistent-mailbox@example.com', referral_code='PARTNERCODE', campaign_slug='spring'
    )

    user = registration.created[0]
    assert response.requires_verification is True
    assert registration.issue_mail.await_count == 1
    assert user.email_verified is False
    assert registration.panel_adoption.await_count == 0
    assert registration.campaign_bonus.await_count == 0
    assert registration.referral_registration.await_count == 0, (
        'награды за регистрацию и реферальный конкурс ждут подтверждения ящика'
    )
    assert user.referred_by_id == REFERRER_ID
    assert user.pending_campaign_slug == 'spring'


@pytest.mark.asyncio
async def test_registration_is_refused_before_creating_an_account_without_smtp(
    monkeypatch: pytest.MonkeyPatch, registration: SimpleNamespace
) -> None:
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', True, raising=False)
    _smtp(monkeypatch, configured=False)

    with pytest.raises(HTTPException) as refused:
        await registration.register('someone@example.com')

    assert refused.value.status_code == 503
    assert refused.value.detail == 'Email service is not configured'
    assert registration.create_user.await_count == 0, 'аккаунт, который нельзя подтвердить, не создаётся'
    assert registration.issue_mail.await_count == 0


# --------------------------------------------------------------------------- тестовый email


@pytest.mark.asyncio
async def test_test_email_signs_in_without_smtp_but_gets_nothing_by_address(
    monkeypatch: pytest.MonkeyPatch, registration: SimpleNamespace
) -> None:
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'TEST_EMAIL', 'review@example.com', raising=False)
    monkeypatch.setattr(settings, 'TEST_EMAIL_PASSWORD', 'review-pass-123', raising=False)
    _smtp(monkeypatch, configured=False)

    response = await registration.register(
        'review@example.com', password='review-pass-123', referral_code='PARTNERCODE', campaign_slug='spring'
    )

    user = registration.created[0]
    assert response.requires_verification is False
    assert user.email_verified is True
    assert not has_proven_email(user)
    assert registration.panel_adoption.await_count == 0
    assert registration.campaign_bonus.await_count == 0
    assert registration.referral_registration.await_count == 0


@pytest.mark.asyncio
async def test_test_email_setting_applies_only_to_that_address(
    monkeypatch: pytest.MonkeyPatch, registration: SimpleNamespace
) -> None:
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'TEST_EMAIL', 'review@example.com', raising=False)
    monkeypatch.setattr(settings, 'TEST_EMAIL_PASSWORD', 'review-pass-123', raising=False)
    _smtp(monkeypatch, configured=True)

    response = await registration.register('review+1@example.com', password='review-pass-123')

    user = registration.created[0]
    assert response.requires_verification is True
    assert user.email_verified is False
    assert registration.issue_mail.await_count == 1


@pytest.mark.asyncio
async def test_test_email_requires_its_password(monkeypatch: pytest.MonkeyPatch, registration: SimpleNamespace) -> None:
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', False, raising=False)
    monkeypatch.setattr(settings, 'TEST_EMAIL', 'review@example.com', raising=False)
    monkeypatch.setattr(settings, 'TEST_EMAIL_PASSWORD', 'review-pass-123', raising=False)

    with pytest.raises(HTTPException) as refused:
        await registration.register('review@example.com', password='other-pass-123')

    assert refused.value.status_code == 400
    assert registration.create_user.await_count == 0


# --------------------------------------------------------------------------- вход по email


def _login_user(**overrides) -> SimpleNamespace:
    base = {
        'id': 501,
        'telegram_id': None,
        'auth_type': 'email',
        'email': 'member@example.com',
        'email_verified': True,
        'email_verification_source': None,
        'password_hash': 'hash',
        'google_id': None,
        'yandex_id': None,
        'discord_id': None,
        'vk_id': None,
        'status': 'active',
        'cabinet_last_login': None,
        'pending_campaign_slug': None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


async def _login(monkeypatch: pytest.MonkeyPatch, user: SimpleNamespace) -> AsyncMock:
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', False, raising=False)
    monkeypatch.setattr(settings, 'TEST_EMAIL', '', raising=False)
    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.9'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes, 'verify_password_async', AsyncMock(return_value=True))
    monkeypatch.setattr(
        auth_routes,
        '_create_auth_response',
        AsyncMock(return_value=SimpleNamespace(refresh_token='refresh', campaign_bonus=None, user=None)),
    )
    monkeypatch.setattr(auth_routes, '_store_refresh_token', AsyncMock())
    campaign_bonus = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_routes, '_process_campaign_bonus', campaign_bonus)

    monkeypatch.setattr(auth_routes, 'lock_user_row', AsyncMock(return_value=user))

    db = MagicMock()
    db.execute = AsyncMock(return_value=_RowResult(user))
    db.commit = AsyncMock()

    await auth_routes.login_email(
        request=EmailLoginRequest(email=user.email, password='any-password', campaign_slug='spring'),
        raw_request=_raw_request(),  # type: ignore[arg-type]
        db=db,
    )
    return campaign_bonus


@pytest.mark.asyncio
async def test_login_does_not_grant_campaign_bonus_to_unconfirmed_email_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Иначе бонус, не выданный при регистрации, достаётся первым же входом с той же ссылкой."""
    user = _login_user()
    campaign_bonus = await _login(monkeypatch, user)

    campaign_bonus.assert_awaited_once()
    assert campaign_bonus.await_args.args[2] is None
    # Кампания не теряется: её выдаст подтверждение адреса.
    assert user.pending_campaign_slug == 'spring'


@pytest.mark.asyncio
async def test_login_keeps_an_earlier_deferred_campaign(monkeypatch: pytest.MonkeyPatch) -> None:
    user = _login_user(pending_campaign_slug='autumn')
    await _login(monkeypatch, user)

    assert user.pending_campaign_slug == 'autumn'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'overrides',
    [
        {'email_verification_source': 'cabinet'},
        {'telegram_id': 700100200},
        {'vk_id': 4242},
    ],
    ids=['confirmed-email', 'telegram-linked', 'oauth-linked'],
)
async def test_login_keeps_campaign_bonus_for_other_accounts(monkeypatch: pytest.MonkeyPatch, overrides) -> None:
    campaign_bonus = await _login(monkeypatch, _login_user(**overrides))

    campaign_bonus.assert_awaited_once()
    assert campaign_bonus.await_args.args[2] == 'spring'


# --------------------------------------------------------------------------- привязка email к Telegram-аккаунту


def _telegram_user(**overrides) -> SimpleNamespace:
    base = {
        'id': 601,
        'telegram_id': 700100300,
        'auth_type': 'telegram',
        'email': None,
        'email_verified': False,
        'email_verified_at': None,
        # Остаток прошлого адреса не должен перейти на новый.
        'email_verification_source': 'cabinet',
        'password_hash': None,
        # Ссылка сброса, выданная на прежний адрес, к новому не относится.
        'password_reset_token': 'reset-for-the-old-address',
        'password_reset_expires': None,
        'first_name': 'Tg',
        'language': 'ru',
    }
    base.update(overrides)
    return SimpleNamespace(**base)


async def _link_email(monkeypatch: pytest.MonkeyPatch, user: SimpleNamespace, email: str = 'linked@example.com'):
    monkeypatch.setattr(auth_routes, 'require_email_auth_enabled', AsyncMock())
    monkeypatch.setattr(auth_routes, 'get_client_ip', MagicMock(return_value='203.0.113.10'))
    monkeypatch.setattr(auth_routes.RateLimitCache, 'is_ip_rate_limited', AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes.disposable_email_service, 'is_disposable', MagicMock(return_value=False))
    monkeypatch.setattr(auth_routes, 'hash_password_async', AsyncMock(return_value='hashed'))

    db = MagicMock()
    db.execute = AsyncMock(return_value=_NoRowResult())
    db.commit = AsyncMock()

    return await auth_routes.register_email(
        request=EmailRegisterRequest(email=email, password='strong-pass-123'),
        raw_request=_raw_request(),  # type: ignore[arg-type]
        user=user,  # type: ignore[arg-type]
        db=db,
    )


@pytest.mark.asyncio
async def test_linked_email_without_verification_is_not_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', False, raising=False)
    user = _telegram_user()

    await _link_email(monkeypatch, user)

    assert user.email == 'linked@example.com'
    assert user.email_verified is True
    assert user.email_verification_source is None
    assert not has_proven_email(user)
    assert user.password_reset_token is None


@pytest.mark.asyncio
async def test_linking_email_is_refused_without_smtp_when_verification_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', '', raising=False)
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', True, raising=False)
    _smtp(monkeypatch, configured=False)
    user = _telegram_user()

    with pytest.raises(HTTPException) as refused:
        await _link_email(monkeypatch, user)

    assert refused.value.status_code == 503
    assert refused.value.detail == 'Email service is not configured'
    assert user.email is None, 'адрес, который нельзя подтвердить, не привязывается'


# --------------------------------------------------------------------------- адреса из ADMIN_EMAILS

FULLWIDTH_ADMIN = 'ｏwner@example.com'


@pytest.mark.asyncio
async def test_registration_refuses_an_admin_address_written_in_fullwidth(
    monkeypatch: pytest.MonkeyPatch, registration: SimpleNamespace
) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'owner@example.com', raising=False)
    _smtp(monkeypatch, configured=True)

    with pytest.raises(HTTPException) as refused:
        await registration.register(FULLWIDTH_ADMIN)

    assert refused.value.status_code == 403
    registration.create_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_linking_refuses_an_admin_address_written_in_fullwidth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, 'ADMIN_EMAILS', 'owner@example.com', raising=False)
    monkeypatch.setattr(settings, 'CABINET_EMAIL_VERIFICATION_ENABLED', False, raising=False)
    user = _telegram_user()

    with pytest.raises(HTTPException) as refused:
        await _link_email(monkeypatch, user, email=FULLWIDTH_ADMIN)

    assert refused.value.status_code == 403
    assert user.email is None


# --------------------------------------------------------------------------- .env.example


def test_env_example_leaves_email_verification_at_the_code_default() -> None:
    """Скопированный пример не должен выключать подтверждение адреса."""
    env_example = Path(__file__).resolve().parents[2] / '.env.example'
    lines = [
        line.strip()
        for line in env_example.read_text(encoding='utf-8').splitlines()
        if 'CABINET_EMAIL_VERIFICATION_ENABLED=' in line
    ]

    assert not [line for line in lines if re.match(r'^CABINET_EMAIL_VERIFICATION_ENABLED=', line)]
    assert lines == ['# CABINET_EMAIL_VERIFICATION_ENABLED=true']
    assert Settings.model_fields['CABINET_EMAIL_VERIFICATION_ENABLED'].default is True
