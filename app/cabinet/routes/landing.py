"""Public landing page routes for guest quick-purchase flow."""

import hashlib
import re
from datetime import UTC, datetime, timedelta

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.auth.auto_login import create_single_use_auto_login_token, hand_out_auto_login_token
from app.cabinet.auth.jwt_handler import AUTH_VERSION_CLAIM, current_auth_version
from app.cabinet.auth.registration_access import (
    evaluate_public_registration,
    raise_for_registration_decision,
)
from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
from app.cabinet.ip_utils import get_client_ip
from app.cabinet.utils.locale import DEFAULT_LOCALE, resolve_locale_text
from app.config import settings
from app.database.crud.landing import get_active_landing_by_slug, get_purchase_by_token
from app.database.crud.tariff import get_tariff_by_id
from app.database.crud.user import get_user_by_email
from app.database.models import GuestPurchase, GuestPurchaseStatus, LandingPage, Tariff, User
from app.services.gift_claim_service import (
    GiftClaimAlreadyOwnedError,
    GiftClaimNotActivatableError,
    GiftClaimNotFoundError,
    GiftClaimSelfActivationError,
    claim_gift_for_user,
)
from app.services.guest_purchase_service import (
    SEPARATE_ACCOUNT_WARNING,
    GuestPurchaseError,
    GuestPurchaseLoginRequiredError,
    TariffChoiceRequiredError,
    _find_or_create_user,
    activate_purchase as activate_guest_purchase,
    create_purchase,
    evaluate_guest_purchase_registration,
    is_admin_contact_email,
    is_delivered_to_existing_account,
    validate_and_calculate,
)
from app.services.payment_method_config_service import _get_method_defaults
from app.services.payment_service import PaymentService
from app.services.registration_access_service import RegistrationChannel
from app.utils.cache import RateLimitCache, cache
from app.utils.gift_links import (
    build_gift_claim_artifacts,
)


logger = structlog.get_logger(__name__)

router = APIRouter(prefix='/landing', tags=['Landing Pages'])


# ============ Schemas ============


class LandingFeature(BaseModel):
    icon: str = ''
    title: str = ''
    description: str = ''


class LandingTariffPeriod(BaseModel):
    days: int
    label: str
    price_kopeks: int
    price_label: str
    original_price_kopeks: int | None = None  # set if discount active
    original_price_label: str | None = None
    discount_percent: int | None = None  # effective discount for this tariff
    # Период, отмеченный оператором как самый выгодный: страница обводит его
    # рамкой и выбирает сразу, вместо первого по счёту.
    is_highlighted: bool = False


class LandingTariff(BaseModel):
    id: int
    name: str
    description: str | None = None
    traffic_limit_gb: int
    device_limit: int
    tier_level: int
    periods: list[LandingTariffPeriod]
    is_highlighted: bool = False  # тариф отмечен оператором как выгодный
    is_daily: bool = False  # суточный тариф: единственный период — 1 день
    daily_price_kopeks: int = 0


class LandingPaymentMethodSubOption(BaseModel):
    id: str
    name: str


class LandingPaymentMethod(BaseModel):
    method_id: str
    display_name: str
    description: str | None = None
    icon_url: str | None = None
    sort_order: int = 0
    min_amount_kopeks: int | None = None
    max_amount_kopeks: int | None = None
    currency: str | None = None
    # Enabled sub-options with display labels (e.g. СБП, Карта).
    # None or empty means no sub-option selection needed.
    sub_options: list[LandingPaymentMethodSubOption] | None = None


class LandingDiscountInfo(BaseModel):
    percent: int  # default discount
    ends_at: str  # ISO datetime
    badge_text: str | None = None  # resolved locale text


class LandingConfigResponse(BaseModel):
    slug: str
    title: str
    subtitle: str | None = None
    features: list[LandingFeature]
    footer_text: str | None = None
    tariffs: list[LandingTariff]
    payment_methods: list[LandingPaymentMethod]
    gift_enabled: bool
    custom_css: str | None = None
    meta_title: str | None = None
    meta_description: str | None = None
    discount: LandingDiscountInfo | None = None  # null if no active discount
    background_config: dict | None = None
    sticky_pay_button: bool = False
    analytics_view_enabled: bool = False
    analytics_view_goal: str | None = None
    analytics_click_enabled: bool = False
    analytics_click_goal: str | None = None


