"""Service for managing payment method display configurations in cabinet."""

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.models import PaymentMethodConfig, PromoGroup


logger = structlog.get_logger(__name__)


# ============ Display-name override cache ============
# The cabinet stores per-method name overrides in PaymentMethodConfig.display_name.
# The bot keyboards (app/keyboards/inline.py) are synchronous and have no DB handle,
# so they read overrides from this in-process cache instead. It is warmed at startup
# and refreshed whenever the cabinet edits a method, keeping bot button labels in sync
# with the cabinet. Bot and cabinet run in the same process, so refresh is immediate.
_display_name_overrides: dict[str, str] = {}
_display_sort_orders: dict[str, int] = {}


def _config_method_id(method_id: str) -> str:
    return {'stars': 'telegram_stars', 'yookassa_sbp': 'yookassa'}.get(method_id, method_id)


async def refresh_display_name_overrides(db: AsyncSession) -> None:
    """Reload names and saved order for synchronous Telegram keyboards."""
    global _display_name_overrides, _display_sort_orders
    result = await db.execute(
        select(PaymentMethodConfig.method_id, PaymentMethodConfig.display_name, PaymentMethodConfig.sort_order)
    )
    rows = result.all()
    _display_name_overrides = {method_id: name for method_id, name, _ in rows if name and name.strip()}
    _display_sort_orders = {method_id: order for method_id, _, order in rows}
    logger.debug('Кэш имён платёжных методов обновлён', count=len(_display_name_overrides))


def get_display_name_override(method_id: str) -> str | None:
    """Sync read of a cabinet-set display name for a method, or None if not set."""
    return _display_name_overrides.get(_config_method_id(method_id))


def get_display_sort_order(method_id: str) -> int | None:
    return _display_sort_orders.get(_config_method_id(method_id))


# ============ Default method definitions ============


