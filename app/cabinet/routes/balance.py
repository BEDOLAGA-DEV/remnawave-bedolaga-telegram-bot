"""Balance and payment routes for cabinet."""

import math
import time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from uuid import NAMESPACE_URL, uuid5

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot_factory import create_bot
from app.config import settings
from app.database.crud.saved_payment_method import (
    deactivate_payment_method,
    get_active_payment_methods_by_user,
)
from app.database.crud.user import get_user_by_id
from app.database.models import PaymentMethod, Transaction, User
from app.localization.texts import get_texts
from app.services.payment_method_config_service import get_enabled_methods_for_user
from app.services.payment_service import PaymentService
from app.services.payment_verification_service import (
    SUPPORTED_MANUAL_CHECK_METHODS,
    PendingPayment,
    get_payment_record,
    list_recent_pending_payments,
    method_display_name,
    run_manual_check,
)
from app.utils.currency_converter import currency_converter

from ..dependencies import get_cabinet_db, get_current_cabinet_user
from ..schemas.balance import (
    BalanceResponse,
    ManualCheckResponse,
    PaymentMethodResponse,
    PendingPaymentListResponse,
    PendingPaymentResponse,
    SavedCardResponse,
    SavedCardsListResponse,
    SavedCardTopUpRequest,
    StarsInvoiceRequest,
    StarsInvoiceResponse,
    TopUpRequest,
    TopUpResponse,
    TransactionListResponse,
    TransactionResponse,
)


logger = structlog.get_logger(__name__)

router = APIRouter(prefix='/balance', tags=['Cabinet Balance'])