_EMAIL_RE = re.compile(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$')
_TELEGRAM_RE = re.compile(r'^@?[a-zA-Z][a-zA-Z0-9_]{4,31}$')
# Тот же набор символов, что валидирует кабинет в schemas/auth.py и утилита
# captureCampaignFromUrl() во фронтенде — слаг ходит между ними без переводов.
# Сверяем через fullmatch: у re «$» пропускает завершающий перевод строки, а у
# pydantic-паттерна в schemas/auth.py — нет, и «одинаковая» проверка разошлась бы.
_CAMPAIGN_SLUG_RE = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')


def _validate_contact(contact_type: str, contact_value: str) -> None:
    """Validate contact value matches the declared type format."""
    if contact_type == 'email' and not _EMAIL_RE.match(contact_value):
        raise ValueError('Invalid email format')
    if contact_type == 'telegram' and not _TELEGRAM_RE.match(contact_value):
        raise ValueError('Invalid Telegram username format')


def _extract_campaign_slug(body_slug: str | None, request: Request) -> str | None:
    """Resolve the advertising campaign slug for a guest purchase.

    Body wins over cookie: the body works for a landing on any domain, while
    the cookie only survives when the landing sits on a sibling subdomain of
    the cabinet. A malformed value is dropped instead of silently falling back
    to the other source — attributing a purchase to the wrong campaign is worse
    than not attributing it at all.

    A blank body value is «not sent», not «sent and malformed»: a frontend that
    always fills the field from storage posts an empty string when there is no
    campaign, and treating that as a malformed slug would disable the cookie
    source on exactly the deployment it exists for.
    """
    if body_slug is not None and body_slug.strip():
        return body_slug if _CAMPAIGN_SLUG_RE.fullmatch(body_slug) else None

    cookie_slug = request.cookies.get('campaign')
    if cookie_slug and _CAMPAIGN_SLUG_RE.fullmatch(cookie_slug):
        return cookie_slug
    return None


class PurchaseRequest(BaseModel):
    @model_validator(mode='after')
    def require_payhot_phone(self):
        if (self.payment_method == 'payhot_sberpay') and not self.payment_phone:
            raise ValueError('SberPay requires your bank-linked phone in +7XXXXXXXXXX format')
        return self

    payment_phone: str | None = Field(default=None, pattern=r'^\+7[0-9]{10}$', max_length=12)

    tariff_id: int
    period_days: int
    contact_type: str = Field(pattern=r'^(email|telegram)$')
    contact_value: str = Field(min_length=1, max_length=255)
    payment_method: str = Field(min_length=1, max_length=50, pattern=r'^[a-z0-9_]+$')
    is_gift: bool = False
    gift_recipient_type: str | None = Field(default=None, pattern=r'^(email|telegram)$')
    gift_recipient_value: str | None = Field(default=None, max_length=255)
    gift_message: str | None = Field(default=None, max_length=1000)
    yandex_cid: str | None = Field(default=None, max_length=128, pattern=r'^[A-Za-z0-9._:-]{4,128}$')
    referrer: str | None = Field(default=None, max_length=500)
    subid: str | None = Field(default=None, max_length=255)
    yclid: str | None = Field(default=None, max_length=64, pattern=r'^[0-9]{1,64}$')
    campaign_slug: str | None = Field(default=None, max_length=64)

    @model_validator(mode='after')
    def validate_contacts(self) -> 'PurchaseRequest':
        _validate_contact(self.contact_type, self.contact_value)
        if (
            self.payment_method == 'platega' or self.payment_method.startswith('platega_')
        ) and self.contact_type != 'email':
            raise ValueError('Для оплаты через Platega укажите вашу почту вместо Telegram-имени.')
        if self.is_gift:
            if not self.gift_recipient_type or not self.gift_recipient_value:
                raise ValueError('Gift recipient type and value are required for gift purchases')
            _validate_contact(self.gift_recipient_type, self.gift_recipient_value)
        return self


class PurchaseResponse(BaseModel):
    purchase_token: str
    payment_url: str


class PurchaseStatusResponse(BaseModel):
    status: str
    subscription_url: str | None = None
    subscription_crypto_link: str | None = None
    is_gift: bool = False
    contact_value: str | None = None
    recipient_contact_value: str | None = None
    period_days: int | None = None
    tariff_name: str | None = None
    gift_message: str | None = None
    contact_type: str | None = None
    cabinet_email: str | None = None
    cabinet_password: str | None = None
    auto_login_token: str | None = None
    recipient_in_bot: bool | None = None
    bot_link: str | None = None
    # Gift claim link (the buyer forwards this; whoever activates it gets the gift).
    # Derived from token + status, NOT from purchase.user (which is NULL until claimed).
    is_claimable: bool = False
    claim_url: str | None = None
    bot_claim_link: str | None = None
    gift_code: str | None = None
    bot_claim_url: str | None = None
    cabinet_claim_url: str | None = None
    # Оплата зачислена на аккаунт, существовавший до покупки. Ссылки подписки, входа и
    # пароля в ответе нет: владелец видит покупку, войдя в кабинет или бот, а ожидающую
    # активации активирует оттуда же.
    account_login_required: bool = False
    # Покупке заведён отдельный аккаунт без почты: адрес из заказа записан на
    # аккаунт, где он не подтверждён. Вход — только автовходом с этой страницы.
    separate_account: bool = False


class PendingLandingPurchaseResponse(BaseModel):
    """Покупка с лендинга на аккаунт пользователя, ждущая его активации."""

    token: str
    tariff_name: str | None = None
    period_days: int
    paid_at: datetime | None = None


def _check_public_tariff_choice(as_copy: bool, extend_existing: bool) -> None:
    if as_copy and extend_existing:
        raise ValueError('as_copy and extend_existing are mutually exclusive')


def _public_tariff_choice_kwargs(*, as_copy: bool, extend_existing: bool, ask_tariff_choice: bool) -> dict:
    """Tariff-copy answer on an unauthenticated landing path.

    The token holder or whoever typed the email is not proven to own the account,
    so a specific subscription is never named here: ``extend_existing`` adds the
    days to the live row with the latest end date (the rule without a question),
    ``as_copy`` activates a separate copy, ``ask_tariff_choice`` asks first.
    """
    return {
        'as_copy': as_copy,
        'ask_tariff_choice': ask_tariff_choice and not extend_existing,
    }


def _public_tariff_choice_conflict(exc: TariffChoiceRequiredError) -> HTTPException:
    """409 for public paths: the question without the account's subscription ids and dates."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=exc.as_detail(include_subscriptions=False),
    )


def _check_public_tariff_choice(as_copy: bool, extend_existing: bool) -> None:
    if as_copy and extend_existing:
        raise ValueError('as_copy and extend_existing are mutually exclusive')


def _public_tariff_choice_kwargs(*, as_copy: bool, extend_existing: bool, ask_tariff_choice: bool) -> dict:
    """Tariff-copy answer on an unauthenticated landing path.

    The token holder or whoever typed the email is not proven to own the account,
    so a specific subscription is never named here: ``extend_existing`` adds the
    days to the live row with the latest end date (the rule without a question),
    ``as_copy`` activates a separate copy, ``ask_tariff_choice`` asks first.
    """
    return {
        'as_copy': as_copy,
        'ask_tariff_choice': ask_tariff_choice and not extend_existing,
    }


def _public_tariff_choice_conflict(exc: TariffChoiceRequiredError) -> HTTPException:
    """409 for public paths: the question without the account's subscription ids and dates."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=exc.as_detail(include_subscriptions=False),
    )