# Mapping: method_id -> (default_display_name_func, is_configured_func, default_min, default_max, has_sub_options)
def _get_method_defaults(*, include_disabled_sub_options: bool = False) -> dict:
    """Get default configuration for each payment method based on env vars."""
    return {
        'telegram_stars': {
            'default_display_name': settings.get_telegram_stars_display_name(),
            'is_configured': settings.TELEGRAM_STARS_ENABLED,
            'default_min': 100,
            'default_max': 1000000,
            'available_sub_options': None,
        },
        'tribute': {
            'default_display_name': 'Tribute',
            'is_configured': settings.TRIBUTE_ENABLED and bool(getattr(settings, 'TRIBUTE_DONATE_LINK', '')),
            'default_min': 10000,
            'default_max': 10000000,
            'available_sub_options': None,
        },
        'cryptobot': {
            'default_display_name': settings.get_cryptobot_display_name(),
            'is_configured': settings.is_cryptobot_enabled(),
            'default_min': 1000,
            'default_max': 10000000,
            'available_sub_options': None,
        },
        'payred': {
            'default_display_name': 'Payred',
            'is_configured': settings.is_payred_enabled(),
            'default_min': settings.PAYRED_MIN_AMOUNT_KOPEKS,
            'default_max': settings.PAYRED_MAX_AMOUNT_KOPEKS,
            'available_sub_options': None,
        },
        'heleket': {
            'default_display_name': settings.get_heleket_display_name(),
            'is_configured': settings.is_heleket_enabled(),
            'default_min': 1000,
            'default_max': 10000000,
            'available_sub_options': None,
        },
        'yookassa': {
            'default_display_name': settings.get_yookassa_display_name(),
            'is_configured': settings.is_yookassa_enabled(),
            'default_min': settings.YOOKASSA_MIN_AMOUNT_KOPEKS,
            'default_max': settings.YOOKASSA_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'card', 'name': 'Карта'},
                {'id': 'sbp', 'name': 'СБП'},
            ],
        },
        'mulenpay': {
            'default_display_name': settings.get_mulenpay_display_name(),
            'is_configured': settings.is_mulenpay_enabled(),
            'default_min': settings.MULENPAY_MIN_AMOUNT_KOPEKS,
            'default_max': settings.MULENPAY_MAX_AMOUNT_KOPEKS,
            'available_sub_options': None,
        },
        'pal24': {
            'default_display_name': settings.get_pal24_display_name(),
            'is_configured': settings.is_pal24_enabled(),
            'default_min': settings.PAL24_MIN_AMOUNT_KOPEKS,
            'default_max': settings.PAL24_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'sbp', 'name': 'СБП'},
                {'id': 'card', 'name': 'Карта'},
            ],
        },
        'platega': {
            'default_display_name': settings.get_platega_display_name(),
            'is_configured': settings.is_platega_enabled(),
            'default_min': settings.PLATEGA_MIN_AMOUNT_KOPEKS,
            'default_max': settings.PLATEGA_MAX_AMOUNT_KOPEKS,
            'available_sub_options': _get_platega_sub_options(),
        },
        'wata': {
            'default_display_name': settings.get_wata_display_name(),
            'is_configured': settings.is_wata_enabled(),
            'default_min': settings.WATA_MIN_AMOUNT_KOPEKS,
            'default_max': settings.WATA_MAX_AMOUNT_KOPEKS,
            'available_sub_options': None,
        },
        'freekassa': {
            'default_display_name': settings.get_freekassa_display_name(),
            'is_configured': settings.is_freekassa_enabled(),
            'default_min': settings.FREEKASSA_MIN_AMOUNT_KOPEKS,
            'default_max': settings.FREEKASSA_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'sbp', 'name': 'NSPK СБП'},
                {'id': 'card', 'name': 'Карта'},
            ],
        },
        'freekassa_sbp': {
            'default_display_name': settings.get_freekassa_sbp_display_name(),
            'is_configured': settings.is_freekassa_sbp_enabled(),
            'default_min': settings.FREEKASSA_MIN_AMOUNT_KOPEKS,
            'default_max': settings.FREEKASSA_MAX_AMOUNT_KOPEKS,
            'available_sub_options': None,
        },
        'freekassa_card': {
            'default_display_name': settings.get_freekassa_card_display_name(),
            'is_configured': settings.is_freekassa_card_enabled(),
            'default_min': settings.FREEKASSA_MIN_AMOUNT_KOPEKS,
            'default_max': settings.FREEKASSA_MAX_AMOUNT_KOPEKS,
            'available_sub_options': None,
        },
        'cloudpayments': {
            'default_display_name': settings.get_cloudpayments_display_name(),
            'is_configured': settings.is_cloudpayments_enabled(),
            'default_min': settings.CLOUDPAYMENTS_MIN_AMOUNT_KOPEKS,
            'default_max': settings.CLOUDPAYMENTS_MAX_AMOUNT_KOPEKS,
            # CloudPayments doesn't support programmatic card/sbp routing —
            # user selects payment method on the provider's payment page.
            'available_sub_options': None,
        },
        'kassa_ai': {
            'default_display_name': settings.get_kassa_ai_display_name(),
            'is_configured': settings.is_kassa_ai_enabled(),
            'default_min': settings.KASSA_AI_MIN_AMOUNT_KOPEKS,
            'default_max': settings.KASSA_AI_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'sbp', 'name': 'СБП'},
                {'id': 'card', 'name': 'Карта'},
                {'id': 'sberpay', 'name': 'SberPay'},
            ],
        },
        'riopay': {
            'default_display_name': settings.get_riopay_display_name(),
            'is_configured': settings.is_riopay_enabled(),
            'default_min': settings.RIOPAY_MIN_AMOUNT_KOPEKS,
            'default_max': settings.RIOPAY_MAX_AMOUNT_KOPEKS,
            'available_sub_options': None,
        },
        'severpay': {
            'default_display_name': settings.get_severpay_display_name(),
            'is_configured': settings.is_severpay_enabled(),
            'default_min': settings.SEVERPAY_MIN_AMOUNT_KOPEKS,
            'default_max': settings.SEVERPAY_MAX_AMOUNT_KOPEKS,
            'available_sub_options': None,
        },
        'rollypay': {
            'default_display_name': settings.get_rollypay_display_name(),
            'is_configured': settings.is_rollypay_enabled(),
            'default_min': settings.ROLLYPAY_MIN_AMOUNT_KOPEKS,
            'default_max': settings.ROLLYPAY_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'sbp', 'name': 'СБП'},
                {'id': 'card', 'name': 'Карта'},
                {'id': 'crypto', 'name': 'Криптовалюта'},
            ],
        },
        'overpay': {
            'default_display_name': settings.get_overpay_display_name(),
            'is_configured': settings.is_overpay_enabled(),
            'default_min': settings.OVERPAY_MIN_AMOUNT_KOPEKS,
            'default_max': settings.OVERPAY_MAX_AMOUNT_KOPEKS,
            'available_sub_options': _get_overpay_sub_options(),
        },
        'aurapay': {
            'default_display_name': settings.get_aurapay_display_name(),
            'is_configured': settings.is_aurapay_enabled(),
            'default_min': settings.AURAPAY_MIN_AMOUNT_KOPEKS,
            'default_max': settings.AURAPAY_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'card', 'name': 'Карта'},
                {'id': 'sbp', 'name': 'СБП'},
            ],
        },
        'etoplatezhi': {
            'default_display_name': settings.get_etoplatezhi_display_name(),
            'is_configured': settings.is_etoplatezhi_enabled(),
            'default_min': settings.ETOPLATEZHI_MIN_AMOUNT_KOPEKS,
            'default_max': settings.ETOPLATEZHI_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'card', 'name': 'Карта'},
                {'id': 'sbp', 'name': 'СБП'},
            ],
        },
        'antilopay': {
            'default_display_name': settings.get_antilopay_display_name(),
            'is_configured': settings.is_antilopay_enabled(),
            'default_min': settings.ANTILOPAY_MIN_AMOUNT_KOPEKS,
            'default_max': settings.ANTILOPAY_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'card', 'name': 'Карта'},
                {'id': 'sbp', 'name': 'СБП'},
                {'id': 'sberpay', 'name': 'SberPay'},
            ],
        },
        'jupiter': {
            'default_display_name': settings.get_jupiter_display_name(),
            'is_configured': settings.is_jupiter_enabled(),
            'default_min': settings.JUPITER_MIN_AMOUNT_KOPEKS,
            'default_max': settings.JUPITER_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'sbp', 'name': 'СБП'},
            ],
        },
        'donut': {
            'default_display_name': settings.get_donut_display_name(),
            'is_configured': settings.is_donut_enabled(),
            'default_min': settings.DONUT_MIN_AMOUNT_KOPEKS,
            'default_max': settings.DONUT_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'card', 'name': 'Карта'},
                {'id': 'sbp', 'name': 'СБП'},
                {'id': 'sbp_qr', 'name': 'СБП QR'},
            ],
        },
        'lava': {
            'default_display_name': settings.get_lava_display_name(),
            'is_configured': settings.is_lava_enabled(),
            'default_min': settings.LAVA_MIN_AMOUNT_KOPEKS,
            'default_max': settings.LAVA_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'card', 'name': 'Карта'},
                {'id': 'sbp', 'name': 'СБП'},
            ],
        },
        'cispay': {
            'default_display_name': settings.get_cispay_display_name(),
            'is_configured': settings.is_cispay_enabled(),
            'default_min': settings.CISPAY_MIN_AMOUNT_KOPEKS,
            'default_max': settings.CISPAY_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {
                    'id': method,
                    'name': {'card': 'Карта', 'sbp': 'СБП', 'crypto': 'Криптовалюта'}[method],
                    **({'min_amount_kopeks': 5000} if method == 'card' else {}),
                    **(
                        {'is_provider_enabled': method in settings.get_cispay_methods()}
                        if include_disabled_sub_options
                        else {}
                    ),
                }
                # Admins need the full catalogue to discover disabled methods.
                # Customer lists and checkout still use enabled methods only.
                for method in (
                    ('card', 'sbp', 'crypto') if include_disabled_sub_options else settings.get_cispay_methods()
                )
            ],
        },
        'paritypay': {
            'default_display_name': settings.get_paritypay_display_name(),
            'is_configured': settings.is_paritypay_enabled(),
            'default_min': settings.PARITYPAY_MIN_AMOUNT_KOPEKS,
            'default_max': settings.PARITYPAY_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'card', 'name': 'Карта'},
                {'id': 'sbp', 'name': 'СБП'},
            ],
        },
        'payhot': {
            'default_display_name': settings.get_payhot_display_name(),
            'is_configured': settings.is_payhot_enabled(),
            'default_min': settings.PAYHOT_MIN_AMOUNT_KOPEKS,
            'default_max': settings.PAYHOT_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {
                    'id': method,
                    'name': {
                        'sbp': 'СБП',
                        'card': 'Карта',
                        'sberpay': 'SberPay',
                        'crypto': 'Криптовалюта',
                        'applepay': 'Apple Pay',
                        'googlepay': 'Google Pay',
                    }[method],
                }
                for method in settings.get_payhot_methods()
            ],
        },
        'anore': {
            'default_display_name': settings.get_anore_display_name(),
            'is_configured': settings.is_anore_enabled(),
            'default_min': settings.ANORE_MIN_AMOUNT_KOPEKS,
            'default_max': settings.ANORE_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {
                    'id': method,
                    'name': {'sbp': 'СБП', 'card': 'Карта', 'yoomoney': 'ЮMoney', 'crypto': 'Криптовалюта'}[method],
                }
                for method in settings.get_anore_methods()
            ],
        },
        'tabpay': {
            'default_display_name': settings.get_tabpay_display_name(),
            'is_configured': settings.is_tabpay_enabled(),
            'default_min': settings.TABPAY_MIN_AMOUNT_KOPEKS,
            'default_max': settings.TABPAY_MAX_AMOUNT_KOPEKS,
            'available_sub_options': [
                {'id': 'card', 'name': 'Карта'},
                {'id': 'sbp', 'name': 'СБП'},
            ],
        },
        'cashera': {
            'default_display_name': settings.get_cashera_display_name(),
            'is_configured': settings.is_cashera_enabled(),
            'default_min': settings.CASHERA_MIN_AMOUNT_KOPEKS,
            'default_max': settings.CASHERA_MAX_AMOUNT_KOPEKS,
            'available_sub_options': _get_cashera_sub_options(),
        },
    }