@router.get('', response_model=BalanceResponse)
async def get_balance(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get current user's balance."""
    # Reload user from current session to get fresh data
    # (user object is from different session in get_current_cabinet_user)
    fresh_user = await get_user_by_id(db, user.id)
    if not fresh_user:
        raise HTTPException(status_code=404, detail='User not found')

    return BalanceResponse(
        balance_kopeks=fresh_user.balance_kopeks,
        balance_rubles=fresh_user.balance_kopeks / 100,
    )


@router.get('/transactions', response_model=TransactionListResponse)
async def get_transactions(
    page: int = Query(1, ge=1, description='Page number'),
    per_page: int = Query(20, ge=1, le=100, description='Items per page'),
    type: str | None = Query(None, description='Filter by transaction type'),
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get transaction history."""
    # Base query
    query = select(Transaction).where(Transaction.user_id == user.id)

    # Filter by type
    if type:
        query = query.where(Transaction.type == type)

    # Get total count
    count_query = select(func.count()).select_from(Transaction).where(Transaction.user_id == user.id)
    if type:
        count_query = count_query.where(Transaction.type == type)

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # Paginate
    offset = (page - 1) * per_page
    query = query.order_by(desc(Transaction.created_at)).offset(offset).limit(per_page)

    result = await db.execute(query)
    transactions = result.scalars().all()

    items = []
    for t in transactions:
        # Determine sign based on transaction type
        # Credits (positive): DEPOSIT, REFERRAL_REWARD, REFUND, POLL_REWARD
        # Debits (negative): SUBSCRIPTION_PAYMENT, WITHDRAWAL, GIFT_PAYMENT
        # Negative amount of a credit type is a debit too (commission reversal, provider refund).
        is_debit = t.type in ['subscription_payment', 'withdrawal', 'gift_payment'] or t.amount_kopeks < 0
        amount_kopeks = -abs(t.amount_kopeks) if is_debit else abs(t.amount_kopeks)

        items.append(
            TransactionResponse(
                id=t.id,
                type=t.type,
                amount_kopeks=amount_kopeks,
                amount_rubles=amount_kopeks / 100,
                description=t.description,
                payment_method=t.payment_method,
                is_completed=t.is_completed,
                created_at=t.created_at,
                completed_at=t.completed_at,
            )
        )

    pages = math.ceil(total / per_page) if total > 0 else 1

    return TransactionListResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        pages=pages,
    )


@router.get('/payment-methods', response_model=list[PaymentMethodResponse])
async def get_payment_methods(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get available payment methods for the current user.

    Uses PaymentMethodConfig from database for:
    - Sort order (sort_order)
    - Enabled/disabled status (is_enabled)
    - Display names (display_name with fallback to env)
    - Min/max amounts (with fallback to env defaults)
    - Sub-options filtering (sub_options)
    - User filters (user_type_filter, first_topup_filter, promo_group_filter)
    """
    # Check if this is user's first topup
    from sqlalchemy import exists

    has_completed_topup = await db.execute(
        select(
            exists().where(
                Transaction.user_id == user.id,
                Transaction.type == 'deposit',
                Transaction.is_completed == True,
            )
        )
    )
    is_first_topup = not has_completed_topup.scalar()

    # Get enabled methods from database config
    enabled_methods = await get_enabled_methods_for_user(db, user=user, is_first_topup=is_first_topup)

    # Build response with additional options formatting
    methods = []
    for method_data in enabled_methods:
        method_id = method_data['id']

        # Format options with descriptions for specific methods
        options = method_data.get('options')
        if options:
            formatted_options = []
            for opt in options:
                opt_id = opt['id']
                opt_name = opt.get('name', opt_id)
                description = ''

                # Add descriptions based on method and option
                if method_id in ('yookassa', 'pal24', 'cloudpayments', 'freekassa'):
                    if opt_id == 'card':
                        opt_name = f'💳 {opt_name}'
                        description = 'Банковская карта'
                    elif opt_id == 'sbp':
                        opt_name = f'🏦 {opt_name}'
                        description = 'Система быстрых платежей'
                elif method_id == 'platega':
                    # Platega options already have descriptions from config
                    definitions = settings.get_platega_method_definitions()
                    info = definitions.get(int(opt_id), {}) if opt_id.isdigit() else {}
                    description = info.get('description') or info.get('name') or ''
                elif method_id == 'cashera':
                    description = settings.get_cashera_method_display_name(opt_id)

                formatted_options.append(
                    {
                        'id': opt_id,
                        'name': opt_name,
                        'description': description,
                    }
                )
            if (
                method_id == 'yookassa'
                and settings.YOOKASSA_RECURRENT_ENABLED
                and any(opt['id'] in ('card', 'sbp') for opt in formatted_options)
            ):
                formatted_options.append({'id': 'link_method', 'name': 'Оплатить и привязать способ'})
            options = formatted_options or None

        methods.append(
            PaymentMethodResponse(
                id=method_id,
                name=method_data['name'],
                description=method_data.get('description'),
                min_amount_kopeks=method_data['min_amount_kopeks'],
                max_amount_kopeks=method_data['max_amount_kopeks'],
                is_available=True,
                options=options,
                quick_amounts=method_data.get('quick_amounts') or [],
                open_url_direct=bool(method_data.get('open_url_direct', False)),
            )
        )

    return methods


@router.post('/stars-invoice', response_model=StarsInvoiceResponse)
async def create_stars_invoice(
    request: StarsInvoiceRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Создать Telegram Stars invoice для пополнения баланса.
    Используется в Telegram Mini App для прямой оплаты Stars.
    """
    if not settings.TELEGRAM_STARS_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Telegram Stars payments are not enabled',
        )

    # Validate amount
    if request.amount_kopeks < 100:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Minimum amount is 1.00 RUB',
        )

    if request.amount_kopeks > 1000000:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Maximum amount is 10,000.00 RUB',
        )

    # Calculate Stars amount and normalize kopeks to match exact star value
    try:
        amount_rubles = request.amount_kopeks / 100
        stars_amount = settings.rubles_to_stars(amount_rubles)

        if stars_amount <= 0:
            stars_amount = 1

        # Normalize kopeks so credited amount = stars * rate (no rounding mismatch)
        normalized_kopeks = round(stars_amount * settings.get_stars_rate() * 100)
    except Exception as e:
        logger.error('Error calculating Stars amount', error=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to calculate Stars amount',
        )

    # Create payload for tracking payment
    payload = f'balance_topup_{user.id}_{normalized_kopeks}_{int(time.time())}'

    # Create invoice through Telegram Bot API
    try:
        from aiogram.exceptions import TelegramAPIError
        from aiogram.types import LabeledPrice

        async with create_bot() as bot:
            texts = get_texts(getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE)
            invoice_url = await bot.create_invoice_link(
                title=texts.t('STARS_INVOICE_TITLE'),
                description=texts.t('STARS_BALANCE_DESCRIPTION').format(
                    amount=normalized_kopeks / 100, stars=stars_amount
                ),
                payload=payload,
                provider_token='',
                currency='XTR',
                prices=[LabeledPrice(label=texts.t('STARS_BALANCE_LABEL'), amount=stars_amount)],
            )

        logger.info(
            'Created Stars invoice for balance top-up: user=, amount= kopeks, stars',
            user_id=user.id,
            amount_kopeks=request.amount_kopeks,
            stars_amount=stars_amount,
        )

        return StarsInvoiceResponse(
            invoice_url=invoice_url,
            stars_amount=stars_amount,
            amount_kopeks=normalized_kopeks,
        )

    except TelegramAPIError as e:
        logger.error('Error creating Stars invoice', error=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to create Stars invoice',
        )


@router.post('/topup/saved-card', response_model=TopUpResponse)
async def create_saved_card_topup(
    request: SavedCardTopUpRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    # A cached frontend must receive a 404 after a server rollback, rather than
    # having an older /topup handler interpret this request as a new-card checkout.
    return await create_topup(request, user, db)


@router.post('/topup', response_model=TopUpResponse)
async def create_topup(
    request: TopUpRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Create payment for balance top-up."""
    if getattr(user, 'restriction_topup', False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Balance top-up is restricted for this account',
        )

    # Validate payment method
    methods = await get_payment_methods(user=user, db=db)
    method = next((m for m in methods if m.id == request.payment_method), None)

    if not method or not method.is_available:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid or unavailable payment method',
        )

    # Validate amount
    if request.amount_kopeks < method.min_amount_kopeks:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Minimum amount is {method.min_amount_kopeks / 100:.2f} RUB',
        )

    if request.amount_kopeks > method.max_amount_kopeks:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Maximum amount is {method.max_amount_kopeks / 100:.2f} RUB',
        )

    amount_rubles = request.amount_kopeks / 100
    payment_url = None
    payment_id = None
    qr_payload: str | None = None
    cabinet_return_url = f'{settings.CABINET_URL.rstrip("/")}/balance/top-up/result?method={request.payment_method}'
    cabinet_success_url = f'{cabinet_return_url}&status=success'
    cabinet_failed_url = f'{cabinet_return_url}&status=failed'

    try:
        if request.payment_method == 'yookassa':
            payment_service = PaymentService()
            yookassa_metadata = {
                'user_telegram_id': str(user.telegram_id) if user.telegram_id else '',
                'user_username': user.username or '',
                'purpose': 'balance_topup',
                'source': 'cabinet',
            }

            # Use payment_option to select card or sbp (default: card)
            option = (request.payment_option or '').strip().lower()
            # Use description with telegram_id for tax receipts
            description = settings.get_balance_payment_description(
                request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
            )
            # The receipt goes only to an address the user has proven; otherwise
            # YOOKASSA_DEFAULT_RECEIPT_EMAIL applies, as for the other YooKassa options.
            receipt_email = user.email if user.email and getattr(user, 'email_verified', False) else None
            if option == 'saved_card':
                if not settings.YOOKASSA_RECURRENT_ENABLED:
                    raise HTTPException(status_code=400, detail='Saved payments are unavailable')
                saved_methods = await get_active_payment_methods_by_user(db, user.id)
                card = next((item for item in saved_methods if item.id == request.saved_card_id), None)
                if card is None or card.method_type not in {
                    'bank_card',
                    'sbp',
                    'sberbank',
                    'alfa_pay',
                    'tinkoff_bank',
                    'yoo_money',
                }:
                    raise HTTPException(status_code=404, detail='Saved method is unavailable')
                required_option = 'sbp' if card.method_type == 'sbp' else 'card'
                if not any(item['id'] == required_option for item in (method.options or [])):
                    raise HTTPException(status_code=400, detail='Saved payment method is disabled')
                # The provider deduplicates concurrent requests and ambiguous network retries.
                # The key covers the method and the amount, so one checkout_id cannot charge
                # a different sum or card under an earlier request's key.
                key = uuid5(
                    NAMESPACE_URL,
                    f'bedolaga:balance:{user.id}:{card.id}:{request.amount_kopeks}:{request.checkout_id}',
                )
                result = await payment_service.create_yookassa_payment(
                    db=db,
                    user_id=user.id,
                    amount_kopeks=request.amount_kopeks,
                    description=description,
                    receipt_email=receipt_email,
                    metadata=yookassa_metadata,
                    saved_method_id=card.yookassa_payment_method_id,
                    idempotence_key=str(key),
                )
            elif option == 'link_method':
                # Only an explicit link request forces saving; plain card/SBP keep
                # YOOKASSA_RECURRENT_REQUIRED semantics (the YooKassa checkbox).
                allowed = {item['id'] for item in method.options or []}
                if not settings.YOOKASSA_RECURRENT_ENABLED or 'link_method' not in allowed:
                    raise HTTPException(status_code=400, detail='Payment method linking is unavailable')
                # With both channels enabled the hosted page lists the merchant's eligible methods.
                link_type = None
                if 'card' not in allowed:
                    link_type = 'sbp'
                elif 'sbp' not in allowed:
                    link_type = 'bank_card'
                result = await payment_service.create_yookassa_payment(
                    db=db,
                    user_id=user.id,
                    amount_kopeks=request.amount_kopeks,
                    description=description,
                    receipt_email=receipt_email,
                    metadata=yookassa_metadata,
                    return_url=cabinet_return_url,
                    save_method=True,
                    link_type=link_type,
                )
            elif option == 'sbp':
                result = await payment_service.create_yookassa_sbp_payment(
                    db=db,
                    user_id=user.id,
                    amount_kopeks=request.amount_kopeks,
                    description=description,
                    metadata=yookassa_metadata,
                    return_url=cabinet_return_url,
                )
            else:
                result = await payment_service.create_yookassa_payment(
                    db=db,
                    user_id=user.id,
                    amount_kopeks=request.amount_kopeks,
                    description=description,
                    metadata=yookassa_metadata,
                    return_url=cabinet_return_url,
                )

            if result:
                payment_url = result.get('confirmation_url')
                if option == 'saved_card' and not payment_url:
                    payment_url = cabinet_return_url
                payment_id = str(result.get('local_payment_id') or result.get('yookassa_payment_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create YooKassa payment',
                )

        elif request.payment_method == 'cryptobot':
            if not settings.is_cryptobot_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='CryptoBot payment method is unavailable',
                )

            try:
                rate = await currency_converter.get_usd_to_rub_rate()
            except Exception:
                rate = 0.0
            if not rate or rate <= 0:
                rate = 95.0

            try:
                amount_usd = float(
                    (Decimal(request.amount_kopeks) / Decimal(100) / Decimal(str(rate))).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP
                    )
                )
            except (InvalidOperation, ValueError):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Unable to convert amount to USD',
                )

            payment_service = PaymentService()
            result = await payment_service.create_cryptobot_payment(
                db=db,
                user_id=user.id,
                amount_usd=amount_usd,
                asset=settings.CRYPTOBOT_DEFAULT_ASSET,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                payload=f'cabinet_topup_{user.id}_{request.amount_kopeks}',
            )
            if result:
                payment_url = (
                    result.get('bot_invoice_url')
                    or result.get('mini_app_invoice_url')
                    or result.get('web_app_invoice_url')
                )
                payment_id = result.get('invoice_id') or str(result.get('local_payment_id', 'pending'))
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create CryptoBot invoice',
                )

        elif request.payment_method == 'telegram_stars':
            # Telegram Stars payments require bot interaction
            bot_username = settings.get_bot_username() or 'bot'
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f'Telegram Stars payments are only available through the bot. Please use @{bot_username}',
            )

        elif request.payment_method == 'platega':
            if not settings.is_platega_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Platega payment method is unavailable',
                )

            active_methods = settings.get_platega_active_methods()
            if not active_methods:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='No Platega payment methods configured',
                )

            # Use payment_option if provided, otherwise use first active method
            method_option = request.payment_option or str(active_methods[0])
            try:
                method_code = int(str(method_option).strip())
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Invalid Platega payment option',
                )

            if method_code not in active_methods:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Selected Platega method is unavailable',
                )

            payment_service = PaymentService()
            result = await payment_service.create_platega_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_code=method_code,
                return_url=cabinet_success_url,
                failed_url=cabinet_failed_url,
            )

            if result and result.get('redirect_url'):
                payment_url = result.get('redirect_url')
                payment_id = result.get('transaction_id') or str(result.get('local_payment_id', 'pending'))
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Platega payment',
                )

        elif request.payment_method == 'heleket':
            if not settings.is_heleket_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Heleket payment method is unavailable',
                )

            payment_service = PaymentService()
            result = await payment_service.create_heleket_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                return_url=cabinet_return_url,
                success_url=cabinet_success_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('uuid') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Heleket payment',
                )

        elif request.payment_method == 'mulenpay':
            if not settings.is_mulenpay_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='MulenPay payment method is unavailable',
                )

            payment_service = PaymentService()
            result = await payment_service.create_mulenpay_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('mulen_payment_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create MulenPay payment',
                )

        elif request.payment_method == 'pal24':
            if not settings.is_pal24_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='PAL24 payment method is unavailable',
                )

            # Use payment_option to select card or sbp (default: sbp)
            option = (request.payment_option or '').strip().lower()
            if option not in {'card', 'sbp'}:
                option = 'sbp'

            payment_service = PaymentService()
            result = await payment_service.create_pal24_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method=option,
            )

            if result:
                # Select appropriate URL based on payment option
                preferred_urls = []
                if option == 'sbp':
                    preferred_urls.append(result.get('sbp_url') or result.get('transfer_url'))
                elif option == 'card':
                    preferred_urls.append(result.get('card_url'))
                preferred_urls.extend(
                    [
                        result.get('link_url'),
                        result.get('link_page_url'),
                        result.get('payment_url'),
                        result.get('transfer_url'),
                    ]
                )
                payment_url = next((url for url in preferred_urls if url), None)
                payment_id = str(result.get('local_payment_id') or result.get('bill_id') or 'pending')

            if not payment_url:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create PAL24 payment',
                )

        elif request.payment_method == 'wata':
            if not settings.is_wata_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Wata payment method is unavailable',
                )

            payment_service = PaymentService()
            result = await payment_service.create_wata_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                return_url=cabinet_success_url,
                failed_url=cabinet_failed_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('payment_link_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Wata payment',
                )

        elif request.payment_method == 'cloudpayments':
            if not settings.is_cloudpayments_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='CloudPayments payment method is unavailable',
                )

            payment_service = PaymentService()
            result = await payment_service.create_cloudpayments_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                telegram_id=user.telegram_id,
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                return_url=cabinet_success_url,
                failed_url=cabinet_failed_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('invoice_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create CloudPayments payment',
                )

        elif request.payment_method == 'freekassa':
            if not settings.is_freekassa_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='FreeKassa payment method is unavailable',
                )

            payment_service = PaymentService()
            result = await payment_service.create_freekassa_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create FreeKassa payment',
                )

        elif request.payment_method == 'kassa_ai':
            if not settings.is_kassa_ai_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='KassaAI payment method is unavailable',
                )

            # Use payment_option to select sbp or card
            KASSA_AI_OPTION_MAP = {'sbp': 44, 'card': 36, 'sberpay': 43}
            option = (request.payment_option or '').strip().lower()
            ps_id = KASSA_AI_OPTION_MAP.get(option)  # None = use env default

            payment_service = PaymentService()
            result = await payment_service.create_kassa_ai_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_system_id=ps_id,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create KassaAI payment',
                )

        elif request.payment_method == 'riopay':
            if not settings.is_riopay_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='RioPay payment method is unavailable',
                )

            payment_service = PaymentService()
            result = await payment_service.create_riopay_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                success_url=cabinet_success_url,
                fail_url=cabinet_failed_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('riopay_order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create RioPay payment',
                )

        elif request.payment_method == 'tribute':
            if not settings.TRIBUTE_ENABLED or not settings.TRIBUTE_DONATE_LINK:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Tribute payment method is unavailable',
                )

            user_identifier = user.telegram_id or user.id
            payment_url = f'{settings.TRIBUTE_DONATE_LINK}&user_id={user_identifier}'
            payment_id = f'tribute_{user_identifier}_{request.amount_kopeks}'

        elif request.payment_method == 'severpay':
            if not settings.is_severpay_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='SeverPay payment method is unavailable',
                )

            payment_service = PaymentService()
            result = await payment_service.create_severpay_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                return_url=cabinet_success_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create SeverPay payment',
                )

        elif request.payment_method == 'rollypay':
            if not settings.is_rollypay_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='RollyPay payment method is unavailable',
                )

            payment_service = PaymentService()
            payment_method_type = request.payment_option or None
            result = await payment_service.create_rollypay_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=cabinet_success_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create RollyPay payment',
                )

        elif request.payment_method == 'overpay':
            if not settings.is_overpay_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Overpay payment method is unavailable',
                )

            payment_service = PaymentService()
            option = (request.payment_option or '').strip().lower() or None
            if option is not None and option not in ('fps', 'card', 'int'):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail='Invalid Overpay payment_option',
                )
            result = await payment_service.create_overpay_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                return_url=cabinet_success_url,
                option=option,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Overpay payment',
                )

        elif request.payment_method == 'aurapay':
            if not settings.is_aurapay_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='AuraPay payment method is unavailable',
                )

            payment_service = PaymentService()
            payment_method_type = request.payment_option or None
            result = await payment_service.create_aurapay_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=cabinet_success_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create AuraPay payment',
                )

        elif request.payment_method == 'jupiter':
            if not settings.is_jupiter_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Jupiter payment method is unavailable',
                )

            payment_service = PaymentService()
            payment_method_type = request.payment_option or None
            result = await payment_service.create_jupiter_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=cabinet_success_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Jupiter payment',
                )

        elif request.payment_method == 'donut':
            if not settings.is_donut_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Donut payment method is unavailable',
                )

            payment_service = PaymentService()
            payment_method_type = request.payment_option or None
            result = await payment_service.create_donut_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=cabinet_success_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Donut payment',
                )

        elif request.payment_method == 'lava':
            if not settings.is_lava_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Lava payment method is unavailable',
                )

            payment_service = PaymentService()
            payment_method_type = request.payment_option or None
            # Lava Business rejects success/fail URLs that carry a query string ("ошибочный
            # формат ссылки", HTTP 422), unlike the other providers. Return to a clean
            # path-based URL — the method goes in the path (read as a fallback by the result
            # page), and success/failure is resolved by polling the backend, so no ?status=.
            lava_return_url = f'{settings.CABINET_URL.rstrip("/")}/balance/top-up/result/lava'
            result = await payment_service.create_lava_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=lava_return_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Lava payment',
                )

        elif request.payment_method == 'cispay':
            if not settings.is_cispay_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='CisPay payment method is unavailable',
                )

            payment_service = PaymentService()
            from app.services.payment_method_config_service import get_cispay_checkout_policy

            policy = await get_cispay_checkout_policy(db, user, request.payment_option or None)
            if policy is None or policy['selected_method'] is None:
                raise HTTPException(status_code=400, detail='Unavailable CisPay payment option')
            if not policy['min_amount_kopeks'] <= request.amount_kopeks <= policy['max_amount_kopeks']:
                raise HTTPException(status_code=400, detail='Amount outside CisPay payment limits')
            payment_method_type = policy['selected_method'].lower()
            result = await payment_service.create_cispay_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=cabinet_success_url,
                fail_url=cabinet_failed_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create CisPay payment',
                )

        elif request.payment_method == 'cashera':
            if not settings.is_cashera_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Cashera payment method is unavailable',
                )

            # Как у Platega: payment_option — код метода Cashera, по умолчанию первый активный.
            active_methods = settings.get_cashera_active_methods()
            method_code = (request.payment_option or active_methods[0]).strip().lower()
            if method_code not in active_methods:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Selected Cashera method is unavailable',
                )

            payment_service = PaymentService()
            result = await payment_service.create_cashera_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_code=method_code,
                return_url=cabinet_success_url,
                fail_url=cabinet_failed_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
                h2h = await payment_service.get_cashera_h2h(result.get('payment_id'), method_code)
                qr_payload = h2h['qr'] if h2h else None
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Cashera payment',
                )

        elif request.payment_method == 'anore':
            if not settings.is_anore_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Anore payment method is unavailable',
                )

            payment_service = PaymentService()
            payment_method_type = request.payment_option or None
            allowed_options = {option['id'] for option in method.options or []}
            if payment_method_type and payment_method_type not in allowed_options:
                raise HTTPException(status_code=400, detail='Unavailable Anore payment option')
            result = await payment_service.create_anore_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=cabinet_success_url,
                fail_url=cabinet_failed_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Anore payment',
                )

        elif request.payment_method == 'payhot':
            if not settings.is_payhot_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='PayHot payment method is unavailable',
                )

            payment_service = PaymentService()
            payment_method_type = request.payment_option or None
            allowed_options = {option['id'] for option in method.options or []}
            if payment_method_type and payment_method_type not in allowed_options:
                raise HTTPException(status_code=400, detail='Unavailable PayHot payment option')
            result = await payment_service.create_payhot_payment(
                payment_phone=request.payment_phone,
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=cabinet_success_url,
                fail_url=cabinet_failed_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create PayHot payment',
                )

        elif request.payment_method == 'tabpay':
            if not settings.is_tabpay_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='TabPay payment method is unavailable',
                )

            payment_service = PaymentService()
            payment_method_type = request.payment_option or None
            result = await payment_service.create_tabpay_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=cabinet_success_url,
                fail_url=cabinet_failed_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create TabPay payment',
                )

        elif request.payment_method == 'lolzteam':
            if not settings.is_lolzteam_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Lolzteam payment method is unavailable',
                )

            payment_service = PaymentService()
            result = await payment_service.create_lolzteam_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                return_url=cabinet_success_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Lolzteam payment',
                )

        elif request.payment_method == 'antilopay':
            if not settings.is_antilopay_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Antilopay payment method is unavailable',
                )

            payment_method_type = (request.payment_option or '').strip().lower() or None
            allowed_options = {opt['id'] for opt in method.options or []} & {'card', 'sbp', 'sberpay'}
            if payment_method_type is None and len(allowed_options) == 1:
                payment_method_type = next(iter(allowed_options))
            if payment_method_type not in allowed_options:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail='Select an available Antilopay payment_option',
                )
            customer_email = request.customer_email or getattr(user, 'email', None)
            if not customer_email:
                raise HTTPException(status_code=422, detail='Укажите email для оплаты через Antilopay')
            payment_service = PaymentService()
            result = await payment_service.create_antilopay_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=customer_email,
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=cabinet_return_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create Antilopay payment',
                )

        elif request.payment_method == 'paritypay':
            if not settings.is_paritypay_enabled():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='ParityPay payment method is unavailable',
                )

            payment_service = PaymentService()
            payment_method_type = request.payment_option or None
            result = await payment_service.create_paritypay_payment(
                db=db,
                user_id=user.id,
                amount_kopeks=request.amount_kopeks,
                description=settings.get_balance_payment_description(
                    request.amount_kopeks, telegram_user_id=user.telegram_id, user_db_id=user.id
                ),
                email=getattr(user, 'email', None),
                language=getattr(user, 'language', None) or settings.DEFAULT_LANGUAGE,
                payment_method_type=payment_method_type,
                return_url=cabinet_success_url,
                fail_url=cabinet_failed_url,
            )

            if result and result.get('payment_url'):
                payment_url = result.get('payment_url')
                payment_id = str(result.get('local_payment_id') or result.get('order_id') or 'pending')
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='Failed to create ParityPay payment',
                )

        else:
            # For other payment methods, redirect to bot
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='This payment method is only available through the Telegram bot.',
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error('Payment creation error', error=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to create payment. Please try again later.',
        )

    if not payment_url:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Payment URL not received',
        )

    return TopUpResponse(
        payment_id=payment_id or 'pending',
        payment_url=payment_url,
        amount_kopeks=request.amount_kopeks,
        amount_rubles=amount_rubles,
        status='pending',
        expires_at=None,
        qr_payload=qr_payload,
    )