class GiftClaimRequest(BaseModel):
    """Web (email) gift claim. The token is the bearer secret; the email is the
    account the gift binds to. No auth — whoever holds the link can claim."""

    email: str = Field(min_length=3, max_length=255)
    # Мультитариф, тариф подарка у получателя уже жив: см. PublicTariffChoice.
    as_copy: bool = Field(default=False, strict=True)
    extend_existing: bool = Field(default=False, strict=True)
    ask_tariff_choice: bool = Field(default=False, strict=True)

    @model_validator(mode='after')
    def validate_tariff_choice(self) -> 'GiftClaimRequest':
        _check_public_tariff_choice(self.as_copy, self.extend_existing)
        return self

    @model_validator(mode='after')
    def validate_email(self) -> 'GiftClaimRequest':
        _validate_contact('email', self.email)
        return self


class GiftClaimResponse(BaseModel):
    """Returned to the claimer (recipient) after a successful web claim. Carries
    the connection link + one-click cabinet login — these are NOT exposed on the
    public GET endpoint, only handed to the person who just claimed."""

    status: str
    tariff_name: str | None = None
    period_days: int | None = None
    subscription_url: str | None = None
    subscription_crypto_link: str | None = None
    auto_login_token: str | None = None
    # Почта принадлежит существующему аккаунту: подарок не принят, его владелец
    # принимает его сам, войдя в кабинет (код подарка) или в бот (ссылка подарка).
    account_login_required: bool = False


_ACCOUNT_LOGIN_REQUIRED_DETAIL = {
    'code': 'account_login_required',
    'message': 'This purchase is credited to an existing account. Sign in to the cabinet to activate it.',
}

#: Сколько раз на одну ссылку подарка можно ввести адрес за сутки. Ответ для адреса
#: существующего аккаунта отличается от ответа для нового, и ссылка подарка не должна
#: служить перебором зарегистрированных адресов.
_GIFT_CLAIM_ADDRESSES_PER_DAY = 5


# ============ Helpers ============


def _mask_contact(value: str) -> str:
    """Mask contact value to avoid leaking PII in API responses."""
    if '@' in value and not value.startswith('@'):
        # Email: show first 2 chars + mask + domain
        local, domain = value.rsplit('@', 1)
        return f'{local[:2]}***@{domain}'
    if value.startswith('@'):
        # Telegram: show first 3 chars + mask
        return f'{value[:3]}***'
    return value[:3] + '***'


_SUBSCRIPTION_URL_EXPIRY_HOURS = 24


def _build_purchase_status_response(
    purchase: GuestPurchase, *, viewer_is_owner: bool = False
) -> PurchaseStatusResponse:
    """Build a PurchaseStatusResponse from a GuestPurchase record.

    ``viewer_is_owner`` — ответ получает вошедший владелец аккаунта, на который
    зачислена покупка: ему ссылка подписки положена всегда.
    """
    tariff_name = purchase.tariff.name if purchase.tariff else None
    # Покупка на существующий аккаунт: тому, у кого есть только токен покупки, не
    # отдаются ни ссылка подписки, ни вход в этот аккаунт.
    account_login_required = is_delivered_to_existing_account(purchase) and not viewer_is_owner

    within_ttl = False
    subscription_url = None
    subscription_crypto_link = None
    if purchase.delivered_at and purchase.subscription_url and not purchase.is_gift and not account_login_required:
        age = datetime.now(UTC) - purchase.delivered_at
        if age < timedelta(hours=_SUBSCRIPTION_URL_EXPIRY_HOURS):
            within_ttl = True
            subscription_url = purchase.subscription_url
            subscription_crypto_link = purchase.subscription_crypto_link

    masked_contact = _mask_contact(purchase.contact_value) if purchase.contact_value else None

    recipient_contact_value = None
    gift_message = None
    if purchase.is_gift:
        if purchase.gift_recipient_value:
            recipient_contact_value = _mask_contact(purchase.gift_recipient_value)
        gift_message = purchase.gift_message

    # Determine effective contact type for the recipient
    if purchase.is_gift and purchase.gift_recipient_type:
        effective_contact_type = purchase.gift_recipient_type
    else:
        effective_contact_type = purchase.contact_type

    # Cabinet credentials for email self-purchases (not gifts)
    cabinet_email = None
    cabinet_password = None
    auto_login_token = None
    is_terminal = purchase.status in (GuestPurchaseStatus.DELIVERED.value, GuestPurchaseStatus.PENDING_ACTIVATION.value)
    is_email_self_purchase = effective_contact_type == 'email' and not purchase.is_gift

    separate_account = not purchase.is_gift and purchase.recipient_warning == SEPARATE_ACCOUNT_WARNING
    if is_terminal and is_email_self_purchase and not account_login_required and not viewer_is_owner:
        # У отдельного аккаунта покупки почты нет: адрес из заказа к нему не относится.
        cabinet_email = None if separate_account else purchase.contact_value
        # For PENDING_ACTIVATION: cap credential exposure at 72h from paid_at
        pending_within_ttl = (
            purchase.status == GuestPurchaseStatus.PENDING_ACTIVATION.value
            and purchase.paid_at
            and (datetime.now(UTC) - purchase.paid_at) < timedelta(hours=72)
        )
        if within_ttl or pending_within_ttl:
            cabinet_password = purchase.cabinet_password
            auto_login_token = purchase.auto_login_token

    # For telegram gifts: indicate whether recipient is known to the bot
    recipient_in_bot: bool | None = None
    bot_link: str | None = None
    if purchase.is_gift and effective_contact_type == 'telegram':
        recipient_in_bot = purchase.user is not None and purchase.user.telegram_id is not None
        if not recipient_in_bot:
            bot_username = settings.get_bot_username()
            if bot_username:
                bot_link = f'https://t.me/{bot_username}'

    # Transferable gift claim link. Derived from token + status only (NOT from
    # purchase.user, which stays NULL until someone claims). The buyer forwards
    # claim_url; whoever activates it gets the gift bound to their account.
    is_claimable = purchase.is_gift and purchase.status in (
        GuestPurchaseStatus.PAID.value,
        GuestPurchaseStatus.PENDING_ACTIVATION.value,
    )
    claim_url: str | None = None
    bot_claim_link: str | None = None
    gift_code: str | None = None
    bot_claim_url: str | None = None
    cabinet_claim_url: str | None = None

    if is_claimable:
        bot_username = settings.get_bot_username()
        cabinet_url = settings.CABINET_URL
        try:
            artifacts = build_gift_claim_artifacts(
                purchase.token,
                bot_username=bot_username,
                cabinet_url=cabinet_url,
            )
            gift_code = artifacts.public_code
            bot_claim_url = artifacts.bot_claim_url
            cabinet_claim_url = artifacts.cabinet_claim_url
            # Keep legacy fields populated with exact values for backwards compatibility
            claim_url = artifacts.cabinet_claim_url
            bot_claim_link = artifacts.bot_claim_url
        except Exception:
            # Ссылки — единственный способ передать подарок, поэтому молча отдавать
            # пустой ответ нельзя: покупатель решит, что подарок не оплатился.
            logger.exception('Failed to build gift claim artifacts', purchase_id=purchase.id)

    return PurchaseStatusResponse(
        status=purchase.status,
        subscription_url=subscription_url,
        subscription_crypto_link=subscription_crypto_link,
        is_gift=purchase.is_gift,
        contact_value=masked_contact,
        recipient_contact_value=recipient_contact_value,
        period_days=purchase.period_days,
        tariff_name=tariff_name,
        gift_message=gift_message,
        contact_type=effective_contact_type,
        cabinet_email=cabinet_email,
        cabinet_password=cabinet_password,
        auto_login_token=auto_login_token,
        separate_account=separate_account,
        recipient_in_bot=recipient_in_bot,
        bot_link=bot_link,
        is_claimable=is_claimable,
        claim_url=claim_url,
        bot_claim_link=bot_claim_link,
        gift_code=gift_code,
        bot_claim_url=bot_claim_url,
        cabinet_claim_url=cabinet_claim_url,
        account_login_required=account_login_required,
    )