def _get_platega_sub_options() -> list[dict] | None:
    """Get available Platega sub-options from config."""
    try:
        active_methods = settings.get_platega_active_methods()
        definitions = settings.get_platega_method_definitions()
        if not active_methods:
            return None
        options = []
        for method_code in active_methods:
            info = definitions.get(method_code, {})
            options.append(
                {
                    'id': str(method_code),
                    'name': info.get('title') or info.get('name') or f'Platega {method_code}',
                }
            )
        return options or None
    except Exception:
        return None


def _get_cashera_sub_options() -> list[dict] | None:
    """Методы Cashera из CASHERA_ACTIVE_METHODS — как у Platega."""
    try:
        return [
            {'id': code, 'name': settings.get_cashera_method_display_title(code)}
            for code in settings.get_cashera_active_methods()
        ] or None
    except Exception:
        return None


def _get_overpay_sub_options() -> list[dict]:
    options = [
        {'id': 'card', 'name': 'Карта'},
        {'id': 'fps', 'name': 'СБП'},
    ]
    if settings.is_overpay_int_enabled():
        options.append({'id': 'int', 'name': 'Международная карта (EUR)'})
    return options


# Default order of methods
DEFAULT_METHOD_ORDER = [
    'telegram_stars',
    'tribute',
    'cryptobot',
    'heleket',
    'payred',
    'yookassa',
    'mulenpay',
    'pal24',
    'platega',
    'wata',
    'freekassa',
    'freekassa_sbp',
    'freekassa_card',
    'cloudpayments',
    'kassa_ai',
    'riopay',
    'severpay',
    'rollypay',
    'overpay',
    'aurapay',
    'etoplatezhi',
    'antilopay',
    'jupiter',
    'donut',
    'lava',
    'cispay',
    'payhot',
    'anore',
    'tabpay',
    'paritypay',
    'cashera',
]


