"""Service for guest (unauthenticated) purchases via landing pages."""

import asyncio
import html as html_lib
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal


if TYPE_CHECKING:
    # Только для аннотаций: в рантайме эти модули импортируются лениво (цикл
    # cabinet services -> services -> cabinet).
    from app.cabinet.services.email_templates import EmailNotificationTemplates
    from app.services.notification_delivery_service import NotificationType


import structlog
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.cabinet.auth.jwt_handler import create_auto_login_token, current_auth_version
from app.cabinet.auth.password_utils import hash_password_async
from app.config import settings
from app.database.constants import ALIVE_SUBSCRIPTION_STATUSES
from app.database.crud.landing import create_guest_purchase
from app.database.crud.subscription import (
    create_paid_subscription,
    extend_subscription,
    get_subscription_by_user_id,
    replace_subscription,
)
from app.database.crud.tariff import get_tariff_by_id
from app.database.crud.transaction import create_transaction
from app.database.crud.user import _get_or_create_default_promo_group, create_unique_referral_code
from app.database.models import (
    GuestPurchase,
    GuestPurchaseStatus,
    LandingPage,
    PaymentMethod,
    Subscription,
    Tariff,
    Transaction,
    TransactionType,
    User,
    _aware,
)
from app.services.rbac_bootstrap_service import has_proven_email, is_admin_contact_email
from app.services.registration_access_service import (
    RegistrationAccessContext,
    RegistrationAccessDecision,
    RegistrationAccessService,
    RegistrationChannel,
    VerifiedRegistrationIdentity,
)
from app.services.subscription_service import SubscriptionService
from app.services.traffic_reset_policy import should_reset_traffic_on_tariff_purchase
from app.utils.gift_links import GIFT_TOKEN_MIN_PREFIX_LENGTH


logger = structlog.get_logger(__name__)

_guest_registration_access_service = RegistrationAccessService()

_TELEGRAM_USERNAME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9_]{4,31}$')

#: Источник отметки email у аккаунта, заведённого покупкой на лендинге. Адрес ввёл
#: покупатель, а владение ящиком он не подтверждал: по такому адресу аккаунт не
#: получает ни подписку из панели, ни права администратора.
GUEST_PURCHASE_EMAIL_SOURCE = 'guest_purchase'

#: ``GuestPurchase.recipient_warning`` покупки, зачисленной на аккаунт, который
#: существовал до неё. Покупатель видит только «оплачено, войдите»: ссылка
#: подписки и вход в аккаунт достаются лишь его владельцу.
EXISTING_ACCOUNT_WARNING = 'existing_account'

#: ``GuestPurchase.recipient_warning`` покупки, для которой заведён отдельный
#: аккаунт без контакта: адрес из заказа к моменту оплаты оказался записан на
#: аккаунт с неподтверждённой почтой. Покупатель получает ссылку подписки и вход
#: в этот отдельный аккаунт, а чужой аккаунт с тем же адресом покупку не получает.
SEPARATE_ACCOUNT_WARNING = 'separate_account'


def is_delivered_to_existing_account(purchase: GuestPurchase) -> bool:
    """Покупка (не подарок) зачислена на аккаунт, существовавший до неё."""
    return not purchase.is_gift and getattr(purchase, 'recipient_warning', None) == EXISTING_ACCOUNT_WARNING


def email_belongs_to_unconfirmed_account(user: User | None) -> bool:
    """Адрес записан на аккаунт, владелец которого ящик не подтверждал.

    Такой аккаунт покупку и подарок по этому адресу не получает: оплата по
    одному лишь введённому адресу досталась бы тому, кто этот адрес себе записал.
    """
    return user is not None and not has_proven_email(user)


def _is_foreign_unconfirmed_account(purchase: GuestPurchase, user: User | None) -> bool:
    """Аккаунт с неподтверждённой почтой, заведённый не этой покупкой."""
    if user is None:
        return False
    if purchase.user_id == user.id and purchase.recipient_warning != EXISTING_ACCOUNT_WARNING:
        return False
    return email_belongs_to_unconfirmed_account(user)


class GuestPurchaseLoginRequiredError(Exception):
    """Действие с покупкой на существующий аккаунт доступно только его владельцу после входа."""


async def _attribute_purchase_campaign(
    db: AsyncSession,
    purchase: GuestPurchase,
    user: User,
) -> None:
    """Attribute a delivered guest purchase to its advertising campaign.

    MUST be called only after the caller's final ``commit()``. The balance
    bonus commits on its own (``add_user_balance``), which would otherwise
    release the ``FOR UPDATE`` lock ``fulfill_purchase`` holds on the purchase
    row halfway through delivery.

    Gifts are deliberately skipped: the user created on this path is the
    recipient, while the campaign brought in the buyer. A guest buyer has no
    account at all, so there is nobody to attribute — the slug still stays on
    the purchase row for reporting.
    """
    if not purchase.campaign_slug or purchase.is_gift:
        return

    try:
        from app.services.campaign_service import AdvertisingCampaignService

        service = AdvertisingCampaignService()
        result = await service.attribute_campaign(db, user, purchase.campaign_slug)
        if result and result.success:
            logger.info(
                'Guest purchase attributed to campaign',
                purchase_id=purchase.id,
                user_id=user.id,
                campaign_slug=purchase.campaign_slug,
                bonus_type=result.bonus_type,
            )
    except Exception:
        logger.exception(
            'Failed to attribute guest purchase to campaign',
            purchase_id=purchase.id,
            campaign_slug=purchase.campaign_slug,
        )


async def _send_admin_notification(
    purchase: GuestPurchase,
    tariff_name: str,
    *,
    is_pending_activation: bool = False,
) -> None:
    """Send admin topic notification about a guest purchase (best-effort)."""
    if not getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False) or not settings.BOT_TOKEN:
        return
    try:
        from app.bot_factory import create_bot
        from app.services.admin_notification_service import AdminNotificationService

        async with create_bot() as bot:
            service = AdminNotificationService(bot)
            await service.send_guest_purchase_notification(
                purchase,
                tariff_name,
                is_pending_activation=is_pending_activation,
            )
    except Exception:
        logger.warning('Failed to send admin notification for guest purchase', purchase_id=purchase.id, exc_info=True)


async def notify_admins_about_gift(db: AsyncSession, purchase: GuestPurchase, tariff_name: str) -> None:
    """Tell admins that a gift was paid or activated (best-effort, call after commit).

    ``purchase.status`` decides which of the two it is. The buyer and the activator are
    assigned by id, so the relationships loaded earlier are stale and are reloaded here.
    """
    try:
        await db.refresh(purchase, attribute_names=['buyer', 'user'])
    except Exception:
        logger.warning('Failed to load gift accounts for admin notification', purchase_id=purchase.id, exc_info=True)
        return
    await _send_admin_notification(purchase, tariff_name)


CLAIMABLE_GIFT_STATUSES = (
    GuestPurchaseStatus.PAID.value,
    GuestPurchaseStatus.PENDING_ACTIVATION.value,
)


async def get_claimable_gift(
    db: AsyncSession,
    token_or_prefix: str,
    *,
    for_update: bool,
) -> GuestPurchase | None:
    """Resolve one still-activatable gift by full token or deep-link prefix.

    Короткий префикс не ищем вовсе: совпадение по нему позволяло бы перебором
    забрать чужой неактивированный подарок.
    """
    token = (token_or_prefix or '').strip()
    if len(token) >= 64:
        token_filter = GuestPurchase.token == token
    elif len(token) >= GIFT_TOKEN_MIN_PREFIX_LENGTH:
        token_filter = GuestPurchase.token.startswith(token, autoescape=True)
    else:
        return None

    query = (
        select(GuestPurchase)
        .options(selectinload(GuestPurchase.tariff))
        .where(
            token_filter,
            GuestPurchase.is_gift.is_(True),
            GuestPurchase.status.in_(CLAIMABLE_GIFT_STATUSES),
            # Возвращённый целиком подарок не активируется.
            GuestPurchase.refunded_kopeks < GuestPurchase.amount_kopeks,
        )
    )
    if for_update:
        query = query.with_for_update()
    result = await db.execute(query)
    return result.scalars().first()


class GuestPurchaseError(Exception):
    """Domain error for guest purchase operations."""

    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


PURCHASE_REFUNDED_CODE = 'purchase_refunded'


class GuestPurchaseRefundedError(GuestPurchaseError):
    """Покупка возвращена целиком (возврат или проигранный чарджбэк) до выдачи: не активируется."""

    code = PURCHASE_REFUNDED_CODE

    def __init__(self):
        super().__init__('This purchase was refunded and can no longer be activated', status_code=409)

    def as_detail(self) -> dict:
        return {'code': self.code, 'message': self.message}


def is_fully_refunded(purchase: GuestPurchase) -> bool:
    """Возвращена вся сумма покупки (решение владельца: частичный возврат не блокирует)."""
    amount = abs(int(getattr(purchase, 'amount_kopeks', 0) or 0))
    return amount > 0 and int(getattr(purchase, 'refunded_kopeks', 0) or 0) >= amount


def is_closed_by_refund(purchase: GuestPurchase) -> bool:
    """Покупка не состоялась, потому что деньги вернулись, а не потому, что оплата не прошла."""
    return purchase.status == GuestPurchaseStatus.FAILED.value and is_fully_refunded(purchase)


def refuse_if_refunded(purchase: GuestPurchase) -> bool:
    """Под блокировкой строки покупки: возвращённая целиком невыданная покупка закрывается.

    Статус FAILED выводит её из повторов доставки и списка «ожидает активации»; уже
    выданная подписка не трогается (решает админ). ``True`` — покупка закрыта, выдавать
    нельзя. Без commit.
    """
    if purchase.status == GuestPurchaseStatus.DELIVERED.value or not is_fully_refunded(purchase):
        return False
    if purchase.status != GuestPurchaseStatus.FAILED.value:
        logger.warning(
            'Покупка возвращена до выдачи, активация закрыта',
            purchase_id=purchase.id,
            previous_status=purchase.status,
        )
        purchase.status = GuestPurchaseStatus.FAILED.value
    return True


class TariffChoiceRequiredError(GuestPurchaseError):
    """The recipient already has this tariff live (multi-tariff): ask before activating.

    Add the days to one of ``subscriptions`` (``target_subscription_id``) or activate
    as one more copy of the tariff (``as_copy``). The purchase stays pending
    activation and bound to the recipient, so the answer re-enters by purchase id.
    """

    def __init__(self, purchase_id: int, subscriptions: list):
        super().__init__('Tariff is already active: choose a subscription to extend or a new copy', 409)
        self.purchase_id = purchase_id
        self.subscriptions = subscriptions

    def as_detail(self, *, include_subscriptions: bool = True) -> dict:
        """Тело ответа 409 для кабинета: из чего выбирать.

        ``include_subscriptions=False`` — публичные пути лендинга: владение
        аккаунтом там не подтверждено, поэтому список пуст и выбор сводится к
        «добавить к имеющейся» / «отдельной подпиской».
        """
        return {
            'code': 'tariff_choice_required',
            'message': self.message,
            'subscriptions': [
                {
                    'id': subscription.id,
                    'end_date': subscription.end_date.isoformat(),
                }
                for subscription in self.subscriptions
            ]
            if include_subscriptions
            else [],
        }


async def require_tariff_choice(
    db: AsyncSession,
    *,
    purchase: GuestPurchase,
    user_id: int,
    target_subscription_id: int | None,
    as_copy: bool,
    ask: bool = True,
) -> None:
    """Raise ``TariffChoiceRequiredError`` when a user-facing activation must ask first.

    ``ask=False`` — клиент выбора не показывает (кабинет до копий тарифа): прежнее
    поведение, дни ложатся в живую подписку тарифа с самой поздней датой.
    """
    if not ask or as_copy or target_subscription_id is not None:
        return
    owned = await _live_subscriptions_awaiting_choice(db, purchase, user_id)
    if owned:
        raise TariffChoiceRequiredError(purchase.id, owned)


async def _live_subscriptions_awaiting_choice(db: AsyncSession, purchase: GuestPurchase, user_id: int | None) -> list:
    """Live subscriptions of the purchase tariff that make activation a person's choice.

    Empty outside multi-tariff mode or when the recipient has no live row of the tariff.
    """
    if not settings.is_multi_tariff_enabled() or purchase.tariff_id is None or user_id is None:
        return []
    from app.database.crud.subscription import get_live_subscriptions_by_user_and_tariff

    return list(await get_live_subscriptions_by_user_and_tariff(db, user_id, purchase.tariff_id))