def _period_label(days: int) -> str:
    """Human-readable label for a period in days."""
    if days == 1:
        return '1 day'
    if days <= 6:
        return f'{days} days'
    if days == 7:
        return '1 week'
    if days == 14:
        return '2 weeks'
    if days == 30:
        return '1 month'
    if days == 60:
        return '2 months'
    if days == 90:
        return '3 months'
    if days == 180:
        return '6 months'
    if days == 365:
        return '1 year'
    if days == 456:
        return '1 year + 3 mo.'

    months = days // 30
    remainder = days % 30
    if months > 0 and remainder == 0:
        return f'{months} mo.'
    if months > 0:
        return f'{months} mo. + {remainder} d.'
    return f'{days} days'


def _get_active_discount(landing: LandingPage, lang: str) -> LandingDiscountInfo | None:
    """Return discount info if currently active, else None."""
    if not landing.discount_percent or not landing.discount_starts_at or not landing.discount_ends_at:
        return None
    now = datetime.now(UTC)
    if not (landing.discount_starts_at <= now < landing.discount_ends_at):
        return None
    badge = resolve_locale_text(landing.discount_badge_text, lang) if landing.discount_badge_text else None
    return LandingDiscountInfo(
        percent=landing.discount_percent,
        ends_at=landing.discount_ends_at.isoformat(),
        badge_text=badge or None,
    )


async def _load_landing_tariffs(
    db: AsyncSession, landing: LandingPage, discount: LandingDiscountInfo | None = None
) -> list[LandingTariff]:
    """Load tariffs for a landing page, filtered by allowed IDs and periods."""
    allowed_ids = landing.allowed_tariff_ids or []
    if not allowed_ids:
        return []

    result = await db.execute(
        select(Tariff)
        .where(Tariff.id.in_(allowed_ids), Tariff.is_active.is_(True))
        .order_by(Tariff.display_order, Tariff.id)
    )
    tariffs = result.scalars().all()

    allowed_periods = landing.allowed_periods or {}
    landing_tariffs = []

    for tariff in tariffs:
        # Determine which periods to show
        tariff_period_override = allowed_periods.get(str(tariff.id))
        if tariff_period_override is not None:
            period_days_list = sorted(tariff_period_override)
        else:
            period_days_list = tariff.get_purchasable_periods()

        periods = []
        for days in period_days_list:
            price = tariff.get_purchasable_price_for_period(days)
            if price is None:
                continue

            original_price_kopeks = None
            original_price_label = None
            effective_discount = None

            if discount:
                # Per-tariff override takes priority (read from landing model, not response DTO)
                overrides = landing.discount_overrides or {}
                tariff_override = overrides.get(str(tariff.id))
                effective_discount = tariff_override if tariff_override is not None else discount.percent
                original_price_kopeks = price
                original_price_label = settings.format_price(price)
                from app.services.pricing_engine import PricingEngine

                price = max(1, PricingEngine.apply_discount(price, effective_discount))

            periods.append(
                LandingTariffPeriod(
                    days=days,
                    label=_period_label(days),
                    price_kopeks=price,
                    price_label=settings.format_price(price),
                    original_price_kopeks=original_price_kopeks,
                    original_price_label=original_price_label,
                    discount_percent=effective_discount,
                    is_highlighted=tariff.highlight_period_days == days,
                )
            )

        if not periods:
            continue

        landing_tariffs.append(
            LandingTariff(
                id=tariff.id,
                name=tariff.name,
                description=tariff.description,
                traffic_limit_gb=tariff.traffic_limit_gb,
                device_limit=tariff.device_limit,
                tier_level=tariff.tier_level,
                periods=periods,
                is_highlighted=bool(tariff.is_highlighted),
                is_daily=bool(tariff.is_daily),
                daily_price_kopeks=tariff.daily_price_kopeks or 0,
            )
        )

    return landing_tariffs