DEFAULT_QUICK_AMOUNTS = [10000, 30000, 50000, 100000]
MAX_QUICK_AMOUNTS = 10
MAX_QUICK_AMOUNT_KOPEKS = 100_000_000


def normalize_quick_amounts(values: list | None) -> list[int] | None:
    if values is None:
        return None
    if not isinstance(values, list):
        raise ValueError('quick_amounts must be a list')
    unique: set[int] = set()
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError('quick_amounts items must be integers')
        if value <= 0:
            raise ValueError('quick_amounts items must be positive')
        if value > MAX_QUICK_AMOUNT_KOPEKS:
            raise ValueError(f'quick_amounts items must not exceed {MAX_QUICK_AMOUNT_KOPEKS // 100} rub')
        unique.add(value)
    if len(unique) > MAX_QUICK_AMOUNTS:
        raise ValueError(f'quick_amounts cannot have more than {MAX_QUICK_AMOUNTS} items')
    # Пустой список — валидное значение «кнопки отключены», НЕ схлопываем в None
    # (None = «использовать дефолты»). Кабинетный фронт для сброса шлёт явный
    # флаг reset_quick_amounts, а не пустой список.
    return sorted(unique)


def get_effective_quick_amounts(
    quick_amounts: list[int] | None,
    min_amount_kopeks: int,
    max_amount_kopeks: int,
) -> list[int]:
    # None → дефолты; [] → админ отключил кнопки быстрых сумм (пустой результат)
    source = DEFAULT_QUICK_AMOUNTS if quick_amounts is None else quick_amounts
    return [amount for amount in source if min_amount_kopeks <= amount <= max_amount_kopeks]