async def validate_and_calculate(
    db: AsyncSession,
    landing: LandingPage,
    tariff_id: int,
    period_days: int,
) -> tuple[Tariff, int]:
    """Validate tariff/period against landing config and return (tariff, price_kopeks).

    Raises:
        GuestPurchaseError: If tariff or period is not allowed or price is unavailable.
    """
    allowed_ids = landing.allowed_tariff_ids or []
    if tariff_id not in allowed_ids:
        raise GuestPurchaseError('Tariff is not available on this landing page')

    tariff = await get_tariff_by_id(db, tariff_id)
    if tariff is None or not tariff.is_active:
        raise GuestPurchaseError('Tariff not found or inactive')

    # Check period against landing-level override (if set)
    allowed_periods = landing.allowed_periods or {}
    if allowed_periods:
        tariff_periods_override = allowed_periods.get(str(tariff_id))
        if tariff_periods_override is not None:
            if period_days not in tariff_periods_override:
                raise GuestPurchaseError('Period is not available for this tariff on this landing page')
        else:
            # No override for this tariff -> all tariff periods allowed
            available = tariff.get_purchasable_periods()
            if period_days not in available:
                raise GuestPurchaseError('Period is not available for this tariff')
    else:
        # No overrides at all -> use tariff's own periods
        available = tariff.get_purchasable_periods()
        if period_days not in available:
            raise GuestPurchaseError('Period is not available for this tariff')

    price_kopeks = tariff.get_purchasable_price_for_period(period_days)
    if price_kopeks is None:
        raise GuestPurchaseError('Price is not configured for this period')

    # Apply landing discount if active
    if landing.discount_percent and landing.discount_starts_at and landing.discount_ends_at:
        now = datetime.now(UTC)
        if landing.discount_starts_at <= now < landing.discount_ends_at:
            overrides = landing.discount_overrides or {}
            tariff_override = overrides.get(str(tariff_id))
            effective_discount = tariff_override if tariff_override is not None else landing.discount_percent
            from app.services.pricing_engine import PricingEngine

            price_kopeks = max(1, PricingEngine.apply_discount(price_kopeks, effective_discount))

    return tariff, price_kopeks


async def create_purchase(
    db: AsyncSession,
    landing: LandingPage | None,
    tariff: Tariff,
    period_days: int,
    amount_kopeks: int,
    contact_type: str,
    contact_value: str,
    payment_method: str,
    is_gift: bool = False,
    gift_recipient_type: str | None = None,
    gift_recipient_value: str | None = None,
    gift_message: str | None = None,
    source: str = 'landing',
    subid: str | None = None,
    referrer: str | None = None,
    campaign_slug: str | None = None,
    buyer_user_id: int | None = None,
    commit: bool = True,
    idempotency_key: str | None = None,
) -> GuestPurchase:
    """Create a guest purchase record."""
    purchase = await create_guest_purchase(
        db,
        commit=commit,
        subid=subid,
        referrer=referrer,
        campaign_slug=campaign_slug,
        landing_id=landing.id if landing else None,
        tariff_id=tariff.id,
        period_days=period_days,
        amount_kopeks=amount_kopeks,
        contact_type=contact_type,
        contact_value=contact_value,
        payment_method=payment_method,
        is_gift=is_gift,
        gift_recipient_type=gift_recipient_type,
        gift_recipient_value=gift_recipient_value,
        gift_message=gift_message,
        source=source,
        buyer_user_id=buyer_user_id,
        idempotency_key=idempotency_key,
        status=GuestPurchaseStatus.PENDING.value,
    )

    logger.info(
        'Guest purchase created',
        purchase_id=purchase.id,
        token_length=len(purchase.token),
        landing_slug=landing.slug if landing else None,
        tariff_id=tariff.id,
        period_days=period_days,
        amount_kopeks=amount_kopeks,
        is_gift=is_gift,
        source=source,
    )

    return purchase


async def _create_nalogo_receipt_for_purchase(
    db: AsyncSession,
    purchase: GuestPurchase,
    user: User,
    transaction: Transaction | None = None,
) -> None:
    """Create NaloGO fiscal receipt for a guest purchase (best-effort)."""
    if not settings.is_nalogo_enabled():
        return

    # Чеки НПД формируются только для оплат через YooKassa — как и в основном потоке бота,
    # где NaloGO вызывает исключительно адаптер YooKassa
    if _resolve_base_payment_method(purchase.payment_method) != PaymentMethod.YOOKASSA.value:
        logger.debug(
            'Skipping NaloGO receipt: guest purchase paid not via YooKassa',
            purchase_id=purchase.id,
            payment_method=purchase.payment_method,
        )
        return

    # Без payment_id нет dedup-ключа в Redis — нельзя гарантировать идемпотентность
    if not purchase.payment_id:
        logger.warning(
            'Cannot create NaloGO receipt: purchase has no payment_id',
            purchase_id=purchase.id,
        )
        return

    # Нулевые/отрицательные суммы не фискализируем
    if purchase.amount_kopeks <= 0:
        return

    # Защита от дублей: если у транзакции или покупки уже есть чек — не создаём новый
    if transaction and transaction.receipt_uuid:
        logger.info(
            'NaloGO receipt already exists for guest purchase (transaction)',
            purchase_id=purchase.id,
            receipt_uuid=transaction.receipt_uuid,
        )
        return

    if purchase.receipt_uuid:
        logger.info(
            'NaloGO receipt already exists for guest purchase (purchase)',
            purchase_id=purchase.id,
            receipt_uuid=purchase.receipt_uuid,
        )
        return

    try:
        from app.services.nalogo_service import NaloGoService

        nalogo_service = NaloGoService()
        if not nalogo_service.configured:
            return

        amount_rubles = purchase.amount_kopeks / 100
        # Не передаём telegram_user_id в описание чека — privacy (VPN-сервис)
        receipt_name = settings.get_balance_payment_description(purchase.amount_kopeks)

        # Адресат чека — покупатель, а не одаряемый (см. _get_receipt_contact)
        receipt_telegram_id, receipt_email = _get_receipt_contact(purchase, user)

        receipt_uuid = await nalogo_service.create_receipt(
            name=receipt_name,
            amount=amount_rubles,
            quantity=1,
            payment_id=purchase.payment_id,
            telegram_user_id=receipt_telegram_id,
            amount_kopeks=purchase.amount_kopeks,
            user_email=receipt_email,
        )

        if receipt_uuid:
            logger.info(
                'NaloGO receipt created for guest purchase',
                purchase_id=purchase.id,
                receipt_uuid=receipt_uuid,
                saved_to_transaction=transaction is not None,
            )
            # Всегда сохраняем receipt_uuid на purchase (persistent dedup)
            try:
                purchase.receipt_uuid = receipt_uuid
                purchase.receipt_created_at = datetime.now(UTC)
                if transaction:
                    transaction.receipt_uuid = receipt_uuid
                    transaction.receipt_created_at = datetime.now(UTC)
                await db.commit()
            except Exception:
                await db.rollback()
                logger.warning(
                    'Failed to save receipt_uuid to purchase/transaction',
                    purchase_id=purchase.id,
                    receipt_uuid=receipt_uuid,
                )

            # Отправляем чек покупателю (Telegram или почта) и дублируем в админ-топик
            try:
                from app.bot_factory import create_bot
                from app.services.nalogo_service import send_nalogo_receipt_notifications

                async with create_bot() as bot:
                    await send_nalogo_receipt_notifications(
                        bot=bot,
                        nalogo_service=nalogo_service,
                        receipt_uuid=receipt_uuid,
                        amount_kopeks=purchase.amount_kopeks,
                        telegram_user_id=receipt_telegram_id,
                        context_label=f'Источник: гостевая покупка с лендинга (purchase_id={purchase.id})',
                        user_email=receipt_email,
                    )
            except Exception as notify_error:
                logger.warning(
                    'Failed to send NaloGO receipt notifications for guest purchase',
                    purchase_id=purchase.id,
                    receipt_uuid=receipt_uuid,
                    error=notify_error,
                )
    except Exception as exc:
        from app.utils.proxy import sanitize_proxy_error

        logger.error(
            'Failed to create nalogo receipt for guest purchase',
            purchase_id=purchase.id,
            error=sanitize_proxy_error(exc),
        )