# ============ Routes ============

# IMPORTANT: /purchase/{token} must come BEFORE /{slug} to avoid shadowing
# (FastAPI checks routes in definition order; "purchase" would match {slug})


async def _hand_out_auto_login_once(
    db: AsyncSession, purchase: GuestPurchase, response: PurchaseStatusResponse
) -> None:
    """The page gets a short single-use auto-login token once; the stored one is cleared."""
    if response.auto_login_token:
        response.auto_login_token = await hand_out_auto_login_token(db, purchase)


@router.get('/purchase/{token}', response_model=PurchaseStatusResponse)
async def get_purchase_status(
    token: str,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get the status of a guest purchase by token.

    No authentication required.
    """
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'purchase_status', limit=30, window=60, fail_closed=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    purchase = await get_purchase_by_token(db, token)
    if purchase is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Purchase not found',
        )

    response = _build_purchase_status_response(purchase)
    await _hand_out_auto_login_once(db, purchase, response)

    # Cleanup: null expired credentials from DB
    needs_cleanup = False
    if purchase.delivered_at and (purchase.cabinet_password or purchase.auto_login_token):
        age = datetime.now(UTC) - purchase.delivered_at
        if age >= timedelta(hours=_SUBSCRIPTION_URL_EXPIRY_HOURS):
            needs_cleanup = True
    elif (
        purchase.status == GuestPurchaseStatus.PENDING_ACTIVATION.value
        and purchase.paid_at
        and (purchase.cabinet_password or purchase.auto_login_token)
        and (datetime.now(UTC) - purchase.paid_at) >= timedelta(hours=72)
    ):
        needs_cleanup = True

    if needs_cleanup:
        purchase.cabinet_password = None
        purchase.auto_login_token = None
        await db.commit()

    return response


class ActivatePurchaseRequest(BaseModel):
    """Optional answer for a multi-tariff purchase whose tariff is already live.

    ``as_copy`` — a separate copy of the tariff; ``extend_existing`` — add the days
    to the existing live subscription (the server picks the latest one);
    ``ask_tariff_choice`` — the client can show the question, answer 409 first.
    Without flags (cabinet before tariff copies) the old rule applies silently.
    """

    as_copy: bool = Field(default=False, strict=True)
    extend_existing: bool = Field(default=False, strict=True)
    ask_tariff_choice: bool = Field(default=False, strict=True)

    @model_validator(mode='after')
    def validate_tariff_choice(self) -> 'ActivatePurchaseRequest':
        _check_public_tariff_choice(self.as_copy, self.extend_existing)
        return self


@router.post('/activate/{token}', response_model=PurchaseStatusResponse)
async def activate_purchase(
    token: str,
    raw_request: Request,
    body: ActivatePurchaseRequest | None = None,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Activate a pending guest purchase, replacing the user's current subscription.

    No authentication required (token is the secret). Multi-tariff: when the
    purchased tariff is already live for the account and the client asks, answers
    409 ``tariff_choice_required`` (without the account's subscriptions) until the
    body says ``extend_existing`` or ``as_copy``.
    """
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'activate_purchase', limit=5, window=60, fail_closed=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    choice = body or ActivatePurchaseRequest()
    try:
        purchase = await activate_guest_purchase(
            db,
            token,
            by_link_only=True,
            **_public_tariff_choice_kwargs(
                as_copy=choice.as_copy,
                extend_existing=choice.extend_existing,
                ask_tariff_choice=choice.ask_tariff_choice,
            ),
        )
    except GuestPurchaseLoginRequiredError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCOUNT_LOGIN_REQUIRED_DETAIL) from exc
    except TariffChoiceRequiredError as exc:
        raise _public_tariff_choice_conflict(exc) from exc
    except GuestPurchaseError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    response = _build_purchase_status_response(purchase)
    await _hand_out_auto_login_once(db, purchase, response)
    return response


@router.get('/purchases/pending', response_model=list[PendingLandingPurchaseResponse])
async def list_my_pending_purchases(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Покупки с лендинга на аккаунт вошедшего пользователя, ждущие активации."""
    result = await db.execute(
        select(GuestPurchase)
        .where(
            GuestPurchase.user_id == user.id,
            GuestPurchase.is_gift.is_(False),
            GuestPurchase.status == GuestPurchaseStatus.PENDING_ACTIVATION.value,
        )
        .order_by(GuestPurchase.created_at.desc())
        .limit(50)
    )
    return [
        PendingLandingPurchaseResponse(
            token=purchase.token,
            tariff_name=purchase.tariff.name if purchase.tariff else None,
            period_days=purchase.period_days,
            paid_at=purchase.paid_at,
        )
        for purchase in result.scalars().all()
    ]


class ActivateMyPurchaseRequest(BaseModel):
    """Выбор при активации своей покупки: владелец вошёл, поэтому можно назвать подписку."""

    # Мультитариф, тариф покупки у владельца уже жив: куда добавить дни
    # (id живой подписки этого тарифа) или активировать отдельной копией.
    target_subscription_id: int | None = Field(default=None, ge=1, strict=True)
    as_copy: bool = Field(default=False, strict=True)
    # Клиент умеет показать выбор; без флага — прежнее правило без вопроса.
    ask_tariff_choice: bool = Field(default=False, strict=True)

    @model_validator(mode='after')
    def validate_tariff_choice(self) -> 'ActivateMyPurchaseRequest':
        if self.as_copy and self.target_subscription_id is not None:
            raise ValueError('as_copy and target_subscription_id are mutually exclusive')
        return self


@router.post('/purchase/{token}/activate', response_model=PurchaseStatusResponse)
async def activate_my_purchase(
    token: str,
    body: ActivateMyPurchaseRequest | None = None,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Активировать покупку с лендинга, зачисленную на аккаунт вошедшего пользователя."""
    if await RateLimitCache.is_rate_limited(user.id, 'landing_owner_activate', limit=10, window=60):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    choice = body or ActivateMyPurchaseRequest()
    try:
        purchase = await activate_guest_purchase(
            db,
            token,
            owner_user_id=user.id,
            target_subscription_id=choice.target_subscription_id,
            as_copy=choice.as_copy,
            ask_tariff_choice=choice.ask_tariff_choice,
        )
    except TariffChoiceRequiredError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.as_detail()) from exc
    except GuestPurchaseError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    return _build_purchase_status_response(purchase, viewer_is_owner=True)