# ============ Initialization ============


async def ensure_payment_method_configs(db: AsyncSession) -> None:
    """Initialize payment method configs if they don't exist yet.

    Called on startup to seed defaults from env vars.
    Also adds any missing methods that were added after initial setup.
    """
    # Get existing method IDs
    existing_result = await db.execute(select(PaymentMethodConfig.method_id))
    existing_method_ids = set(existing_result.scalars().all())

    if not existing_method_ids:
        # First-time initialization
        logger.info('Initializing payment method configurations from env vars...')
        defaults = _get_method_defaults()

        for idx, method_id in enumerate(DEFAULT_METHOD_ORDER):
            method_def = defaults.get(method_id, {})
            is_configured = method_def.get('is_configured', False)
            sub_options = None
            available = method_def.get('available_sub_options')
            if available:
                # Enable all sub-options by default
                sub_options = {opt['id']: True for opt in available}

            config = PaymentMethodConfig(
                method_id=method_id,
                sort_order=idx,
                is_enabled=is_configured,
                display_name=None,
                sub_options=sub_options,
                min_amount_kopeks=None,
                max_amount_kopeks=None,
                user_type_filter='all',
                first_topup_filter='any',
                promo_group_filter_mode='all',
            )
            db.add(config)

        await db.commit()
        logger.info(
            'Payment method configurations initialized ( methods).',
            DEFAULT_METHOD_ORDER_count=len(DEFAULT_METHOD_ORDER),
        )
        return

    # Add missing methods (for cases when new methods are added to code)
    defaults = _get_method_defaults()
    missing_methods = [m for m in DEFAULT_METHOD_ORDER if m not in existing_method_ids]

    if missing_methods:
        logger.info('Adding missing payment methods', missing_methods=missing_methods)
        # Get max sort_order to append new methods at the end
        max_order_result = await db.execute(select(func.max(PaymentMethodConfig.sort_order)))
        max_order = max_order_result.scalar() or 0

        for idx, method_id in enumerate(missing_methods, start=max_order + 1):
            method_def = defaults.get(method_id, {})
            is_configured = method_def.get('is_configured', False)
            sub_options = None
            available = method_def.get('available_sub_options')
            if available:
                sub_options = {opt['id']: True for opt in available}

            config = PaymentMethodConfig(
                method_id=method_id,
                sort_order=idx,
                is_enabled=is_configured,
                display_name=None,
                sub_options=sub_options,
                min_amount_kopeks=None,
                max_amount_kopeks=None,
                user_type_filter='all',
                first_topup_filter='any',
                promo_group_filter_mode='all',
            )
            db.add(config)

        await db.commit()
        logger.info('Added missing payment method(s).', missing_methods_count=len(missing_methods))