async def fulfill_purchase(
    db: AsyncSession,
    purchase_token: str,
    pre_resolved_telegram_id: int | None = None,
) -> GuestPurchase | None:
    """Fulfill a paid guest purchase by creating/extending the user account and subscription.

    Args:
        pre_resolved_telegram_id: If caller already resolved the recipient's telegram_id
            via Bot API, pass it here to avoid a duplicate API call.
    """
    result = await db.execute(select(GuestPurchase).where(GuestPurchase.token == purchase_token).with_for_update())
    purchase = result.scalars().first()

    if purchase is None:
        logger.warning('Fulfill called for unknown purchase', token_length=len(purchase_token))
        return None

    if refuse_if_refunded(purchase):
        # Возвращена целиком до выдачи — доставка (в том числе повторы и восстановление) не выдаёт.
        await db.commit()
        return purchase

    if purchase.status != GuestPurchaseStatus.PAID.value:
        logger.warning(
            'Fulfill called for purchase not in PAID status',
            purchase_id=purchase.id,
            current_status=purchase.status,
        )
        return purchase

    try:
        # Paid gifts are bearer claims. They must stay unbound until a Telegram or
        # web claim proves the recipient; fulfillment must never create a phantom.
        if purchase.is_gift:
            logger.info(
                'Gift fulfillment deferred until claim',
                purchase_id=purchase.id,
                token_length=len(purchase_token),
            )
            return purchase

        # Determine recipient contact info
        recipient_type, recipient_value = _get_recipient_contact(purchase)

        # Re-check current invite-only policy immediately before mutating User.
        _, access_decision = await evaluate_guest_purchase_registration(
            db,
            channel=RegistrationChannel.LANDING_PURCHASE,
            contact_type=recipient_type,
            contact_value=recipient_value,
            pre_resolved_telegram_id=pre_resolved_telegram_id,
        )
        _raise_guest_registration_denial(access_decision)

        if recipient_type == 'email' and is_admin_contact_email(recipient_value):
            raise GuestPurchaseError('This email address cannot be used for a purchase', status_code=403)

        # Find or create user for the recipient (no commit — stays within our transaction)
        separate_account = purchase.recipient_warning == SEPARATE_ACCOUNT_WARNING and purchase.user_id is not None
        if separate_account:
            # Прошлая попытка доставки уже завела этой покупке отдельный аккаунт.
            user = (await db.execute(select(User).where(User.id == purchase.user_id))).scalars().first()
            if user is None:
                raise GuestPurchaseError('User not found', status_code=500)
            created = False
        else:
            # Оформление покупку на адрес аккаунта с неподтверждённой почтой не
            # пропускает, но адрес мог уйти на такой аккаунт уже после оплаты. Деньги
            # уплачены, поэтому покупатель, как и раньше, получает подписку — на
            # отдельном аккаунте, а аккаунт с неподтверждённым адресом её не получает.
            if recipient_type == 'email':
                email_owner = await find_guest_purchase_user(db, 'email', recipient_value)
                separate_account = _is_foreign_unconfirmed_account(purchase, email_owner)
            if not separate_account:
                user, created = await _find_or_create_user(
                    db,
                    recipient_type,
                    recipient_value,
                    purchase=purchase,
                    pre_resolved_telegram_id=pre_resolved_telegram_id,
                    tariff_id=purchase.tariff_id,
                )
                # Аккаунт с этим адресом мог появиться одновременно с доставкой.
                separate_account = (
                    recipient_type == 'email' and not created and _is_foreign_unconfirmed_account(purchase, user)
                )
            if separate_account:
                logger.warning(
                    'Landing purchase address belongs to an account without a confirmed email; '
                    'the purchase gets a separate account',
                    purchase_id=purchase.id,
                )
                user = await _create_separate_purchase_account(db, tariff_id=purchase.tariff_id)
                created = True
                purchase.recipient_warning = SEPARATE_ACCOUNT_WARNING
        # Аккаунт «этой покупки» — заведённый ею, в том числе прошлой попыткой доставки,
        # которая успела его записать. На аккаунт, существовавший до покупки, оплата
        # зачисляется, но покупатель не получает ни входа в него, ни ссылки подписки.
        account_from_this_purchase = (
            created
            or separate_account
            or (purchase.user_id == user.id and purchase.recipient_warning != EXISTING_ACCOUNT_WARNING)
        )
        if account_from_this_purchase:
            purchase.user_id = user.id
        else:
            purchase.recipient_warning = EXISTING_ACCOUNT_WARNING
        # Вход в новый аккаунт (пароль и автовход) — только у email-получателя.
        is_new_account = account_from_this_purchase and recipient_type == 'email'
        # Владельцу аккаунта, на который зачислена покупка, — уведомление после commit.
        owner_notice = None if account_from_this_purchase else _OwnerNotice.of(user)

        # Load tariff early — needed for both PENDING_ACTIVATION and DELIVERED paths
        tariff = await get_tariff_by_id(db, purchase.tariff_id)
        if tariff is None:
            logger.error('Tariff not found during fulfillment', tariff_id=purchase.tariff_id)
            raise GuestPurchaseError('Tariff not found', status_code=500)

        # Resolve notification params before any commit (avoids lazy-loading after commit)
        notification_tariff_name = tariff.name
        notification_language = user.language or 'ru'

        # Verify the tariff still has a price configured for this period.
        # We do NOT re-verify the exact amount because discounts, price changes,
        # or promo codes may have altered the price at purchase time. The amount
        # was validated server-side in validate_and_calculate() and the payment
        # provider confirmed the charged amount.
        expected_price = tariff.get_price_for_period(purchase.period_days)
        if expected_price is None:
            logger.error(
                'Price no longer configured for period — aborting fulfillment',
                purchase_id=purchase.id,
                tariff_id=tariff.id,
                period_days=purchase.period_days,
            )
            purchase.status = GuestPurchaseStatus.FAILED.value
            await db.commit()
            return purchase

        # Check if user already has a subscription
        if settings.is_multi_tariff_enabled():
            from app.database.crud.subscription import get_subscription_by_user_and_tariff

            # In multi-tariff mode, only block if user already has THIS SPECIFIC tariff active.
            # Different tariffs can be purchased simultaneously — that's the whole point.
            existing_subscription = await get_subscription_by_user_and_tariff(
                db, user.id, tariff.id, include_inactive=not purchase.is_gift
            )
        else:
            existing_subscription = await get_subscription_by_user_id(db, user.id)
        if existing_subscription is not None and (existing_subscription.is_active or purchase.is_gift):
            # Active subscription or gift with any existing subscription — hold for manual activation
            purchase.status = GuestPurchaseStatus.PENDING_ACTIVATION.value
            purchase.user_id = user.id
            if recipient_type == 'email' and not purchase.is_gift and is_new_account:
                purchase.auto_login_token = create_auto_login_token(user.id, auth_version=current_auth_version(user))
            await db.commit()
            await db.refresh(purchase, attribute_names=['landing', 'user', 'buyer'])

            if owner_notice is not None:
                await notify_owner_about_credited_purchase(
                    owner_notice,
                    tariff_name=notification_tariff_name,
                    period_days=purchase.period_days,
                    is_pending_activation=True,
                )
            else:
                try:
                    await send_guest_notification(
                        purchase,
                        is_pending_activation=True,
                        tariff_name=notification_tariff_name,
                        language=notification_language,
                        is_new_account=is_new_account,
                    )
                except Exception:
                    logger.exception('Failed to send pending_activation notification', purchase_id=purchase.id)

            await _send_admin_notification(purchase, notification_tariff_name, is_pending_activation=True)

            # Создаем чек через NaloGO (деньги получены, чек нужен)
            await _create_nalogo_receipt_for_purchase(db, purchase, user)
            await db.refresh(purchase)  # guard: inner rollback may expire the object

            # Clear plaintext password after email delivery
            if purchase.cabinet_password:
                purchase.cabinet_password = None
                await db.commit()

            if account_from_this_purchase:
                await _attribute_purchase_campaign(db, purchase, user)

            logger.info(
                'Guest purchase held for activation (existing subscription)',
                purchase_id=purchase.id,
                user_id=user.id,
            )
            return purchase

        squads = list(tariff.allowed_squads or [])
        if not squads:
            from app.database.crud.server_squad import get_all_server_squads

            all_servers, _ = await get_all_server_squads(db, available_only=True)
            squads = [s.squad_uuid for s in all_servers if s.squad_uuid]

        is_tariff_renewal = (
            not purchase.is_gift and existing_subscription is not None and existing_subscription.tariff_id == tariff.id
        )
        reset_traffic = False  # Preserve the existing policy for new purchases and tariff changes.
        if is_tariff_renewal:
            reset_traffic = should_reset_traffic_on_tariff_purchase(
                is_tariff_change=False, was_trial=existing_subscription.is_trial, paid_kopeks=purchase.amount_kopeks
            )
            subscription = await extend_subscription(
                db,
                existing_subscription,
                purchase.period_days,
                remember_purchase_period=True,
                tariff_id=tariff.id,
                traffic_limit_gb=tariff.traffic_limit_gb,
                device_limit=tariff.device_limit,
                connected_squads=squads,
                paid_traffic_reset=False,
                reset_used_traffic=reset_traffic,
                commit=False,
                paid_period=True,
            )
        elif existing_subscription is not None:
            # A different tariff keeps the existing replacement policy.
            if existing_subscription.tariff_id != tariff.id:
                existing_subscription.daily_devices_billing_version = 0
            existing_subscription.tariff_id = tariff.id
            subscription = await replace_subscription(
                db,
                existing_subscription,
                duration_days=purchase.period_days,
                traffic_limit_gb=tariff.traffic_limit_gb,
                device_limit=tariff.device_limit,
                connected_squads=squads,
                is_trial=False,
                update_server_counters=True,
                commit=False,
            )
        else:
            # No subscription at all — create new
            subscription = await create_paid_subscription(
                remember_purchase_period=True,
                db=db,
                user_id=user.id,
                duration_days=purchase.period_days,
                traffic_limit_gb=tariff.traffic_limit_gb,
                device_limit=tariff.device_limit,
                connected_squads=squads,
                tariff_id=tariff.id,
                update_server_counters=True,
                commit=False,
            )

        # Update purchase directly (already locked — no need to re-fetch)
        purchase.status = GuestPurchaseStatus.DELIVERED.value
        purchase.user_id = user.id
        purchase.delivered_at = datetime.now(UTC)

        # Extract subid from Redis cache (saved at purchase creation)
        try:
            from app.utils.cache import cache

            _cached_subid = await cache.get(f'subid:purchase:{purchase.token}')
            if _cached_subid:
                purchase.subid = _cached_subid if isinstance(_cached_subid, str) else _cached_subid.decode()
                # Метку источника получает только аккаунт, заведённый этой покупкой:
                # у существующего аккаунта она своя.
                if account_from_this_purchase:
                    from app.database.crud.yandex_client_id import upsert_subid

                    await upsert_subid(db, user.id, purchase.subid, source='landing')
        except Exception:
            pass

        if recipient_type == 'email' and not purchase.is_gift and is_new_account:
            purchase.auto_login_token = create_auto_login_token(user.id, auth_version=current_auth_version(user))

        # Срок и статус «выдано» — одним commit до обращения к панели: её отказ не должен
        # ни отменить оплаченный период, ни оставить покупку в повторах, где он выдаётся ещё раз.
        await db.commit()
        if is_tariff_renewal:
            from app.services.payment.lava import shift_lava_next_charge_after_manual_extension

            try:
                await shift_lava_next_charge_after_manual_extension(db, subscription.id, purchase.period_days)
            except Exception as lava_error:
                logger.warning('Failed to shift Lava next charge after guest renewal', error=lava_error)
        await _deliver_to_panel(db, purchase, subscription, user, reset_traffic=reset_traffic)

        # Save Yandex CID from Redis → DB BEFORE create_transaction, so the
        # central purchase hook fired from create_transaction (every completed
        # SUBSCRIPTION_PAYMENT) can read the stored CID. Without this ordering
        # the background fire would race the CID write and no-op.
        try:
            from app.services import yandex_offline_conv_service as yandex_conv
            from app.utils.cache import cache

            _cached_cid = await cache.get(f'yacid:purchase:{purchase.token}')
            _cached_yclid = await cache.get(f'yclid:purchase:{purchase.token}')
            if _cached_cid and account_from_this_purchase:
                await yandex_conv.store_cid(db, user.id, _cached_cid, source='landing', yclid=_cached_yclid)
                await db.commit()
        except Exception:
            logger.debug('Failed to save CID from Redis')

        # Create transaction so promo group auto-assignment and contest tracking work.
        # Skip for gift recipients — they didn't pay, so their spending shouldn't be inflated.
        transaction = None
        if not purchase.is_gift:
            try:
                payment_method_enum = _resolve_payment_method(purchase.payment_method)
                transaction = await create_transaction(
                    db=db,
                    user_id=user.id,
                    type=TransactionType.SUBSCRIPTION_PAYMENT,
                    amount_kopeks=purchase.amount_kopeks,
                    description=f'Покупка подписки через лендинг ({notification_tariff_name}, {purchase.period_days} дн.)',
                    payment_method=payment_method_enum,
                    external_id=purchase.payment_id,
                    is_completed=True,
                    # Возврат пришёл раньше активации: доля уже учтена — без комиссии и
                    # билетов за возвращённое.
                    refunded_kopeks=await _locked_refunded_kopeks(db, purchase),
                )
            except Exception:
                logger.exception('Failed to create transaction for guest purchase', purchase_id=purchase.id)
                # Доставка уже закоммичена выше; транзакция — побочный учётный след
                # (промогруппа/конкурс). Если её запись упала (например, дубль
                # external_id при ретрае платёжки), откатываем ТОЛЬКО её, чтобы не
                # «отравить» сессию и не сорвать дальнейшие коммиты (CID, постбэки).
                try:
                    await db.rollback()
                except Exception:
                    pass

        # Registration event (new accounts only) + S2S postback
        if is_new_account:
            try:
                from app.services import yandex_offline_conv_service as yandex_conv

                await yandex_conv.on_registration(db, user.id)
            except Exception:
                logger.debug('Yandex on_registration hook error')

            try:
                from app.database.crud.yandex_client_id import get_subid
                from app.services.s2s_postback_service import send_postback

                _subid = purchase.subid or await get_subid(db, user.id)
                if _subid:
                    await send_postback('registration', _subid, user_id=user.id)
            except Exception:
                logger.debug('S2S postback registration hook error')

        # Purchase event fires centrally from create_transaction (the
        # SUBSCRIPTION_PAYMENT created above, after the CID was persisted).
        # S2S postback is independent and still fires here.
        try:
            from app.database.crud.yandex_client_id import get_subid
            from app.services.s2s_postback_service import send_postback

            _subid = purchase.subid or await get_subid(db, user.id)
            if _subid:
                await send_postback('purchase', _subid, amount=purchase.amount_kopeks / 100, user_id=user.id)
        except Exception:
            logger.debug('S2S postback purchase hook error')

        if owner_notice is not None:
            await notify_owner_about_credited_purchase(
                owner_notice,
                tariff_name=notification_tariff_name,
                period_days=purchase.period_days,
                is_pending_activation=False,
            )
        else:
            try:
                await send_guest_notification(
                    purchase,
                    is_pending_activation=False,
                    tariff_name=notification_tariff_name,
                    language=notification_language,
                    is_new_account=is_new_account,
                )
            except Exception:
                logger.exception('Failed to send delivery notification', purchase_id=purchase.id)

        await _send_admin_notification(purchase, notification_tariff_name, is_pending_activation=False)

        # Создаем чек через NaloGO
        await _create_nalogo_receipt_for_purchase(db, purchase, user, transaction)

        # Refresh purchase: если внутри nalogo helper был rollback, объект expired
        await db.refresh(purchase)

        # Clear plaintext password after email delivery — no longer needed in DB
        if purchase.cabinet_password:
            purchase.cabinet_password = None
            await db.commit()

        # Кампания закрепляется только за аккаунтом, заведённым этой покупкой: адрес
        # или @username чужого аккаунта не повод менять его пригласившего и кампанию.
        if account_from_this_purchase:
            await _attribute_purchase_campaign(db, purchase, user)

        logger.info(
            'Guest purchase fulfilled',
            purchase_id=purchase.id,
            user_id=user.id,
            recipient_type=recipient_type,
        )

    except GuestPurchaseError:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception(
            'Failed to fulfill purchase',
            purchase_id=purchase.id,
        )
        raise GuestPurchaseError('Purchase fulfillment failed', status_code=500)

    return purchase