def _get_status_info(record: PendingPayment) -> tuple[str, str]:
    """Get status emoji and text for a pending payment."""
    status = (record.status or '').lower()

    if (record.method == PaymentMethod.ANORE and bool(getattr(record.payment, 'is_test', False))) or (
        record.method == PaymentMethod.CISPAY and bool(getattr(record.payment, 'is_sandbox', False))
    ):
        return '🧪', 'Тестовый платёж — баланс не пополнен'

    if record.method == PaymentMethod.PLATEGA:
        post_payment = {
            'disputed': ('⏸', 'Платёж оспаривается'),
            'chargebacked': ('↩️', 'Возврат по спору'),
            'partially_refunded': ('↩️', 'Частичный возврат'),
        }
        if status in post_payment:
            return post_payment[status]

    if record.is_paid:
        return '✅', 'Оплачено'

    if record.method == PaymentMethod.PAL24:
        mapping = {
            'new': ('⏳', 'Ожидает оплаты'),
            'process': ('⌛', 'Обрабатывается'),
            'success': ('✅', 'Оплачено'),
            'fail': ('❌', 'Ошибка'),
            'canceled': ('❌', 'Отменено'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.MULENPAY:
        mapping = {
            'created': ('⏳', 'Ожидает оплаты'),
            'processing': ('⌛', 'Обрабатывается'),
            'hold': ('🔒', 'На удержании'),
            'success': ('✅', 'Оплачено'),
            'canceled': ('❌', 'Отменено'),
            'error': ('❌', 'Ошибка'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.WATA:
        mapping = {
            'opened': ('⏳', 'Ожидает оплаты'),
            'pending': ('⏳', 'Ожидает оплаты'),
            'processing': ('⌛', 'Обрабатывается'),
            'paid': ('✅', 'Оплачено'),
            'closed': ('✅', 'Оплачено'),
            'declined': ('❌', 'Отклонено'),
            'canceled': ('❌', 'Отменено'),
            'expired': ('⌛', 'Истёк'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.PLATEGA:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'inprogress': ('⌛', 'Обрабатывается'),
            'confirmed': ('✅', 'Оплачено'),
            'failed': ('❌', 'Ошибка'),
            'canceled': ('❌', 'Отменено'),
            'expired': ('⌛', 'Истёк'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.HELEKET:
        if status in {'pending', 'created', 'waiting', 'check', 'processing'}:
            return '⏳', 'Ожидает оплаты'
        if status in {'paid', 'paid_over'}:
            return '✅', 'Оплачено'
        if status in {'cancel', 'canceled', 'fail', 'failed', 'expired'}:
            return '❌', 'Отменено'
        return '❓', 'Неизвестно'

    if record.method == PaymentMethod.YOOKASSA:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'waiting_for_capture': ('⌛', 'Обрабатывается'),
            'succeeded': ('✅', 'Оплачено'),
            'canceled': ('❌', 'Отменено'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.CRYPTOBOT:
        mapping = {
            'active': ('⏳', 'Ожидает оплаты'),
            'paid': ('✅', 'Оплачено'),
            'expired': ('⌛', 'Истёк'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.CLOUDPAYMENTS:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'authorized': ('⌛', 'Авторизовано'),
            'completed': ('✅', 'Оплачено'),
            'failed': ('❌', 'Ошибка'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.FREEKASSA:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'success': ('✅', 'Оплачено'),
            'paid': ('✅', 'Оплачено'),
            'canceled': ('❌', 'Отменено'),
            'error': ('❌', 'Ошибка'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.KASSA_AI:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'success': ('✅', 'Оплачено'),
            'paid': ('✅', 'Оплачено'),
            'canceled': ('❌', 'Отменено'),
            'failed': ('❌', 'Ошибка'),
            'expired': ('⌛', 'Истёк'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.RIOPAY:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'success': ('✅', 'Оплачено'),
            'failed': ('❌', 'Ошибка'),
            'canceled': ('❌', 'Отменено'),
            'expired': ('⌛', 'Истёк'),
            'amount_mismatch': ('⚠️', 'Несовпадение суммы'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.JUPITER:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'processing': ('⌛', 'Обрабатывается'),
            'success': ('✅', 'Оплачено'),
            'cancelled': ('❌', 'Отменено'),
            'declined': ('❌', 'Отклонено'),
            'error': ('❌', 'Ошибка'),
            'amount_mismatch': ('⚠️', 'Несовпадение суммы'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.DONUT:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'created': ('⏳', 'Создано'),
            'processing': ('⌛', 'Обрабатывается'),
            'success': ('✅', 'Оплачено'),
            'cancelled': ('❌', 'Отменено'),
            'error': ('❌', 'Ошибка'),
            'amount_mismatch': ('⚠️', 'Несовпадение суммы'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.LAVA:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'created': ('⏳', 'Создано'),
            'processing': ('⌛', 'Обрабатывается'),
            'success': ('✅', 'Оплачено'),
            'cancel': ('❌', 'Отменено'),
            'cancelled': ('❌', 'Отменено'),
            'expired': ('⌛', 'Истёк'),
            'failed': ('❌', 'Ошибка'),
            'error': ('❌', 'Ошибка'),
            'amount_mismatch': ('⚠️', 'Несовпадение суммы'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.CASHERA:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'success': ('✅', 'Оплачено'),
            'failed': ('❌', 'Оплата не прошла'),
            'expired': ('⌛', 'Истёк'),
            'refunded': ('↩️', 'Возвращён'),
            'chargeback': ('↩️', 'Чарджбэк'),
            'error': ('❌', 'Ошибка'),
            'amount_mismatch': ('⚠️', 'Несовпадение суммы'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.CISPAY:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'success': ('✅', 'Оплачено'),
            'declined': ('❌', 'Отклонено'),
            'expired': ('⌛', 'Истёк'),
            'refunded': ('↩️', 'Возвращён'),
            'error': ('❌', 'Ошибка'),
            'amount_mismatch': ('⚠️', 'Несовпадение суммы'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.PARITYPAY:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'success': ('✅', 'Оплачено'),
            'declined': ('❌', 'Ошибка оплаты'),
            'expired': ('⌛', 'Истёк'),
            'refunded': ('↩️', 'Возвращён'),
            'error': ('❌', 'Ошибка'),
            'amount_mismatch': ('⚠️', 'Несовпадение суммы'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.ANTILOPAY:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'success': ('✅', 'Оплачено'),
            'failed': ('❌', 'Ошибка оплаты'),
            'cancelled': ('❌', 'Отменено'),
            'expired': ('⌛', 'Истёк'),
            'chargeback': ('↩️', 'Возвращён'),
            'reversed': ('↩️', 'Возвращён'),
            'amount_mismatch': ('⚠️', 'Несовпадение суммы'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.PAYHOT:
        return {
            'succeeded': ('✅', 'Оплачено'),
            'failed': ('❌', 'Ошибка оплаты'),
            'cancelled': ('❌', 'Отменено'),
            'refunded': ('↩️', 'Возвращено'),
        }.get(status, ('⏳', 'Ожидает проверки'))

    if record.method == PaymentMethod.ANORE:
        return {'new': ('⏳', 'Ожидает оплаты'), 'paid': ('✅', 'Оплачено'), 'expired': ('⌛', 'Истёк')}.get(
            status, ('⏳', 'Ожидает проверки')
        )

    if record.method == PaymentMethod.TABPAY:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'processing': ('⌛', 'Оплачивается'),
            'success': ('✅', 'Оплачено'),
            'declined': ('❌', 'Отклонено'),
            'expired': ('⌛', 'Истёк'),
            'refunded': ('↩️', 'Возвращён'),
            'canceled': ('❌', 'Отменён'),
            'error': ('❌', 'Ошибка'),
            'amount_mismatch': ('⚠️', 'Несовпадение суммы'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    if record.method == PaymentMethod.LOLZTEAM:
        mapping = {
            'pending': ('⏳', 'Ожидает оплаты'),
            'not_paid': ('⏳', 'Ожидает оплаты'),
            'success': ('✅', 'Оплачено'),
            'expired': ('⌛', 'Истёк'),
            'canceled': ('❌', 'Отменён'),
            'error': ('❌', 'Ошибка'),
            'amount_mismatch': ('⚠️', 'Несовпадение суммы'),
        }
        return mapping.get(status, ('❓', 'Неизвестно'))

    return '❓', 'Неизвестно'


def _is_checkable(record: PendingPayment) -> bool:
    """Check if payment can be manually checked."""
    if record.method not in SUPPORTED_MANUAL_CHECK_METHODS:
        return False
    if not record.is_recent():
        return False
    status = (record.status or '').lower()
    if record.method == PaymentMethod.PAL24:
        return status in {'new', 'process'}
    if record.method == PaymentMethod.MULENPAY:
        return status in {'created', 'processing', 'hold'}
    if record.method == PaymentMethod.WATA:
        return status in {'opened', 'pending', 'processing', 'inprogress', 'in_progress'}
    if record.method == PaymentMethod.PLATEGA:
        return status in {'pending', 'inprogress', 'in_progress'}
    if record.method == PaymentMethod.HELEKET:
        return status not in {'paid', 'paid_over', 'cancel', 'canceled', 'fail', 'failed', 'expired'}
    if record.method == PaymentMethod.YOOKASSA:
        return status in {'pending', 'waiting_for_capture'}
    if record.method == PaymentMethod.CRYPTOBOT:
        return status == 'active'
    if record.method == PaymentMethod.CLOUDPAYMENTS:
        return status in {'pending', 'authorized'}
    if record.method == PaymentMethod.FREEKASSA:
        return status in {'pending', 'created', 'processing'}
    if record.method == PaymentMethod.KASSA_AI:
        return status in {'pending', 'created', 'processing'}
    if record.method == PaymentMethod.RIOPAY:
        return status == 'pending'
    if record.method == PaymentMethod.CISPAY:
        return status == 'pending'
    if record.method == PaymentMethod.CASHERA:
        return status == 'pending'
    if record.method == PaymentMethod.PAYHOT:
        from app.services.payhot_service import CHECKABLE_STATUSES

        return not record.is_paid and status in CHECKABLE_STATUSES

    if record.method == PaymentMethod.ANORE:
        return status in {'new', 'creating', 'create_unknown'}
    if record.method == PaymentMethod.TABPAY:
        # PENDING держится 20 минут после начала оплаты, поэтому проверяем и его.
        return status in {'pending', 'processing'}
    if record.method == PaymentMethod.PARITYPAY:
        return status == 'pending'
    if record.method == PaymentMethod.LOLZTEAM:
        return status in {'pending', 'not_paid'}
    return False


def _get_payment_url(record: PendingPayment) -> str | None:
    """Extract payment URL from record."""
    payment = record.payment
    payment_url = getattr(payment, 'payment_url', None)

    if record.method == PaymentMethod.PAL24:
        payment_url = getattr(payment, 'link_url', None) or getattr(payment, 'link_page_url', None) or payment_url
    elif record.method == PaymentMethod.WATA:
        payment_url = getattr(payment, 'url', None) or payment_url
    elif record.method == PaymentMethod.YOOKASSA:
        payment_url = getattr(payment, 'confirmation_url', None) or payment_url
    elif record.method == PaymentMethod.CRYPTOBOT:
        payment_url = (
            getattr(payment, 'bot_invoice_url', None)
            or getattr(payment, 'mini_app_invoice_url', None)
            or getattr(payment, 'web_app_invoice_url', None)
            or payment_url
        )
    elif record.method == PaymentMethod.PLATEGA:
        payment_url = getattr(payment, 'redirect_url', None) or payment_url
    elif record.method in (
        PaymentMethod.CLOUDPAYMENTS,
        PaymentMethod.FREEKASSA,
        PaymentMethod.KASSA_AI,
        PaymentMethod.RIOPAY,
    ):
        payment_url = getattr(payment, 'payment_url', None) or payment_url

    return payment_url


def _record_to_response(record: PendingPayment) -> PendingPaymentResponse:
    """Convert PendingPayment to API response."""
    sandbox = (record.method == PaymentMethod.ANORE and bool(getattr(record.payment, 'is_test', False))) or (
        record.method == PaymentMethod.CISPAY and bool(getattr(record.payment, 'is_sandbox', False))
    )
    status_emoji, status_text = ('🧪', 'Тестовый платёж — баланс не пополнен') if sandbox else _get_status_info(record)
    return PendingPaymentResponse(
        id=record.local_id,
        method=record.method.value,
        method_display=method_display_name(record.method),
        identifier=record.identifier,
        amount_kopeks=record.amount_kopeks,
        amount_rubles=record.amount_kopeks / 100,
        status='test_paid' if sandbox and record.is_paid else record.status or '',
        status_emoji=status_emoji,
        status_text=status_text,
        is_test=sandbox,
        is_paid=record.is_paid and not sandbox,
        is_checkable=_is_checkable(record) and not sandbox,
        created_at=record.created_at,
        expires_at=record.expires_at,
        payment_url=_get_payment_url(record),
        user_id=record.user.id if record.user else None,
        user_telegram_id=record.user.telegram_id if record.user else None,
        user_username=record.user.username if record.user else None,
    )


@router.get('/pending-payments', response_model=PendingPaymentListResponse)
async def get_pending_payments(
    page: int = Query(1, ge=1, description='Page number'),
    per_page: int = Query(10, ge=1, le=50, description='Items per page'),
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get user's pending payments for manual verification."""
    all_pending = await list_recent_pending_payments(db)

    # Filter only current user's payments
    user_payments = [p for p in all_pending if p.user and p.user.id == user.id]

    total = len(user_payments)
    pages = math.ceil(total / per_page) if total > 0 else 1

    # Paginate
    start_idx = (page - 1) * per_page
    page_payments = user_payments[start_idx : start_idx + per_page]

    items = [_record_to_response(p) for p in page_payments]

    return PendingPaymentListResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        pages=pages,
    )


@router.get('/pending-payments/{method}/latest', response_model=PendingPaymentResponse)
async def get_latest_payment_by_method(
    method: str,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get user's most recent payment for a given method (any status, not just pending)."""
    try:
        payment_method = PaymentMethod(method)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Invalid payment method: {method}',
        )

    from datetime import UTC, datetime, timedelta

    from sqlalchemy.orm import selectinload

    from app.database.models import (
        AnorePayment,
        AntilopayPayment,
        AuraPayPayment,
        CisPayPayment,
        CloudPaymentsPayment,
        CryptoBotPayment,
        FreekassaPayment,
        HeleketPayment,
        KassaAiPayment,
        MulenPayPayment,
        OverpayPayment,
        Pal24Payment,
        PayHotPayment,
        PlategaPayment,
        RioPayPayment,
        RollyPayPayment,
        SeverPayPayment,
        WataPayment,
        YooKassaPayment,
    )

    model_map: dict[PaymentMethod, type] = {
        PaymentMethod.CISPAY: CisPayPayment,
        PaymentMethod.PAYHOT: PayHotPayment,
        PaymentMethod.ANORE: AnorePayment,
        PaymentMethod.ANTILOPAY: AntilopayPayment,
        PaymentMethod.YOOKASSA: YooKassaPayment,
        PaymentMethod.CRYPTOBOT: CryptoBotPayment,
        PaymentMethod.HELEKET: HeleketPayment,
        PaymentMethod.MULENPAY: MulenPayPayment,
        PaymentMethod.PAL24: Pal24Payment,
        PaymentMethod.WATA: WataPayment,
        PaymentMethod.PLATEGA: PlategaPayment,
        PaymentMethod.CLOUDPAYMENTS: CloudPaymentsPayment,
        PaymentMethod.FREEKASSA: FreekassaPayment,
        PaymentMethod.KASSA_AI: KassaAiPayment,
        PaymentMethod.RIOPAY: RioPayPayment,
        PaymentMethod.SEVERPAY: SeverPayPayment,
        PaymentMethod.ROLLYPAY: RollyPayPayment,
        PaymentMethod.OVERPAY: OverpayPayment,
        PaymentMethod.AURAPAY: AuraPayPayment,
    }

    model = model_map.get(payment_method)
    if not model:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Unsupported payment method: {method}',
        )

    cutoff = datetime.now(UTC) - timedelta(hours=1)
    stmt = (
        select(model)
        .options(selectinload(model.user))
        .where(model.user_id == user.id, model.created_at >= cutoff)
        .order_by(desc(model.created_at))
        .limit(1)
    )
    result = await db.execute(stmt)
    payment = result.scalars().first()

    if not payment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='No recent payments found',
        )

    record = PendingPayment(
        local_id=payment.id,
        method=payment_method,
        identifier=str(getattr(payment, 'correlation_id', None) or payment.id),
        amount_kopeks=payment.amount_kopeks,
        status=payment.status or '',
        is_paid=bool(payment.is_paid),
        created_at=payment.created_at,
        expires_at=getattr(payment, 'expires_at', None),
        user=payment.user,
        payment=payment,
    )

    return _record_to_response(record)


@router.get('/pending-payments/{method}/{payment_id}', response_model=PendingPaymentResponse)
async def get_pending_payment_details(
    method: str,
    payment_id: int,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get details of a specific pending payment."""
    try:
        payment_method = PaymentMethod(method)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Invalid payment method: {method}',
        )

    record = await get_payment_record(db, payment_method, payment_id)

    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Payment not found',
        )

    # Check that payment belongs to the current user
    if not record.user or record.user.id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Access denied',
        )

    return _record_to_response(record)


@router.post('/pending-payments/{method}/{payment_id}/check', response_model=ManualCheckResponse)
async def check_payment_status(
    method: str,
    payment_id: int,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Manually check and update payment status."""
    try:
        payment_method = PaymentMethod(method)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Invalid payment method: {method}',
        )

    # Get current record
    record = await get_payment_record(db, payment_method, payment_id)

    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Payment not found',
        )

    # Check that payment belongs to the current user
    if not record.user or record.user.id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Access denied',
        )

    # Check if manual check is available
    if not _is_checkable(record):
        return ManualCheckResponse(
            success=False,
            message='Ручная проверка недоступна для этого платежа',
            payment=_record_to_response(record),
            status_changed=False,
        )

    old_status = record.status
    old_is_paid = record.is_paid

    # Run manual check
    bot = create_bot()
    try:
        payment_service = PaymentService(bot=bot)
        updated = await run_manual_check(db, payment_method, payment_id, payment_service)
    finally:
        await bot.session.close()

    if not updated:
        return ManualCheckResponse(
            success=False,
            message='Не удалось проверить статус платежа',
            payment=_record_to_response(record),
            status_changed=False,
        )

    status_changed = updated.status != old_status or updated.is_paid != old_is_paid

    if status_changed:
        _, new_status_text = _get_status_info(updated)
        message = f'Статус обновлён: {new_status_text}'
    else:
        message = 'Статус не изменился'

    return ManualCheckResponse(
        success=True,
        message=message,
        payment=_record_to_response(updated),
        status_changed=status_changed,
        old_status=old_status,
        new_status=updated.status,
    )


@router.get('/saved-cards', response_model=SavedCardsListResponse)
async def get_saved_cards(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get user's saved payment methods (cards) for recurrent payments."""
    recurrent_enabled = settings.YOOKASSA_RECURRENT_ENABLED

    if not recurrent_enabled:
        return SavedCardsListResponse(cards=[], recurrent_enabled=False)

    methods = await get_active_payment_methods_by_user(db, user.id)

    cards = [
        SavedCardResponse(
            id=m.id,
            method_type=m.method_type,
            card_last4=m.card_last4,
            card_type=m.card_type,
            title=m.title,
            created_at=m.created_at,
        )
        for m in methods
    ]

    return SavedCardsListResponse(cards=cards, recurrent_enabled=True, topup_enabled=True)


@router.delete('/saved-cards/{card_id}', status_code=status.HTTP_200_OK)
async def delete_saved_card(
    card_id: int,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Unlink (deactivate) a saved payment method."""
    if not settings.YOOKASSA_RECURRENT_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Recurrent payments are not enabled',
        )

    success = await deactivate_payment_method(db, card_id, user.id)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Saved card not found',
        )

    return {'success': True, 'message': 'Card unlinked successfully'}