# ============ CRUD ============


async def get_all_configs(db: AsyncSession) -> list[PaymentMethodConfig]:
    """Get supported payment method configs ordered by sort_order."""
    result = await db.execute(
        select(PaymentMethodConfig)
        .options(selectinload(PaymentMethodConfig.allowed_promo_groups))
        .where(PaymentMethodConfig.method_id.in_(DEFAULT_METHOD_ORDER))
        .order_by(PaymentMethodConfig.sort_order)
    )
    return list(result.scalars().all())


async def get_config_by_method_id(db: AsyncSession, method_id: str) -> PaymentMethodConfig | None:
    """Get a single config by method_id, ignoring retired backup entries."""
    if method_id not in DEFAULT_METHOD_ORDER:
        return None
    result = await db.execute(
        select(PaymentMethodConfig)
        .options(selectinload(PaymentMethodConfig.allowed_promo_groups))
        .where(PaymentMethodConfig.method_id == method_id)
    )
    return result.scalar_one_or_none()


async def update_config(
    db: AsyncSession,
    method_id: str,
    data: dict,
    promo_group_ids: list[int] | None = None,
) -> PaymentMethodConfig | None:
    """Update a payment method config."""
    config = await get_config_by_method_id(db, method_id)
    if not config:
        return None

    if 'quick_amounts' in data:
        data = {**data, 'quick_amounts': normalize_quick_amounts(data['quick_amounts'])}

    # Update scalar fields
    updatable_fields = (
        'is_enabled',
        'display_name',
        'description',
        'sub_options',
        'quick_amounts',
        'min_amount_kopeks',
        'max_amount_kopeks',
        'user_type_filter',
        'first_topup_filter',
        'promo_group_filter_mode',
        'open_url_direct',
    )
    for key in updatable_fields:
        if key in data:
            setattr(config, key, data[key])

    # Update promo groups M2M if specified
    if promo_group_ids is not None:
        if promo_group_ids:
            result = await db.execute(select(PromoGroup).where(PromoGroup.id.in_(promo_group_ids)))
            groups = list(result.scalars().all())
        else:
            groups = []
        config.allowed_promo_groups = groups

    await db.commit()
    await db.refresh(config)
    await refresh_display_name_overrides(db)
    return config


async def update_sort_order(db: AsyncSession, ordered_method_ids: list[str]) -> None:
    """Batch update sort order for all methods."""
    for index, method_id in enumerate(ordered_method_ids):
        result = await db.execute(select(PaymentMethodConfig).where(PaymentMethodConfig.method_id == method_id))
        config = result.scalar_one_or_none()
        if config:
            config.sort_order = index

    await db.commit()
    await refresh_display_name_overrides(db)


async def get_all_promo_groups(db: AsyncSession) -> list[PromoGroup]:
    """Get all promo groups for the filter selector."""
    result = await db.execute(select(PromoGroup).order_by(PromoGroup.priority.desc(), PromoGroup.name))
    return list(result.scalars().all())


# ============ User-facing methods ============