# Не шлюзы и ключи отображения: по префиксу строки не подбираются.
_NON_PREFIX_METHODS = frozenset({PaymentMethod.MANUAL, PaymentMethod.BALANCE, PaymentMethod.PLATEGA_RECURRENT})


def _resolve_base_payment_method(method_str: str | None) -> str:
    """Resolve base payment method string by stripping sub-option suffixes.

    'yookassa_sbp' → 'yookassa', 'kassa_ai' → 'kassa_ai' (enum match keeps it),
    'platega_2' → 'platega'.
    """
    if not method_str:
        return ''
    # If exact enum match, return as-is (handles 'telegram_stars', 'kassa_ai', etc.)
    try:
        PaymentMethod(method_str)
        return method_str
    except ValueError:
        pass
    # Strip sub-option suffixes: the longest enum value that prefixes the string
    # ('payhot_sbp_qr' → 'payhot', 'kassa_ai_card' → 'kassa_ai'). A gateway payment
    # with an unrecognised sub-option must still be recorded under its provider —
    # stored as 'balance' it would vanish from revenue and raffle tickets.
    # manual/balance/platega_recurrent never match by prefix (_NON_PREFIX_METHODS).
    candidates = [
        member.value
        for member in PaymentMethod
        if member not in _NON_PREFIX_METHODS and method_str.startswith(f'{member.value}_')
    ]
    if candidates:
        return max(candidates, key=len)
    return method_str