@router.get('/gift/{token}', response_model=PurchaseStatusResponse)
async def get_gift_claim(
    token: str,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Public gift claim page data (tariff, period, message, claim links).

    No authentication required — the token is the bearer secret. Subscription
    URL / credentials are never exposed here (only to the actual claimer via the
    POST claim endpoint).
    """
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'gift_claim_status', limit=30, window=60, fail_closed=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    purchase = await get_purchase_by_token(db, token)
    if purchase is None or not purchase.is_gift:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Gift not found')

    return _build_purchase_status_response(purchase)


@router.post('/gift/{token}/claim', response_model=GiftClaimResponse)
async def claim_gift(
    token: str,
    body: GiftClaimRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Web (email) arm of the channel-agnostic gift claim.

    Binds the gift's subscription to the activator's email account and returns
    the connection link + one-click cabinet login. First-writer-wins via
    SELECT ... FOR UPDATE; the typed gift_recipient_value is never the binding
    key (whoever holds the link claims). Telegram recipients use the bot deep
    link instead of this endpoint.
    """
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'gift_claim', limit=5, window=60, fail_closed=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    # Public endpoint: require the full 64-char token (no short-prefix matching,
    # which is reserved for the human-typed cabinet code path) to rule out
    # prefix collisions / enumeration.
    if len(token) < 64:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Gift not found')

    # Lock the row so concurrent claims serialize (exactly one binds).
    result = await db.execute(select(GuestPurchase).where(GuestPurchase.token == token).with_for_update())
    purchase = result.scalars().first()
    if purchase is None or not purchase.is_gift:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Gift not found')

    if purchase.status not in (
        GuestPurchaseStatus.PAID.value,
        GuestPurchaseStatus.PENDING_ACTIVATION.value,
        GuestPurchaseStatus.DELIVERED.value,
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='This gift cannot be activated')

    if await RateLimitCache.is_subject_rate_limited(
        hashlib.sha256(token.encode()).hexdigest(),
        'gift_claim_email',
        limit=_GIFT_CLAIM_ADDRESSES_PER_DAY,
        window=86400,
        fail_closed=True,
    ):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    if is_admin_contact_email(body.email):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This email address cannot be used to receive a gift',
        )

    # Resolve the activator by email WITHOUT creating an account yet, so a
    # rejected claim (self-gift / already-claimed) never leaves an orphan account.
    existing_user = await get_user_by_email(db, body.email)

    # Self-activation guard — only meaningful for cabinet-originated gifts where
    # the buyer is a known account (landing buyers are anonymous → inert).
    if existing_user is not None and purchase.buyer_user_id is not None and purchase.buyer_user_id == existing_user.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Cannot activate your own gift')

    # Ownership guard — already claimed by a different account.
    if purchase.user_id is not None and (existing_user is None or purchase.user_id != existing_user.id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='This gift has already been claimed')

    if existing_user is not None:
        # Введённая почта принадлежит существующему аккаунту. Подарок на него
        # принимает только владелец, войдя в кабинет или бот: здесь ничего не
        # привязывается и не активируется. Ответ одинаков при подтверждённой и
        # неподтверждённой почте: он не говорит, как устроен чужой аккаунт.
        tariff = await get_tariff_by_id(db, purchase.tariff_id)
        return GiftClaimResponse(
            status=purchase.status,
            tariff_name=tariff.name if tariff else None,
            period_days=purchase.period_days,
            account_login_required=True,
        )

    # Public web claim cannot create or revive an account while invite-only is
    # enabled — the typed email is not proof of an administrative identity. The
    # full 64-char gift token required above IS the invitation, though: it is the
    # same bearer secret the Telegram ``GIFT_`` deep link carries, so the claim is
    # admitted whenever gift links are an accepted invite (INVITE_ONLY_ALLOW_GIFT_LINKS).
    decision = await evaluate_public_registration(
        db,
        channel=RegistrationChannel.LANDING_GIFT_CLAIM,
        existing_user=existing_user,
        email=body.email,
        email_verified=False,
        verified_admin=False,
        start_parameter=f'GIFT_{token}',
    )
    raise_for_registration_decision(decision)

    # Guards passed — now create the account the gift binds to.
    user, created = await _find_or_create_user(db, 'email', body.email, purchase=purchase, tariff_id=purchase.tariff_id)
    if not created:
        # Аккаунт с этой почтой появился одновременно с запросом — это уже чужой
        # аккаунт: ответ тот же, что для любого существующего.
        purchase.cabinet_password = None
        tariff = await get_tariff_by_id(db, purchase.tariff_id)
        await db.commit()
        return GiftClaimResponse(
            status=purchase.status,
            tariff_name=tariff.name if tariff else None,
            period_days=purchase.period_days,
            account_login_required=True,
        )

    try:
        purchase = await claim_gift_for_user(
            db,
            claimant_user_id=user.id,
            claim_input=token,
            allow_legacy_short=False,
            **_public_tariff_choice_kwargs(
                as_copy=body.as_copy,
                extend_existing=body.extend_existing,
                ask_tariff_choice=body.ask_tariff_choice,
            ),
        )
    except TariffChoiceRequiredError as exc:
        await db.commit()
        raise _public_tariff_choice_conflict(exc) from exc
    except GiftClaimNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Gift not found') from exc
    except GiftClaimAlreadyOwnedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='This gift has already been claimed') from exc
    except GiftClaimSelfActivationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Cannot activate your own gift') from exc
    except GiftClaimNotActivatableError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='This gift cannot be activated') from exc
    except GuestPurchaseError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    # Аккаунт заведён этим запросом — вход в него получает тот, кто принял подарок.
    # Вход выдаётся один раз и ненадолго, как и для покупки на лендинге.
    auto_login_token = create_single_use_auto_login_token(
        user.id,
        extra_claims={AUTH_VERSION_CLAIM: current_auth_version(user)},
    )
    tariff = await get_tariff_by_id(db, purchase.tariff_id)
    return GiftClaimResponse(
        status=purchase.status,
        tariff_name=tariff.name if tariff else None,
        period_days=purchase.period_days,
        subscription_url=purchase.subscription_url,
        subscription_crypto_link=purchase.subscription_crypto_link,
        auto_login_token=auto_login_token,
    )