async def get_enabled_methods_for_user(
    db: AsyncSession,
    user: 'User | None' = None,
    is_first_topup: bool | None = None,
) -> list[dict]:
    """Get payment methods available for a specific user.

    Applies all filters from PaymentMethodConfig:
    - is_enabled
    - is_provider_configured (from env)
    - user_type_filter
    - first_topup_filter
    - promo_group_filter

    Returns list of dicts with method info ready for API response.
    """
    from app.database.models import UserPromoGroup

    configs = await get_all_configs(db)
    defaults = _get_method_defaults()

    result = []

    for config in configs:
        method_id = config.method_id
        method_def = defaults.get(method_id, {})

        # Skip if not enabled in admin panel
        if not config.is_enabled:
            continue

        # Skip if provider not configured in env
        if not method_def.get('is_configured', False):
            continue

        # Apply user_type_filter
        if user and config.user_type_filter != 'all':
            if config.user_type_filter == 'telegram' and not user.telegram_id:
                continue
            if config.user_type_filter == 'email' and not getattr(user, 'email', None):
                continue

        # Apply first_topup_filter
        if config.first_topup_filter != 'any' and is_first_topup is not None:
            if config.first_topup_filter == 'yes' and not is_first_topup:
                continue
            if config.first_topup_filter == 'no' and is_first_topup:
                continue

        # Apply promo_group_filter
        if config.promo_group_filter_mode == 'selected' and user:
            allowed_group_ids = {pg.id for pg in config.allowed_promo_groups}
            if allowed_group_ids:
                # Собираем ВСЕ промогруппы юзера — из M2M `user_promo_groups` (новая
                # система) И из legacy `user.promo_group_id` (одна группа на юзера,
                # для бэк-совместимости со старыми записями). Без учёта legacy юзеры,
                # созданные до миграции на M2M, "теряют" фильтрованные методы оплаты —
                # их фактическая промогруппа невидима фильтру (issue #422).
                user_groups_result = await db.execute(
                    select(UserPromoGroup.promo_group_id).where(UserPromoGroup.user_id == user.id)
                )
                user_group_ids = set(user_groups_result.scalars().all())
                legacy_group_id = getattr(user, 'promo_group_id', None)
                if legacy_group_id is not None:
                    user_group_ids.add(legacy_group_id)

                # Check if user has at least one allowed group
                if not user_group_ids.intersection(allowed_group_ids):
                    continue

        # Build display name
        display_name = config.display_name or method_def.get('default_display_name', method_id)

        # Build min/max amounts (DB overrides env defaults)
        min_amount = (
            config.min_amount_kopeks if config.min_amount_kopeks is not None else method_def.get('default_min', 1000)
        )
        max_amount = (
            config.max_amount_kopeks
            if config.max_amount_kopeks is not None
            else method_def.get('default_max', 10000000)
        )

        # Build options (filter by sub_options config)
        options = None
        available_sub_options = method_def.get('available_sub_options')
        if method_id in {'antilopay', 'anore', 'payhot', 'cispay'} and available_sub_options:
            # Preserve the distinction between default options and all disabled.
            # Cabinet checkout must never fall back to the provider's unrestricted form.
            configured_options = config.sub_options or {}
            options = [opt for opt in available_sub_options if configured_options.get(opt['id'], True)]
            if not options:
                continue
        elif available_sub_options and config.sub_options:
            enabled_options = []
            for opt in available_sub_options:
                opt_id = opt['id']
                if config.sub_options.get(opt_id, True):
                    enabled_options.append(opt)
            if enabled_options:
                options = enabled_options

        result.append(
            {
                'id': method_id,
                'name': display_name,
                'description': config.description,
                'min_amount_kopeks': min_amount,
                'max_amount_kopeks': max_amount,
                'options': options,
                'quick_amounts': get_effective_quick_amounts(config.quick_amounts, min_amount, max_amount),
                'sort_order': config.sort_order,
                # Если True — кабинет, получив payment_url, делает
                # window.location.href сразу вместо показа панели с ссылкой.
                'open_url_direct': bool(getattr(config, 'open_url_direct', False)),
            }
        )

    return result