async def _locked_refunded_kopeks(db: AsyncSession, purchase: GuestPurchase) -> int:
    """Доля возврата покупки — из базы под блокировкой строки, прямо перед транзакцией выдачи.

    Возврат берёт ту же строку FOR UPDATE: либо он закоммичен раньше и его доля видна
    здесь, либо он ждёт выдачи и затем найдёт её транзакцию и сторнирует долю.
    """
    value = await db.scalar(
        select(GuestPurchase.refunded_kopeks)
        .where(GuestPurchase.id == purchase.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return int(value or 0)


def _resolve_payment_method(method_str: str | None) -> PaymentMethod | None:
    """Convert payment method string from GuestPurchase to PaymentMethod enum."""
    if not method_str:
        return None
    base = _resolve_base_payment_method(method_str)
    try:
        return PaymentMethod(base)
    except ValueError:
        logger.debug('Unknown payment method for transaction', method=method_str)
        return None


def _mask_email(email: str) -> str:
    """Mask email for logging: 'user@example.com' -> 'u***@e***.com'."""
    if not email:
        return '***'
    parts = email.split('@')
    if len(parts) != 2:
        return '***'
    local = parts[0][0] + '***' if parts[0] else '***'
    domain_parts = parts[1].split('.')
    if not domain_parts[0]:
        return f'{local}@***'
    domain = domain_parts[0][0] + '***'
    tld = domain_parts[-1] if len(domain_parts) > 1 else ''
    return f'{local}@{domain}.{tld}'


async def find_guest_purchase_user(
    db: AsyncSession,
    contact_type: Literal['email', 'telegram'],
    contact_value: str,
    *,
    pre_resolved_telegram_id: int | None = None,
) -> User | None:
    """Find a guest-purchase user without mutating the account or session state."""
    if contact_type == 'email':
        result = await db.execute(select(User).where(func.lower(User.email) == contact_value.strip().lower()))
        return result.scalars().first()

    if contact_type != 'telegram':
        raise GuestPurchaseError(f'Unsupported contact type: {contact_type}', status_code=500)

    username = contact_value.lstrip('@')
    if not _TELEGRAM_USERNAME_RE.match(username):
        raise GuestPurchaseError('Invalid Telegram username format', status_code=400)
    normalized = username.lower()

    resolved_telegram_id = pre_resolved_telegram_id
    if resolved_telegram_id is None:
        try:
            from app.bot_factory import create_bot

            async with create_bot() as bot:
                chat = await asyncio.wait_for(bot.get_chat(chat_id=f'@{username}'), timeout=5.0)
                resolved_telegram_id = chat.id
                if chat.username:
                    normalized = chat.username.lower()
        except Exception as exc:
            logger.debug('Could not resolve telegram_id for username', username=username, error=str(exc))

    if resolved_telegram_id:
        result = await db.execute(select(User).where(User.telegram_id == resolved_telegram_id))
        user = result.scalars().first()
        if user is not None:
            return user

    result = await db.execute(select(User).where(func.lower(User.username) == normalized))
    return result.scalars().first()


async def evaluate_guest_purchase_registration(
    db: AsyncSession,
    *,
    channel: RegistrationChannel,
    contact_type: Literal['email', 'telegram'],
    contact_value: str,
    pre_resolved_telegram_id: int | None = None,
) -> tuple[User | None, RegistrationAccessDecision]:
    """Evaluate invite-only policy before a landing flow may mutate ``User``."""
    existing_user = await find_guest_purchase_user(
        db,
        contact_type,
        contact_value,
        pre_resolved_telegram_id=pre_resolved_telegram_id,
    )
    identity = VerifiedRegistrationIdentity(
        user_id=getattr(existing_user, 'id', None),
        telegram_id=(getattr(existing_user, 'telegram_id', None) if contact_type == 'telegram' else None),
        email=contact_value if contact_type == 'email' else None,
        email_verified=False,
        verified_admin=False,
    )
    decision = await _guest_registration_access_service.evaluate(
        db,
        RegistrationAccessContext(
            channel=channel,
            identity=identity,
            existing_user=existing_user,
            lock_limited_invite=False,
        ),
    )
    return existing_user, decision


def _raise_guest_registration_denial(decision: RegistrationAccessDecision) -> None:
    if decision.allowed:
        return
    if decision.reason.value == 'check_unavailable':
        raise GuestPurchaseError('Registration check unavailable', status_code=503)
    if decision.reason.value == 'blocked':
        raise GuestPurchaseError('User account is not active', status_code=403)
    raise GuestPurchaseError('Registration is available by invitation only', status_code=403)


async def _find_or_create_user(
    db: AsyncSession,
    contact_type: Literal['email', 'telegram'],
    contact_value: str,
    purchase: GuestPurchase | None = None,
    pre_resolved_telegram_id: int | None = None,
    tariff_id: int | None = None,
) -> tuple[User, bool]:
    """Find user by email/telegram username or create a new one.

    For email contacts: creates a cabinet account with generated password; the
    address is marked with the untrusted ``guest_purchase`` source.
    For telegram contacts: creates user without password (QR flow only).

    Returns (user, created) where created means this call inserted the User row.
    An existing account is returned as is: it gets no password and its email is
    not marked verified — only missing defaults (promo group, referral code) are
    filled in.

    Args:
        pre_resolved_telegram_id: If caller already resolved the telegram_id via Bot API,
            pass it here to skip the redundant API call.

    NOTE: Does NOT commit — caller is responsible for committing the transaction.
    This preserves FOR UPDATE locks held by the caller.
    """
    if contact_type == 'email':
        email = contact_value.strip().lower()
        result = await db.execute(select(User).where(func.lower(User.email) == email))
        user = result.scalars().first()
        if user:
            await _fill_guest_user_defaults(db, user)
            return user, False

        # Create new email user with a cabinet account
        plain_password = secrets.token_urlsafe(12)
        # Resolve promo group: prefer tariff's allowed group, fallback to default
        resolved_group = None
        if tariff_id:
            tariff_obj = await get_tariff_by_id(db, tariff_id)
            if tariff_obj and tariff_obj.allowed_promo_groups:
                resolved_group = tariff_obj.allowed_promo_groups[0]
        if not resolved_group:
            resolved_group = await _get_or_create_default_promo_group(db)
        referral_code = await create_unique_referral_code(db)
        user = User(
            auth_type='email',
            email=email,
            # Вход по почте и паролю открыт сразу, но адрес ввёл покупатель, а не
            # подтвердил владелец ящика: has_proven_email() для такого источника ложно.
            email_verified=True,
            email_verified_at=datetime.now(UTC),
            email_verification_source=GUEST_PURCHASE_EMAIL_SOURCE,
            password_hash=await hash_password_async(plain_password),
            promo_group_id=resolved_group.id,
            referral_code=referral_code,
        )
        if purchase:
            purchase.cabinet_password = plain_password
        try:
            async with db.begin_nested():
                db.add(user)
                await db.flush()
        except IntegrityError:
            if purchase:
                purchase.cabinet_password = None
            result = await db.execute(select(User).where(func.lower(User.email) == email))
            user = result.scalars().first()
            if user:
                # Аккаунт с этим адресом появился одновременно с нами — он чужой этой покупке.
                await _fill_guest_user_defaults(db, user)
                return user, False
            raise
        logger.info(
            'Created new email user with cabinet account for guest purchase',
            user_id=user.id,
            email_masked=_mask_email(email),
        )
        return user, True

    if contact_type != 'telegram':
        raise GuestPurchaseError(f'Unsupported contact type: {contact_type}', status_code=500)

    username = contact_value.lstrip('@')
    if not _TELEGRAM_USERNAME_RE.match(username):
        raise GuestPurchaseError('Invalid Telegram username format', status_code=400)
    normalized = username.lower()

    # Try to resolve telegram_id via Bot API (works if user has interacted with the bot)
    resolved_telegram_id: int | None = pre_resolved_telegram_id
    if resolved_telegram_id is None:
        try:
            from app.bot_factory import create_bot

            async with create_bot() as bot:
                chat = await asyncio.wait_for(
                    bot.get_chat(chat_id=f'@{username}'),
                    timeout=5.0,
                )
                resolved_telegram_id = chat.id
                # Use the canonical username from Telegram if available
                if chat.username:
                    username = chat.username
                    normalized = username.lower()
        except Exception as exc:
            logger.debug('Could not resolve telegram_id for username', username=username, error=str(exc))

    # Search by telegram_id first (most reliable), then by username (case-insensitive)
    user = None
    if resolved_telegram_id:
        result = await db.execute(
            select(User).where(User.telegram_id == resolved_telegram_id),
        )
        user = result.scalars().first()

    if not user:
        result = await db.execute(
            select(User).where(func.lower(User.username) == normalized),
        )
        user = result.scalars().first()

    if user:
        # Backfill telegram_id if we resolved it and user doesn't have it yet
        if resolved_telegram_id and not user.telegram_id:
            try:
                async with db.begin_nested():
                    user.telegram_id = resolved_telegram_id
                    await db.flush()
            except IntegrityError:
                logger.warning(
                    'Could not backfill telegram_id (unique constraint)',
                    user_id=user.id,
                    resolved_telegram_id=resolved_telegram_id,
                )
                await db.refresh(user)
        await _fill_guest_user_defaults(db, user)
        return user, False

    # Create new telegram user
    default_group = await _get_or_create_default_promo_group(db)
    referral_code = await create_unique_referral_code(db)
    user = User(
        auth_type='telegram',
        username=username,
        telegram_id=resolved_telegram_id,
        promo_group_id=default_group.id,
        referral_code=referral_code,
    )
    try:
        async with db.begin_nested():
            db.add(user)
            await db.flush()
    except IntegrityError:
        if resolved_telegram_id:
            result = await db.execute(select(User).where(User.telegram_id == resolved_telegram_id))
            user = result.scalars().first()
            if user:
                await _fill_guest_user_defaults(db, user)
                return user, False
        result = await db.execute(select(User).where(func.lower(User.username) == normalized))
        user = result.scalars().first()
        if user:
            await _fill_guest_user_defaults(db, user)
            return user, False
        raise
    logger.info(
        'Created new telegram user for guest purchase',
        user_id=user.id,
        username=username,
        has_telegram_id=resolved_telegram_id is not None,
    )
    return user, True


async def _fill_guest_user_defaults(db: AsyncSession, user: User) -> None:
    """Заполнить у найденного аккаунта недостающие промогруппу и реферальный код."""
    if not user.promo_group_id:
        default_group = await _get_or_create_default_promo_group(db)
        user.promo_group_id = default_group.id
    if not user.referral_code:
        user.referral_code = await create_unique_referral_code(db)


async def _create_separate_purchase_account(db: AsyncSession, *, tariff_id: int | None) -> User:
    """Завести покупке отдельный аккаунт без контакта.

    Вход в него — только автовходом со страницы покупки: ни почты, ни пароля у
    такого аккаунта нет. NOTE: не коммитит.
    """
    resolved_group = None
    if tariff_id:
        tariff_obj = await get_tariff_by_id(db, tariff_id)
        if tariff_obj and tariff_obj.allowed_promo_groups:
            resolved_group = tariff_obj.allowed_promo_groups[0]
    if not resolved_group:
        resolved_group = await _get_or_create_default_promo_group(db)
    user = User(
        auth_type='email',
        promo_group_id=resolved_group.id,
        referral_code=await create_unique_referral_code(db),
    )
    db.add(user)
    await db.flush()
    return user


@dataclass(frozen=True, slots=True)
class _OwnerNotice:
    """Куда сообщить владельцу аккаунта о зачисленной на него покупке.

    Снимается до commit, чтобы после него не трогать ленивые атрибуты аккаунта.
    Письмо — только на подтверждённый адрес.
    """

    user_id: int
    telegram_id: int | None
    email: str | None
    language: str

    @classmethod
    def of(cls, user: User) -> '_OwnerNotice':
        return cls(
            user_id=user.id,
            telegram_id=user.telegram_id,
            email=user.email if has_proven_email(user) else None,
            language=user.language or 'ru',
        )


def _owner_purchase_texts(language: str, *, tariff_name: str, period_days: int, is_pending_activation: bool):
    from app.localization.texts import get_texts

    texts = get_texts(language)
    if is_pending_activation:
        body = texts.t('LANDING_OWNER_PURCHASE_PENDING')
    else:
        body = texts.t('LANDING_OWNER_PURCHASE_CREDITED')
    body = body.format(tariff=html_lib.escape(tariff_name or ''), days=period_days)
    button = texts.t('LANDING_OWNER_PURCHASE_OPEN_CABINET')
    subject = texts.t('LANDING_OWNER_PURCHASE_EMAIL_SUBJECT')
    return body, button, subject


def _owner_cabinet_button(text: str):
    """Кнопка, открывающая кабинет: без токенов и ссылок, дающих вход или подписку."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

    from app.utils.miniapp_buttons import build_cabinet_url

    miniapp_url = build_cabinet_url('/')
    if miniapp_url:
        button = InlineKeyboardButton(text=text, web_app=WebAppInfo(url=miniapp_url))
    else:
        cabinet_url = (settings.CABINET_URL or '').strip()
        if not cabinet_url:
            return None
        button = InlineKeyboardButton(text=text, url=cabinet_url)
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


async def notify_owner_about_credited_purchase(
    notice: _OwnerNotice,
    *,
    tariff_name: str,
    period_days: int,
    is_pending_activation: bool,
) -> None:
    """Сообщить владельцу, что на его аккаунт зачислена покупка с лендинга.

    Вызывается после commit. В Telegram — сообщение с кнопкой кабинета, на почту —
    только если адрес подтверждён. Ни ссылки подписки, ни входа в аккаунт в
    сообщениях нет. Ошибки отправки не мешают доставке покупки.
    """
    body, button_text, subject = _owner_purchase_texts(
        notice.language,
        tariff_name=tariff_name,
        period_days=period_days,
        is_pending_activation=is_pending_activation,
    )

    if notice.telegram_id and settings.BOT_TOKEN:
        try:
            from app.bot_factory import create_bot

            async with create_bot() as bot:
                await bot.send_message(
                    chat_id=notice.telegram_id,
                    text=body,
                    reply_markup=_owner_cabinet_button(button_text),
                )
        except Exception as error:
            logger.warning(
                'Failed to notify account owner about credited landing purchase in Telegram',
                user_id=notice.user_id,
                error=str(error),
            )

    if notice.email:
        try:
            from app.cabinet.services.email_service import email_service
            from app.cabinet.services.email_templates import EmailNotificationTemplates

            if not email_service.is_configured():
                return
            content_html = ''.join(
                f'<p>{paragraph.replace(chr(10), "<br>")}</p>' for paragraph in body.split('\n\n') if paragraph
            )
            body_html = EmailNotificationTemplates().render_cabinet_notice(content_html, notice.language)
            sent = await asyncio.to_thread(
                email_service.send_email,
                to_email=notice.email,
                subject=subject,
                body_html=body_html,
            )
            if not sent:
                logger.warning(
                    'Failed to email account owner about credited landing purchase',
                    user_id=notice.user_id,
                )
        except Exception as error:
            logger.warning(
                'Failed to email account owner about credited landing purchase',
                user_id=notice.user_id,
                error=str(error),
            )


def _get_recipient_contact(purchase: GuestPurchase) -> tuple[str, str]:
    """Return (contact_type, contact_value) for the purchase recipient."""
    if purchase.is_gift and purchase.gift_recipient_type and purchase.gift_recipient_value:
        return purchase.gift_recipient_type, purchase.gift_recipient_value
    return purchase.contact_type, purchase.contact_value


def _get_receipt_contact(purchase: GuestPurchase, user: User) -> tuple[int | None, str | None]:
    """Return (telegram_id, email) для адресата чека НПД — это ПОКУПАТЕЛЬ.

    Для обычных покупок покупатель и получатель — одно лицо, и user подходит.
    Для подарочных user — это одаряемый (см. _get_recipient_contact), а чек
    остаётся финансовым документом дарителя: слать чек получателю нельзя —
    он раскрывает третьему лицу уплаченную сумму (в подарочном письме
    GUEST_GIFT_RECEIVED суммы нет), а до самого покупателя чек по 422-ФЗ всё
    равно обязан дойти.
    """
    if not purchase.is_gift:
        return user.telegram_id, user.email

    buyer = purchase.buyer
    if buyer is not None:
        return buyer.telegram_id, buyer.email

    # Гостевой подарок с лендинга: аккаунта покупателя нет, но его собственный
    # контакт лежит в contact_type/contact_value самой покупки. Telegram-контакт
    # там — username, отправить чек по нему нельзя, остаётся только почта.
    if purchase.contact_type == 'email':
        return None, purchase.contact_value
    return None, None


async def _send_telegram_gift_notification(
    purchase: GuestPurchase,
    *,
    is_pending_activation: bool = False,
    tariff_name: str = '',
) -> None:
    """Send Telegram bot message to gift recipient if they have a telegram_id."""
    if not settings.BOT_TOKEN:
        return
    user = purchase.user
    if not user or not user.telegram_id:
        return

    try:
        import html as html_mod

        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        from app.bot_factory import create_bot
        from app.localization.texts import get_texts

        texts = get_texts(getattr(user, 'language', None))

        gift_from = ''
        if purchase.contact_value:
            safe_name = html_mod.escape(purchase.contact_value)
            gift_from = texts.t('REFERRAL_GIFT_UI_031').format(value1=safe_name)

        gift_msg = ''
        if purchase.gift_message:
            safe_msg = html_mod.escape(purchase.gift_message)
            gift_msg = f'\n\n"{safe_msg}"'

        safe_tariff = html_mod.escape(tariff_name) if tariff_name else ''
        period_text = (
            texts.t('REFERRAL_GIFT_UI_032').format(value1=purchase.period_days) if purchase.period_days else ''
        )
        tariff_text = f'{safe_tariff} — {period_text}' if safe_tariff else period_text

        text = texts.t('REFERRAL_GIFT_UI_030').format(value1=tariff_text, value2=gift_from, value3=gift_msg)

        keyboard = None
        if is_pending_activation:
            text += texts.t('REFERRAL_GIFT_UI_033')
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=texts.t('REFERRAL_GIFT_UI_034'),
                            callback_data=f'gift_activate:{purchase.id}',
                        )
                    ]
                ]
            )

        async with create_bot() as bot:
            await bot.send_message(
                chat_id=user.telegram_id,
                text=text,
                reply_markup=keyboard,
            )

        logger.info(
            'Telegram gift notification sent',
            purchase_id=purchase.id,
            recipient_telegram_id=user.telegram_id,
            is_pending_activation=is_pending_activation,
        )
    except Exception:
        logger.warning(
            'Failed to send Telegram gift notification',
            purchase_id=purchase.id,
            recipient_telegram_id=user.telegram_id if user else None,
            exc_info=True,
        )


async def _send_guest_main_email(
    templates: 'EmailNotificationTemplates',
    purchase: GuestPurchase,
    notification_type: 'NotificationType',
    language: str,
    context: dict,
    recipient_email: str,
) -> None:
    """Основное письмо гостевой покупки (доставка / активация / подарок).

    Письмо с доступами кабинета уходит отдельно и от этого письма не зависит:
    ни выключатель типа, ни отсутствие шаблона не должны его глушить — иначе
    покупатель остался бы без пароля.
    """
    from app.cabinet.services.email_service import email_service
    from app.cabinet.services.email_type_switch import is_email_type_enabled

    if not is_email_type_enabled(notification_type.value):
        logger.info('Гостевое письмо отключено админом', notification_type=notification_type.value)
        return

    # Check DB override first, then fall back to hardcoded template
    template = None
    try:
        from app.cabinet.services.email_template_overrides import get_rendered_override

        rendered = await get_rendered_override(notification_type.value, language, context)
        if rendered:
            subject, body_html = rendered
            template = {
                'subject': subject,
                'body_html': body_html,
            }
    except Exception as e:
        logger.debug('Failed to check template override', e=e)

    if not template:
        template = templates.get_template(notification_type, language, context)

    if not template:
        logger.warning('No email template found for guest notification', notification_type=notification_type.value)
        return

    result = await asyncio.to_thread(
        email_service.send_email,
        to_email=recipient_email,
        subject=template['subject'],
        body_html=template['body_html'],
    )

    if result:
        logger.info(
            'Guest purchase notification sent',
            purchase_id=purchase.id,
            notification_type=notification_type.value,
            recipient_masked=_mask_email(recipient_email),
        )
    else:
        logger.warning(
            'Failed to send guest purchase notification',
            purchase_id=purchase.id,
            notification_type=notification_type.value,
        )


async def send_guest_notification(
    purchase: GuestPurchase,
    *,
    is_pending_activation: bool = False,
    tariff_name: str = '',
    language: str = 'ru',
    is_new_account: bool = False,
) -> None:
    """Send notification for guest purchase delivery or activation requirement.

    For telegram gift contacts, sends a Telegram bot message to the recipient.
    For telegram non-gift contacts, no notification is sent (success page only).
    For email contacts, sends an email notification.
    For gifts, notification goes to the recipient, not the buyer.

    Args:
        purchase: The guest purchase record.
        is_pending_activation: Whether this is a pending activation notification.
        tariff_name: Pre-resolved tariff name (avoids lazy-loading after commit).
        language: User language for email template (avoids lazy-loading user relationship).
        is_new_account: Whether a new cabinet account / password was just created.
    """
    # Lazy imports to avoid circular dependencies (cabinet services -> services -> cabinet)
    from app.cabinet.services.email_service import email_service
    from app.cabinet.services.email_templates import EmailNotificationTemplates
    from app.services.notification_delivery_service import NotificationType

    recipient_type, recipient_value = _get_recipient_contact(purchase)

    if recipient_type == 'telegram':
        if purchase.is_gift:
            await _send_telegram_gift_notification(
                purchase, is_pending_activation=is_pending_activation, tariff_name=tariff_name
            )
        return

    recipient_email = recipient_value
    if recipient_type != 'email':
        return

    cabinet_base = (settings.CABINET_URL or '').rstrip('/')
    success_page_url = f'{cabinet_base}/buy/success/{purchase.token}'
    # For gift pending activation: add hint so the recipient's success page shows the activate button
    if is_pending_activation and purchase.is_gift:
        success_page_url += '?activate=1'

    context = {
        'tariff_name': tariff_name,
        'period_days': purchase.period_days,
        'success_page_url': success_page_url,
        'subscription_url': purchase.subscription_url or '',
        'is_gift': purchase.is_gift,
        'gift_message': purchase.gift_message,
        'is_existing_user': not is_new_account,
        'cabinet_url': cabinet_base,
        'cabinet_email': recipient_email,
        'cabinet_password': purchase.cabinet_password,
        'email': recipient_email,
    }

    if is_pending_activation:
        notification_type = NotificationType.GUEST_ACTIVATION_REQUIRED
    elif purchase.is_gift:
        notification_type = NotificationType.GUEST_GIFT_RECEIVED
    else:
        notification_type = NotificationType.GUEST_SUBSCRIPTION_DELIVERED

    templates = EmailNotificationTemplates()
    await _send_guest_main_email(templates, purchase, notification_type, language, context, recipient_email)

    # Send separate credentials email for new accounts (self-purchases and gifts)
    if purchase.cabinet_password:
        cred_template = None
        try:
            from app.cabinet.services.email_template_overrides import get_rendered_override

            cred_rendered = await get_rendered_override(
                NotificationType.GUEST_CABINET_CREDENTIALS.value,
                language,
                context,
                required_vars=['cabinet_email', 'cabinet_password'],
            )
            if cred_rendered:
                cred_subject, cred_body = cred_rendered
                cred_template = {
                    'subject': cred_subject,
                    'body_html': cred_body,
                }
        except Exception as e:
            logger.debug('Failed to check credentials template override', e=e)
        if not cred_template:
            cred_template = templates.get_template(NotificationType.GUEST_CABINET_CREDENTIALS, language, context)
        if cred_template:
            cred_result = await asyncio.to_thread(
                email_service.send_email,
                to_email=recipient_email,
                subject=cred_template['subject'],
                body_html=cred_template['body_html'],
            )
            if cred_result:
                logger.info(
                    'Cabinet credentials email sent',
                    purchase_id=purchase.id,
                    recipient_masked=_mask_email(recipient_email),
                )
            else:
                logger.warning('Failed to send cabinet credentials email', purchase_id=purchase.id)


async def notify_gift_claim_available(
    purchase: GuestPurchase,
    *,
    tariff_name: str = '',
    period_days: int | None = None,
    language: str = 'ru',
) -> None:
    """Best-effort: tell people a paid gift is waiting, with the CLAIM link.

    Sends the transferable claim link (NOT a pre-bound subscription) to:
      - the typed recipient, only if they gave an email (telegram usernames are
        NOT auto-DMed — a spoofed @username would receive the gift; the buyer
        forwards the link manually instead);
      - the BUYER, if they gave an email — a durable backstop so the claim link
        is never lost if the buyer closes the success page.

    Never raises — a notification failure must never break the payment flow.
    """
    if not purchase.is_gift:
        return
    cabinet_base = (settings.CABINET_URL or '').rstrip('/')
    if not cabinet_base:
        return
    claim_url = f'{cabinet_base}/buy/gift/{purchase.token}'

    from app.cabinet.services.email_service import email_service
    from app.cabinet.services.email_templates import EmailNotificationTemplates

    # Recipient: reuse the gift-received template, but its CTA now points at the
    # claim page and it carries no credentials/subscription (none exist yet).
    from app.cabinet.services.email_type_switch import is_email_type_enabled
    from app.services.notification_delivery_service import NotificationType

    if (
        purchase.gift_recipient_type == 'email'
        and purchase.gift_recipient_value
        and is_email_type_enabled(NotificationType.GUEST_GIFT_RECEIVED.value)
    ):
        try:
            context = {
                'tariff_name': tariff_name,
                'period_days': period_days if period_days is not None else purchase.period_days,
                'success_page_url': claim_url,
                'subscription_url': '',
                'is_gift': True,
                'gift_message': purchase.gift_message,
                'is_existing_user': False,
                'cabinet_url': cabinet_base,
                'cabinet_email': '',
                'cabinet_password': '',
            }
            # Сохранённый в редакторе шаблон, как и в остальных гостевых письмах;
            # иначе получатель подарка по ссылке видел только стандартный.
            from app.cabinet.services.email_template_overrides import get_rendered_override

            rendered = await get_rendered_override(NotificationType.GUEST_GIFT_RECEIVED.value, language, context)
            if rendered:
                template = {'subject': rendered[0], 'body_html': rendered[1]}
            else:
                templates = EmailNotificationTemplates()
                template = templates.get_template(NotificationType.GUEST_GIFT_RECEIVED, language, context)
            if template:
                await asyncio.to_thread(
                    email_service.send_email,
                    to_email=purchase.gift_recipient_value,
                    subject=template['subject'],
                    body_html=template['body_html'],
                )
        except Exception:
            logger.warning('Failed to send gift claim email to recipient', purchase_id=purchase.id, exc_info=True)

    # Buyer backstop: a durable copy of the link to forward, regardless of which
    # channel the recipient used or whether the buyer kept the success tab open.
    if (
        purchase.contact_type == 'email'
        and purchase.contact_value
        and is_email_type_enabled(NotificationType.GUEST_GIFT_LINK_BUYER.value)
    ):
        try:
            # Шаблон guest_gift_link_buyer: сохранённый в редакторе, иначе дефолтный.
            # Раньше текст был зашит здесь на двух языках и без обёртки.
            buyer_context = {
                'claim_url': claim_url,
                'tariff_name': tariff_name,
                'period_days': period_days if period_days is not None else purchase.period_days,
                'cabinet_url': cabinet_base,
            }
            from app.cabinet.services.email_template_overrides import get_rendered_override

            rendered = await get_rendered_override(
                NotificationType.GUEST_GIFT_LINK_BUYER.value, language, buyer_context
            )
            if rendered:
                buyer_template = {'subject': rendered[0], 'body_html': rendered[1]}
            else:
                buyer_template = EmailNotificationTemplates().get_template(
                    NotificationType.GUEST_GIFT_LINK_BUYER, language, buyer_context
                )
            if buyer_template:
                await asyncio.to_thread(
                    email_service.send_email,
                    to_email=purchase.contact_value,
                    subject=buyer_template['subject'],
                    body_html=buyer_template['body_html'],
                )
        except Exception:
            logger.warning('Failed to send gift link to buyer', purchase_id=purchase.id, exc_info=True)


async def _deliver_to_panel(
    db: AsyncSession, purchase: GuestPurchase, subscription: Subscription, user: User, *, reset_traffic: bool
) -> None:
    """Send an already delivered purchase to the panel and keep its links; a failed panel is left to the queue."""
    from app.services.remnawave_retry_queue import deliver_paid_change

    await deliver_paid_change(SubscriptionService(), db, subscription, user, create=True, reset_traffic=reset_traffic)
    await db.refresh(subscription)
    purchase.subscription_url = subscription.subscription_url
    purchase.subscription_crypto_link = subscription.subscription_crypto_link
    await db.commit()
    await db.refresh(purchase, attribute_names=['landing', 'user', 'buyer'])


async def fill_missing_delivery_links(db: AsyncSession, purchase: GuestPurchase) -> None:
    """Copy the links once the queue has created the panel account of a purchase delivered during an outage."""
    if (
        purchase.status != GuestPurchaseStatus.DELIVERED.value
        or purchase.subscription_url
        or purchase.is_gift
        or not purchase.user_id
    ):
        return
    subscription = await db.scalar(
        select(Subscription)
        .where(
            Subscription.user_id == purchase.user_id,
            Subscription.tariff_id == purchase.tariff_id,
            Subscription.is_trial.is_(False),
            Subscription.subscription_url.is_not(None),
        )
        .order_by(Subscription.end_date.desc())
        .limit(1)
    )
    if subscription is None:
        return
    purchase.subscription_url = subscription.subscription_url
    purchase.subscription_crypto_link = subscription.subscription_crypto_link
    await db.commit()


async def activate_purchase(
    db: AsyncSession,
    purchase_token: str,
    *,
    skip_notification: bool = False,
    by_link_only: bool = False,
    owner_user_id: int | None = None,
    target_subscription_id: int | None = None,
    as_copy: bool = False,
    ask_tariff_choice: bool = False,
) -> GuestPurchase:
    """Activate a PENDING_ACTIVATION purchase by replacing or creating a subscription.

    Uses SELECT ... FOR UPDATE to prevent concurrent activation.
    Raises GuestPurchaseError on validation failures.
    Returns the updated purchase (status=DELIVERED).

    Args:
        by_link_only: the caller has only the purchase token (public success page).
            A purchase delivered to an existing account is then refused with
            ``GuestPurchaseLoginRequiredError``: it is activated by the account owner.
        owner_user_id: the signed-in user activating their own purchase; any other
            purchase is reported as not found.

    Multi-tariff, the tariff is already live for the recipient: the person chooses.
    ``target_subscription_id`` — add the days to that live subscription of the
    tariff; ``as_copy`` — activate as one more copy of the tariff. Without a choice
    the old rule applies (the live subscription with the latest end date), unless
    ``ask_tariff_choice`` — then ``TariffChoiceRequiredError`` asks first.
    """
    result = await db.execute(select(GuestPurchase).where(GuestPurchase.token == purchase_token).with_for_update())
    purchase = result.scalars().first()

    if purchase is None:
        raise GuestPurchaseError('Purchase not found', status_code=404)

    if owner_user_id is not None and (purchase.is_gift or purchase.user_id != owner_user_id):
        raise GuestPurchaseError('Purchase not found', status_code=404)

    if by_link_only and is_delivered_to_existing_account(purchase):
        raise GuestPurchaseLoginRequiredError

    # Idempotent: already delivered
    if purchase.status == GuestPurchaseStatus.DELIVERED.value:
        return purchase

    if refuse_if_refunded(purchase):
        await db.commit()
        raise GuestPurchaseRefundedError

    if purchase.status != GuestPurchaseStatus.PENDING_ACTIVATION.value:
        raise GuestPurchaseError('Purchase is not pending activation', status_code=400)

    tariff = await get_tariff_by_id(db, purchase.tariff_id)
    if tariff is None:
        raise GuestPurchaseError('Tariff not found', status_code=500)

    if not purchase.user_id:
        raise GuestPurchaseError('No user linked to purchase', status_code=500)

    user_result = await db.execute(select(User).where(User.id == purchase.user_id))
    user = user_result.scalars().first()
    if user is None:
        raise GuestPurchaseError('User not found', status_code=500)

    await require_tariff_choice(
        db,
        purchase=purchase,
        user_id=user.id,
        target_subscription_id=target_subscription_id,
        as_copy=as_copy,
        ask=ask_tariff_choice,
    )

    # Активация только применяет оплату: пароль, отметку email и вход аккаунту получателя
    # она не выдаёт. Вход в новый аккаунт выдаётся там, где он создан.

    # Resolve notification params before any commit (avoids lazy-loading after commit)
    notification_tariff_name = tariff.name
    notification_language = user.language or 'ru'

    try:
        squads = list(tariff.allowed_squads or [])
        if not squads:
            from app.database.crud.server_squad import get_all_server_squads

            all_servers, _ = await get_all_server_squads(db, available_only=True)
            squads = [s.squad_uuid for s in all_servers if s.squad_uuid]

        copy_key = None
        if settings.is_multi_tariff_enabled() and as_copy:
            from app.database.crud.subscription import (
                TariffCopyLimitError,
                ensure_tariff_copy_allowed,
                new_tariff_copy_key,
            )

            try:
                await ensure_tariff_copy_allowed(db, user.id)
            except TariffCopyLimitError as limit_error:
                raise GuestPurchaseError(limit_error.message, status_code=409) from limit_error
            existing_subscription = None
            copy_key = new_tariff_copy_key()
        elif settings.is_multi_tariff_enabled() and target_subscription_id is not None:
            from app.database.crud.subscription import get_subscription_by_id_for_user

            existing_subscription = await get_subscription_by_id_for_user(db, target_subscription_id, user.id)
            if (
                existing_subscription is None
                or existing_subscription.tariff_id != tariff.id
                or existing_subscription.is_trial
                # Same statuses as the offered list (get_live_subscriptions_by_user_and_tariff).
                or existing_subscription.status not in ALIVE_SUBSCRIPTION_STATUSES
            ):
                raise GuestPurchaseError('Selected subscription is unavailable', status_code=409)
        elif settings.is_multi_tariff_enabled():
            from app.database.crud.subscription import get_subscription_by_user_and_tariff

            existing_subscription = await get_subscription_by_user_and_tariff(
                db, user.id, tariff.id, include_inactive=not purchase.is_gift
            )
        else:
            existing_subscription = await get_subscription_by_user_id(db, user.id)
        is_tariff_renewal = (
            not purchase.is_gift and existing_subscription is not None and existing_subscription.tariff_id == tariff.id
        )
        reset_traffic = False  # New purchases and tariff changes retain their existing policy.
        if is_tariff_renewal:
            reset_traffic = should_reset_traffic_on_tariff_purchase(
                is_tariff_change=False, was_trial=existing_subscription.is_trial, paid_kopeks=purchase.amount_kopeks
            )
        has_time = (
            existing_subscription is not None
            and existing_subscription.end_date is not None
            and (_aware(existing_subscription.end_date) > datetime.now(UTC))
        )
        if existing_subscription is not None and (is_tariff_renewal or has_time):
            subscription = await extend_subscription(
                db,
                existing_subscription,
                purchase.period_days,
                remember_purchase_period=True,
                tariff_id=tariff.id if is_tariff_renewal or not settings.is_multi_tariff_enabled() else None,
                traffic_limit_gb=tariff.traffic_limit_gb,
                device_limit=tariff.device_limit,
                connected_squads=squads,
                paid_traffic_reset=False,
                reset_used_traffic=reset_traffic if is_tariff_renewal else None,
                commit=False,
                paid_period=True,
            )
        elif existing_subscription is not None:
            subscription = await replace_subscription(
                db,
                existing_subscription,
                duration_days=purchase.period_days,
                traffic_limit_gb=tariff.traffic_limit_gb,
                device_limit=tariff.device_limit,
                connected_squads=squads,
                is_trial=False,
                tariff_id=tariff.id,
                update_server_counters=True,
                commit=False,
            )
        else:
            subscription = await create_paid_subscription(
                remember_purchase_period=True,
                db=db,
                user_id=user.id,
                duration_days=purchase.period_days,
                traffic_limit_gb=tariff.traffic_limit_gb,
                device_limit=tariff.device_limit,
                connected_squads=squads,
                tariff_id=tariff.id,
                update_server_counters=True,
                commit=False,
                copy_key=copy_key,
            )

        purchase.status = GuestPurchaseStatus.DELIVERED.value
        purchase.delivered_at = datetime.now(UTC)

        # Single atomic commit: subscription + purchase status + user changes.
        # The panel is asked only afterwards: a failed call rolls the session back,
        # and an uncommitted period would be lost behind a DELIVERED purchase.
        await db.commit()
        await _deliver_to_panel(db, purchase, subscription, user, reset_traffic=reset_traffic)

        # Create transaction so promo group auto-assignment and contest tracking work.
        # Skip for gift recipients — they didn't pay, so their spending shouldn't be inflated.
        if not purchase.is_gift:
            try:
                payment_method_enum = _resolve_payment_method(purchase.payment_method)
                await create_transaction(
                    db=db,
                    user_id=user.id,
                    type=TransactionType.SUBSCRIPTION_PAYMENT,
                    amount_kopeks=purchase.amount_kopeks,
                    description=f'Покупка подписки через лендинг ({notification_tariff_name}, {purchase.period_days} дн.)',
                    payment_method=payment_method_enum,
                    external_id=purchase.payment_id,
                    is_completed=True,
                    # Возврат пришёл раньше активации: доля уже учтена — без комиссии и
                    # билетов за возвращённое.
                    refunded_kopeks=await _locked_refunded_kopeks(db, purchase),
                )
            except Exception:
                logger.exception('Failed to create transaction for activated purchase', purchase_id=purchase.id)
                # Доставка уже закоммичена (db.commit выше). Транзакция — побочный
                # учётный след; при сбое откатываем только её, иначе отравленная
                # сессия сорвёт очистку пароля (db.commit ниже) и уведомления.
                try:
                    await db.rollback()
                except Exception:
                    pass

        if not skip_notification:
            try:
                await send_guest_notification(
                    purchase,
                    is_pending_activation=False,
                    tariff_name=notification_tariff_name,
                    language=notification_language,
                    is_new_account=False,
                )
            except Exception:
                logger.exception('Failed to send delivery notification after activation', purchase_id=purchase.id)

        if purchase.is_gift:
            await notify_admins_about_gift(db, purchase, notification_tariff_name)
        else:
            await _send_admin_notification(purchase, notification_tariff_name, is_pending_activation=False)

        # Clear plaintext password after email delivery
        if purchase.cabinet_password:
            purchase.cabinet_password = None
            await db.commit()

        logger.info(
            'Guest purchase activated',
            purchase_id=purchase.id,
            user_id=user.id,
        )

    except GuestPurchaseError:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception('Failed to activate purchase', purchase_id=purchase.id)
        raise GuestPurchaseError('Activation failed, please try again', status_code=500)

    return purchase


async def retry_stuck_paid_purchases(
    db: AsyncSession,
    stale_minutes: int = 5,
    limit: int = 10,
    max_age_hours: int = 24,
    max_retries: int = 20,
) -> int:
    """Retry fulfillment for purchases stuck in PAID status.

    Finds purchases that have been in PAID status for longer than stale_minutes
    (but not older than max_age_hours, and with retry_count < max_retries) and
    attempts to fulfill them in isolated sessions.

    Purchases exceeding max_retries are marked FAILED and an admin alert is sent.
    Returns the number of successfully retried purchases.
    """
    from app.database.database import AsyncSessionLocal

    cutoff = datetime.now(UTC) - timedelta(minutes=stale_minutes)
    max_age = datetime.now(UTC) - timedelta(hours=max_age_hours)

    # Collect tokens only — each retry gets its own session.
    # NULL paid_at is included via or_() as a safety net for data anomalies.
    # Filter retry_count < max_retries in SQL to avoid wasting LIMIT slots.
    result = await db.execute(
        select(GuestPurchase.token)
        .where(
            GuestPurchase.status == GuestPurchaseStatus.PAID.value,
            GuestPurchase.retry_count < max_retries,
            or_(GuestPurchase.paid_at < cutoff, GuestPurchase.paid_at.is_(None)),
            or_(GuestPurchase.paid_at > max_age, GuestPurchase.paid_at.is_(None)),
            # Exclude ALL gifts — they stay PAID intentionally until claimed via
            # the gift link (the subscription is created at claim time, bound to
            # whoever activates). Retrying would eagerly fulfill a directed gift
            # to a phantom recipient and re-introduce the wrong-recipient binding.
            ~GuestPurchase.is_gift.is_(True),
        )
        .order_by(GuestPurchase.paid_at.asc().nulls_first())
        .limit(limit)
    )
    tokens = result.scalars().all()

    # Separately fail exhausted purchases (retry_count >= max_retries)
    await _fail_exhausted_purchases_batch(db, GuestPurchaseStatus.PAID, max_retries, max_age)

    if not tokens:
        return 0

    retried = 0
    for token in tokens:
        try:
            async with AsyncSessionLocal() as retry_db:
                await _increment_retry_count(retry_db, token)
                await fulfill_purchase(retry_db, token)
                retried += 1
                logger.info('Retried stuck purchase successfully', token_length=len(token))
        except Exception:
            logger.exception('Failed to retry stuck purchase', token_length=len(token))

    return retried


async def retry_stuck_pending_activation(
    db: AsyncSession,
    stale_minutes: int = 10,
    limit: int = 10,
    max_age_hours: int = 24,
    max_retries: int = 20,
) -> int:
    """Retry activation for purchases stuck in PENDING_ACTIVATION status.

    This handles the case where activate_purchase() failed after the status
    was already transitioned to PENDING_ACTIVATION (e.g., Remnawave panel was
    temporarily down). Each retry runs in an isolated session.

    Purchases exceeding max_retries are marked FAILED and an admin alert is sent.
    """
    from app.database.database import AsyncSessionLocal

    cutoff = datetime.now(UTC) - timedelta(minutes=stale_minutes)
    max_age = datetime.now(UTC) - timedelta(hours=max_age_hours)

    result = await db.execute(
        select(GuestPurchase.token)
        .where(
            GuestPurchase.status == GuestPurchaseStatus.PENDING_ACTIVATION.value,
            GuestPurchase.retry_count < max_retries,
            or_(GuestPurchase.paid_at < cutoff, GuestPurchase.paid_at.is_(None)),
            or_(GuestPurchase.paid_at > max_age, GuestPurchase.paid_at.is_(None)),
            GuestPurchase.user_id.isnot(None),
            # Покупку на существующий аккаунт активирует его владелец после входа:
            # она ждёт его, а не повтор по таймеру.
            or_(
                GuestPurchase.recipient_warning.is_(None),
                GuestPurchase.recipient_warning != EXISTING_ACCOUNT_WARNING,
            ),
        )
        .order_by(GuestPurchase.paid_at.asc().nulls_first())
        .limit(limit)
    )
    tokens = result.scalars().all()

    # Separately fail exhausted purchases (retry_count >= max_retries)
    await _fail_exhausted_purchases_batch(db, GuestPurchaseStatus.PENDING_ACTIVATION, max_retries, max_age)

    if not tokens:
        return 0

    retried = 0
    for token in tokens:
        try:
            async with AsyncSessionLocal() as retry_db:
                if await _awaits_tariff_choice(retry_db, token):
                    # Multi-tariff: the recipient decides between extending and a copy;
                    # the purchase is waiting for that answer, not stuck. No retry_count
                    # bump, otherwise it would end up FAILED.
                    logger.info('Pending activation awaits a tariff choice, skipped', token_length=len(token))
                    continue
                await _increment_retry_count(retry_db, token)
                await activate_purchase(retry_db, token)
                retried += 1
                logger.info('Retried stuck pending_activation successfully', token_length=len(token))
        except GuestPurchaseRefundedError:
            # Возвращена целиком: покупка закрыта (FAILED) и из очереди вышла — это не сбой.
            logger.info('Pending activation refunded, closed', token_length=len(token))
        except Exception:
            logger.exception('Failed to retry stuck pending_activation', token_length=len(token))

    return retried


async def _awaits_tariff_choice(db: AsyncSession, purchase_token: str) -> bool:
    """Whether a pending activation would ask the recipient first (see ``require_tariff_choice``)."""
    result = await db.execute(select(GuestPurchase).where(GuestPurchase.token == purchase_token))
    purchase = result.scalars().first()
    if purchase is None:
        return False
    awaiting = bool(await _live_subscriptions_awaiting_choice(db, purchase, purchase.user_id))
    await db.rollback()
    return awaiting


async def _increment_retry_count(db: AsyncSession, purchase_token: str) -> None:
    """Atomically increment retry_count via UPDATE statement (no SELECT, no identity map pollution)."""
    await db.execute(
        update(GuestPurchase)
        .where(GuestPurchase.token == purchase_token)
        .values(retry_count=GuestPurchase.retry_count + 1)
    )
    await db.commit()


async def _fail_exhausted_purchases_batch(
    db: AsyncSession,
    status: GuestPurchaseStatus,
    max_retries: int,
    max_age: datetime,
) -> None:
    """Find and mark exhausted purchases as FAILED, then send admin alerts."""
    from app.database.crud.landing import update_purchase_status
    from app.database.database import AsyncSessionLocal

    result = await db.execute(
        select(GuestPurchase.token, GuestPurchase.retry_count)
        .where(
            GuestPurchase.status == status.value,
            GuestPurchase.retry_count >= max_retries,
            or_(GuestPurchase.paid_at > max_age, GuestPurchase.paid_at.is_(None)),
        )
        .limit(10)
    )
    exhausted = result.all()

    for token, retry_count in exhausted:
        # Collect alert data before closing the session
        alert_data: dict | None = None
        try:
            async with AsyncSessionLocal() as fail_db:
                row = await fail_db.execute(select(GuestPurchase).where(GuestPurchase.token == token).with_for_update())
                purchase = row.scalars().first()
                if purchase and purchase.status not in (
                    GuestPurchaseStatus.DELIVERED.value,
                    GuestPurchaseStatus.FAILED.value,
                ):
                    # Capture alert data before commit expires attributes
                    alert_data = {
                        'id': purchase.id,
                        'token': purchase.token,
                        'amount_kopeks': purchase.amount_kopeks,
                        'payment_method': purchase.payment_method,
                        'payment_id': purchase.payment_id,
                        'contact_type': purchase.contact_type,
                        'contact_value': purchase.contact_value,
                        'created_at': purchase.created_at,
                    }
                    await update_purchase_status(fail_db, token, GuestPurchaseStatus.FAILED)
                    logger.error(
                        'Purchase exceeded max retries — marked FAILED',
                        purchase_id=purchase.id,
                        retry_count=retry_count,
                        phase=status.value,
                    )
        except Exception:
            logger.exception('Failed to mark exhausted purchase as FAILED', token_length=len(token))

        # Send alert OUTSIDE the session (no row lock held)
        if alert_data:
            await _send_stuck_purchase_alert(alert_data, retry_count, status.value)


async def _send_stuck_purchase_alert(data: dict, retry_count: int, phase: str) -> None:
    """Send admin notification about a purchase that exhausted all retries.

    Accepts a plain dict (not ORM object) so it can be called after the session is closed.
    """
    if not getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False) or not settings.BOT_TOKEN:
        return
    try:
        import html as html_mod

        from app.bot_factory import create_bot
        from app.services.admin_notification_service import AdminNotificationService, NotificationCategory

        amount_rub = data['amount_kopeks'] / 100
        contact_value = html_mod.escape(str(data.get('contact_value', '?')))
        contact_type = html_mod.escape(str(data.get('contact_type', '?')))
        text = (
            f'<b>STUCK PURCHASE — retries exhausted</b>\n\n'
            f'Token: <code>{data["token"][:8]}...</code>\n'
            f'Status: <code>{phase}</code> → <code>FAILED</code>\n'
            f'Retries: <b>{retry_count}</b>\n'
            f'Amount: <b>{amount_rub:.0f} ₽</b>\n'
            f'Payment: <code>{html_mod.escape(str(data.get("payment_method") or "?"))}</code>\n'
            f'Payment ID: <code>{html_mod.escape(str(data.get("payment_id") or "?"))}</code>\n'
            f'Contact: {contact_type}: <code>{contact_value}</code>\n'
            f'Created: {data["created_at"]:%Y-%m-%d %H:%M UTC}\n\n'
            f'Requires manual investigation.'
        )

        async with create_bot() as bot:
            service = AdminNotificationService(bot)
            await service.send_admin_notification(text, category=NotificationCategory.ERRORS)
    except Exception:
        logger.warning('Failed to send stuck purchase admin alert', purchase_id=data.get('id'), exc_info=True)


async def _send_amount_mismatch_alert(
    purchase: GuestPurchase,
    provider_amount_kopeks: int,
    provider_payment_id: str,
    payment_method: str | None,
) -> None:
    """Send admin alert when recovery detects an amount mismatch (possible fraud or bug)."""
    if not getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False) or not settings.BOT_TOKEN:
        return
    try:
        import html as html_mod

        from app.bot_factory import create_bot
        from app.services.admin_notification_service import AdminNotificationService, NotificationCategory

        text = (
            f'<b>AMOUNT MISMATCH — purchase marked FAILED</b>\n\n'
            f'Token: <code>{purchase.token[:8]}...</code>\n'
            f'Expected: <b>{purchase.amount_kopeks / 100:.0f} ₽</b>\n'
            f'Provider: <b>{provider_amount_kopeks / 100:.0f} ₽</b>\n'
            f'Payment: <code>{html_mod.escape(str(payment_method or "?"))}</code>\n'
            f'Payment ID: <code>{html_mod.escape(str(provider_payment_id))}</code>\n'
            f'Contact: {html_mod.escape(str(purchase.contact_type))}: '
            f'<code>{html_mod.escape(str(purchase.contact_value))}</code>\n\n'
            f'Requires manual investigation.'
        )

        async with create_bot() as bot:
            service = AdminNotificationService(bot)
            await service.send_admin_notification(text, category=NotificationCategory.ERRORS)
    except Exception:
        logger.warning('Failed to send amount mismatch alert', purchase_id=purchase.id, exc_info=True)


async def recover_stuck_pending_purchases(
    db: AsyncSession,
    stale_minutes: int = 10,
    limit: int = 10,
    max_age_hours: int = 24,
) -> int:
    """Recover purchases stuck in PENDING by checking provider payment status.

    Queries all payment provider tables (YooKassa, Heleket, CryptoBot, etc.)
    for succeeded payments matching the purchase_token. If a provider payment
    is confirmed but the GuestPurchase is still PENDING (webhook was lost or
    processing failed), marks the purchase as PAID so retry_stuck_paid_purchases
    can fulfill it. Includes amount verification.

    Returns the number of recovered purchases.
    """
    from app.database.database import AsyncSessionLocal

    cutoff = datetime.now(UTC) - timedelta(minutes=stale_minutes)
    max_age = datetime.now(UTC) - timedelta(hours=max_age_hours)

    # Find PENDING purchases older than stale_minutes but younger than max_age_hours
    result = await db.execute(
        select(GuestPurchase.token, GuestPurchase.payment_method)
        .where(
            GuestPurchase.status == GuestPurchaseStatus.PENDING.value,
            GuestPurchase.created_at < cutoff,
            GuestPurchase.created_at > max_age,
        )
        .order_by(GuestPurchase.created_at.asc())
        .limit(limit)
    )
    pending_purchases = result.all()

    if not pending_purchases:
        return 0

    recovered = 0
    for token, payment_method in pending_purchases:
        try:
            async with AsyncSessionLocal() as recover_db:
                paid = await _check_and_recover_pending_purchase(recover_db, token, payment_method)
                if paid:
                    recovered += 1
        except Exception:
            logger.exception('Failed to recover pending purchase', token_length=len(token))

    return recovered


async def _find_succeeded_provider_payment(
    db: AsyncSession,
    base_method: str,
    purchase_token: str,
) -> tuple[str, int | None] | None:
    """Query provider payment tables for a succeeded payment matching purchase_token.

    Returns ``(provider_payment_id, amount_kopeks)`` or ``None``.
    ``amount_kopeks`` is ``None`` when the amount check should be skipped
    (e.g., CryptoBot where USD→RUB conversion introduces imprecision).
    """
    from sqlalchemy import case, cast
    from sqlalchemy.types import JSON as SA_JSON

    from app.database.models import (
        AnorePayment,
        CisPayPayment,
        CloudPaymentsPayment,
        CryptoBotPayment,
        FreekassaPayment,
        HeleketPayment,
        KassaAiPayment,
        MulenPayPayment,
        Pal24Payment,
        PayHotPayment,
        PlategaPayment,
        RioPayPayment,
        SeverPayPayment,
        WataPayment,
        YooKassaPayment,
    )

    # --- CryptoBot: special case — payload field (text JSON), skip amount check ---
    if base_method == 'cryptobot':
        # `CAST(payload AS json)` в WHERE небезопасен: Postgres не гарантирует
        # порядок вычисления предикатов и может выполнить каст на не-JSON payload
        # (например 'balance_2_10000' от пополнения баланса) ДО фильтра LIKE '{%',
        # что роняет запрос с "invalid input syntax for type json" (Telegram-баг
        # #607443). CASE гарантирует короткое замыкание — каст только для JSON-строк.
        purchase_token_expr = case(
            (
                CryptoBotPayment.payload.like('{%'),
                cast(CryptoBotPayment.payload, SA_JSON)['purchase_token'].as_string(),
            ),
            else_=None,
        )
        result = await db.execute(
            select(CryptoBotPayment).where(
                CryptoBotPayment.status == 'paid',
                CryptoBotPayment.payload.like('{%'),
                purchase_token_expr == purchase_token,
            )
        )
        p = result.scalars().first()
        return (p.invoice_id, None) if p else None

    # --- All other providers: metadata_json['purchase_token'] + is_paid/status filters ---
    model = None
    payment_id_attr: str = ''
    extra_conditions: list = []

    if base_method.startswith('yookassa'):
        model = YooKassaPayment
        payment_id_attr = 'yookassa_payment_id'
        extra_conditions = [YooKassaPayment.status == 'succeeded', YooKassaPayment.is_paid.is_(True)]
    elif base_method == 'heleket':
        model = HeleketPayment
        payment_id_attr = 'uuid'
        extra_conditions = [HeleketPayment.status.in_(['paid', 'paid_over'])]
    elif base_method == 'mulenpay':
        model = MulenPayPayment
        payment_id_attr = 'uuid'
        extra_conditions = [MulenPayPayment.is_paid.is_(True)]
    elif base_method == 'pal24':
        model = Pal24Payment
        payment_id_attr = 'bill_id'
        extra_conditions = [Pal24Payment.is_paid.is_(True)]
    elif base_method == 'cispay':
        model = CisPayPayment
        payment_id_attr = 'order_id'
        extra_conditions = [CisPayPayment.is_paid.is_(True), CisPayPayment.is_sandbox.is_(False)]
    elif base_method == 'anore':
        model = AnorePayment
        # Guest creation and callbacks identify Anore purchases by local order.
        payment_id_attr = 'order_id'
        extra_conditions = [
            AnorePayment.is_paid.is_(True),
            AnorePayment.is_test.is_(False),
            AnorePayment.anore_payment_id.is_not(None),
        ]

    elif base_method == 'payhot':
        model = PayHotPayment
        # Guest creation and callbacks identify PayHot purchases by local order.
        payment_id_attr = 'order_id'
        extra_conditions = [
            PayHotPayment.is_paid.is_(True),
            PayHotPayment.payhot_payment_id.is_not(None),
        ]
    elif base_method == 'wata':
        model = WataPayment
        payment_id_attr = 'payment_link_id'
        extra_conditions = [WataPayment.is_paid.is_(True)]
    elif base_method == 'platega':
        model = PlategaPayment
        payment_id_attr = 'platega_transaction_id'
        extra_conditions = [PlategaPayment.is_paid.is_(True)]
    elif base_method == 'cloudpayments':
        model = CloudPaymentsPayment
        payment_id_attr = 'invoice_id'
        extra_conditions = [CloudPaymentsPayment.status == 'completed', CloudPaymentsPayment.is_paid.is_(True)]
    elif base_method == 'freekassa':
        model = FreekassaPayment
        payment_id_attr = 'order_id'
        extra_conditions = [FreekassaPayment.status == 'success', FreekassaPayment.is_paid.is_(True)]
    elif base_method == 'kassa_ai':
        model = KassaAiPayment
        payment_id_attr = 'order_id'
        extra_conditions = [KassaAiPayment.status == 'success', KassaAiPayment.is_paid.is_(True)]
    elif base_method == 'riopay':
        model = RioPayPayment
        payment_id_attr = 'order_id'
        extra_conditions = [RioPayPayment.status == 'success', RioPayPayment.is_paid.is_(True)]
    elif base_method == 'severpay':
        model = SeverPayPayment
        payment_id_attr = 'order_id'
        extra_conditions = [SeverPayPayment.status == 'success', SeverPayPayment.is_paid.is_(True)]

    if model is None:
        return None

    result = await db.execute(
        select(model).where(
            model.metadata_json['purchase_token'].as_string() == purchase_token,
            *extra_conditions,
        )
    )
    p = result.scalars().first()
    if p is None:
        return None

    payment_id = str(getattr(p, payment_id_attr))
    # amount_kopeks: Integer column for most providers, @property for Heleket
    amount = getattr(p, 'amount_kopeks', None)
    return (payment_id, amount)


async def _check_and_recover_pending_purchase(
    db: AsyncSession,
    purchase_token: str,
    payment_method: str | None,
) -> bool:
    """Check if a PENDING purchase has a succeeded payment and transition to PAID.

    Uses SELECT ... FOR UPDATE on the GuestPurchase row to prevent concurrent
    webhook processing from racing with the recovery.
    Verifies amount match between provider payment and guest purchase.
    """
    from app.database.crud.landing import update_purchase_status

    # Lock the row to prevent TOCTOU race with concurrent webhook processing
    result = await db.execute(select(GuestPurchase).where(GuestPurchase.token == purchase_token).with_for_update())
    purchase = result.scalars().first()
    if purchase is None or purchase.status != GuestPurchaseStatus.PENDING.value:
        return False

    # Resolve base method: 'yookassa_sbp' → 'yookassa', 'kassa_ai' stays 'kassa_ai'
    base_method = _resolve_base_payment_method(payment_method)

    match = await _find_succeeded_provider_payment(db, base_method, purchase_token)
    if match is None:
        # Это нормальный путь — гость нажал «Оплатить», но ещё не завершил оплату
        # у провайдера. Polling задача проверяет каждые N секунд для каждой PENDING
        # покупки, поэтому раньше этот debug-лог спамил в LOG_LEVEL=DEBUG режиме
        # без полезной diagnostic info. Реальные ошибки (amount mismatch и т.д.)
        # логируются на уровне ERROR ниже.
        return False

    provider_payment_id, provider_amount_kopeks = match

    # Amount verification (skip when provider_amount_kopeks is None, e.g., crypto)
    if provider_amount_kopeks is not None and provider_amount_kopeks != purchase.amount_kopeks:
        logger.error(
            'Amount mismatch during PENDING recovery — skipping',
            purchase_id=purchase.id,
            provider_amount=provider_amount_kopeks,
            purchase_amount=purchase.amount_kopeks,
            payment_method=payment_method,
        )
        # Mark FAILED to prevent repeated mismatch logs every cycle
        from app.database.crud.landing import update_purchase_status as _update_status

        await _update_status(db, purchase_token, GuestPurchaseStatus.FAILED)
        await _send_amount_mismatch_alert(purchase, provider_amount_kopeks, provider_payment_id, payment_method)
        return False

    # Transition PENDING → PAID for retry_stuck_paid_purchases to handle
    await update_purchase_status(
        db,
        purchase_token,
        GuestPurchaseStatus.PAID,
        payment_id=provider_payment_id,
        paid_at=datetime.now(UTC),
    )
    logger.info(
        'Recovered stuck PENDING purchase → PAID',
        purchase_id=purchase.id,
        payment_method=payment_method,
        provider_payment_id=provider_payment_id,
    )
    return True