@router.get('/{slug}', response_model=LandingConfigResponse)
async def get_landing_config(
    raw_request: Request,
    slug: str = Path(max_length=100),
    lang: str = Query(DEFAULT_LOCALE, max_length=5, description='Locale: ru, en, zh, fa'),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get public landing page configuration with tariffs and payment methods.

    No authentication required. Pass ``?lang=en`` to get localized text.
    """
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'landing_config', limit=60, window=60, fail_closed=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail='Too many requests')

    landing = await get_active_landing_by_slug(db, slug)
    if landing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Landing page not found',
        )

    discount = _get_active_discount(landing, lang)
    tariffs = await _load_landing_tariffs(db, landing, discount)

    # Build payment methods from landing config
    raw_methods = landing.payment_methods or []
    method_defaults = _get_method_defaults()

    payment_methods: list[LandingPaymentMethod] = []
    for m in raw_methods:
        method_id = m.get('method_id', '')
        raw_sub_options = m.get('sub_options')  # dict[str, bool] | None

        # Resolve sub-options: filter enabled ones and attach display names
        resolved_sub_options: list[LandingPaymentMethodSubOption] | None = None
        method_def = method_defaults.get(method_id)
        available = method_def.get('available_sub_options') if method_def else None
        if available:
            resolved = []
            for opt in available:
                opt_id = opt['id']
                # If landing has explicit sub_options config, respect it; otherwise all enabled
                if raw_sub_options is None or raw_sub_options.get(opt_id, True):
                    resolved.append(LandingPaymentMethodSubOption(id=opt_id, name=opt['name']))
            if resolved:
                resolved_sub_options = resolved

        payment_methods.append(
            LandingPaymentMethod(
                method_id=method_id,
                display_name=m.get('display_name', ''),
                description=m.get('description'),
                icon_url=m.get('icon_url'),
                sort_order=m.get('sort_order', 0),
                min_amount_kopeks=m.get('min_amount_kopeks'),
                max_amount_kopeks=m.get('max_amount_kopeks'),
                currency=m.get('currency'),
                sub_options=resolved_sub_options,
            )
        )

    # Resolve locale dicts to flat strings for the requested language
    features = [
        LandingFeature(
            icon=f.get('icon', ''),
            title=resolve_locale_text(f.get('title'), lang),
            description=resolve_locale_text(f.get('description'), lang),
        )
        for f in (landing.features or [])
    ]

    return LandingConfigResponse(
        slug=landing.slug,
        title=resolve_locale_text(landing.title, lang),
        subtitle=resolve_locale_text(landing.subtitle, lang) or None,
        features=features,
        footer_text=resolve_locale_text(landing.footer_text, lang) or None,
        tariffs=tariffs,
        payment_methods=payment_methods,
        gift_enabled=landing.gift_enabled,
        custom_css=landing.custom_css,
        meta_title=resolve_locale_text(landing.meta_title, lang) or None,
        meta_description=resolve_locale_text(landing.meta_description, lang) or None,
        discount=discount,
        background_config=landing.background_config,
        sticky_pay_button=landing.sticky_pay_button,
        analytics_view_enabled=landing.analytics_view_enabled,
        analytics_view_goal=landing.analytics_view_goal,
        analytics_click_enabled=landing.analytics_click_enabled,
        analytics_click_goal=landing.analytics_click_goal,
    )


@router.post('/{slug}/purchase', response_model=PurchaseResponse)
async def create_landing_purchase(
    slug: str,
    body: PurchaseRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Create a guest purchase on a landing page.

    No authentication required.
    """
    client_ip = get_client_ip(raw_request)
    if await RateLimitCache.is_ip_rate_limited(client_ip, 'landing_purchase', limit=30, window=60, fail_closed=True):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many purchase attempts, please try again later',
        )

    landing = await get_active_landing_by_slug(db, slug)
    if landing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Landing page not found',
        )

    if body.is_gift and not landing.gift_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Gift purchases are not enabled for this landing page',
        )

    # Validate payment method is available on this landing.
    # The frontend may send a suffixed method ID (e.g. "platega_2", "yookassa_sbp")
    # to select a specific sub-option. We match against the base method_id and
    # validate the suffix against known & enabled sub-options.
    raw_methods = landing.payment_methods or []
    method_defaults = _get_method_defaults()

    method_config = next((m for m in raw_methods if m.get('method_id') == body.payment_method), None)
    if method_config is None:
        # Try matching by prefix: "platega_2" → base "platega"
        # Sort by length descending so "freekassa_sbp" is checked before "freekassa"
        sorted_methods = sorted(raw_methods, key=lambda m: len(m.get('method_id', '')), reverse=True)
        for m in sorted_methods:
            mid = m.get('method_id', '')
            if body.payment_method.startswith(mid + '_'):
                suffix = body.payment_method[len(mid) + 1 :]
                # Validate suffix is a known sub-option
                method_def = method_defaults.get(mid)
                available = (method_def.get('available_sub_options') if method_def else None) or []
                valid_ids = {opt['id'] for opt in available}
                if suffix not in valid_ids:
                    break  # invalid suffix → reject
                # Validate suffix is enabled on this landing
                raw_sub_options = m.get('sub_options')  # dict[str, bool] | None
                if raw_sub_options is not None and not raw_sub_options.get(suffix, True):
                    break  # disabled sub-option → reject
                method_config = m
                break
    if method_config is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Payment method is not available on this landing page',
        )

    # Validate tariff + period + calculate price
    try:
        tariff, amount_kopeks = await validate_and_calculate(db, landing, body.tariff_id, body.period_days)
    except GuestPurchaseError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    # Gift purchases require the tariff to be visible in the gift section
    if body.is_gift and not tariff.show_in_gift:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='This tariff is not available for gift purchases',
        )

    # Validate amount against per-method min/max limits (before creating purchase record)
    min_amount = method_config.get('min_amount_kopeks')
    max_amount = method_config.get('max_amount_kopeks')
    if min_amount is not None and amount_kopeks < min_amount:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Amount is below the minimum ({settings.format_price(min_amount)}) for this payment method',
        )
    if max_amount is not None and amount_kopeks > max_amount:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Amount exceeds the maximum ({settings.format_price(max_amount)}) for this payment method',
        )

    # На адрес из ADMIN_EMAILS покупка и подарок не оформляются.
    recipient_type = body.gift_recipient_type if body.is_gift else body.contact_type
    recipient_value = body.gift_recipient_value if body.is_gift else body.contact_value
    if recipient_type == 'email' and is_admin_contact_email(recipient_value):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This email address cannot be used for a purchase',
        )

    # A non-gift landing purchase would create or revive the recipient after
    # payment. Enforce the current policy before creating any payment record;
    # fulfillment repeats the check immediately before mutating User.
    if not body.is_gift:
        _, decision = await evaluate_guest_purchase_registration(
            db,
            channel=RegistrationChannel.LANDING_PURCHASE,
            contact_type=body.contact_type,
            contact_value=body.contact_value,
        )
        raise_for_registration_decision(decision)
        # Покупка на адрес аккаунта с неподтверждённой почтой оформляется так же, как
        # на любой другой: отказ до оплаты выдавал бы, что адрес зарегистрирован. При
        # доставке такой аккаунт покупку не получает — её получает отдельный аккаунт.

    # Create purchase record (no commit yet — wait for payment creation)
    purchase = await create_purchase(
        db,
        landing=landing,
        tariff=tariff,
        period_days=body.period_days,
        amount_kopeks=amount_kopeks,
        contact_type=body.contact_type,
        contact_value=body.contact_value,
        payment_method=body.payment_method,
        is_gift=body.is_gift,
        gift_recipient_type=body.gift_recipient_type,
        gift_recipient_value=body.gift_recipient_value,
        gift_message=body.gift_message,
        subid=body.subid,
        referrer=body.referrer,
        campaign_slug=_extract_campaign_slug(body.campaign_slug, raw_request),
        commit=False,
    )

    # Fallback to HTTP Referer header if body did not supply one
    if not purchase.referrer:
        http_referrer = raw_request.headers.get('referer') or raw_request.headers.get('referrer')
        if http_referrer and len(http_referrer) <= 500:
            purchase.referrer = http_referrer

    # Determine return URL: per-method override → default cabinet URL
    cabinet_base = (settings.CABINET_URL or '').rstrip('/')
    default_return_url = f'{cabinet_base}/buy/success/{purchase.token}'
    method_return_url = method_config.get('return_url')
    if method_return_url:
        # Allow {token} placeholder in custom return URLs
        return_url = method_return_url.replace('{token}', purchase.token)
    else:
        return_url = default_return_url

    payment_service = PaymentService()
    payment_result = await payment_service.create_guest_payment(
        payment_phone=body.payment_phone,
        db=db,
        amount_kopeks=amount_kopeks,
        payment_method=body.payment_method,
        description=f'{tariff.name} — {body.period_days}d',
        purchase_token=purchase.token,
        return_url=return_url,
    )

    if payment_result is None:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Payment provider is unavailable, please try again later',
        )

    payment_url = payment_result.get('payment_url')
    if not payment_url:
        await db.rollback()
        logger.error(
            'Payment created but no payment_url returned',
            purchase_id=purchase.id,
            provider=payment_result.get('provider'),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Payment provider returned an invalid response',
        )

    await db.commit()
    await db.refresh(purchase)

    # Persist Yandex CID in cache so fulfill_purchase can link it to the user later
    if body.yandex_cid and settings.YANDEX_OFFLINE_CONV_ENABLED:
        try:
            await cache.set(f'yacid:purchase:{purchase.token}', body.yandex_cid, expire=86400)
        except Exception:
            pass

    # Persist yclid in cache for the yclid-keyed offline conversion upload
    if body.yclid and settings.YANDEX_OFFLINE_CONV_ENABLED:
        try:
            await cache.set(f'yclid:purchase:{purchase.token}', body.yclid, expire=86400)
        except Exception:
            pass

    # Persist subid in cache for S2S postback
    if body.subid:
        try:
            await cache.set(f'subid:purchase:{purchase.token}', body.subid, expire=86400)
        except Exception:
            pass

    return PurchaseResponse(
        purchase_token=purchase.token,
        payment_url=payment_url,
    )