async def get_anore_checkout_policy(db: AsyncSession, user) -> dict | None:
    """Effective policy shared by checkout prompts and creation entry points."""
    if not settings.is_anore_enabled():
        return None
    config = await get_config_by_method_id(db, 'anore')
    if config is not None:
        methods = await get_enabled_methods_for_user(
            db, user, is_first_topup=not getattr(user, 'has_made_first_topup', False) if user else None
        )
        return next((method for method in methods if method['id'] == 'anore'), None)
    default = _get_method_defaults()['anore']
    return {
        'id': 'anore',
        'name': default['default_display_name'],
        'min_amount_kopeks': default['default_min'],
        'max_amount_kopeks': default['default_max'],
        'options': default['available_sub_options'],
    }


async def get_payhot_checkout_policy(db: AsyncSession, user) -> dict | None:
    """Effective policy shared by checkout prompts and creation entry points."""
    if not settings.is_payhot_enabled():
        return None
    config = await get_config_by_method_id(db, 'payhot')
    if config is not None:
        if user is None and (
            config.user_type_filter != 'all'
            or config.first_topup_filter != 'any'
            or config.promo_group_filter_mode == 'selected'
        ):
            return None
        methods = await get_enabled_methods_for_user(
            db, user, is_first_topup=not getattr(user, 'has_made_first_topup', False) if user else None
        )
        return next((method for method in methods if method['id'] == 'payhot'), None)
    default = _get_method_defaults()['payhot']
    return {
        'id': 'payhot',
        'name': default['default_display_name'],
        'min_amount_kopeks': default['default_min'],
        'max_amount_kopeks': default['default_max'],
        'options': default['available_sub_options'],
    }


async def get_payred_checkout_policy(db: AsyncSession, user: 'User') -> dict | None:
    from sqlalchemy import exists

    from app.database.models import Transaction, TransactionType

    if not settings.is_payred_enabled() or user.restriction_topup:
        return None
    completed_deposit = await db.scalar(
        select(
            exists().where(
                Transaction.user_id == user.id,
                Transaction.type == TransactionType.DEPOSIT.value,
                Transaction.is_completed.is_(True),
            )
        )
    )
    methods = await get_enabled_methods_for_user(db, user, is_first_topup=not completed_deposit)
    return next((method for method in methods if method['id'] == 'payred'), None)


async def get_cispay_checkout_policy(
    db: AsyncSession, user, payment_method_type: str | None = None, *, telegram_checkout: bool = False
) -> dict | None:
    """Use bot settings for Telegram, cabinet configuration for cabinet/guest checkout.

    PaymentMethodConfig historically controls the cabinet only. Applying its old
    seeded disables to Telegram broke working ENV-configured bots in v5.1.0.
    The channel is set by trusted handlers, never inferred from a linked account.
    """
    if not settings.is_cispay_enabled():
        return None
    if telegram_checkout and not getattr(user, 'telegram_id', None):
        return None
    config = None if telegram_checkout else await get_config_by_method_id(db, 'cispay')
    if config is not None:
        if user is None and (
            config.user_type_filter != 'all'
            or config.first_topup_filter != 'any'
            or config.promo_group_filter_mode == 'selected'
        ):
            return None
        methods = await get_enabled_methods_for_user(
            db, user, is_first_topup=not getattr(user, 'has_made_first_topup', False) if user else None
        )
        policy = next((method for method in methods if method['id'] == 'cispay'), None)
        if policy is None:
            return None
        policy = dict(policy)
    else:
        default = _get_method_defaults()['cispay']
        policy = {
            'id': 'cispay',
            'name': default['default_display_name'],
            'min_amount_kopeks': default['default_min'],
            'max_amount_kopeks': default['default_max'],
            'options': default['available_sub_options'],
        }
    enabled = set(settings.get_cispay_methods())
    policy['options'] = [option for option in (policy.get('options') or []) if option['id'] in enabled]
    allowed = {option['id'] for option in policy['options']}
    if not allowed:
        return None
    requested = payment_method_type.lower() if isinstance(payment_method_type, str) else payment_method_type
    if requested is not None and requested not in allowed:
        return None
    selected = requested or next((method for method in ('card', 'sbp') if method in allowed), None)
    policy['selected_method'] = selected.upper() if selected else None
    if selected == 'card':
        policy['min_amount_kopeks'] = max(policy['min_amount_kopeks'], 5000)
    return policy
