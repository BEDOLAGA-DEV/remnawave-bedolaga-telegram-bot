from datetime import UTC, datetime, time, timedelta


def _aware(dt: datetime | None) -> datetime | None:
    """Ensure datetime is timezone-aware (handles pre-TIMESTAMPTZ databases)."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


from enum import Enum, StrEnum

import structlog
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Table,
    Text,
    Time,
    TypeDecorator,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import Mapped, backref, mapped_column, relationship, validates
from sqlalchemy.sql import func


logger = structlog.get_logger(__name__)


class AwareDateTime(TypeDecorator):
    """DateTime that auto-converts naive values to UTC-aware on load from DB.

    Handles pre-TIMESTAMPTZ databases that return naive datetimes.
    """

    impl = DateTime
    cache_ok = True

    def __init__(self):
        super().__init__(timezone=True)

    def process_result_value(self, value, dialect):
        if value is not None and isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value


Base = declarative_base()


server_squad_promo_groups = Table(
    'server_squad_promo_groups',
    Base.metadata,
    Column(
        'server_squad_id',
        Integer,
        ForeignKey('server_squads.id', ondelete='CASCADE'),
        primary_key=True,
    ),
    Column(
        'promo_group_id',
        Integer,
        ForeignKey('promo_groups.id', ondelete='CASCADE'),
        primary_key=True,
    ),
)


# M2M таблица для связи тарифов с промогруппами (доступ к тарифу)
tariff_promo_groups = Table(
    'tariff_promo_groups',
    Base.metadata,
    Column(
        'tariff_id',
        Integer,
        ForeignKey('tariffs.id', ondelete='CASCADE'),
        primary_key=True,
    ),
    Column(
        'promo_group_id',
        Integer,
        ForeignKey('promo_groups.id', ondelete='CASCADE'),
        primary_key=True,
    ),
)


# M2M таблица для связи платёжных методов с промогруппами (условия показа)
payment_method_promo_groups = Table(
    'payment_method_promo_groups',
    Base.metadata,
    Column(
        'payment_method_config_id',
        Integer,
        ForeignKey('payment_method_configs.id', ondelete='CASCADE'),
        primary_key=True,
    ),
    Column(
        'promo_group_id',
        Integer,
        ForeignKey('promo_groups.id', ondelete='CASCADE'),
        primary_key=True,
    ),
)


class UserStatus(Enum):
    ACTIVE = 'active'
    BLOCKED = 'blocked'
    DELETED = 'deleted'


class SubscriptionStatus(Enum):
    TRIAL = 'trial'
    ACTIVE = 'active'
    EXPIRED = 'expired'
    DISABLED = 'disabled'
    LIMITED = 'limited'
    PENDING = 'pending'


class TransactionType(Enum):
    DEPOSIT = 'deposit'
    WITHDRAWAL = 'withdrawal'
    SUBSCRIPTION_PAYMENT = 'subscription_payment'
    REFUND = 'refund'
    FAILED_REFUND = 'failed_refund'
    REFERRAL_REWARD = 'referral_reward'
    POLL_REWARD = 'poll_reward'
    GIFT_PAYMENT = 'gift_payment'


class PromoCodeType(Enum):
    BALANCE = 'balance'
    SUBSCRIPTION_DAYS = 'subscription_days'
    TRIAL_SUBSCRIPTION = 'trial_subscription'
    PROMO_GROUP = 'promo_group'
    DISCOUNT = 'discount'  # Одноразовая процентная скидка (balance_bonus_kopeks = процент, subscription_days = часы)
    BALANCE_AND_DAYS = 'balance_and_days'  # Комбинированный: и бонус на баланс, и дни подписки одним кодом


class PaymentMethod(Enum):
    TELEGRAM_STARS = 'telegram_stars'
    TRIBUTE = 'tribute'
    YOOKASSA = 'yookassa'
    CRYPTOBOT = 'cryptobot'
    HELEKET = 'heleket'
    MULENPAY = 'mulenpay'
    PAL24 = 'pal24'
    WATA = 'wata'
    PLATEGA = 'platega'
    # СБП-автопродление Platega. В базу НЕ пишется: сами списания хранятся
    # обычными транзакциями с методом `platega`, а это значение служит ключом
    # отображения и маршрутизации в админке платежей. Без отдельного ключа
    # детали открывались бы роутом /platega/{id} и грузили бы строку
    # platega_payments с тем же номером — чужой платёж.
    PLATEGA_RECURRENT = 'platega_recurrent'
    CLOUDPAYMENTS = 'cloudpayments'
    FREEKASSA = 'freekassa'
    KASSA_AI = 'kassa_ai'
    RIOPAY = 'riopay'
    SEVERPAY = 'severpay'
    APPLE_IAP = 'apple_iap'
    ROLLYPAY = 'rollypay'
    OVERPAY = 'overpay'
    AURAPAY = 'aurapay'
    ETOPLATEZHI = 'etoplatezhi'
    ANTILOPAY = 'antilopay'
    JUPITER = 'jupiter'
    CISPAY = 'cispay'
    TABPAY = 'tabpay'
    ANORE = 'anore'
    PAYHOT = 'payhot'
    PARITYPAY = 'paritypay'
    DONUT = 'donut'
    LAVA = 'lava'
    CASHERA = 'cashera'
    LOLZTEAM = 'lolzteam'
    MANUAL = 'manual'
    BALANCE = 'balance'


class MainMenuButtonActionType(Enum):
    URL = 'url'
    MINI_APP = 'mini_app'


class MainMenuButtonVisibility(Enum):
    ALL = 'all'
    ADMINS = 'admins'
    SUBSCRIBERS = 'subscribers'


class WheelPrizeType(Enum):
    """Типы призов на колесе удачи."""

    SUBSCRIPTION_DAYS = 'subscription_days'
    BALANCE_BONUS = 'balance_bonus'
    TRAFFIC_GB = 'traffic_gb'
    PROMOCODE = 'promocode'
    NOTHING = 'nothing'


class WheelSpinPaymentType(Enum):
    """Способы оплаты спина колеса."""

    TELEGRAM_STARS = 'telegram_stars'
    SUBSCRIPTION_DAYS = 'subscription_days'


class YooKassaPayment(Base):
    __tablename__ = 'yookassa_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)
    yookassa_payment_id = Column(String(255), unique=True, nullable=False, index=True)
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(3), default='RUB', nullable=False)
    description = Column(Text, nullable=True)
    status = Column(String(50), nullable=False)
    is_paid = Column(Boolean, default=False)
    is_captured = Column(Boolean, default=False)
    confirmation_url = Column(Text, nullable=True)
    metadata_json = Column(JSON, nullable=True)
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)
    payment_method_type = Column(String(50), nullable=True)
    refundable = Column(Boolean, default=False)
    test_mode = Column(Boolean, default=False)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())
    yookassa_created_at = Column(AwareDateTime(), nullable=True)
    captured_at = Column(AwareDateTime(), nullable=True)
    user = relationship('User', backref='yookassa_payments')
    transaction = relationship('Transaction', backref='yookassa_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_succeeded(self) -> bool:
        return self.status == 'succeeded' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['canceled', 'failed']

    @property
    def can_be_captured(self) -> bool:
        return self.status == 'waiting_for_capture'

    def __repr__(self):
        return f'<YooKassaPayment(id={self.id}, yookassa_id={self.yookassa_payment_id}, amount={self.amount_rubles}₽, status={self.status})>'


class SavedPaymentMethod(Base):
    __tablename__ = 'saved_payment_methods'
    __table_args__ = (Index('ix_saved_payment_methods_user_active', 'user_id', 'is_active'),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)

    # YooKassa payment_method.id — ключ для рекуррентных списаний
    yookassa_payment_method_id = Column(String(255), unique=True, nullable=False, index=True)

    # Тип метода: bank_card, yoo_money, sberbank, tinkoff_bank, sbp, mir_pay
    method_type = Column(String(50), nullable=False, default='bank_card')

    # Отображаемые данные карты (маскированные)
    card_first6 = Column(String(6), nullable=True)
    card_last4 = Column(String(4), nullable=True)
    card_type = Column(String(50), nullable=True)  # Visa, MasterCard, Mir
    card_expiry_month = Column(String(2), nullable=True)
    card_expiry_year = Column(String(4), nullable=True)
    title = Column(String(255), nullable=True)  # "Bank card *4444"

    is_active = Column(Boolean, default=True)

    created_at = Column(AwareDateTime(), nullable=False, server_default=func.now())
    updated_at = Column(AwareDateTime(), nullable=False, server_default=func.now(), onupdate=func.now())

    user = relationship('User', backref='saved_payment_methods')

    def __repr__(self):
        return f'<SavedPaymentMethod(id={self.id}, user_id={self.user_id}, type={self.method_type}, last4={self.card_last4})>'


class CryptoBotPayment(Base):
    __tablename__ = 'cryptobot_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)

    invoice_id = Column(String(255), unique=True, nullable=False, index=True)
    amount = Column(String(50), nullable=False)
    asset = Column(String(10), nullable=False)

    status = Column(String(50), nullable=False)
    description = Column(Text, nullable=True)
    payload = Column(Text, nullable=True)

    bot_invoice_url = Column(Text, nullable=True)
    mini_app_invoice_url = Column(Text, nullable=True)
    web_app_invoice_url = Column(Text, nullable=True)

    paid_at = Column(AwareDateTime(), nullable=True)
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='cryptobot_payments')
    transaction = relationship('Transaction', backref='cryptobot_payment')

    @property
    def amount_float(self) -> float:
        try:
            return float(self.amount)
        except (ValueError, TypeError):
            return 0.0

    @property
    def is_paid(self) -> bool:
        return self.status == 'paid'

    @property
    def is_pending(self) -> bool:
        return self.status == 'active'

    @property
    def is_expired(self) -> bool:
        return self.status == 'expired'

    def __repr__(self):
        return f'<CryptoBotPayment(id={self.id}, invoice_id={self.invoice_id}, amount={self.amount} {self.asset}, status={self.status})>'


class AppleTransaction(Base):
    __tablename__ = 'apple_transactions'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    transaction_id = Column(String(64), unique=True, nullable=False, index=True)
    original_transaction_id = Column(String(64), nullable=True, index=True)
    product_id = Column(String(128), nullable=False)
    bundle_id = Column(String(255), nullable=False)
    amount_kopeks = Column(Integer, nullable=False)
    environment = Column(String(16), nullable=False)
    app_account_token = Column(String(36), nullable=True, index=True)
    web_order_line_item_id = Column(String(64), unique=True, nullable=True, index=True)
    storefront = Column(String(16), nullable=True)
    currency = Column(String(3), nullable=True)
    price_micros = Column(BigInteger, nullable=True)
    purchase_date = Column(AwareDateTime(), nullable=True)
    revocation_date = Column(AwareDateTime(), nullable=True)
    revocation_reason = Column(String(50), nullable=True)

    status = Column(String(50), default='verified')
    is_paid = Column(Boolean, default=True)
    paid_at = Column(AwareDateTime(), nullable=True)
    credited_at = Column(AwareDateTime(), nullable=True)
    refunded_at = Column(AwareDateTime(), nullable=True)
    refund_reversed_at = Column(AwareDateTime(), nullable=True)

    transaction_id_fk = Column(Integer, ForeignKey('transactions.id'), nullable=True)
    signed_transaction_hash = Column(String(64), nullable=True, index=True)
    metadata_json = Column(JSON, nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='apple_transactions')
    transaction = relationship('Transaction', backref='apple_transaction')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    def __repr__(self):
        return f'<AppleTransaction(id={self.id}, txn={self.transaction_id}, product={self.product_id}, status={self.status})>'


class AppleIAPAccount(Base):
    __tablename__ = 'apple_iap_accounts'
    __table_args__ = (
        UniqueConstraint('user_id', name='uq_apple_iap_accounts_user_id'),
        UniqueConstraint('account_token_uuid', name='uq_apple_iap_accounts_token'),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    account_token_uuid = Column(String(36), nullable=False)
    created_at = Column(AwareDateTime(), default=func.now())
    rotated_at = Column(AwareDateTime(), nullable=True)
    disabled_at = Column(AwareDateTime(), nullable=True)

    user = relationship('User', backref='apple_iap_account')

    def __repr__(self):
        return f'<AppleIAPAccount(id={self.id}, user_id={self.user_id})>'


class AppleNotification(Base):
    __tablename__ = 'apple_notifications'

    id = Column(Integer, primary_key=True, index=True)
    notification_uuid = Column(String(64), unique=True, nullable=False, index=True)
    notification_type = Column(String(64), nullable=False, index=True)
    subtype = Column(String(64), nullable=True)
    environment = Column(String(16), nullable=True, index=True)
    transaction_id = Column(String(64), nullable=True, index=True)
    original_transaction_id = Column(String(64), nullable=True, index=True)
    status = Column(String(32), nullable=False, default='received')
    error = Column(Text, nullable=True)
    payload_hash = Column(String(64), unique=True, nullable=False, index=True)
    metadata_json = Column(JSON, nullable=True)
    received_at = Column(AwareDateTime(), default=func.now())
    processed_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    def __repr__(self):
        return (
            f'<AppleNotification(uuid={self.notification_uuid}, type={self.notification_type}, status={self.status})>'
        )


class AppleIAPAbuseEvent(Base):
    __tablename__ = 'apple_iap_abuse_events'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    event_type = Column(String(64), nullable=False, index=True)
    severity = Column(String(16), nullable=False, default='warning')
    transaction_id = Column(String(64), nullable=True, index=True)
    product_id = Column(String(128), nullable=True)
    ip_address = Column(String(64), nullable=True)
    details_json = Column(JSON, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())

    user = relationship('User', backref='apple_iap_abuse_events')

    def __repr__(self):
        return f'<AppleIAPAbuseEvent(type={self.event_type}, user_id={self.user_id})>'


class HeleketPayment(Base):
    __tablename__ = 'heleket_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)

    uuid = Column(String(255), unique=True, nullable=False, index=True)
    order_id = Column(String(128), unique=True, nullable=False, index=True)

    amount = Column(String(50), nullable=False)
    currency = Column(String(10), nullable=False)
    payer_amount = Column(String(50), nullable=True)
    payer_currency = Column(String(10), nullable=True)
    exchange_rate = Column(Float, nullable=True)
    discount_percent = Column(Integer, nullable=True)

    status = Column(String(50), nullable=False)
    payment_url = Column(Text, nullable=True)
    metadata_json = Column(JSON, nullable=True)

    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='heleket_payments')
    transaction = relationship('Transaction', backref='heleket_payment')

    @property
    def amount_float(self) -> float:
        try:
            return float(self.amount)
        except (TypeError, ValueError):
            return 0.0

    @property
    def amount_kopeks(self) -> int:
        return int(round(self.amount_float * 100))

    @property
    def payer_amount_float(self) -> float:
        try:
            return float(self.payer_amount) if self.payer_amount is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    @property
    def is_paid(self) -> bool:
        return self.status in {'paid', 'paid_over'}

    def __repr__(self):
        return (
            f'<HeleketPayment(id={self.id}, uuid={self.uuid}, order_id={self.order_id}, amount={self.amount}'
            f' {self.currency}, status={self.status})>'
        )


class MulenPayPayment(Base):
    __tablename__ = 'mulenpay_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)

    mulen_payment_id = Column(Integer, nullable=True, index=True)
    uuid = Column(String(255), unique=True, nullable=False, index=True)
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    status = Column(String(50), nullable=False, default='created')
    is_paid = Column(Boolean, default=False)
    paid_at = Column(AwareDateTime(), nullable=True)

    payment_url = Column(Text, nullable=True)
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='mulenpay_payments')
    transaction = relationship('Transaction', backref='mulenpay_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<MulenPayPayment(id={self.id}, mulen_id={self.mulen_payment_id}, amount={self.amount_rubles}₽, status={self.status})>'


class Pal24Payment(Base):
    __tablename__ = 'pal24_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)

    bill_id = Column(String(255), unique=True, nullable=False, index=True)
    order_id = Column(String(255), nullable=True, index=True)
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)
    type = Column(String(20), nullable=False, default='normal')

    status = Column(String(50), nullable=False, default='NEW')
    is_active = Column(Boolean, default=True)
    is_paid = Column(Boolean, default=False)
    paid_at = Column(AwareDateTime(), nullable=True)
    last_status = Column(String(50), nullable=True)
    last_status_checked_at = Column(AwareDateTime(), nullable=True)

    link_url = Column(Text, nullable=True)
    link_page_url = Column(Text, nullable=True)
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    payment_id = Column(String(255), nullable=True, index=True)
    payment_status = Column(String(50), nullable=True)
    payment_method = Column(String(50), nullable=True)
    balance_amount = Column(String(50), nullable=True)
    balance_currency = Column(String(10), nullable=True)
    payer_account = Column(String(255), nullable=True)

    ttl = Column(Integer, nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)

    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='pal24_payments')
    transaction = relationship('Transaction', backref='pal24_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status in {'NEW', 'PROCESS'}

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (
            f'<Pal24Payment(id={self.id}, bill_id={self.bill_id}, amount={self.amount_rubles}₽, status={self.status})>'
        )


class WataPayment(Base):
    __tablename__ = 'wata_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)

    payment_link_id = Column(String(64), unique=True, nullable=False, index=True)
    order_id = Column(String(255), nullable=True, index=True)
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)
    type = Column(String(50), nullable=True)

    status = Column(String(50), nullable=False, default='Opened')
    is_paid = Column(Boolean, default=False)
    paid_at = Column(AwareDateTime(), nullable=True)
    last_status = Column(String(50), nullable=True)
    terminal_public_id = Column(String(64), nullable=True)

    url = Column(Text, nullable=True)
    success_redirect_url = Column(Text, nullable=True)
    fail_redirect_url = Column(Text, nullable=True)
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    expires_at = Column(AwareDateTime(), nullable=True)

    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='wata_payments')
    transaction = relationship('Transaction', backref='wata_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<WataPayment(id={self.id}, link_id={self.payment_link_id}, amount={self.amount_rubles}₽, status={self.status})>'


class PlategaPayment(Base):
    __tablename__ = 'platega_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)

    platega_transaction_id = Column(String(255), unique=True, nullable=True, index=True)
    correlation_id = Column(String(64), unique=True, nullable=False, index=True)
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    payment_method_code = Column(Integer, nullable=False)
    status = Column(String(50), nullable=False, default='PENDING')
    is_paid = Column(Boolean, default=False)
    paid_at = Column(AwareDateTime(), nullable=True)

    redirect_url = Column(Text, nullable=True)
    return_url = Column(Text, nullable=True)
    failed_url = Column(Text, nullable=True)
    payload = Column(String(255), nullable=True)
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    expires_at = Column(AwareDateTime(), nullable=True)

    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='platega_payments')
    transaction = relationship('Transaction', backref='platega_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<PlategaPayment(id={self.id}, transaction_id={self.platega_transaction_id}, amount={self.amount_rubles}₽, status={self.status}, method={self.payment_method_code})>'


class PlategaSubscription(Base):
    __tablename__ = 'platega_subscriptions'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='CASCADE'), nullable=False, index=True)
    tariff_id = Column(Integer, ForeignKey('tariffs.id'), nullable=True)

    platega_subscription_id = Column(String(255), unique=True, nullable=True, index=True)
    interval = Column(Integer, nullable=False)  # 1=day,2=week,3=month,4=year
    charge_days = Column(Integer, nullable=False)  # шаг продления за одно списание
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')

    status = Column(String(20), nullable=False, default='PENDING')  # PENDING/ACTIVE/PAST_DUE/CANCELLED/FAILED
    redirect_url = Column(Text, nullable=True)
    next_charge_at = Column(AwareDateTime(), nullable=True)
    last_charge_at = Column(AwareDateTime(), nullable=True)
    last_charge_external_id = Column(String(255), nullable=True)  # идемпотентность коллбека по charge Id
    charges_success = Column(Integer, nullable=False, default=0)
    charges_failed = Column(Integer, nullable=False, default=0)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='platega_subscriptions')
    subscription = relationship('Subscription', backref='platega_subscriptions')

    __table_args__ = (
        Index('ix_platega_subscriptions_user_active', 'user_id', 'status'),
        # Одна живая привязка на подписку: гонка конкурентного enable проходит
        # идемпотентную проверку ДО вставки — индекс делает вторую вставку
        # IntegrityError, сервис возвращает существующую запись (миграция 0100).
        Index(
            'uq_platega_subscriptions_alive',
            'subscription_id',
            unique=True,
            postgresql_where=text("status IN ('PENDING', 'ACTIVE', 'PAST_DUE')"),
            sqlite_where=text("status IN ('PENDING', 'ACTIVE', 'PAST_DUE')"),
        ),
    )

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100


class LavaSubscription(Base):
    """Рекуррентная подписка Lava, привязанная к подписке бота.

    Аналог :class:`PlategaSubscription`. Отличие: сумма и периодичность заданы
    ПРОДУКТОМ в кабинете Lava (``lava_product_id``), а не выводятся из тарифа —
    ``charge_days`` копируется из продукта на момент оформления.
    """

    __tablename__ = 'lava_subscriptions'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='CASCADE'), nullable=False, index=True)
    tariff_id = Column(Integer, ForeignKey('tariffs.id'), nullable=True)

    lava_subscription_id = Column(String(255), unique=True, nullable=True, index=True)
    lava_product_id = Column(String(255), nullable=False)
    lava_consumer_id = Column(String(255), nullable=True)
    # orderId подписки: по нему вебхук отличает списание по подписке от инвойса
    order_id = Column(String(255), unique=True, nullable=False, index=True)

    charge_days = Column(Integer, nullable=False)  # шаг продления за одно списание
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')

    status = Column(String(20), nullable=False, default='PENDING')  # PENDING/ACTIVE/PAST_DUE/CANCELLED/FAILED
    redirect_url = Column(Text, nullable=True)
    next_charge_at = Column(AwareDateTime(), nullable=True)
    last_charge_at = Column(AwareDateTime(), nullable=True)
    last_charge_external_id = Column(String(255), nullable=True)  # идемпотентность коллбека по invoice_id
    charges_success = Column(Integer, nullable=False, default=0)
    charges_failed = Column(Integer, nullable=False, default=0)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='lava_subscriptions')
    subscription = relationship('Subscription', backref='lava_subscriptions')

    __table_args__ = (
        Index('ix_lava_subscriptions_user_active', 'user_id', 'status'),
        # Одна живая привязка на подписку: проигравший гонку enable ловит
        # IntegrityError и возвращает победителя (зеркало Platega).
        Index(
            'uq_lava_subscriptions_alive',
            'subscription_id',
            unique=True,
            postgresql_where=text("status IN ('PENDING', 'ACTIVE', 'PAST_DUE')"),
            sqlite_where=text("status IN ('PENDING', 'ACTIVE', 'PAST_DUE')"),
        ),
    )

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100


class CasheraSubscription(Base):
    """Подписка Cashera (sbp_recurring), привязанная к подписке бота.

    Push-модель, как у :class:`PlategaSubscription`: клиент один раз подтверждает
    подписку по ``redirect_url``, дальше Cashera списывает сама по интервалу, а
    каждое списание приходит вебхуком ``transaction.status_updated`` с объектом
    ``subscription``. Сумма и интервал задаются нами при оформлении.
    """

    __tablename__ = 'cashera_subscriptions'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='CASCADE'), nullable=False, index=True)
    tariff_id = Column(Integer, ForeignKey('tariffs.id'), nullable=True)

    cashera_subscription_uuid = Column(String(64), unique=True, nullable=True, index=True)
    # Наш external_id подписки (ключ идемпотентности создания у Cashera)
    external_id = Column(String(255), unique=True, nullable=False, index=True)
    interval = Column(String(16), nullable=False)  # daily / weekly / monthly / yearly
    charge_days = Column(Integer, nullable=False)  # шаг продления за одно списание
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')

    status = Column(String(20), nullable=False, default='PENDING')  # PENDING/ACTIVE/PAST_DUE/CANCELLED/FAILED
    remote_status = Column(String(32), nullable=True)  # последний статус подписки у Cashera
    redirect_url = Column(Text, nullable=True)
    next_charge_at = Column(AwareDateTime(), nullable=True)
    last_charge_at = Column(AwareDateTime(), nullable=True)
    last_charge_external_id = Column(String(255), nullable=True)  # uuid последнего списания
    charges_success = Column(Integer, nullable=False, default=0)
    charges_failed = Column(Integer, nullable=False, default=0)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='cashera_subscriptions')
    subscription = relationship('Subscription', backref='cashera_subscriptions')

    __table_args__ = (
        Index('ix_cashera_subscriptions_user_active', 'user_id', 'status'),
        # Одна живая привязка на подписку: проигравший гонку enable ловит IntegrityError.
        Index(
            'uq_cashera_subscriptions_alive',
            'subscription_id',
            unique=True,
            postgresql_where=text("status IN ('PENDING', 'ACTIVE', 'PAST_DUE')"),
            sqlite_where=text("status IN ('PENDING', 'ACTIVE', 'PAST_DUE')"),
        ),
    )

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100


class CisPaySubscription(Base):
    """Durable recurring agreement; keep financial identity after account deletion."""

    __tablename__ = 'cispay_subscriptions'
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='SET NULL'), nullable=True, index=True)
    owner_id = Column(Integer, nullable=False)
    shop_id = Column(String(64), nullable=False)
    checkout_id = Column(String(36), nullable=False)
    provider_id = Column(String(36), nullable=True)
    snapshot = Column(JSON, nullable=False)
    purpose = Column(String(255), nullable=False)
    status = Column(String(32), nullable=False, default='CREATING')
    remote_status = Column(String(20), nullable=True)
    redirect_url = Column(Text, nullable=True)
    reason = Column(String(64), nullable=True)
    next_charge_at = Column(AwareDateTime(), nullable=True)
    last_charge_at = Column(AwareDateTime(), nullable=True)
    expected_end_date = Column(AwareDateTime(), nullable=True)
    request_started_at = Column(AwareDateTime(), nullable=True)
    retry_at = Column(AwareDateTime(), nullable=True)
    last_reconciled_at = Column(AwareDateTime(), nullable=True)
    reconcile_offset = Column(Integer, nullable=False, default=0)
    recovery_candidates = Column(JSON, nullable=False, default=list)
    created_at = Column(AwareDateTime(), default=func.now(), nullable=False)
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now(), nullable=False)
    __table_args__ = (
        UniqueConstraint('shop_id', 'checkout_id', name='uq_cispay_subscription_checkout'),
        UniqueConstraint('shop_id', 'provider_id', name='uq_cispay_subscription_remote'),
        Index(
            'uq_cispay_subscription_live_target',
            'subscription_id',
            unique=True,
            postgresql_where=text(
                "status IN ('CREATING','CREATION_UNKNOWN','PENDING','ACTIVE','PAUSED','CANCEL_PENDING')"
            ),
            sqlite_where=text("status IN ('CREATING','CREATION_UNKNOWN','PENDING','ACTIVE','PAUSED','CANCEL_PENDING')"),
        ),
        Index(
            'uq_cispay_subscription_unresolved_owner',
            'shop_id',
            'owner_id',
            unique=True,
            postgresql_where=text("status IN ('CREATING','CREATION_UNKNOWN')"),
            sqlite_where=text("status IN ('CREATING','CREATION_UNKNOWN')"),
        ),
    )


class CisPaySubscriptionCharge(Base):
    __tablename__ = 'cispay_subscription_charges'
    id = Column(Integer, primary_key=True)
    agreement_id = Column(Integer, ForeignKey('cispay_subscriptions.id'), nullable=False, index=True)
    shop_id = Column(String(64), nullable=False)
    provider_transaction_id = Column(String(36), nullable=False)
    amount_kopeks = Column(Integer, nullable=False)
    status = Column(String(32), nullable=False)
    transaction_id = Column(Integer, ForeignKey('transactions.id', ondelete='SET NULL'), nullable=True)
    paid_at = Column(AwareDateTime(), nullable=True)
    delivery_completed_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now(), nullable=False)
    __table_args__ = (UniqueConstraint('shop_id', 'provider_transaction_id', name='uq_cispay_subscription_charge'),)


class CisPaySubscriptionEvent(Base):
    __tablename__ = 'cispay_subscription_events'
    id = Column(Integer, primary_key=True)
    shop_id = Column(String(64), nullable=False)
    event_key = Column(String(100), nullable=False)
    provider_subscription_id = Column(String(36), nullable=False, index=True)
    payload = Column(JSON, nullable=False)
    processed_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now(), nullable=False)
    __table_args__ = (UniqueConstraint('shop_id', 'event_key', name='uq_cispay_subscription_event'),)


class CloudPaymentsPayment(Base):
    __tablename__ = 'cloudpayments_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)

    # CloudPayments идентификаторы
    transaction_id_cp = Column(BigInteger, unique=True, nullable=True, index=True)  # TransactionId от CloudPayments
    invoice_id = Column(String(255), unique=True, nullable=False, index=True)  # Наш InvoiceId

    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    status = Column(String(50), nullable=False, default='pending')  # pending, completed, failed, authorized
    is_paid = Column(Boolean, default=False)
    paid_at = Column(AwareDateTime(), nullable=True)

    # Данные карты (маскированные)
    card_first_six = Column(String(6), nullable=True)
    card_last_four = Column(String(4), nullable=True)
    card_type = Column(String(50), nullable=True)  # Visa, MasterCard, etc.
    card_exp_date = Column(String(10), nullable=True)  # MM/YY

    # Токен для рекуррентных платежей
    token = Column(String(255), nullable=True)

    # URL для оплаты (виджет)
    payment_url = Column(Text, nullable=True)

    # Email плательщика
    email = Column(String(255), nullable=True)

    # Тестовый режим
    test_mode = Column(Boolean, default=False)

    # Дополнительные данные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Связь с транзакцией в нашей системе
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', backref='cloudpayments_payments')
    transaction = relationship('Transaction', backref='cloudpayments_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_completed(self) -> bool:
        return self.status == 'completed' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status == 'failed'

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<CloudPaymentsPayment(id={self.id}, invoice={self.invoice_id}, amount={self.amount_rubles}₽, status={self.status})>'


class FreekassaPayment(Base):
    __tablename__ = 'freekassa_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш ID заказа
    freekassa_order_id = Column(String(64), unique=True, nullable=True, index=True)  # intid от Freekassa

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')  # pending, success, failed, expired
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_system_id = Column(Integer, nullable=True)  # ID платежной системы FK

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='freekassa_payments')
    transaction = relationship('Transaction', backref='freekassa_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<FreekassaPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class KassaAiPayment(Base):
    """Платежи через KassaAI (api.fk.life)."""

    __tablename__ = 'kassa_ai_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш ID заказа
    kassa_ai_order_id = Column(String(64), unique=True, nullable=True, index=True)  # orderId от KassaAI

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')  # pending, success, failed, expired
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_system_id = Column(Integer, nullable=True)  # ID платежной системы (44=СБП, 36=Карты, 43=SberPay)

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='kassa_ai_payments')
    transaction = relationship('Transaction', backref='kassa_ai_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<KassaAiPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class RioPayPayment(Base):
    """Платежи через RioPay (api.riopay.online)."""

    __tablename__ = 'riopay_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш internal ID
    riopay_order_id = Column(String(64), unique=True, nullable=True, index=True)  # UUID от RioPay

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')  # pending, success, failed, expired, canceled
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)  # CARD, SBP

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='riopay_payments')
    transaction = relationship('Transaction', backref='riopay_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'canceled']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<RioPayPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class SeverPayPayment(Base):
    """Платежи через SeverPay (severpay.io)."""

    __tablename__ = 'severpay_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш internal ID
    severpay_id = Column(String(64), unique=True, nullable=True, index=True)  # ID от SeverPay
    severpay_uid = Column(String(64), unique=True, nullable=True, index=True)  # UID от SeverPay

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='severpay_payments')
    transaction = relationship('Transaction', backref='severpay_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'declined', 'amount_mismatch']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<SeverPayPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class RollyPayPayment(Base):
    """Платежи через RollyPay (rollypay.io)."""

    __tablename__ = 'rollypay_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш internal ID
    rollypay_payment_id = Column(String(128), unique=True, nullable=True, index=True)  # pay_uuid от RollyPay

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='rollypay_payments')
    transaction = relationship('Transaction', backref='rollypay_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'canceled', 'chargeback', 'amount_mismatch']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<RollyPayPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class OverpayPayment(Base):
    """Платежи через Overpay (pay.overpay.io)."""

    __tablename__ = 'overpay_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш internal ID
    overpay_payment_id = Column(String(128), unique=True, nullable=True, index=True)  # ID от Overpay

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='overpay_payments')
    transaction = relationship('Transaction', backref='overpay_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'canceled', 'chargeback', 'amount_mismatch']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<OverpayPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class AuraPayPayment(Base):
    """Платежи через AuraPay (aurapay.tech)."""

    __tablename__ = 'aurapay_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш internal ID
    aurapay_invoice_id = Column(String(128), unique=True, nullable=True, index=True)  # UUID от AuraPay

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='aurapay_payments')
    transaction = relationship('Transaction', backref='aurapay_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'canceled', 'amount_mismatch']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<AuraPayPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class EtoplatezhiPayment(Base):
    """Платежи через Etoplatezhi (paymentpage.etoplatezhi.ru)."""

    __tablename__ = 'etoplatezhi_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш internal ID
    etoplatezhi_payment_id = Column(String(128), unique=True, nullable=True, index=True)  # ID от Etoplatezhi

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='etoplatezhi_payments')
    transaction = relationship('Transaction', backref='etoplatezhi_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'canceled', 'amount_mismatch']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<EtoplatezhiPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class AntilopayPayment(Base):
    """Платежи через Antilopay (lk.antilopay.com)."""

    __tablename__ = 'antilopay_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш internal ID
    antilopay_payment_id = Column(String(128), unique=True, nullable=True, index=True)  # ID от Antilopay (APAY...)

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='antilopay_payments')
    transaction = relationship('Transaction', backref='antilopay_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'canceled', 'amount_mismatch']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<AntilopayPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class JupiterPayment(Base):
    """Платежи через Jupiter (FPGate P2P v2.1, app.juppiter.tech)."""

    __tablename__ = 'jupiter_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш internal ID
    jupiter_transaction_id = Column(String(128), unique=True, nullable=True, index=True)  # transaction_id от Jupiter

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)  # qrcode_url из details (если есть)
    payment_method = Column(String(32), nullable=True)  # 'sbp' и т.д.

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='jupiter_payments')
    transaction = relationship('Transaction', backref='jupiter_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'cancelled', 'amount_mismatch', 'declined', 'error']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<JupiterPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class DonutPayment(Base):
    """Платежи через Donut P2P (gw.donut.business)."""

    __tablename__ = 'donut_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш internal ID
    donut_transaction_id = Column(String(128), unique=True, nullable=True, index=True)  # transaction_id от Donut

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)  # redirect_url или qrcode_url
    payment_method = Column(String(32), nullable=True)  # 'card', 'sbp', 'sbp_qr'

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='donut_payments')
    transaction = relationship('Transaction', backref='donut_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status in ('pending', 'created', 'processing')

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'cancelled', 'amount_mismatch', 'error']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f'<DonutPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'


class LavaPayment(Base):
    """Платежи через Lava Business (gate.lava.ru)."""

    __tablename__ = 'lava_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш orderId
    lava_invoice_id = Column(String(128), unique=True, nullable=True, index=True)  # invoice_id (UUID) от Lava

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)  # 'card', 'sbp' и т.д.

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='lava_payments')
    transaction = relationship('Transaction', backref='lava_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status in ('pending', 'created', 'processing')

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'cancel', 'cancelled', 'amount_mismatch', 'error']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (
            f'<LavaPayment(id={self.id}, order_id={self.order_id}, amount={self.amount_rubles}₽, status={self.status})>'
        )


class CisPayPayment(Base):
    """Платежи через cisPay (api.cispay.app, H2H карта/СБП)."""

    __tablename__ = 'cispay_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш order_id
    cispay_payment_id = Column(String(64), unique=True, nullable=True, index=True)  # id (UUIDv7) от cisPay

    # Суммы
    amount_kopeks = Column(Integer, nullable=False)
    # Сумма к оплате покупателем (может включать комиссию, если её платит покупатель)
    charged_amount_kopeks = Column(Integer, nullable=True)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)
    is_sandbox = Column(Boolean, nullable=False, default=False, server_default='false')

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)  # 'CARD' / 'SBP' / 'CRYPTO'

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    next_check_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='cispay_payments')
    transaction = relationship('Transaction', backref='cispay_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid and not self.is_sandbox

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'declined', 'expired', 'refunded', 'amount_mismatch', 'error']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (
            f'<CisPayPayment(id={self.id}, order_id={self.order_id}, '
            f'amount={self.amount_rubles}₽, status={self.status})>'
        )


class CasheraPayment(Base):
    """Платежи через Cashera (api.cashera.cash): СБП, карты, крипта, CryptoBot."""

    __tablename__ = 'cashera_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы: наш external_id (ключ идемпотентности Cashera) и uuid транзакции Cashera
    order_id = Column(String(64), unique=True, nullable=False, index=True)
    cashera_uuid = Column(String(64), unique=True, nullable=True, index=True)

    # Суммы — копейки (минорные единицы RUB)
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы: наш внутренний и последний сырой статус Cashera (идемпотентность вебхуков)
    status = Column(String(32), nullable=False, default='pending')
    cashera_status = Column(String(32), nullable=True)
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)  # sbp / card / mastercard / crypto / cryptobot

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='cashera_payments')
    transaction = relationship('Transaction', backref='cashera_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'refunded', 'chargeback', 'amount_mismatch', 'error']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (
            f'<CasheraPayment(id={self.id}, order_id={self.order_id}, '
            f'amount={self.amount_rubles}₽, status={self.status})>'
        )


class AnorePayment(Base):
    """Hosted Anore invoices; acceptance and money share one transaction."""

    __tablename__ = 'anore_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    order_id = Column(String(64), unique=True, nullable=False, index=True)
    anore_payment_id = Column(String(128), unique=True, nullable=True, index=True)
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)
    status = Column(String(32), nullable=False, default='new')
    is_paid = Column(Boolean, nullable=False, default=False)
    is_test = Column(Boolean, nullable=False, default=False)
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)
    processed_events = Column(JSON, nullable=True)
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    last_checked_at = Column(AwareDateTime(), nullable=True)
    next_check_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)
    user = relationship('User', backref='anore_payments')
    transaction = relationship('Transaction', backref='anore_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return not self.is_paid and self.status == 'new'

    @property
    def is_success(self) -> bool:
        return self.is_paid and self.status == 'paid'

    @property
    def is_failed(self) -> bool:
        return self.status == 'expired'


class PayHotPayment(Base):
    """Hosted PayHot invoices; acceptance and money share one transaction."""

    __tablename__ = 'payhot_payments'
    __table_args__ = (CheckConstraint("amount_kopeks > 0 AND currency = 'RUB'", name='ck_payhot_rub_principal'),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    order_id = Column(String(64), unique=True, nullable=False, index=True)
    payhot_payment_id = Column(String(128), unique=True, nullable=True, index=True)
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)
    status = Column(String(32), nullable=False, default='creating')
    is_paid = Column(Boolean, nullable=False, default=False)
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)
    metadata_json = Column(JSON, nullable=True)
    request_payload = Column(JSON, nullable=True)
    fulfillment_state = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)
    processed_events = Column(JSON, nullable=True)
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    last_checked_at = Column(AwareDateTime(), nullable=True)
    next_check_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)
    user = relationship('User', backref='payhot_payments')
    transaction = relationship('Transaction', backref='payhot_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return not self.is_paid and self.status not in ('succeeded', 'refunded', 'partially_refunded')

    @property
    def is_success(self) -> bool:
        return self.is_paid and self.status == 'succeeded'

    @property
    def is_failed(self) -> bool:
        return self.status in ('failed', 'cancelled')


class PayHotAgreement(Base):
    """Immutable consent identity retained after customer/subscription deletion."""

    __tablename__ = 'payhot_agreements'
    __table_args__ = (
        UniqueConstraint('owner_id', 'checkout_id', name='uq_payhot_agreement_checkout'),
        Index(
            'uq_payhot_agreement_live_target',
            'subscription_id',
            unique=True,
            postgresql_where=text(
                "status IN ('CREATING','CREATION_UNKNOWN','PENDING','ACTIVE','PAUSED','CANCEL_PENDING')"
            ),
        ),
    )
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='SET NULL'), nullable=True, index=True)
    owner_id = Column(Integer, nullable=False)
    checkout_id = Column(String(128), nullable=False)
    mandate_id = Column(String(128), unique=True, nullable=True)
    first_payment_id = Column(Integer, ForeignKey('payhot_payments.id', ondelete='SET NULL'), nullable=True)
    consent_snapshot = Column(JSON, nullable=False)
    status = Column(String(32), nullable=False, default='CREATING')
    cancel_requested_at = Column(AwareDateTime(), nullable=True)
    next_charge_at = Column(AwareDateTime(), nullable=True)
    reason = Column(String(64), nullable=True)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now())
    updated_at = Column(AwareDateTime(), nullable=False, default=func.now(), onupdate=func.now())


class PayHotChargeAttempt(Base):
    """One immutable provider request per merchant billing cycle."""

    __tablename__ = 'payhot_charge_attempts'
    __table_args__ = (
        UniqueConstraint('agreement_id', 'cycle_key', name='uq_payhot_charge_cycle'),
        UniqueConstraint('agreement_id', 'expected_end_date', name='uq_payhot_charge_boundary'),
        Index(
            'uq_payhot_charge_unresolved',
            'agreement_id',
            unique=True,
            postgresql_where=text(
                "status IN ('RESERVED','UNKNOWN','PROCESSING','REVIEW','REFUND_REVIEW') OR (status = 'SUCCEEDED' AND delivery_completed_at IS NULL)"
            ),
        ),
        CheckConstraint("amount_kopeks > 0 AND currency = 'RUB'", name='ck_payhot_charge_rub_principal'),
    )
    id = Column(Integer, primary_key=True)
    agreement_id = Column(Integer, ForeignKey('payhot_agreements.id', ondelete='RESTRICT'), nullable=False, index=True)
    cycle_key = Column(String(128), nullable=False)
    provider_charge_id = Column(String(128), unique=True, nullable=True)
    idempotency_key = Column(String(128), unique=True, nullable=False)
    merchant_reference = Column(String(128), unique=True, nullable=False)
    request_payload = Column(JSON, nullable=False)
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    expected_end_date = Column(AwareDateTime(), nullable=False)
    status = Column(String(32), nullable=False, default='RESERVED')
    transaction_id = Column(Integer, ForeignKey('transactions.id', ondelete='SET NULL'), nullable=True)
    accepted_at = Column(AwareDateTime(), nullable=True)
    delivery_completed_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now())
    updated_at = Column(AwareDateTime(), nullable=False, default=func.now(), onupdate=func.now())


class TabPayPayment(Base):
    """Платежи через TabPay (tabpay.org, СБП и карты с 3-D Secure)."""

    __tablename__ = 'tabpay_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш orderId
    tabpay_payment_id = Column(String(64), unique=True, nullable=True, index=True)  # id (UUID) от TabPay

    # Суммы (TabPay считает только в копейках и только в рублях)
    amount_kopeks = Column(Integer, nullable=False)
    commission_kopeks = Column(Integer, nullable=True)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)
    # Платёж магазина-песочницы или тестовый вебхук из кабинета: баланс по нему
    # не зачисляется, деньги у провайдера не двигались.
    is_test = Column(Boolean, nullable=False, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)  # 'CARD' / 'SBP' / None (выбирает покупатель)

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)
    # Ключи уже обработанных вебхуков вида "{id}:{STATUS}". Повтор доставки и
    # поздняя оплата (EXPIRED -> SUCCESS) приходят одним и тем же телом, поэтому
    # идемпотентность считается по паре (id, status), а не по факту оплаты.
    processed_events = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    # Ссылка не сгорает, пока покупатель не начал оплату, поэтому срок известен
    # только со стороны TabPay — заполняется, если провайдер его сообщил.
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='tabpay_payments')
    transaction = relationship('Transaction', backref='tabpay_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'declined', 'expired', 'refunded', 'canceled', 'amount_mismatch', 'error']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (
            f'<TabPayPayment(id={self.id}, order_id={self.order_id}, '
            f'amount={self.amount_rubles}₽, status={self.status})>'
        )


class LolzteamPayment(Base):
    """Платежи через Lolzteam Market Invoice API (prod-api.lzt.market/invoice)."""

    __tablename__ = 'lolzteam_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш payment_id для LZT
    lzt_invoice_id = Column(String(64), unique=True, nullable=True, index=True)  # invoice_id от LZT Market
    merchant_id = Column(String(64), nullable=True)

    # Суммы и валюта
    amount_kopeks = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, nullable=False, default=False)
    # Тестовый инвойс (is_test=true в LZT API): деньги не двигались,
    # баланс по такому платежу не зачисляется.
    is_test = Column(Boolean, nullable=False, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payer_user_id = Column(String(64), nullable=True)

    # Метаданные и идемпотентность вебхуков
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)
    processed_events = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='lolzteam_payments')
    transaction = relationship('Transaction', backref='lolzteam_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status in ('pending', 'not_paid')

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'expired', 'canceled', 'amount_mismatch', 'error']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (
            f'<LolzteamPayment(id={self.id}, order_id={self.order_id}, '
            f'amount={self.amount_rubles} {self.currency}, status={self.status})>'
        )


class ParityPayPayment(Base):
    """Платежи через ParityPay (api.paritypay.net v2, СБП и карты)."""

    __tablename__ = 'paritypay_payments'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    # Идентификаторы
    order_id = Column(String(64), unique=True, nullable=False, index=True)  # Наш order_id
    paritypay_payment_id = Column(String(64), unique=True, nullable=True, index=True)  # id счёта в процессинге

    # Суммы. Провайдер считает в рублях дробным числом, у нас канон — копейки,
    # поэтому конвертация только через Decimal.
    amount_kopeks = Column(Integer, nullable=False)
    # Сколько зачислено на баланс кассы за вычетом комиссии (поле credited)
    credited_kopeks = Column(Integer, nullable=True)
    currency = Column(String(10), nullable=False, default='RUB')
    description = Column(Text, nullable=True)

    # Статусы
    status = Column(String(32), nullable=False, default='pending')
    is_paid = Column(Boolean, default=False)

    # Данные платежа
    payment_url = Column(Text, nullable=True)
    payment_method = Column(String(32), nullable=True)  # service: 'sbp' / 'card' / None

    # Метаданные
    metadata_json = Column(JSON, nullable=True)
    callback_payload = Column(JSON, nullable=True)
    # Ключи уже обработанных уведомлений вида "{id}:{STATUS}": повтор доставки
    # приходит тем же телом, а REFUNDED следует за PAID по тому же счёту.
    processed_events = Column(JSON, nullable=True)

    # Временные метки
    paid_at = Column(AwareDateTime(), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # Связь с транзакцией
    transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)

    # Relationships
    user = relationship('User', backref='paritypay_payments')
    transaction = relationship('Transaction', backref='paritypay_payment')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100

    @property
    def is_pending(self) -> bool:
        return self.status == 'pending'

    @property
    def is_success(self) -> bool:
        return self.status == 'success' and self.is_paid

    @property
    def is_failed(self) -> bool:
        return self.status in ['failed', 'declined', 'expired', 'refunded', 'amount_mismatch', 'error']

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (
            f'<ParityPayPayment(id={self.id}, order_id={self.order_id}, '
            f'amount={self.amount_rubles}₽, status={self.status})>'
        )


class PromoGroup(Base):
    __tablename__ = 'promo_groups'

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), unique=True, nullable=False)
    priority = Column(Integer, nullable=False, default=0, index=True)
    server_discount_percent = Column(Integer, nullable=False, default=0)
    traffic_discount_percent = Column(Integer, nullable=False, default=0)
    device_discount_percent = Column(Integer, nullable=False, default=0)
    period_discounts = Column(JSON, nullable=True, default=dict)
    auto_assign_total_spent_kopeks = Column(Integer, nullable=True, default=None)
    apply_discounts_to_addons = Column(Boolean, nullable=False, default=True)
    is_default = Column(Boolean, nullable=False, default=False)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    users = relationship('User', back_populates='promo_group')
    user_promo_groups = relationship('UserPromoGroup', back_populates='promo_group', cascade='all, delete-orphan')
    server_squads = relationship(
        'ServerSquad',
        secondary=server_squad_promo_groups,
        back_populates='allowed_promo_groups',
        lazy='selectin',
    )

    def _get_period_discounts_map(self) -> dict[int, int]:
        raw_discounts = self.period_discounts or {}

        if isinstance(raw_discounts, dict):
            items = raw_discounts.items()
        else:
            items = []

        normalized: dict[int, int] = {}

        for key, value in items:
            try:
                period = int(key)
                percent = int(value)
            except (TypeError, ValueError):
                continue

            normalized[period] = max(0, min(100, percent))

        return normalized

    def _get_period_discount(self, period_days: int | None) -> int:
        if not period_days:
            return 0

        discounts = self._get_period_discounts_map()

        if period_days in discounts:
            return discounts[period_days]

        if self.is_default:
            try:
                from app.config import settings

                if settings.is_base_promo_group_period_discount_enabled():
                    config_discounts = settings.get_base_promo_group_period_discounts()
                    return config_discounts.get(period_days, 0)
            except Exception:
                return 0

        return 0

    def get_discount_percent(self, category: str, period_days: int | None = None) -> int:
        if category == 'period':
            return max(0, min(100, self._get_period_discount(period_days)))

        mapping = {
            'servers': self.server_discount_percent,
            'traffic': self.traffic_discount_percent,
            'devices': self.device_discount_percent,
        }
        percent = mapping.get(category) or 0

        if percent == 0 and self.is_default:
            base_period_discount = self._get_period_discount(period_days)
            percent = max(percent, base_period_discount)

        return max(0, min(100, percent))


class UserPromoGroup(Base):
    """Таблица связи Many-to-Many между пользователями и промогруппами."""

    __tablename__ = 'user_promo_groups'

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    promo_group_id = Column(Integer, ForeignKey('promo_groups.id', ondelete='CASCADE'), primary_key=True)
    assigned_at = Column(AwareDateTime(), default=func.now())
    assigned_by = Column(String(50), default='system')

    user = relationship('User', back_populates='user_promo_groups')
    promo_group = relationship('PromoGroup', back_populates='user_promo_groups')

    def __repr__(self):
        return f"<UserPromoGroup(user_id={self.user_id}, promo_group_id={self.promo_group_id}, assigned_by='{self.assigned_by}')>"


class Tariff(Base):
    """Тарифный план для режима продаж 'Тарифы'."""

    __tablename__ = 'tariffs'

    id = Column(Integer, primary_key=True, index=True)

    # Основная информация
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    display_order = Column(Integer, default=0, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)

    # Параметры тарифа
    traffic_limit_gb = Column(Integer, nullable=False, default=100)  # 0 = безлимит
    device_limit = Column(Integer, nullable=False, default=1)
    device_price_kopeks = Column(
        Integer, nullable=True, default=None
    )  # Цена за доп. устройство (None = нельзя докупить)
    max_device_limit = Column(Integer, nullable=True, default=None)  # Макс. устройств (None = без ограничений)

    # Сквады (серверы) доступные в тарифе
    allowed_squads = Column(JSON, default=list)  # список UUID сквадов

    # Лимиты трафика по серверам (JSON: {"uuid": {"traffic_limit_gb": 100}, ...})
    # Если сервер не указан - используется общий traffic_limit_gb
    server_traffic_limits = Column(JSON, default=dict)

    # Цены на периоды в копейках (JSON: {"14": 30000, "30": 50000, "90": 120000, ...})
    period_prices = Column(JSON, nullable=False, default=dict)

    # Уровень тарифа (для визуального отображения, 1 = базовый)
    tier_level = Column(Integer, default=1, nullable=False)

    # Период, выделенный оператором как самый выгодный (число дней из period_prices).
    # Хранится днями, а не индексом: набор периодов правят, и индекс после правки
    # указывал бы на другой период. None = ничего не выделено.
    highlight_period_days = Column(Integer, nullable=True, default=None)

    # Сам тариф отмечен оператором как выгодный: выделяется в списке тарифов.
    # Отдельно от highlight_period_days — это разные экраны: сначала выбирают
    # тариф, потом период внутри него.
    is_highlighted = Column(Boolean, default=False, server_default='false', nullable=False)

    # Дополнительные настройки
    is_trial_available = Column(Boolean, default=False, nullable=False)  # Можно ли взять триал на этом тарифе
    allow_traffic_topup = Column(Boolean, default=True, nullable=False)  # Разрешена ли докупка трафика для этого тарифа

    # Докупка трафика
    traffic_topup_enabled = Column(Boolean, default=False, nullable=False)  # Разрешена ли докупка трафика
    # Пакеты трафика: JSON {"5": 5000, "10": 9000, "20": 15000} (ГБ: цена в копейках)
    traffic_topup_packages = Column(JSON, default=dict)
    # Максимальный лимит трафика после докупки (0 = без ограничений)
    max_topup_traffic_gb = Column(Integer, default=0, nullable=False)

    # Суточный тариф - ежедневное списание
    is_daily = Column(Boolean, default=False, nullable=False)  # Является ли тариф суточным
    daily_price_kopeks = Column(Integer, default=0, nullable=False)  # Цена за день в копейках

    # UUID продукта Lava для рекуррентных подписок: цена и периодичность списаний
    # задаются в кабинете Lava, здесь только привязка тарифа к продукту.
    lava_product_id = Column(String(255), nullable=True)

    # Произвольное количество дней
    custom_days_enabled = Column(Boolean, default=False, nullable=False)  # Разрешить произвольное кол-во дней
    price_per_day_kopeks = Column(Integer, default=0, nullable=False)  # Цена за 1 день в копейках
    min_days = Column(Integer, default=1, nullable=False)  # Минимальное количество дней
    max_days = Column(Integer, default=365, nullable=False)  # Максимальное количество дней

    # Произвольный трафик при покупке
    custom_traffic_enabled = Column(Boolean, default=False, nullable=False)  # Разрешить произвольный трафик
    traffic_price_per_gb_kopeks = Column(Integer, default=0, nullable=False)  # Цена за 1 ГБ в копейках
    min_traffic_gb = Column(Integer, default=1, nullable=False)  # Минимальный трафик в ГБ
    max_traffic_gb = Column(Integer, default=1000, nullable=False)  # Максимальный трафик в ГБ

    # Видимость в разделе подарков
    show_in_gift = Column(Boolean, default=True, server_default='true', nullable=False)

    # Режим сброса трафика: DAY, WEEK, MONTH, MONTH_ROLLING, MONTH_PAID_PERIOD, NO_RESET (по умолчанию берётся из конфига)
    traffic_reset_mode = Column(String(20), nullable=True, default=None)  # None = использовать глобальную настройку

    # Внешний сквад RemnaWave (UUID) — назначается пользователю при создании подписки
    external_squad_uuid = Column(String(255), nullable=True, default=None)

    # Свой тег панельного пользователя для тарифа (A–Z, 0–9, _, до 16). Побеждает общие
    # TRIAL_USER_TAG/PAID_SUBSCRIPTION_USER_TAG; None = общий тег из настроек.
    panel_tag = Column(String(16), nullable=True, default=None)

    # Дни триала на этом тарифе; None = глобальный TRIAL_DURATION_DAYS
    trial_duration_days = Column(Integer, nullable=True, default=None)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    # M2M связь с промогруппами (какие промогруппы имеют доступ к тарифу)
    allowed_promo_groups = relationship(
        'PromoGroup',
        secondary=tariff_promo_groups,
        lazy='selectin',
    )

    # Подписки на этом тарифе
    subscriptions = relationship('Subscription', back_populates='tariff')

    @property
    def is_unlimited_traffic(self) -> bool:
        """Проверяет, безлимитный ли трафик."""
        return self.traffic_limit_gb == 0

    def get_price_for_period(self, period_days: int) -> int | None:
        """Возвращает цену в копейках для указанного периода."""
        prices = self.period_prices or {}
        return prices.get(str(period_days))

    def has_configured_price_for_period(self, period_days: int) -> bool:
        """Настроена ли цена этого периода — бесплатный (0 ₽) считается настроенным.

        Признак верной настройки — наличие цены, а не её величина. Бесплатный
        тариф в проекте штатный (см. ``is_free``), и бот продаёт его, проверяя
        только наличие периода в ``period_prices``. Кабинет же считал нулевую
        цену признаком поломанной конфигурации и отказывал в покупке тарифа,
        который сам же показывал как «Бесплатно».

        Непроставленная цена (``None``) настроенной не считается — это и есть
        тот случай, ради которого проверка появилась.
        """
        if self.is_daily:
            return period_days <= 1
        prices = self.period_prices or {}
        if prices.get(str(period_days)) is not None:
            return True
        return self.can_purchase_custom_days() and self.get_price_for_custom_days(period_days) is not None

    @property
    def is_free(self) -> bool:
        """Тариф полностью бесплатный (все доступные цены = 0).

        Используется при смене тарифа: дни, наспамленные на бесплатном (0₽) тарифе,
        не переносятся на платный — см. extend_subscription / TARIFF_SWITCH_RESET_FREE_DAYS.
        """
        if self.is_daily:
            return (self.daily_price_kopeks or 0) <= 0
        prices = list((self.period_prices or {}).values())
        if not prices:
            return False
        return all((price or 0) <= 0 for price in prices)

    def get_available_periods(self) -> list[int]:
        """Возвращает список доступных периодов в днях."""
        prices = self.period_prices or {}
        return sorted([int(p) for p in prices.keys()])

    def get_purchasable_periods(self) -> list[int]:
        """Периоды, доступные для покупки, с учётом суточных тарифов.

        У суточных тарифов ``period_prices`` пуст — оплата идёт за день,
        поэтому единственный «период» покупки равен 1 дню. Для обычных
        тарифов поведение совпадает с :meth:`get_available_periods`.
        """
        if self.is_daily and self.daily_price_kopeks:
            return [1]
        return self.get_available_periods()

    def get_purchasable_price_for_period(self, period_days: int) -> int | None:
        """Цена за период с учётом суточных тарифов.

        Для суточного тарифа период в 1 день стоит ``daily_price_kopeks``;
        в остальных случаях используется обычная цена из ``period_prices``.
        """
        if self.is_daily and period_days == 1:
            return self.daily_price_kopeks or None
        return self.get_price_for_period(period_days)

    def get_shortest_period(self) -> int | None:
        """Возвращает минимальный доступный период в днях (для автопродления)."""
        periods = self.get_available_periods()
        return periods[0] if periods else None

    def get_price_rubles(self, period_days: int) -> float | None:
        """Возвращает цену в рублях для указанного периода."""
        price_kopeks = self.get_price_for_period(period_days)
        if price_kopeks is not None:
            return price_kopeks / 100
        return None

    def get_traffic_limit_for_server(self, squad_uuid: str) -> int:
        """Возвращает лимит трафика для конкретного сервера.

        Если для сервера настроен отдельный лимит - возвращает его,
        иначе возвращает общий traffic_limit_gb тарифа.
        """
        limits = self.server_traffic_limits or {}
        if squad_uuid in limits:
            server_limit = limits[squad_uuid]
            if isinstance(server_limit, dict) and 'traffic_limit_gb' in server_limit:
                return server_limit['traffic_limit_gb']
            if isinstance(server_limit, int):
                return server_limit
        return self.traffic_limit_gb

    def is_available_for_promo_group(self, promo_group_id: int | None) -> bool:
        """Проверяет, доступен ли тариф для указанной промогруппы."""
        if not self.allowed_promo_groups:
            return True  # Если нет ограничений - доступен всем
        if promo_group_id is None:
            return False  # Ограниченный тариф недоступен без подходящей группы
        return any(pg.id == promo_group_id for pg in self.allowed_promo_groups)

    def get_traffic_topup_packages(self) -> dict[int, int]:
        """Возвращает пакеты трафика для докупки: {ГБ: цена в копейках}."""
        packages = self.traffic_topup_packages or {}
        return {int(gb): int(price) for gb, price in packages.items()}

    def get_traffic_topup_price(self, gb: int) -> int | None:
        """Возвращает цену в копейках для указанного пакета трафика."""
        packages = self.get_traffic_topup_packages()
        return packages.get(gb)

    def get_available_traffic_packages(self) -> list[int]:
        """Возвращает список доступных пакетов трафика в ГБ."""
        packages = self.get_traffic_topup_packages()
        return sorted(packages.keys())

    def can_topup_traffic(self) -> bool:
        """Проверяет, можно ли докупить трафик на этом тарифе."""
        return self.traffic_topup_enabled and bool(self.traffic_topup_packages) and not self.is_unlimited_traffic

    def get_daily_price_rubles(self) -> float:
        """Возвращает суточную цену в рублях."""
        return self.daily_price_kopeks / 100 if self.daily_price_kopeks else 0

    def get_price_for_custom_days(self, days: int) -> int | None:
        """Возвращает цену для произвольного количества дней."""
        if not self.custom_days_enabled or not self.price_per_day_kopeks:
            return None
        if days < self.min_days or days > self.max_days:
            return None
        return self.price_per_day_kopeks * days

    def get_price_for_custom_traffic(self, gb: int) -> int | None:
        """Возвращает цену для произвольного количества трафика."""
        if not self.custom_traffic_enabled or not self.traffic_price_per_gb_kopeks:
            return None
        if gb < self.min_traffic_gb or gb > self.max_traffic_gb:
            return None
        return self.traffic_price_per_gb_kopeks * gb

    def can_purchase_custom_days(self) -> bool:
        """Проверяет, можно ли купить произвольное количество дней."""
        return self.custom_days_enabled and self.price_per_day_kopeks > 0

    def can_purchase_custom_traffic(self) -> bool:
        """Проверяет, можно ли купить произвольный трафик."""
        return self.custom_traffic_enabled and self.traffic_price_per_gb_kopeks > 0

    def __repr__(self):
        return f"<Tariff(id={self.id}, name='{self.name}', tier={self.tier_level}, active={self.is_active})>"


class PartnerStatus(Enum):
    """Статусы партнёрского аккаунта."""

    NONE = 'none'  # Не подавал заявку
    PENDING = 'pending'  # Заявка на рассмотрении
    APPROVED = 'approved'  # Партнёр одобрен
    REJECTED = 'rejected'  # Заявка отклонена


class User(Base):
    __tablename__ = 'users'

    id = Column(Integer, primary_key=True, index=True)
    telegram_id = Column(BigInteger, unique=True, index=True, nullable=True)  # Nullable для email-only пользователей
    auth_type = Column(String(20), default='telegram', nullable=False)  # "telegram" или "email"
    username = Column(String(255), nullable=True)
    first_name = Column(String(255), nullable=True)
    last_name = Column(String(255), nullable=True)
    status = Column(String(20), default=UserStatus.ACTIVE.value)
    language = Column(String(5), default='ru')
    balance_kopeks = Column(Integer, default=0)
    used_promocodes = Column(Integer, default=0)
    has_had_paid_subscription = Column(Boolean, default=False, nullable=False)
    # Когда админ последний раз открыл человеку триал заново (кнопка «Сбросить триал»).
    #
    # Саму отметку «когда-то платил» сброс не снимает: по ней считаются конверсия,
    # выручка и выборки кампаний — она про факт, а не про право на триал. Эта дата
    # перекрывает её ровно до того момента, пока у человека снова не появится
    # подписка: взял новый триал — и он снова закрыт обычным правилом.
    trial_reset_at = Column(AwareDateTime(), nullable=True)
    # Когда человек последний раз получил триал. Живёт отдельно от строк подписок:
    # удалённая подписка не должна возвращать право на триал. Админский сброс
    # (`trial_reset_at` позже этой даты) открывает триал заново.
    trial_used_at = Column(AwareDateTime(), nullable=True)
    referred_by_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    referral_code = Column(String(20), unique=True, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())
    last_activity = Column(AwareDateTime(), default=func.now())
    # Панельный идентификатор пользователя (Remnawave 3.0.0: числовой id).
    # remnawave_uuid оставлен как исторические данные, читается только одноразовым бэкфилом (восстановление идентичности).
    remnawave_id = Column(BigInteger, nullable=True, unique=True, index=True)
    remnawave_uuid = Column(String(255), nullable=True, unique=True)

    # Cabinet authentication fields
    email = Column(String(255), unique=True, nullable=True, index=True)
    email_verified = Column(Boolean, default=False, nullable=False)
    email_verified_at = Column(AwareDateTime(), nullable=True)
    # Источник отметки email — признак того, что владение ящиком подтверждено
    # (has_proven_email). 'cabinet'/'oauth_google'/'oauth_discord'/'admin_override' —
    # подтверждено; 'oauth_vk'/'oauth_yandex'/'guest_purchase' и NULL — адрес отмечен
    # без проверки: входить по нему можно, но ни подписку из панели, ни права из
    # ADMIN_EMAILS он не даёт.
    email_verification_source = Column(String(32), nullable=True)
    password_hash = Column(String(255), nullable=True)
    email_verification_token = Column(String(255), nullable=True)
    email_verification_expires = Column(AwareDateTime(), nullable=True)
    password_reset_token = Column(String(255), nullable=True)
    password_reset_expires = Column(AwareDateTime(), nullable=True)
    cabinet_last_login = Column(AwareDateTime(), nullable=True)
    # Версия входов в кабинет. Каждый токен кабинета (access, refresh, автовход,
    # состояние привязки соцсети) несёт версию, с которой выдан, и годен, пока она
    # совпадает с этой. Сброс пароля и переход аккаунта к владельцу ящика увеличивают
    # её — все выданные раньше токены перестают действовать.
    cabinet_auth_version = Column(Integer, nullable=False, default=0, server_default='0')
    # Campaign slug saved at registration, consumed at email verification
    pending_campaign_slug = Column(String(64), nullable=True)
    # Email change fields
    email_change_new = Column(String(255), nullable=True)  # New email pending verification
    email_change_code = Column(String(6), nullable=True)  # 6-digit verification code
    email_change_expires = Column(AwareDateTime(), nullable=True)  # Code expiration
    # OAuth provider IDs
    google_id = Column(String(255), unique=True, nullable=True, index=True)
    yandex_id = Column(String(255), unique=True, nullable=True, index=True)
    discord_id = Column(String(255), unique=True, nullable=True, index=True)
    vk_id = Column(BigInteger, unique=True, nullable=True, index=True)
    broadcasts = relationship('BroadcastHistory', back_populates='admin')
    referrals = relationship(
        'User', backref='referrer', remote_side=[id], foreign_keys='User.referred_by_id', post_update=True
    )
    subscriptions = relationship('Subscription', back_populates='user', order_by='Subscription.created_at.desc()')

    @property
    def subscription(self) -> 'Subscription | None':
        """Deprecated: returns the first active subscription or most recent one.

        Use user.subscriptions directly for multi-tariff support.
        """
        if not self.subscriptions:
            return None
        # Prefer active/trial subscription
        for sub in self.subscriptions:
            if sub.status in (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIAL.value):
                return sub
        # Fallback to most recent real subscription (already ordered by created_at desc).
        # Неоплаченные черновики триала пропускаем — иначе меню покажет незавершённую
        # покупку триала как существующую подписку.
        for sub in self.subscriptions:
            if not sub.is_pending_trial:
                return sub
        return None

    def is_trial_already_used(self) -> bool:
        """Единый гейт доступности триала для бота И кабинета.

        Раньше проверка дублировалась 4× в боте (purchase.py) и 2× в кабинете, причём
        с разной логикой. Триал недоступен, если пользователь уже оплачивал подписку
        ЛИБО у него есть ЛЮБАЯ подписка — кроме PENDING-триала (это повторная попытка
        оплаты того же триала). Проверяются ВСЕ подписки (multi-tariff-safe). Требует
        загруженного `subscriptions`.

        Факт получения триала хранится и отдельно от подписок (`trial_used_at`):
        удаление строки подписки право на триал не возвращает.

        Исключение — админский сброс (`trial_reset_at`): он открывает триал заново
        тому, кто когда-то платил или уже брал триал, и «сгорает» сам, как только
        у человека снова появляется подписка или новый триал.
        """
        reset_at = _aware(self.trial_reset_at)
        used_at = _aware(self.trial_used_at)
        if used_at is not None and (reset_at is None or used_at > reset_at):
            return True
        if self.has_had_paid_subscription and reset_at is None:
            return True
        return any(not sub.is_pending_trial for sub in (self.subscriptions or []))

    transactions = relationship('Transaction', back_populates='user')
    referral_earnings = relationship('ReferralEarning', foreign_keys='ReferralEarning.user_id', back_populates='user')
    discount_offers = relationship('DiscountOffer', back_populates='user')
    promo_offer_logs = relationship('PromoOfferLog', back_populates='user')
    lifetime_used_traffic_bytes = Column(BigInteger, default=0)
    auto_promo_group_assigned = Column(Boolean, nullable=False, default=False)
    auto_promo_group_threshold_kopeks = Column(BigInteger, nullable=False, default=0)
    referral_commission_percent = Column(Integer, nullable=True)
    # Выбор пользователя, куда класть дни реферальной награды. NULL — «решай сам»,
    # то есть прежний автоматический подбор. Хранится идентификатором конкретной
    # подписки, а не номером тарифа: подписок на один тариф может быть несколько.
    #
    # БЕЗ внешнего ключа намеренно. Между users и subscriptions уже есть связь
    # subscriptions.user_id -> users.id, и вторая делает join между этими
    # таблицами неоднозначным: SQLAlchemy перестаёт его выводить и роняет
    # половину запросов приложения. Ссылка здесь мягкая — протухший выбор
    # (подписка удалена, перенесена при слиянии) проверяется запросом при
    # начислении и превращается в автоподбор, а не в отказ.
    referral_days_subscription_id = Column(Integer, nullable=True)
    # Что предпочитает получать, когда правило платит и деньгами, и днями:
    # 'money' | 'days'. NULL — «и то и другое», как правило и настроено.
    referral_reward_preference = Column(String(10), nullable=True)
    promo_offer_discount_percent = Column(Integer, nullable=False, default=0)
    promo_offer_discount_source = Column(String(100), nullable=True)
    promo_offer_discount_expires_at = Column(AwareDateTime(), nullable=True)
    last_remnawave_sync = Column(AwareDateTime(), nullable=True)
    trojan_password = Column(String(255), nullable=True)
    vless_uuid = Column(String(255), nullable=True)
    ss_password = Column(String(255), nullable=True)
    has_made_first_topup: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    promo_group_id = Column(Integer, ForeignKey('promo_groups.id', ondelete='RESTRICT'), nullable=True, index=True)
    promo_group = relationship('PromoGroup', back_populates='users')
    user_promo_groups = relationship('UserPromoGroup', back_populates='user', cascade='all, delete-orphan')
    poll_responses = relationship('PollResponse', back_populates='user')
    admin_roles_rel = relationship('UserRole', foreign_keys='[UserRole.user_id]', back_populates='user')
    notification_settings = Column(JSONB, nullable=True, default=dict)
    last_pinned_message_id = Column(Integer, nullable=True)

    # Ограничения пользователя
    restriction_topup = Column(Boolean, default=False, nullable=False)  # Запрет пополнения
    restriction_subscription = Column(Boolean, default=False, nullable=False)  # Запрет продления/покупки
    restriction_reason = Column(String(500), nullable=True)  # Причина ограничения

    # Партнёрская система
    partner_status = Column(String(20), default=PartnerStatus.NONE.value, nullable=False, index=True)

    @property
    def is_partner(self) -> bool:
        """Проверить, является ли пользователь одобренным партнёром."""
        return self.partner_status == PartnerStatus.APPROVED.value

    @property
    def has_restrictions(self) -> bool:
        """Проверить, есть ли у пользователя активные ограничения."""
        return self.restriction_topup or self.restriction_subscription

    @property
    def balance_rubles(self) -> float:
        return self.balance_kopeks / 100

    @property
    def full_name(self) -> str:
        """Полное имя пользователя с поддержкой email-only юзеров."""
        parts = [self.first_name, self.last_name]
        name = ' '.join(filter(None, parts))
        if name:
            return name
        if self.username:
            return self.username
        if self.telegram_id:
            return f'ID{self.telegram_id}'
        if self.email:
            return self.email.split('@')[0]
        return f'User{self.id}'

    @property
    def is_email_user(self) -> bool:
        """Пользователь зарегистрирован через email (без Telegram)."""
        return self.auth_type == 'email' and self.telegram_id is None

    @property
    def is_web_user(self) -> bool:
        """Пользователь без Telegram (email, OAuth и т.д.)."""
        return self.telegram_id is None

    def get_primary_promo_group(self):
        """Возвращает промогруппу с максимальным приоритетом."""
        try:
            if not self.user_promo_groups:
                return getattr(self, 'promo_group', None)

            # Сортируем по приоритету группы (убывание), затем по ID группы
            # Используем getattr для защиты от ленивой загрузки
            sorted_groups = sorted(
                self.user_promo_groups,
                key=lambda upg: (getattr(upg.promo_group, 'priority', 0) if upg.promo_group else 0, upg.promo_group_id),
                reverse=True,
            )

            if sorted_groups and sorted_groups[0].promo_group:
                return sorted_groups[0].promo_group
        except Exception:
            # Если возникла ошибка (например, ленивая загрузка в async), fallback на старую связь
            pass

        # Fallback на старую связь если новая пустая или возникла ошибка
        return getattr(self, 'promo_group', None)

    def get_promo_discount(self, category: str, period_days: int | None = None) -> int:
        primary_group = self.get_primary_promo_group()
        if not primary_group:
            return 0
        return primary_group.get_discount_percent(category, period_days)

    def add_balance(self, kopeks: int) -> None:
        self.balance_kopeks += kopeks

    def subtract_balance(self, kopeks: int) -> bool:
        if self.balance_kopeks >= kopeks:
            self.balance_kopeks -= kopeks
            return True
        return False


class Subscription(Base):
    __tablename__ = 'subscriptions'
    __table_args__ = (
        Index(
            'ix_subscriptions_pending_expiry',
            'id',
            postgresql_where=text('pending_panel_expire_at IS NOT NULL'),
            sqlite_where=text('pending_panel_expire_at IS NOT NULL'),
        ),
        Index('ix_subscriptions_status_trial', 'status', 'is_trial'),
        Index('ix_subscriptions_trial_created', 'is_trial', 'created_at'),
        Index('ix_subscriptions_user_id', 'user_id'),
        Index('ix_subscriptions_user_status', 'user_id', 'status'),
        Index('ix_subscriptions_user_tariff_status', 'user_id', 'tariff_id', 'status'),
        Index('ix_subscriptions_grace_expiry_scan', 'status', 'is_trial', 'end_date'),
        Index('ix_subscriptions_grace_candidate', 'grace_candidate_at', 'grace_candidate_reason'),
        # Одна живая обычная подписка на тариф. Копии тарифа (``copy_key`` задан)
        # индекс не держит: каждая копия — отдельная явная покупка со своим ключом.
        # Для обычных строк индекс остаётся сторожем гонок: двойной клик или
        # повторный вебхук не заведут вторую подписку молча.
        Index(
            'uq_subscriptions_user_tariff_active',
            'user_id',
            'tariff_id',
            unique=True,
            postgresql_where=text(
                "tariff_id IS NOT NULL AND copy_key IS NULL AND status IN ('active', 'trial', 'limited')"
            ),
            sqlite_where=text(
                "tariff_id IS NOT NULL AND copy_key IS NULL AND status IN ('active', 'trial', 'limited')"
            ),
        ),
        Index('uq_subscriptions_copy_key', 'copy_key', unique=True),
        # Панельная идентичность подписки. Уникальность частичная: непривязанных
        # подписок (remnawave_id IS NULL) может быть сколько угодно, а вот две
        # подписки на одного панельного пользователя — всегда ошибка. Код это и
        # так предполагал (scalar_one_or_none в crud/user.py), но ничем не
        # гарантировал; попутно снимает seq-scan с горячего webhook/grace-пути.
        Index(
            'uq_subscriptions_remnawave_id',
            'remnawave_id',
            unique=True,
            postgresql_where=text('remnawave_id IS NOT NULL'),
            sqlite_where=text('remnawave_id IS NOT NULL'),
        ),
        # shortUuid пережил 3.0.0 и остаётся единственным панельным ключом,
        # которым можно резолвить строку, потерявшую связь.
        Index('ix_subscriptions_remnawave_short_uuid', 'remnawave_short_uuid'),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    status = Column(String(20), default=SubscriptionStatus.TRIAL.value)
    is_trial = Column(Boolean, default=True)

    start_date = Column(AwareDateTime(), default=func.now())
    end_date = Column(AwareDateTime(), nullable=False)

    # Local expiry committed before the panel write. Survives retry exhaustion
    # and process restart; cleared only after a matching confirmed panel write.
    pending_panel_expire_at = Column(AwareDateTime(), nullable=True)

    # Durable migration fence, visible even to panel writers without a Session.
    traffic_accounting_mode = Column(String(16), nullable=False, default='legacy', server_default='legacy')

    traffic_limit_gb = Column(Integer, default=0)
    traffic_used_gb = Column(Float, default=0.0)
    purchased_traffic_gb = Column(Integer, default=0)  # Докупленный трафик
    traffic_reset_at = Column(
        AwareDateTime(), nullable=True
    )  # Дата сброса докупленного трафика (30 дней после первой докупки)

    subscription_url = Column(String, nullable=True)
    subscription_crypto_link = Column(String, nullable=True)

    device_limit = Column(Integer, default=1)
    modem_enabled = Column(Boolean, default=False)

    connected_squads = Column(JSON, default=list)

    autopay_enabled = Column(Boolean, default=False)
    autopay_days_before = Column(Integer, default=3)
    # NULL → fall back to settings.DEFAULT_AUTOPAY_PERIOD_DAYS, then tariff shortest period
    autopay_period_days = Column(Integer, nullable=True)
    # Last paid period (purchase or manual extension). Autopay uses it only when
    # AUTOPAY_USE_LAST_PURCHASED_PERIOD is on and autopay_period_days is NULL.
    last_purchased_period_days = Column(Integer, nullable=True)
    # Режим сброса MONTH_PAID_PERIOD: начало текущего оплаченного периода и
    # начало уже оплаченного следующего (досрочное продление). NULL у старых
    # строк — якорем служит start_date.
    traffic_cycle_anchor_at = Column(AwareDateTime(), nullable=True)
    traffic_cycle_next_anchor_at = Column(AwareDateTime(), nullable=True)
    # Последняя граница цикла, обработанная классическим сбросом (traffic_paid_period).
    # NULL — режим только что включён: первая граница лишь записывается.
    last_paid_reset_boundary_at = Column(AwareDateTime(), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    last_webhook_update_at = Column(AwareDateTime(), nullable=True)
    last_revoke_at = Column(AwareDateTime(), nullable=True)

    # Когда текущий DISABLED поставила политика обязательного канала (выход из
    # канала). Только такую паузу снимает возвращение в канал: DISABLED от
    # админа, панели (webhook user.disabled) или другой политики после
    # реподписки не должен включаться. Любая смена статуса метку сбрасывает
    # (см. _guard_status_change), ставит её только
    # deactivate_subscription(channel_pause=True).
    channel_paused_at = Column(AwareDateTime(), nullable=True)

    # Когда текущий DISABLED пришёл из панели: подписку отключили там (лимитер
    # устройств, админ в панели), а не бот. Пока метка стоит, статус остаётся
    # DISABLED, что бы бот ни присвоил — продление, покупка, промокод, докупка,
    # возвращение в канал (см. _guard_status_change). Снимают её только
    # включение в панели (webhook user.enabled, сверка с панелью) и явная
    # активация админом (stage_authorized_activation).
    panel_disabled_at = Column(AwareDateTime(), nullable=True)

    # Grace-access ingress marker.  Only trusted status transitions set the
    # candidate timestamp; generic updated_at/webhooks must not resurrect old
    # expired subscriptions when the feature is enabled.
    grace_candidate_reason = Column(String(16), nullable=True)
    grace_candidate_at = Column(AwareDateTime(), nullable=True)
    # Administrative cancellation/shortening suppresses only the current
    # incident. A later renewal has a newer end_date and becomes eligible again.
    grace_suppressed_until = Column(AwareDateTime(), nullable=True)
    # Дата, которую грейс оставил в панели после завершения: прошедшую дату
    # PATCH не принимает, вернуть настоящую нельзя. Импорт «панель — истина»,
    # увидев в панели ровно её, не двигает дату и статус подписки — иначе
    # истёкшая подписка «истекала» заново в конец грейса, воркер видел свежее
    # истечение и выдавал грейс снова (проверено на стенде 2026-09-14).
    grace_tail_expire_at = Column(AwareDateTime(), nullable=True)
    # Грейс-сессия открыта (pending/active/restoring): в панели стоит оверлей
    # грейса — его дата, статус, сквад и лимит. Импорт «панель — истина» эти поля
    # в бота не переносит, мониторинг не принимает ACTIVE панели за продление.
    # Ведёт хранилище грейс-сессий в той же транзакции, что и состояние сессии,
    # поэтому защищён любой путь импорта, а не только помнящий про ``grace_open``.
    grace_session_open = Column(Boolean, nullable=False, default=False, server_default=text('false'))
    # Дата оверлея последней грейс-сессии — «конец грейса», выставленный в панели.
    # Пишется вместе с сессией до отправки оверлея и при закрытии не стирается:
    # снимок панели с этой датой — всегда оверлей, а не продление, даже если его
    # обрабатывают уже после досрочного закрытия грейса (признак выше тогда снят).
    grace_overlay_expire_at = Column(AwareDateTime(), nullable=True)

    remnawave_short_uuid = Column(String(255), nullable=True)
    # Панельный идентификатор пользователя. С Remnawave 3.0.0 это числовой id —
    # поле uuid из UsersSchema удалено. remnawave_uuid оставлен как исторические
    # данные для аудита и разбора незарезолвленных строк; читается только одноразовым бэкфилом (восстановление идентичности).
    remnawave_id = Column(BigInteger, nullable=True)
    remnawave_uuid = Column(String(255), nullable=True)
    remnawave_short_id = Column(
        String(16), nullable=False, unique=True, server_default=''
    )  # Permanent short ID for username suffix
    # Ключ покупки копии тарифа: задан у подписки, купленной (или переведённой на
    # тариф) рядом с уже живой подпиской того же тарифа. Уникален, поэтому
    # повторная обработка той же покупки упирается в базу так же, как обычная
    # покупка упирается в ``uq_subscriptions_user_tariff_active``.
    copy_key = Column(String(64), nullable=True)

    # Тариф (для режима продаж "Тарифы")
    tariff_id = Column(Integer, ForeignKey('tariffs.id', ondelete='RESTRICT'), nullable=True, index=True)

    # Суточная подписка
    daily_devices_billing_version = Column(Integer, nullable=False, default=0, server_default='0')
    is_daily_paused = Column(
        Boolean, default=False, nullable=False
    )  # Приостановлена ли суточная подписка пользователем
    last_daily_charge_at = Column(AwareDateTime(), nullable=True)  # Время последнего суточного списания

    user = relationship('User', back_populates='subscriptions')
    tariff = relationship('Tariff', back_populates='subscriptions')
    discount_offers = relationship('DiscountOffer', back_populates='subscription')
    temporary_accesses = relationship(
        'SubscriptionTemporaryAccess', back_populates='subscription', passive_deletes=True
    )
    traffic_purchases = relationship(
        'TrafficPurchase', back_populates='subscription', passive_deletes=True, cascade='all, delete-orphan'
    )
    grace_access_sessions = relationship(
        'GraceAccessSessionModel', back_populates='subscription', passive_deletes=True, lazy='noload'
    )

    @validates('status')
    def _guard_status_change(self, _key: str, value: str) -> str:
        # Статус присваивается напрямую во многих местах (покупка, продление,
        # промокод, докупка, синхронизация с панелью, учёт трафика), поэтому обе
        # метки отключения стережёт одна эта точка.
        if self.panel_disabled_at is not None and value != SubscriptionStatus.DISABLED.value:
            # Отключение из панели снимают только панель и админ (см. panel_disabled_at).
            logger.info(
                'Подписка отключена из панели: статус остаётся DISABLED',
                subscription_id=self.id,
                requested_status=value,
            )
            value = SubscriptionStatus.DISABLED.value
        # Метка паузы за канал верна, только пока статус не менялся после неё:
        # иначе устаревшая метка от прошлой паузы позволила бы реподписке снять
        # чужое отключение.
        if value != self.status:
            self.channel_paused_at = None
        return value

    @property
    def is_active(self) -> bool:
        current_time = datetime.now(UTC)
        end = _aware(self.end_date)
        return self.status == SubscriptionStatus.ACTIVE.value and end is not None and end > current_time

    @property
    def is_pending_trial(self) -> bool:
        """Неоплаченный черновик триала (PENDING + is_trial).

        Такой драфт создаётся при выборе способа оплаты платного триала и означает
        «повторную попытку оплаты», а не реальную подписку. Он не считается
        использованным триалом (см. User.is_trial_already_used) и не должен
        отображаться в пользовательских меню как существующая подписка.
        """
        return self.status == SubscriptionStatus.PENDING.value and bool(self.is_trial)

    @property
    def is_expired(self) -> bool:
        """Проверяет, истёк ли срок подписки"""
        end = _aware(self.end_date)
        return end is not None and end <= datetime.now(UTC)

    @property
    def should_be_expired(self) -> bool:
        current_time = datetime.now(UTC)
        end = _aware(self.end_date)
        return self.status == SubscriptionStatus.ACTIVE.value and end is not None and end <= current_time

    @property
    def actual_status(self) -> str:
        current_time = datetime.now(UTC)
        end = _aware(self.end_date)

        if self.status == SubscriptionStatus.EXPIRED.value:
            return 'expired'

        if self.status == SubscriptionStatus.DISABLED.value:
            return 'disabled'

        if self.status == SubscriptionStatus.LIMITED.value:
            return 'limited'

        if self.status == SubscriptionStatus.ACTIVE.value:
            if end is None or end <= current_time:
                return 'expired'
            return 'active'

        if self.status == SubscriptionStatus.TRIAL.value:
            if end is None or end <= current_time:
                return 'expired'
            return 'trial'

        return self.status

    @property
    def status_display(self) -> str:
        actual_status = self.actual_status

        if actual_status == 'expired':
            return '🔴 Истекла'
        if actual_status == 'active':
            if self.is_trial:
                return '🎯 Тестовая'
            return '🟢 Активна'
        if actual_status == 'disabled':
            return '⚫ Отключена'
        if actual_status == 'limited':
            return '⚠️ Трафик исчерпан'
        if actual_status == 'trial':
            return '🎯 Тестовая'

        return '❓ Неизвестно'

    @property
    def status_emoji(self) -> str:
        actual_status = self.actual_status

        if actual_status == 'expired':
            return '🔴'
        if actual_status == 'active':
            if self.is_trial:
                return '🎁'
            return '💎'
        if actual_status == 'disabled':
            return '⚫'
        if actual_status == 'limited':
            return '⚠️'
        if actual_status == 'trial':
            return '🎁'

        return '❓'

    @property
    def days_left(self) -> int:
        end = _aware(self.end_date)
        if end is None:
            return 0
        current_time = datetime.now(UTC)
        if end <= current_time:
            return 0
        delta = end - current_time
        return max(0, delta.days)

    @property
    def time_left_display(self) -> str:
        end = _aware(self.end_date)
        current_time = datetime.now(UTC)
        if end is None or end <= current_time:
            return 'истёк'

        delta = end - current_time
        days = delta.days
        hours = delta.seconds // 3600
        minutes = (delta.seconds % 3600) // 60

        if days > 0:
            return f'{days} дн.'
        if hours > 0:
            return f'{hours} ч.'
        return f'{minutes} мин.'

    @property
    def traffic_used_percent(self) -> float:
        if not self.traffic_limit_gb:
            return 0.0
        used = self.traffic_used_gb or 0.0
        return min((used / self.traffic_limit_gb) * 100, 100.0)

    def extend_subscription(self, days: int):
        """Оплаченное рекуррентное продление (Lava, Platega, Cashera, CisPay).

        Только оплаченные списания: якоря цикла MONTH_PAID_PERIOD двигаются здесь же.
        """
        now = datetime.now(UTC)
        end = _aware(self.end_date)
        if end and end > now:
            self.end_date = end + timedelta(days=days)
        else:
            self.end_date = now + timedelta(days=days)
        if days > 0:
            from app.services.traffic_cycle_anchor import advance_paid_period

            advance_paid_period(self, previous_end=end, now=now, restarted=False)

        if days > 0:
            self.pending_panel_expire_at = self.end_date

        if self.status in (SubscriptionStatus.EXPIRED.value, SubscriptionStatus.LIMITED.value):
            self.status = SubscriptionStatus.ACTIVE.value

    def add_traffic(self, gb: int):
        if self.traffic_limit_gb == 0:
            return
        self.traffic_limit_gb += gb

    @property
    def is_daily_tariff(self) -> bool:
        """Проверяет, является ли тариф подписки суточным."""
        if self.tariff:
            return getattr(self.tariff, 'is_daily', False)
        return False

    @property
    def daily_price_kopeks(self) -> int:
        """Возвращает суточную цену тарифа в копейках."""
        if self.tariff:
            return getattr(self.tariff, 'daily_price_kopeks', 0)
        return 0

    @property
    def can_charge_daily(self) -> bool:
        """Проверяет, можно ли списать суточную оплату."""
        if not self.is_daily_tariff:
            return False
        if self.is_daily_paused:
            return False
        if self.status != SubscriptionStatus.ACTIVE.value:
            return False
        return True


class GraceAccessSessionModel(Base):
    """Persistent snapshot for one restricted grace-access incident."""

    __tablename__ = 'grace_access_sessions'
    __table_args__ = (
        UniqueConstraint(
            'subscription_id',
            'incident_key',
            name='uq_grace_access_sessions_incident',
        ),
        CheckConstraint(
            "reason IN ('expired', 'limited')",
            name='ck_grace_access_sessions_reason',
        ),
        CheckConstraint(
            "state IN ('pending', 'active', 'restoring', 'completed')",
            name='ck_grace_access_sessions_state',
        ),
        CheckConstraint(
            """
            (
                state = 'completed'
                AND completion_reason IS NOT NULL
                AND completion_reason IN ('paid', 'timeout', 'drained', 'conflict', 'revoked')
                AND completed_at IS NOT NULL
            )
            OR
            (
                state <> 'completed'
                AND completion_reason IS NULL
                AND completed_at IS NULL
            )
            """,
            name='ck_grace_access_sessions_completion',
        ),
        CheckConstraint(
            'grace_until > started_at',
            name='ck_grace_access_sessions_dates',
        ),
        CheckConstraint(
            'snapshot_version > 0',
            name='ck_grace_access_sessions_snapshot_version',
        ),
        CheckConstraint(
            'version > 0',
            name='ck_grace_access_sessions_version',
        ),
        Index(
            'uq_grace_access_sessions_one_open',
            'subscription_id',
            unique=True,
            postgresql_where=text("state IN ('pending', 'active', 'restoring')"),
            sqlite_where=text("state IN ('pending', 'active', 'restoring')"),
        ),
        Index(
            'ix_grace_access_sessions_state_until',
            'state',
            'grace_until',
        ),
    )

    id = Column(String(36), primary_key=True)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='CASCADE'), nullable=False)
    # Панельная идентичность сессии (Remnawave 3.0.0: числовой id). Nullable на
    # время бэкфила: колонку нельзя добавить сразу NOT NULL на живой таблице, а
    # флип делается отдельной ревизией после проверки нулей.
    remnawave_id = Column(BigInteger, nullable=True, index=True)
    # Ослаблено до nullable в 0104: панель 3.0.0 не отдаёт uuid, поэтому новые
    # сессии его физически не могут заполнить. Историческое поле.
    remnawave_uuid = Column(String(255), nullable=True)
    reason = Column(String(16), nullable=False)
    incident_key = Column(String(255), nullable=False)
    state = Column(String(16), nullable=False)

    snapshot_version = Column(Integer, nullable=False, default=2, server_default='2')
    version = Column(Integer, nullable=False, default=1, server_default='1')
    billing_before = Column(JSON, nullable=False)
    panel_before = Column(JSON, nullable=False)
    overlay = Column(JSON, nullable=False)

    started_at = Column(AwareDateTime(), nullable=False)
    grace_until = Column(AwareDateTime(), nullable=False)
    updated_at = Column(AwareDateTime(), nullable=False)
    completion_reason = Column(String(16), nullable=True)
    completed_at = Column(AwareDateTime(), nullable=True)
    last_error = Column(Text, nullable=True)

    subscription = relationship('Subscription', back_populates='grace_access_sessions')


class TrafficAccountingState(Base):
    """Durable finite quota state; prepared does not imply a switched panel."""

    __tablename__ = 'traffic_accounting_states'
    __table_args__ = (
        CheckConstraint(
            'lifetime_bytes >= 0 AND used_bytes >= 0 AND used_bytes <= lifetime_bytes',
            name='ck_traffic_accounting_counters',
        ),
        CheckConstraint('revision >= 0', name='ck_traffic_accounting_revision'),
    )

    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='CASCADE'), primary_key=True)
    panel_identity = Column(String(128), nullable=False)
    lifetime_bytes = Column(BigInteger, nullable=False)
    used_bytes = Column(BigInteger, nullable=False)
    revision = Column(BigInteger, nullable=False, default=0)
    projected_revision = Column(BigInteger, nullable=False, default=-1)
    base_budget_bytes = Column(BigInteger, nullable=False, default=0)
    last_base_operation_at = Column(AwareDateTime(), nullable=True)
    next_delivery_at = Column(AwareDateTime(), nullable=True, index=True)
    delivery_failures = Column(Integer, nullable=False, default=0)
    last_delivery_error = Column(String(128), nullable=True)
    recreation_started_at = Column(AwareDateTime(), nullable=True)
    recreation_username = Column(String(36), nullable=True)
    recreation_previous_phase = Column(String(32), nullable=True)
    phase = Column(String(32), nullable=False, default='prepared')
    quota_disabled = Column(Boolean, nullable=False, default=False)
    activation_requested = Column(Boolean, nullable=False, default=False)
    pending_sync_fields = Column(JSON, nullable=False, default=list)
    pending_user_tag = Column(String(255), nullable=True)
    grace_excluded = Column(Boolean, nullable=False, default=False)
    business_strategy = Column(String(32), nullable=False)
    calendar_timezone = Column(String(64), nullable=False)
    calendar_anchor = Column(AwareDateTime(), nullable=False)
    next_refresh_at = Column(AwareDateTime(), nullable=True, index=True)
    # Calendar base refresh committed; the panel counter must show a reset at or
    # after this boundary. Delivery resets it once, then clears the marker.
    counter_reset_after = Column(AwareDateTime(), nullable=True)
    migrated_at = Column(AwareDateTime(), nullable=False, default=func.now())
    updated_at = Column(AwareDateTime(), nullable=False, default=func.now(), onupdate=func.now())


class TrafficAllowance(Base):
    """Paid grant and its remainder; exhausted rows retain idempotency keys."""

    __tablename__ = 'traffic_allowances'
    __table_args__ = (
        CheckConstraint(
            'granted_bytes >= 0 AND remaining_bytes >= 0 AND remaining_bytes <= granted_bytes',
            name='ck_traffic_allowance_amounts',
        ),
        Index('ix_traffic_allowances_expires_at', 'expires_at'),
    )

    subscription_id = Column(
        Integer, ForeignKey('traffic_accounting_states.subscription_id', ondelete='CASCADE'), primary_key=True
    )
    operation_key = Column(String(160), primary_key=True)
    granted_bytes = Column(BigInteger, nullable=False)
    remaining_bytes = Column(BigInteger, nullable=False)
    expires_at = Column(AwareDateTime(), nullable=False)


class TrafficBaseGrantIntent(Base):
    """Paid base refresh committed with money, delivered after fresh usage settlement."""

    __tablename__ = 'traffic_base_grant_intents'
    __table_args__ = (
        UniqueConstraint('subscription_id', 'operation_key', name='uq_traffic_base_grant_operation'),
        CheckConstraint('base_bytes >= 0', name='ck_traffic_base_grant_amount'),
        CheckConstraint("state IN ('pending', 'applied', 'superseded')", name='ck_traffic_base_grant_state'),
        Index('ix_traffic_base_grant_pending', 'subscription_id', 'state', 'id'),
    )
    id = Column(Integer, primary_key=True)
    subscription_id = Column(
        Integer, ForeignKey('traffic_accounting_states.subscription_id', ondelete='CASCADE'), nullable=False
    )
    operation_key = Column(String(128), nullable=False)
    base_bytes = Column(BigInteger, nullable=False)
    target_unlimited = Column(Boolean, nullable=False, default=False)
    reset_base = Column(Boolean, nullable=False, default=True)
    business_strategy = Column(String(32), nullable=False)
    tariff_id = Column(Integer, nullable=True)
    requested_at = Column(AwareDateTime(), nullable=False)
    expires_at = Column(AwareDateTime(), nullable=False)
    state = Column(String(16), nullable=False, default='pending')
    processed_at = Column(AwareDateTime(), nullable=True)


class TrafficPurchase(Base):
    """Докупка трафика с индивидуальной датой истечения."""

    __tablename__ = 'traffic_purchases'
    __table_args__ = (
        Index('ix_traffic_purchases_created_at', 'created_at'),
        # Composite index ускоряет housekeeping-запросы вида
        # `WHERE subscription_id = :id AND expires_at <op> :now` (DELETE/SELECT
        # в _housekeep_expired_purchases / _apply_base_limit_preserving_active_purchases).
        Index('ix_traffic_purchases_sub_expires', 'subscription_id', 'expires_at'),
        # Allowance operation keys retain purchase IDs after the purchase row
        # expires. SQLite must never reuse a deleted ROWID for a new payment.
        {'sqlite_autoincrement': True},
    )

    id = Column(Integer, primary_key=True, index=True)
    # subscription_id: индекс не нужен — leftmost prefix покрывается композитным
    # ix_traffic_purchases_sub_expires(subscription_id, expires_at).
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='CASCADE'), nullable=False)

    traffic_gb = Column(Integer, nullable=False)  # Количество ГБ в покупке
    expires_at = Column(AwareDateTime(), nullable=False, index=True)  # Дата истечения (покупка + 30 дней)

    created_at = Column(AwareDateTime(), default=func.now())

    subscription = relationship('Subscription', back_populates='traffic_purchases')

    @property
    def is_expired(self) -> bool:
        """Проверяет, истекла ли докупка."""
        return datetime.now(UTC) >= _aware(self.expires_at)


class Transaction(Base):
    __tablename__ = 'transactions'
    __table_args__ = (
        UniqueConstraint('external_id', 'payment_method', name='uq_transaction_external_id_method'),
        Index('ix_transactions_type_created_completed', 'type', 'created_at', 'is_completed'),
        Index('ix_transactions_user_created', 'user_id', 'created_at'),
        Index('ix_transactions_type_method_created', 'type', 'payment_method', 'created_at'),
        Index('ix_transactions_user_type_completed_amount', 'user_id', 'type', 'is_completed', 'amount_kopeks'),
        {'sqlite_autoincrement': True},
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    type = Column(String(50), nullable=False)
    amount_kopeks = Column(Integer, nullable=False)
    description = Column(Text, nullable=True)

    payment_method = Column(String(50), nullable=True)
    external_id = Column(String(255), nullable=True)

    is_completed = Column(Boolean, default=True)

    # NaloGO чек
    receipt_uuid = Column(String(255), nullable=True, index=True)
    receipt_created_at = Column(AwareDateTime(), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    completed_at = Column(AwareDateTime(), nullable=True)

    # Пополнение, оспоренное админом (платёж отозван или не подтверждён провайдером).
    # Комиссии пригласившему с такого пополнения сторнируются, повторная пометка
    # ничего не меняет. Баланс плательщика пометка не трогает: его админ при
    # необходимости корректирует отдельно. Кто пометил — в журнале действий админов.
    disputed_at = Column(AwareDateTime(), nullable=True)
    dispute_reason = Column(Text, nullable=True)
    # Сколько из платежа провайдер вернул (сумма возвратов по его данным, не больше
    # платежа). По этой доле сторнируются комиссии пригласивших и пересчитываются
    # билеты розыгрышей при частичном возврате (app.services.payment_refund_share).
    refunded_kopeks = Column(Integer, nullable=False, default=0, server_default='0')

    user = relationship('User', back_populates='transactions')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100


class TariffPurchaseIntent(Base):
    """Durable identity of a completed selected-device purchase, committed with its debit."""

    __tablename__ = 'tariff_purchase_intents'
    __table_args__ = (UniqueConstraint('user_id', 'checkout_id', name='uq_tariff_purchase_checkout'),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    checkout_id = Column(String(36), nullable=False)
    fingerprint = Column(String(64), nullable=False)
    parameters = Column(JSON, nullable=False)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='SET NULL'), nullable=True)
    transaction_id = Column(Integer, ForeignKey('transactions.id', ondelete='SET NULL'), nullable=True)
    charged_kopeks = Column(Integer, nullable=False)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now())


class PaidTrafficResetIntent(Base):
    """A daily charge's destructive panel reset, acknowledged independently of expiry."""

    __tablename__ = 'paid_traffic_reset_intents'
    __table_args__ = (
        CheckConstraint(
            "state IN ('pending', 'attempted', 'confirmed', 'blocked', 'superseded')", name='ck_paid_reset_state'
        ),
        CheckConstraint(
            "state != 'attempted' OR (target_panel_id IS NOT NULL AND target_short_uuid IS NOT NULL AND attempted_at IS NOT NULL)",
            name='ck_paid_reset_attempt_target',
        ),
        Index('ix_paid_traffic_reset_due', 'state', 'next_check_at', 'id'),
        Index('ix_paid_traffic_reset_subscription', 'subscription_id', 'id'),
        Index(
            'uq_paid_traffic_reset_unresolved_target',
            'target_panel_id',
            unique=True,
            postgresql_where=text("attempted_at IS NOT NULL AND state IN ('attempted', 'blocked')"),
            sqlite_where=text("attempted_at IS NOT NULL AND state IN ('attempted', 'blocked')"),
        ),
    )
    id = Column(Integer, primary_key=True)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='SET NULL'), nullable=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    transaction_id = Column(Integer, ForeignKey('transactions.id', ondelete='SET NULL'), nullable=True, unique=True)
    operation_key = Column(String(128), nullable=False, unique=True)
    charge_at = Column(AwareDateTime(), nullable=False)
    reason = Column(String(128), nullable=False)
    state = Column(String(16), nullable=False, default='pending')
    target_panel_id = Column(BigInteger, nullable=True)
    target_short_uuid = Column(String(255), nullable=True)
    baseline_observed = Column(Boolean, nullable=False, default=False)
    baseline_last_reset_at = Column(AwareDateTime(), nullable=True)
    attempted_at = Column(AwareDateTime(), nullable=True)
    activation_pending = Column(Boolean, nullable=False, default=False)
    confirmed_at = Column(AwareDateTime(), nullable=True)
    confirmed_last_reset_at = Column(AwareDateTime(), nullable=True)
    checks = Column(Integer, nullable=False, default=0)
    next_check_at = Column(AwareDateTime(), nullable=True)
    last_error = Column(String(128), nullable=True)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now())


class SubscriptionConversion(Base):
    __tablename__ = 'subscription_conversions'
    __table_args__ = (
        Index('ix_sub_conversions_converted_at', 'converted_at'),
        Index('ix_sub_conversions_user_id', 'user_id'),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    converted_at = Column(AwareDateTime(), default=func.now())

    trial_duration_days = Column(Integer, nullable=True)

    payment_method = Column(String(50), nullable=True)

    first_payment_amount_kopeks = Column(Integer, nullable=True)

    first_paid_period_days = Column(Integer, nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())

    user = relationship('User', backref='subscription_conversions')

    @property
    def first_payment_amount_rubles(self) -> float:
        return (self.first_payment_amount_kopeks or 0) / 100

    def __repr__(self):
        return f'<SubscriptionConversion(user_id={self.user_id}, converted_at={self.converted_at})>'


class PromoCode(Base):
    __tablename__ = 'promocodes'

    id = Column(Integer, primary_key=True, index=True)

    code = Column(String(50), unique=True, nullable=False, index=True)
    type = Column(String(50), nullable=False)

    balance_bonus_kopeks = Column(Integer, default=0)
    subscription_days = Column(Integer, default=0)
    # Гигабайты к подписке. Часть набора бонусов наравне с балансом и днями;
    # 0 — трафик не начисляется.
    traffic_gb = Column(Integer, default=0, server_default='0', nullable=False)

    max_uses = Column(Integer, default=1)
    current_uses = Column(Integer, default=0)

    valid_from = Column(AwareDateTime(), default=func.now())
    valid_until = Column(AwareDateTime(), nullable=True)

    is_active = Column(Boolean, default=True)
    first_purchase_only = Column(Boolean, default=False)  # Только для первой покупки

    tariff_id = Column(Integer, ForeignKey('tariffs.id', ondelete='SET NULL'), nullable=True, index=True)

    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    promo_group_id = Column(Integer, ForeignKey('promo_groups.id', ondelete='SET NULL'), nullable=True, index=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    uses = relationship('PromoCodeUse', back_populates='promocode')
    promo_group = relationship('PromoGroup')
    tariff = relationship('Tariff', foreign_keys=[tariff_id])

    @property
    def is_valid(self) -> bool:
        now = datetime.now(UTC)
        return (
            self.is_active
            and self.current_uses < self.max_uses
            and _aware(self.valid_from) <= now
            and (self.valid_until is None or _aware(self.valid_until) >= now)
        )

    @property
    def uses_left(self) -> int:
        return max(0, self.max_uses - self.current_uses)


class PromoCodeUse(Base):
    __tablename__ = 'promocode_uses'
    __table_args__ = (UniqueConstraint('user_id', 'promocode_id', name='uq_promocode_uses_user_promo'),)

    id = Column(Integer, primary_key=True, index=True)
    promocode_id = Column(Integer, ForeignKey('promocodes.id'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    used_at = Column(AwareDateTime(), default=func.now())

    promocode = relationship('PromoCode', back_populates='uses')
    user = relationship('User')


class CouponStatus(StrEnum):
    ACTIVE = 'active'
    REDEEMED = 'redeemed'
    REVOKED = 'revoked'


class CouponBatch(Base):
    """Batch of one-time coupons for wholesale/partner sales.

    The admin generates N coupons for a tariff+period, hands the links to a
    partner and settles payment outside the bot; ``wholesale_price_kopeks``
    is bookkeeping only.
    """

    __tablename__ = 'coupon_batches'

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    tariff_id = Column(Integer, ForeignKey('tariffs.id', ondelete='SET NULL'), nullable=True, index=True)
    period_days = Column(Integer, nullable=False)
    coupons_total = Column(Integer, nullable=False)
    wholesale_price_kopeks = Column(Integer, nullable=False, default=0)  # за купон; 0 — не указана
    # Сколько купонов ЭТОЙ партии может активировать один пользователь.
    # 0 — без ограничения (прежнее поведение); для раздач/конкурсов ставится 1,
    # чтобы один человек не забрал всю партию.
    max_per_user = Column(Integer, nullable=False, default=0)
    valid_until = Column(AwareDateTime(), nullable=True)
    # Display-only cache for list views; per-coupon Coupon.status is the
    # authority (redemption never consults this flag)
    is_revoked = Column(Boolean, nullable=False, default=False)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), server_default=func.now())
    updated_at = Column(AwareDateTime(), server_default=func.now(), onupdate=func.now())

    coupons = relationship('Coupon', back_populates='batch', lazy='noload')
    tariff = relationship('Tariff', lazy='selectin')

    @property
    def is_expired(self) -> bool:
        return self.valid_until is not None and _aware(self.valid_until) < datetime.now(UTC)

    def __repr__(self) -> str:
        return f"<CouponBatch id={self.id} name='{self.name}'>"


class Coupon(Base):
    """One-time coupon redeemed via the ``/start coupon_<token>`` deep link."""

    __tablename__ = 'coupons'
    __table_args__ = (Index('ix_coupons_batch_status', 'batch_id', 'status'),)

    id = Column(Integer, primary_key=True, index=True)
    batch_id = Column(Integer, ForeignKey('coupon_batches.id', ondelete='CASCADE'), nullable=False)
    token = Column(String(64), unique=True, nullable=False, index=True)
    status = Column(String(20), nullable=False, default=CouponStatus.ACTIVE.value)
    redeemed_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    redeemed_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), server_default=func.now())

    batch = relationship('CouponBatch', back_populates='coupons', lazy='selectin')
    user = relationship('User', foreign_keys=[redeemed_by], lazy='noload')

    def __repr__(self) -> str:
        token_prefix = self.token[:5] if self.token else '?'
        return f"<Coupon token='{token_prefix}...' status='{self.status}'>"


class ReferralRewardType(Enum):
    """Чем именно выдана награда за реферала."""

    MONEY = 'money'
    DAYS = 'days'


class ReferralRewardTrigger(Enum):
    """Повод для награды. Задаётся на каждом уровне отдельно."""

    REGISTRATION = 'registration'
    FIRST_TOPUP = 'first_topup'
    EVERY_TOPUP = 'every_topup'


class ReferralRewardMode(Enum):
    """Какие бонусы уровня активны: деньги, дни или оба."""

    MONEY = 'money'
    DAYS = 'days'
    BOTH = 'both'


class ReferralRewardLevel(Base):
    """Правило награды для одного уровня реферальной цепочки.

    Конфигурация живёт в БД, а не в Settings, намеренно: ключ, заданный в .env,
    попадает в ENV_OVERRIDE_KEYS и перестаёт меняться из админки. Отдельная таблица
    этого механизма не касается, поэтому редактируется одинаково из бота и кабинета
    и переживает перезапуск по определению.

    NULL в percent/fixed_kopeks означает «не начисляется» — ровно то же, что и 0.
    Отката к legacy-настройкам ``REFERRAL_*`` нет ни на одном уровне, включая
    первый: иначе уровень с бонусом только приглашённому втихую платил бы и
    пригласившему. Перенос прежних настроек — отдельная явная кнопка в админке.
    """

    __tablename__ = 'referral_reward_levels'

    id = Column(Integer, primary_key=True, index=True)
    level = Column(Integer, nullable=False, unique=True, index=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default='true')

    reward_mode = Column(String(10), nullable=False, default=ReferralRewardMode.MONEY.value, server_default='money')
    trigger = Column(
        String(20), nullable=False, default=ReferralRewardTrigger.FIRST_TOPUP.value, server_default='first_topup'
    )

    # Пригласивший
    referrer_percent = Column(Integer, nullable=True)
    referrer_fixed_kopeks = Column(Integer, nullable=True)
    referrer_days = Column(Integer, nullable=False, default=0, server_default='0')
    referrer_tariff_id = Column(Integer, ForeignKey('tariffs.id', ondelete='SET NULL'), nullable=True)

    # Приглашённый
    referee_fixed_kopeks = Column(Integer, nullable=True)
    referee_days = Column(Integer, nullable=False, default=0, server_default='0')
    referee_tariff_id = Column(Integer, ForeignKey('tariffs.id', ondelete='SET NULL'), nullable=True)

    # 0 — без лимита, как у REFERRAL_MAX_COMMISSION_PAYMENTS
    max_payments = Column(Integer, nullable=False, default=0, server_default='0')

    # Сколько рефералов открывают этот уровень. 0 — доступен сразу.
    #
    # Отвечает на вопрос, которого в схеме не хватало: за ЧТО уровень получают.
    # Номер уровня говорит, чьё пополнение приносит награду (1 — приглашённый
    # напрямую, 2 — приглашённый им), а порог — с какого момента партнёр начинает
    # получать доход с этого звена вообще.
    required_referrals = Column(Integer, nullable=False, default=0, server_default='0')

    # Считать только рефералов с пополнением. По умолчанию да: иначе порог берётся
    # накруткой пустых регистраций, и уровень открывается, ничего не принеся.
    required_referrals_active_only = Column(Boolean, nullable=False, default=True, server_default='true')

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    referrer_tariff = relationship('Tariff', foreign_keys=[referrer_tariff_id])
    referee_tariff = relationship('Tariff', foreign_keys=[referee_tariff_id])

    def __repr__(self) -> str:
        return f'<ReferralRewardLevel level={self.level} mode={self.reward_mode} trigger={self.trigger}>'


class ReferralEarning(Base):
    __tablename__ = 'referral_earnings'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    referral_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)

    amount_kopeks = Column(Integer, nullable=False)
    reason = Column(String(100), nullable=False)

    # Награда может быть выдана днями подписки, а не деньгами. Без этих колонок
    # дни физически не помещаются в ledger, а вся статистика построена на сумме
    # amount_kopeks — то есть дневные награды просто не были бы видны.
    # Без index=True намеренно: обе колонки участвуют либо в выборках, уже
    # суженных индексом по user_id, либо в агрегатах по всей таблице, которым
    # индекс не помогает. А их построение на старте — блокирующий CREATE INDEX
    # на таблице начислений, которая на живой установке большая.
    reward_type = Column(String(10), nullable=False, default=ReferralRewardType.MONEY.value, server_default='money')
    level = Column(Integer, nullable=False, default=1, server_default='1')
    days_granted = Column(Integer, nullable=False, default=0, server_default='0')
    tariff_id = Column(Integer, ForeignKey('tariffs.id', ondelete='SET NULL'), nullable=True)

    referral_transaction_id = Column(Integer, ForeignKey('transactions.id'), nullable=True)
    # Внешний платёж приглашённого (DEPOSIT или SUBSCRIPTION_PAYMENT прямой покупки),
    # с которого начислена награда. По нему комиссия сторнируется при возврате или
    # оспаривании платежа.
    source_transaction_id = Column(
        Integer, ForeignKey('transactions.id', ondelete='SET NULL'), nullable=True, index=True
    )
    campaign_id = Column(
        Integer, ForeignKey('advertising_campaigns.id', ondelete='SET NULL'), nullable=True, index=True
    )

    # Сторнированное начисление не входит ни в «заработано», ни в доступное к выводу.
    reversed_at = Column(AwareDateTime(), nullable=True)
    reversal_reason = Column(String(50), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())

    __table_args__ = (
        # Реферальная регистрация засчитывается один раз на пару (миграция 0085):
        # вторая строка-маркер той же пары — IntegrityError, а не второе начисление.
        Index(
            'uq_referral_earnings_registration_pending',
            'user_id',
            'referral_id',
            unique=True,
            postgresql_where=text("reason = 'referral_registration_pending'"),
            sqlite_where=text("reason = 'referral_registration_pending'"),
        ),
    )

    user = relationship('User', foreign_keys=[user_id], back_populates='referral_earnings')
    referral = relationship('User', foreign_keys=[referral_id])
    referral_transaction = relationship('Transaction', foreign_keys=[referral_transaction_id])
    source_transaction = relationship('Transaction', foreign_keys=[source_transaction_id])
    campaign = relationship('AdvertisingCampaign')

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100


class WithdrawalRequestStatus(Enum):
    """Статусы заявки на вывод реферального баланса."""

    PENDING = 'pending'  # Ожидает рассмотрения
    APPROVED = 'approved'  # Одобрена
    REJECTED = 'rejected'  # Отклонена
    COMPLETED = 'completed'  # Выполнена (деньги переведены)
    CANCELLED = 'cancelled'  # Отменена пользователем


class WithdrawalRequest(Base):
    """Заявка на вывод реферального баланса."""

    __tablename__ = 'withdrawal_requests'
    __table_args__ = (
        # Не больше одной заявки на рассмотрении у пользователя — на уровне БД,
        # а не только проверкой «последней заявки» в сервисе.
        Index(
            'uq_withdrawal_requests_user_pending',
            'user_id',
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)

    amount_kopeks = Column(Integer, nullable=False)  # Сумма к выводу
    status = Column(String(50), default=WithdrawalRequestStatus.PENDING.value, nullable=False, index=True)

    # Удержание суммы под заявку: списание с баланса при создании (WITHDRAWAL)
    # и возврат при отказе или отмене (REFUND). Удержанная сумма хранится явно в
    # held_amount_kopeks: ссылки на транзакции — только ссылки (при удалении
    # транзакций они обнуляются). У заявок, созданных до удержания,
    # held_amount_kopeks = 0 — их одобрение списывает сумму, как раньше.
    held_amount_kopeks = Column(Integer, nullable=False, default=0, server_default='0')
    hold_transaction_id = Column(Integer, ForeignKey('transactions.id', ondelete='SET NULL'), nullable=True)
    release_transaction_id = Column(Integer, ForeignKey('transactions.id', ondelete='SET NULL'), nullable=True)

    @property
    def is_amount_held(self) -> bool:
        return int(self.held_amount_kopeks or 0) > 0

    @property
    def is_hold_released(self) -> bool:
        """Удержание вернулось на баланс: заявка с удержанием отклонена или отменена."""
        return self.is_amount_held and self.status in (
            WithdrawalRequestStatus.REJECTED.value,
            WithdrawalRequestStatus.CANCELLED.value,
        )

    # Данные для вывода (заполняет пользователь)
    payment_details = Column(Text, nullable=True)  # Реквизиты для перевода

    # Анализ на отмывание
    risk_score = Column(Integer, default=0)  # 0-100, чем выше — тем подозрительнее
    risk_analysis = Column(Text, nullable=True)  # JSON с деталями анализа

    # Обработка админом
    processed_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    processed_at = Column(AwareDateTime(), nullable=True)
    admin_comment = Column(Text, nullable=True)

    # Последнее напоминание админам о заявке без решения (MonitoringService._check_withdrawal_reminders)
    last_reminder_at = Column(AwareDateTime(), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', foreign_keys=[user_id], backref='withdrawal_requests')
    admin = relationship('User', foreign_keys=[processed_by])

    @property
    def amount_rubles(self) -> float:
        return self.amount_kopeks / 100


class PartnerApplication(Base):
    """Заявка на получение статуса партнёра."""

    __tablename__ = 'partner_applications'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    company_name = Column(String(255), nullable=True)
    website_url = Column(String(500), nullable=True)
    telegram_channel = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    expected_monthly_referrals = Column(Integer, nullable=True)
    desired_commission_percent = Column(Integer, nullable=True)

    status = Column(String(20), default=PartnerStatus.PENDING.value, nullable=False)

    # Обработка админом
    admin_comment = Column(Text, nullable=True)
    approved_commission_percent = Column(Integer, nullable=True)
    processed_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    processed_at = Column(AwareDateTime(), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', foreign_keys=[user_id], backref='partner_applications')
    admin = relationship('User', foreign_keys=[processed_by])


class ReferralContest(Base):
    __tablename__ = 'referral_contests'

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    prize_text = Column(Text, nullable=True)
    contest_type = Column(String(50), nullable=False, default='referral_paid')
    start_at = Column(AwareDateTime(), nullable=False)
    end_at = Column(AwareDateTime(), nullable=False)
    daily_summary_time = Column(Time, nullable=False, default=time(hour=12, minute=0))
    daily_summary_times = Column(String(255), nullable=True)  # CSV HH:MM
    timezone = Column(String(64), nullable=False, default='UTC')
    is_active = Column(Boolean, nullable=False, default=True)
    last_daily_summary_date = Column(Date, nullable=True)
    last_daily_summary_at = Column(AwareDateTime(), nullable=True)
    final_summary_sent = Column(Boolean, nullable=False, default=False)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    creator = relationship('User', backref='created_referral_contests')
    events = relationship(
        'ReferralContestEvent',
        back_populates='contest',
        cascade='all, delete-orphan',
    )

    def __repr__(self):
        return f"<ReferralContest id={self.id} title='{self.title}'>"


class ReferralContestEvent(Base):
    __tablename__ = 'referral_contest_events'
    __table_args__ = (
        UniqueConstraint(
            'contest_id',
            'referral_id',
            name='uq_referral_contest_referral',
        ),
        Index('idx_referral_contest_referrer', 'contest_id', 'referrer_id'),
    )

    id = Column(Integer, primary_key=True, index=True)
    contest_id = Column(Integer, ForeignKey('referral_contests.id', ondelete='CASCADE'), nullable=False)
    referrer_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    referral_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    event_type = Column(String(50), nullable=False)
    amount_kopeks = Column(Integer, nullable=False, default=0)
    occurred_at = Column(AwareDateTime(), nullable=False, default=func.now())

    contest = relationship('ReferralContest', back_populates='events')
    referrer = relationship('User', foreign_keys=[referrer_id])
    referral = relationship('User', foreign_keys=[referral_id])

    def __repr__(self):
        return (
            f'<ReferralContestEvent contest={self.contest_id} referrer={self.referrer_id} referral={self.referral_id}>'
        )


class ReferralContestVirtualParticipant(Base):
    __tablename__ = 'referral_contest_virtual_participants'

    id = Column(Integer, primary_key=True, index=True)
    contest_id = Column(Integer, ForeignKey('referral_contests.id', ondelete='CASCADE'), nullable=False)
    display_name = Column(String(255), nullable=False)
    referral_count = Column(Integer, nullable=False, default=0)
    total_amount_kopeks = Column(Integer, nullable=False, default=0)
    created_at = Column(AwareDateTime(), default=func.now())

    contest = relationship('ReferralContest')

    def __repr__(self):
        return (
            f"<ReferralContestVirtualParticipant id={self.id} name='{self.display_name}' count={self.referral_count}>"
        )


class ContestTemplate(Base):
    __tablename__ = 'contest_templates'

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    slug = Column(String(50), nullable=False, unique=True, index=True)
    description = Column(Text, nullable=True)
    prize_type = Column(String(20), nullable=False, default='days')
    prize_value = Column(String(50), nullable=False, default='1')
    max_winners = Column(Integer, nullable=False, default=1)
    attempts_per_user = Column(Integer, nullable=False, default=1)
    times_per_day = Column(Integer, nullable=False, default=1)
    schedule_times = Column(String(255), nullable=True)  # CSV of HH:MM in local TZ
    cooldown_hours = Column(Integer, nullable=False, default=24)
    payload = Column(JSON, nullable=True)
    is_enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    rounds = relationship('ContestRound', back_populates='template')


class ContestRound(Base):
    __tablename__ = 'contest_rounds'
    __table_args__ = (
        Index('idx_contest_round_status', 'status'),
        Index('idx_contest_round_template', 'template_id'),
    )

    id = Column(Integer, primary_key=True, index=True)
    template_id = Column(Integer, ForeignKey('contest_templates.id', ondelete='CASCADE'), nullable=False)
    starts_at = Column(AwareDateTime(), nullable=False)
    ends_at = Column(AwareDateTime(), nullable=False)
    status = Column(String(20), nullable=False, default='active')  # active, finished
    payload = Column(JSON, nullable=True)
    winners_count = Column(Integer, nullable=False, default=0)
    max_winners = Column(Integer, nullable=False, default=1)
    attempts_per_user = Column(Integer, nullable=False, default=1)
    message_id = Column(BigInteger, nullable=True)
    chat_id = Column(BigInteger, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    template = relationship('ContestTemplate', back_populates='rounds')
    attempts = relationship('ContestAttempt', back_populates='round', cascade='all, delete-orphan')


class ContestAttempt(Base):
    __tablename__ = 'contest_attempts'
    __table_args__ = (
        UniqueConstraint('round_id', 'user_id', name='uq_round_user_attempt'),
        Index('idx_contest_attempt_round', 'round_id'),
    )

    id = Column(Integer, primary_key=True, index=True)
    round_id = Column(Integer, ForeignKey('contest_rounds.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    answer = Column(Text, nullable=True)
    is_winner = Column(Boolean, nullable=False, default=False)
    created_at = Column(AwareDateTime(), default=func.now())

    round = relationship('ContestRound', back_populates='attempts')
    user = relationship('User')


class Squad(Base):
    __tablename__ = 'squads'

    id = Column(Integer, primary_key=True, index=True)

    uuid = Column(String(255), unique=True, nullable=False)
    name = Column(String(255), nullable=False)
    country_code = Column(String(5), nullable=True)

    is_available = Column(Boolean, default=True)
    price_kopeks = Column(Integer, default=0)

    description = Column(Text, nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    @property
    def price_rubles(self) -> float:
        return self.price_kopeks / 100


class ServiceRule(Base):
    __tablename__ = 'service_rules'

    id = Column(Integer, primary_key=True, index=True)

    order = Column(Integer, default=0)
    title = Column(String(255), nullable=False)

    content = Column(Text, nullable=False)

    is_active = Column(Boolean, default=True)

    language = Column(String(5), default='ru')

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())


class PrivacyPolicy(Base):
    __tablename__ = 'privacy_policies'

    id = Column(Integer, primary_key=True, index=True)
    language = Column(String(10), nullable=False, unique=True)
    content = Column(Text, nullable=False)
    is_enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())


class PublicOffer(Base):
    __tablename__ = 'public_offers'

    id = Column(Integer, primary_key=True, index=True)
    language = Column(String(10), nullable=False, unique=True)
    content = Column(Text, nullable=False)
    is_enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())


class LegalConsent(Base):
    """Отметка «ознакомлен» с офертой/политикой, поставленная при регистрации.

    Смысл чекбокса — в доказательстве, поэтому пишем журнал: кто, с каким документом,
    когда и откуда согласился. Таблица append-only, уникальности нет намеренно: когда
    появится переподтверждение после смены редакции документа, новая запись должна
    лечь рядом со старой, а не затереть её.
    """

    __tablename__ = 'legal_consents'
    __table_args__ = (Index('ix_legal_consents_user_document', 'user_id', 'document'),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    document = Column(String(32), nullable=False)
    accepted_at = Column(AwareDateTime(), default=func.now(), nullable=False)
    # Откуда поставлена галочка: cabinet_telegram / cabinet_email / …
    source = Column(String(32), nullable=True)
    ip_address = Column(String(64), nullable=True)

    user = relationship('User')


class RecurrentPayments(Base):
    __tablename__ = 'recurrent_payments'

    id = Column(Integer, primary_key=True, index=True)
    language = Column(String(10), nullable=False, unique=True)
    content = Column(Text, nullable=False)
    is_enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())


class FaqSetting(Base):
    __tablename__ = 'faq_settings'

    id = Column(Integer, primary_key=True, index=True)
    language = Column(String(10), nullable=False, unique=True)
    is_enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())


class FaqPage(Base):
    __tablename__ = 'faq_pages'

    id = Column(Integer, primary_key=True, index=True)
    language = Column(String(10), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    content = Column(Text, nullable=False)
    display_order = Column(Integer, default=0, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())


class SystemSetting(Base):
    __tablename__ = 'system_settings'

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(255), unique=True, nullable=False)
    value = Column(Text, nullable=True)
    description = Column(Text, nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())


class EmailTemplate(Base):
    """Custom email template overrides (accessed via raw SQL in cabinet services)."""

    __tablename__ = 'email_templates'
    __table_args__ = (
        UniqueConstraint('notification_type', 'language', name='uq_email_templates_type_lang'),
        Index('ix_email_templates_notification_type', 'notification_type'),
    )

    id = Column(Integer, primary_key=True)
    notification_type = Column(String(100), nullable=False)
    language = Column(String(10), nullable=False)
    subject = Column(String(500), nullable=False)
    body_html = Column(Text, nullable=False)
    is_active = Column(Boolean, nullable=False, server_default='true')
    created_at = Column(AwareDateTime(), nullable=False, server_default=func.now())
    updated_at = Column(AwareDateTime(), nullable=False, server_default=func.now())


class MonitoringLog(Base):
    __tablename__ = 'monitoring_logs'

    id = Column(Integer, primary_key=True, index=True)

    event_type = Column(String(100), nullable=False)

    message = Column(Text, nullable=False)
    data = Column(JSON, nullable=True)

    is_success = Column(Boolean, default=True)

    created_at = Column(AwareDateTime(), default=func.now())


class SentNotification(Base):
    __tablename__ = 'sent_notifications'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='CASCADE'), nullable=False)
    notification_type = Column(String(50), nullable=False)
    days_before = Column(Integer, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())

    user = relationship('User', backref='sent_notifications')
    subscription = relationship('Subscription', backref=backref('sent_notifications', passive_deletes=True))


class SubscriptionEvent(Base):
    __tablename__ = 'subscription_events'

    id = Column(Integer, primary_key=True, index=True)
    event_type = Column(String(50), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='SET NULL'), nullable=True)
    transaction_id = Column(Integer, ForeignKey('transactions.id', ondelete='SET NULL'), nullable=True)
    amount_kopeks = Column(Integer, nullable=True)
    currency = Column(String(16), nullable=True)
    message = Column(Text, nullable=True)
    occurred_at = Column(AwareDateTime(), nullable=False, default=func.now())
    extra = Column(JSON, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())

    user = relationship('User', backref='subscription_events')
    subscription = relationship('Subscription', backref='subscription_events')
    transaction = relationship('Transaction', backref='subscription_events')


class DiscountOffer(Base):
    __tablename__ = 'discount_offers'
    __table_args__ = (Index('ix_discount_offers_user_type', 'user_id', 'notification_type'),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='SET NULL'), nullable=True)
    notification_type = Column(String(50), nullable=False)
    discount_percent = Column(Integer, nullable=False, default=0)
    bonus_amount_kopeks = Column(Integer, nullable=False, default=0)
    expires_at = Column(AwareDateTime(), nullable=False)
    claimed_at = Column(AwareDateTime(), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    effect_type = Column(String(50), nullable=False, default='percent_discount')
    extra_data = Column(JSON, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    user = relationship('User', back_populates='discount_offers')
    subscription = relationship('Subscription', back_populates='discount_offers')
    logs = relationship('PromoOfferLog', back_populates='offer')


class PromoOfferTemplate(Base):
    __tablename__ = 'promo_offer_templates'
    __table_args__ = (Index('ix_promo_offer_templates_type', 'offer_type'),)

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    offer_type = Column(String(50), nullable=False)
    message_text = Column(Text, nullable=False)
    button_text = Column(String(255), nullable=False)
    valid_hours = Column(Integer, nullable=False, default=24)
    discount_percent = Column(Integer, nullable=False, default=0)
    bonus_amount_kopeks = Column(Integer, nullable=False, default=0)
    active_discount_hours = Column(Integer, nullable=True)
    test_duration_hours = Column(Integer, nullable=True)
    test_squad_uuids = Column(JSON, default=list)
    is_active = Column(Boolean, default=True, nullable=False)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    creator = relationship('User')


class SubscriptionTemporaryAccess(Base):
    __tablename__ = 'subscription_temporary_access'

    id = Column(Integer, primary_key=True, index=True)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='CASCADE'), nullable=False)
    offer_id = Column(Integer, ForeignKey('discount_offers.id', ondelete='CASCADE'), nullable=False)
    squad_uuid = Column(String(255), nullable=False)
    expires_at = Column(AwareDateTime(), nullable=False)
    created_at = Column(AwareDateTime(), default=func.now())
    deactivated_at = Column(AwareDateTime(), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    was_already_connected = Column(Boolean, default=False, nullable=False)

    subscription = relationship('Subscription', back_populates='temporary_accesses')
    offer = relationship('DiscountOffer')


class PromoOfferLog(Base):
    __tablename__ = 'promo_offer_logs'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    offer_id = Column(Integer, ForeignKey('discount_offers.id', ondelete='SET NULL'), nullable=True, index=True)
    action = Column(String(50), nullable=False)
    source = Column(String(100), nullable=True)
    percent = Column(Integer, nullable=True)
    effect_type = Column(String(50), nullable=True)
    details = Column(JSON, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())

    user = relationship('User', back_populates='promo_offer_logs')
    offer = relationship('DiscountOffer', back_populates='logs')


class BroadcastHistory(Base):
    __tablename__ = 'broadcast_history'

    id = Column(Integer, primary_key=True, index=True)
    target_type = Column(String(100), nullable=False)
    audience = Column(JSON, nullable=True)  # Conditions used by cabinet broadcasts.
    message_text = Column(Text, nullable=True)  # Nullable for email-only broadcasts
    has_media = Column(Boolean, default=False)
    media_type = Column(String(20), nullable=True)
    media_file_id = Column(String(255), nullable=True)
    media_caption = Column(Text, nullable=True)
    total_count = Column(Integer, default=0)
    sent_count = Column(Integer, default=0)
    failed_count = Column(Integer, default=0)
    blocked_count = Column(Integer, default=0)
    status = Column(String(50), default='in_progress')
    admin_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    admin_name = Column(String(255))
    created_at = Column(AwareDateTime(), server_default=func.now())
    completed_at = Column(AwareDateTime(), nullable=True)

    # Broadcast category for user notification preferences filtering
    category = Column(String(20), default='system', nullable=False)  # system|news|promo

    # Email broadcast fields
    channel = Column(String(20), default='telegram', nullable=False)  # telegram|email|both
    email_subject = Column(String(255), nullable=True)
    email_html_content = Column(Text, nullable=True)

    admin = relationship('User', back_populates='broadcasts')


class Poll(Base):
    __tablename__ = 'polls'

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    reward_enabled = Column(Boolean, nullable=False, default=False)
    reward_amount_kopeks = Column(Integer, nullable=False, default=0)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now(), nullable=False)
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now(), nullable=False)

    creator = relationship('User', backref='created_polls', foreign_keys=[created_by])
    questions = relationship(
        'PollQuestion',
        back_populates='poll',
        cascade='all, delete-orphan',
        order_by='PollQuestion.order',
    )
    responses = relationship(
        'PollResponse',
        back_populates='poll',
        cascade='all, delete-orphan',
    )


class PollQuestion(Base):
    __tablename__ = 'poll_questions'

    id = Column(Integer, primary_key=True, index=True)
    poll_id = Column(Integer, ForeignKey('polls.id', ondelete='CASCADE'), nullable=False, index=True)
    text = Column(Text, nullable=False)
    order = Column(Integer, nullable=False, default=0)

    poll = relationship('Poll', back_populates='questions')
    options = relationship(
        'PollOption',
        back_populates='question',
        cascade='all, delete-orphan',
        order_by='PollOption.order',
    )
    answers = relationship('PollAnswer', back_populates='question')


class PollOption(Base):
    __tablename__ = 'poll_options'

    id = Column(Integer, primary_key=True, index=True)
    question_id = Column(Integer, ForeignKey('poll_questions.id', ondelete='CASCADE'), nullable=False, index=True)
    text = Column(Text, nullable=False)
    order = Column(Integer, nullable=False, default=0)

    question = relationship('PollQuestion', back_populates='options')
    answers = relationship('PollAnswer', back_populates='option')


class PollResponse(Base):
    __tablename__ = 'poll_responses'

    id = Column(Integer, primary_key=True, index=True)
    poll_id = Column(Integer, ForeignKey('polls.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    sent_at = Column(AwareDateTime(), default=func.now(), nullable=False)
    started_at = Column(AwareDateTime(), nullable=True)
    completed_at = Column(AwareDateTime(), nullable=True)
    reward_given = Column(Boolean, nullable=False, default=False)
    reward_amount_kopeks = Column(Integer, nullable=False, default=0)

    poll = relationship('Poll', back_populates='responses')
    user = relationship('User', back_populates='poll_responses')
    answers = relationship(
        'PollAnswer',
        back_populates='response',
        cascade='all, delete-orphan',
    )

    __table_args__ = (UniqueConstraint('poll_id', 'user_id', name='uq_poll_user'),)


class PollAnswer(Base):
    __tablename__ = 'poll_answers'

    id = Column(Integer, primary_key=True, index=True)
    response_id = Column(Integer, ForeignKey('poll_responses.id', ondelete='CASCADE'), nullable=False, index=True)
    question_id = Column(Integer, ForeignKey('poll_questions.id', ondelete='CASCADE'), nullable=False, index=True)
    option_id = Column(Integer, ForeignKey('poll_options.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = Column(AwareDateTime(), default=func.now(), nullable=False)

    response = relationship('PollResponse', back_populates='answers')
    question = relationship('PollQuestion', back_populates='answers')
    option = relationship('PollOption', back_populates='answers')

    __table_args__ = (UniqueConstraint('response_id', 'question_id', name='uq_poll_answer_unique'),)


class ServerSquad(Base):
    __tablename__ = 'server_squads'

    id = Column(Integer, primary_key=True, index=True)

    squad_uuid = Column(String(255), unique=True, nullable=False, index=True)

    display_name = Column(String(255), nullable=False)

    original_name = Column(String(255), nullable=True)

    country_code = Column(String(5), nullable=True)

    is_available = Column(Boolean, default=True)
    is_trial_eligible = Column(Boolean, default=False, nullable=False)

    price_kopeks = Column(Integer, default=0)

    description = Column(Text, nullable=True)

    sort_order = Column(Integer, default=0)

    max_users = Column(Integer, nullable=True)
    current_users = Column(Integer, default=0)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    allowed_promo_groups = relationship(
        'PromoGroup',
        secondary=server_squad_promo_groups,
        back_populates='server_squads',
        lazy='selectin',
    )

    @property
    def price_rubles(self) -> float:
        return self.price_kopeks / 100

    @property
    def is_full(self) -> bool:
        if self.max_users is None:
            return False
        return self.current_users >= self.max_users

    @property
    def availability_status(self) -> str:
        if not self.is_available:
            return 'Недоступен'
        if self.is_full:
            return 'Переполнен'
        return 'Доступен'


class SubscriptionServer(Base):
    __tablename__ = 'subscription_servers'

    id = Column(Integer, primary_key=True, index=True)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='CASCADE'), nullable=False, index=True)
    server_squad_id = Column(Integer, ForeignKey('server_squads.id'), nullable=False)

    connected_at = Column(AwareDateTime(), default=func.now())

    paid_price_kopeks = Column(Integer, default=0)

    subscription = relationship('Subscription', backref=backref('subscription_servers', passive_deletes=True))
    server_squad = relationship('ServerSquad', backref='subscription_servers')


class SupportAuditLog(Base):
    __tablename__ = 'support_audit_logs'

    id = Column(Integer, primary_key=True, index=True)
    actor_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    actor_telegram_id = Column(BigInteger, nullable=True)  # Can be None for email-only users
    is_moderator = Column(Boolean, default=False)
    action = Column(String(50), nullable=False)  # close_ticket, block_user_timed, block_user_perm, unblock_user
    ticket_id = Column(Integer, ForeignKey('tickets.id', ondelete='SET NULL'), nullable=True)
    target_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    details = Column(JSON, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())

    actor = relationship('User', foreign_keys=[actor_user_id])
    ticket = relationship('Ticket', foreign_keys=[ticket_id])


class UserMessage(Base):
    __tablename__ = 'user_messages'
    id = Column(Integer, primary_key=True, index=True)
    message_text = Column(Text, nullable=False)
    is_active = Column(Boolean, default=True)
    sort_order = Column(Integer, default=0)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())
    creator = relationship('User', backref='created_messages')

    def __repr__(self):
        return f"<UserMessage(id={self.id}, active={self.is_active}, text='{self.message_text[:50]}...')>"


class WelcomeText(Base):
    __tablename__ = 'welcome_texts'

    id = Column(Integer, primary_key=True, index=True)
    text_content = Column(Text, nullable=False)
    is_active = Column(Boolean, default=True)
    is_enabled = Column(Boolean, default=True)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    creator = relationship('User', backref='created_welcome_texts')


class PinnedMessage(Base):
    __tablename__ = 'pinned_messages'

    id = Column(Integer, primary_key=True, index=True)
    content = Column(Text, nullable=False, default='')
    media_type = Column(String(32), nullable=True)
    media_file_id = Column(String(255), nullable=True)
    send_before_menu = Column(Boolean, nullable=False, server_default='1', default=True)
    send_on_every_start = Column(Boolean, nullable=False, server_default='1', default=True)
    is_active = Column(Boolean, default=True)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    creator = relationship('User', backref='pinned_messages')


class AdvertisingCampaign(Base):
    __tablename__ = 'advertising_campaigns'

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    start_parameter = Column(String(64), nullable=False, unique=True, index=True)
    bonus_type = Column(String(20), nullable=False)

    balance_bonus_kopeks = Column(Integer, default=0)

    subscription_duration_days = Column(Integer, nullable=True)
    subscription_traffic_gb = Column(Integer, nullable=True)
    subscription_device_limit = Column(Integer, nullable=True)
    subscription_squads = Column(JSON, default=list)

    # Поля для типа "tariff" - выдача тарифа
    tariff_id = Column(Integer, ForeignKey('tariffs.id', ondelete='SET NULL'), nullable=True)
    tariff_duration_days = Column(Integer, nullable=True)

    is_active = Column(Boolean, default=True)

    # Привязка к партнёру
    partner_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    registrations = relationship('AdvertisingCampaignRegistration', back_populates='campaign')
    tariff = relationship('Tariff', foreign_keys=[tariff_id])
    partner = relationship('User', foreign_keys=[partner_user_id])

    @property
    def is_balance_bonus(self) -> bool:
        return self.bonus_type == 'balance'

    @property
    def is_subscription_bonus(self) -> bool:
        return self.bonus_type == 'subscription'

    @property
    def is_none_bonus(self) -> bool:
        """Ссылка без награды - только для отслеживания."""
        return self.bonus_type == 'none'

    @property
    def is_tariff_bonus(self) -> bool:
        """Выдача тарифа на определённое время."""
        return self.bonus_type == 'tariff'


class AdvertisingCampaignRegistration(Base):
    __tablename__ = 'advertising_campaign_registrations'
    __table_args__ = (
        UniqueConstraint('campaign_id', 'user_id', name='uq_campaign_user'),
        Index('ix_campaign_reg_user_created', 'user_id', 'created_at'),
    )

    id = Column(Integer, primary_key=True, index=True)
    campaign_id = Column(Integer, ForeignKey('advertising_campaigns.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    bonus_type = Column(String(20), nullable=False)
    balance_bonus_kopeks = Column(Integer, default=0)
    subscription_duration_days = Column(Integer, nullable=True)

    # Поля для типа "tariff"
    tariff_id = Column(Integer, ForeignKey('tariffs.id', ondelete='SET NULL'), nullable=True)
    tariff_duration_days = Column(Integer, nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())

    campaign = relationship('AdvertisingCampaign', back_populates='registrations')
    user = relationship('User')
    tariff = relationship('Tariff')

    @property
    def balance_bonus_rubles(self) -> float:
        return (self.balance_bonus_kopeks or 0) / 100


class TicketStatus(Enum):
    OPEN = 'open'
    ANSWERED = 'answered'
    CLOSED = 'closed'
    PENDING = 'pending'


class Ticket(Base):
    __tablename__ = 'tickets'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    title = Column(String(255), nullable=False)
    status = Column(String(20), default=TicketStatus.OPEN.value, nullable=False)
    priority = Column(String(20), default='normal', nullable=False)  # low, normal, high, urgent
    # Блокировка ответов пользователя в этом тикете
    user_reply_block_permanent = Column(Boolean, default=False, nullable=False)
    user_reply_block_until = Column(AwareDateTime(), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())
    closed_at = Column(AwareDateTime(), nullable=True)
    # SLA reminders
    last_sla_reminder_at = Column(AwareDateTime(), nullable=True)

    # Связи
    user = relationship('User', backref='tickets')
    # Порядок задан явно: без ORDER BY PostgreSQL отдаёт строки в порядке их
    # размещения в таблице, и новое сообщение, записанное на освободившееся
    # место, показывается в переписке раньше старых.
    messages = relationship(
        'TicketMessage',
        back_populates='ticket',
        cascade='all, delete-orphan',
        order_by='[TicketMessage.created_at, TicketMessage.id]',
    )

    @property
    def is_open(self) -> bool:
        return self.status == TicketStatus.OPEN.value

    @property
    def is_answered(self) -> bool:
        return self.status == TicketStatus.ANSWERED.value

    @property
    def is_closed(self) -> bool:
        return self.status == TicketStatus.CLOSED.value

    @property
    def is_pending(self) -> bool:
        return self.status == TicketStatus.PENDING.value

    @property
    def is_user_reply_blocked(self) -> bool:
        if self.user_reply_block_permanent:
            return True
        if self.user_reply_block_until:
            return _aware(self.user_reply_block_until) > datetime.now(UTC)
        return False

    @property
    def status_emoji(self) -> str:
        status_emojis = {
            TicketStatus.OPEN.value: '🔴',
            TicketStatus.ANSWERED.value: '🟡',
            TicketStatus.CLOSED.value: '🟢',
            TicketStatus.PENDING.value: '⏳',
        }
        return status_emojis.get(self.status, '❓')

    @property
    def priority_emoji(self) -> str:
        priority_emojis = {'low': '🟢', 'normal': '🟡', 'high': '🟠', 'urgent': '🔴'}
        return priority_emojis.get(self.priority, '🟡')

    def __repr__(self):
        return f"<Ticket(id={self.id}, user_id={self.user_id}, status={self.status}, title='{self.title[:30]}...')>"


class TicketMessage(Base):
    __tablename__ = 'ticket_messages'

    id = Column(Integer, primary_key=True, index=True)
    ticket_id = Column(Integer, ForeignKey('tickets.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    message_text = Column(Text, nullable=False)
    is_from_admin = Column(Boolean, default=False, nullable=False)

    # Для медиа файлов
    has_media = Column(Boolean, default=False)
    media_type = Column(String(20), nullable=True)  # photo, video, document, voice, etc.
    media_file_id = Column(String(255), nullable=True)
    media_caption = Column(Text, nullable=True)
    # Multi-media gallery (photos/videos/documents bundled in one bubble)
    media_items = Column(JSONB, nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())

    # Связи
    ticket = relationship('Ticket', back_populates='messages')
    user = relationship('User')

    @property
    def is_user_message(self) -> bool:
        return not self.is_from_admin

    @property
    def is_admin_message(self) -> bool:
        return self.is_from_admin

    def __repr__(self):
        return f"<TicketMessage(id={self.id}, ticket_id={self.ticket_id}, is_admin={self.is_from_admin}, text='{self.message_text[:30]}...')>"


class WebApiToken(Base):
    __tablename__ = 'web_api_tokens'

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    token_hash = Column(String(128), nullable=False, unique=True, index=True)
    token_prefix = Column(String(32), nullable=False, index=True)
    description = Column(Text, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())
    expires_at = Column(AwareDateTime(), nullable=True)
    last_used_at = Column(AwareDateTime(), nullable=True)
    last_used_ip = Column(String(64), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_by = Column(String(255), nullable=True)

    def __repr__(self) -> str:
        status = 'active' if self.is_active else 'revoked'
        return f"<WebApiToken id={self.id} name='{self.name}' status={status}>"


class WebApiTokenTombstone(Base):
    """Hash of a deleted Web API token: the bootstrap token from env is never re-created."""

    __tablename__ = 'web_api_token_tombstones'

    id = Column(Integer, primary_key=True)
    token_hash = Column(String(128), nullable=False, unique=True)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())


class MainMenuButton(Base):
    __tablename__ = 'main_menu_buttons'

    id = Column(Integer, primary_key=True, index=True)
    text = Column(String(64), nullable=False)
    action_type = Column(String(20), nullable=False)
    action_value = Column(Text, nullable=False)
    visibility = Column(String(20), nullable=False, default=MainMenuButtonVisibility.ALL.value)
    is_active = Column(Boolean, nullable=False, default=True)
    display_order = Column(Integer, nullable=False, default=0)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    __table_args__ = (Index('ix_main_menu_buttons_order', 'display_order', 'id'),)

    @property
    def action_type_enum(self) -> MainMenuButtonActionType:
        try:
            return MainMenuButtonActionType(self.action_type)
        except ValueError:
            return MainMenuButtonActionType.URL

    @property
    def visibility_enum(self) -> MainMenuButtonVisibility:
        try:
            return MainMenuButtonVisibility(self.visibility)
        except ValueError:
            return MainMenuButtonVisibility.ALL

    def __repr__(self) -> str:
        return (
            f"<MainMenuButton id={self.id} text='{self.text}' "
            f'action={self.action_type} visibility={self.visibility} active={self.is_active}>'
        )


class MenuLayoutHistory(Base):
    """История изменений конфигурации меню."""

    __tablename__ = 'menu_layout_history'

    id = Column(Integer, primary_key=True, index=True)
    config_json = Column(Text, nullable=False)  # Полная конфигурация в JSON
    action = Column(String(50), nullable=False)  # update, reset, import
    changes_summary = Column(Text, nullable=True)  # Краткое описание изменений
    user_info = Column(String(255), nullable=True)  # Информация о пользователе/токене
    created_at = Column(AwareDateTime(), default=func.now(), index=True)

    __table_args__ = (Index('ix_menu_layout_history_created', 'created_at'),)

    def __repr__(self) -> str:
        return f"<MenuLayoutHistory id={self.id} action='{self.action}' created_at={self.created_at}>"


class ButtonClickLog(Base):
    """Логи кликов по кнопкам меню."""

    __tablename__ = 'button_click_logs'

    id = Column(Integer, primary_key=True, index=True)
    button_id = Column(String(100), nullable=False, index=True)  # ID кнопки
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    callback_data = Column(String(255), nullable=True)  # callback_data кнопки
    clicked_at = Column(AwareDateTime(), default=func.now(), index=True)

    # Дополнительная информация
    button_type = Column(String(20), nullable=True, index=True)  # builtin, callback, url, mini_app
    button_text = Column(String(255), nullable=True)  # Текст кнопки на момент клика

    __table_args__ = (
        Index('ix_button_click_logs_button_date', 'button_id', 'clicked_at'),
        Index('ix_button_click_logs_user_date', 'user_id', 'clicked_at'),
    )

    # Связи
    user = relationship('User', foreign_keys=[user_id])

    def __repr__(self) -> str:
        return f"<ButtonClickLog id={self.id} button='{self.button_id}' user={self.user_id} at={self.clicked_at}>"


class Webhook(Base):
    """Webhook конфигурация для подписки на события."""

    __tablename__ = 'webhooks'
    __table_args__ = (
        Index('ix_webhooks_event_type', 'event_type'),
        Index('ix_webhooks_is_active', 'is_active'),
    )

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    url = Column(Text, nullable=False)
    secret = Column(String(128), nullable=True)  # Секрет для подписи payload
    event_type = Column(String(50), nullable=False)  # user.created, payment.completed, ticket.created, etc.
    is_active = Column(Boolean, default=True, nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())
    last_triggered_at = Column(AwareDateTime(), nullable=True)
    failure_count = Column(Integer, default=0, nullable=False)
    success_count = Column(Integer, default=0, nullable=False)

    deliveries = relationship('WebhookDelivery', back_populates='webhook', cascade='all, delete-orphan')

    def __repr__(self) -> str:
        status = 'active' if self.is_active else 'inactive'
        return f"<Webhook id={self.id} name='{self.name}' event='{self.event_type}' status={status}>"


class WebhookDelivery(Base):
    """История доставки webhooks."""

    __tablename__ = 'webhook_deliveries'
    __table_args__ = (
        Index('ix_webhook_deliveries_webhook_created', 'webhook_id', 'created_at'),
        Index('ix_webhook_deliveries_status', 'status'),
    )

    id = Column(Integer, primary_key=True, index=True)
    webhook_id = Column(Integer, ForeignKey('webhooks.id', ondelete='CASCADE'), nullable=False)
    event_type = Column(String(50), nullable=False)
    payload = Column(JSON, nullable=False)  # Отправленный payload
    response_status = Column(Integer, nullable=True)  # HTTP статус ответа
    response_body = Column(Text, nullable=True)  # Тело ответа (может быть обрезано)
    status = Column(String(20), nullable=False)  # pending, success, failed
    error_message = Column(Text, nullable=True)
    attempt_number = Column(Integer, default=1, nullable=False)
    created_at = Column(AwareDateTime(), default=func.now())
    delivered_at = Column(AwareDateTime(), nullable=True)
    next_retry_at = Column(AwareDateTime(), nullable=True)

    webhook = relationship('Webhook', back_populates='deliveries')

    def __repr__(self) -> str:
        return f"<WebhookDelivery id={self.id} webhook_id={self.webhook_id} status='{self.status}' event='{self.event_type}'>"


class CabinetRefreshToken(Base):
    """Refresh tokens for cabinet JWT authentication."""

    __tablename__ = 'cabinet_refresh_tokens'
    __table_args__ = (Index('ix_cabinet_refresh_tokens_user', 'user_id'),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    token_hash = Column(String(255), unique=True, nullable=False, index=True)
    device_info = Column(String(500), nullable=True)
    expires_at = Column(AwareDateTime(), nullable=False)
    created_at = Column(AwareDateTime(), default=func.now())
    revoked_at = Column(AwareDateTime(), nullable=True)
    # Rotation: /refresh swaps token_hash for the new token and keeps the replaced
    # one here, so a replaced token presented again is recognised as reuse.
    previous_token_hash = Column(String(255), nullable=True, index=True)
    rotated_at = Column(AwareDateTime(), nullable=True)

    user = relationship('User', backref='cabinet_tokens')

    @property
    def is_expired(self) -> bool:
        return datetime.now(UTC) > _aware(self.expires_at)

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    @property
    def is_valid(self) -> bool:
        return not self.is_expired and not self.is_revoked

    def __repr__(self) -> str:
        status = 'valid' if self.is_valid else ('revoked' if self.is_revoked else 'expired')
        return f'<CabinetRefreshToken id={self.id} user_id={self.user_id} status={status}>'


# ==================== FORTUNE WHEEL ====================


class WheelConfig(Base):
    """Глобальная конфигурация колеса удачи."""

    __tablename__ = 'wheel_configs'

    id = Column(Integer, primary_key=True, index=True)

    # Основные настройки
    is_enabled = Column(Boolean, default=False, nullable=False)
    name = Column(String(255), default='Колесо удачи', nullable=False)

    # Стоимость спина
    spin_cost_stars = Column(Integer, default=10, nullable=False)  # Стоимость в Stars
    spin_cost_days = Column(Integer, default=1, nullable=False)  # Стоимость в днях подписки
    spin_cost_stars_enabled = Column(Boolean, default=True, nullable=False)
    spin_cost_days_enabled = Column(Boolean, default=True, nullable=False)

    # RTP настройки (Return to Player) - процент возврата 0-100
    rtp_percent = Column(Integer, default=80, nullable=False)

    # Лимиты
    daily_spin_limit = Column(Integer, default=5, nullable=False)  # 0 = без лимита
    min_subscription_days_for_day_payment = Column(Integer, default=3, nullable=False)

    # Генерация промокодов
    promo_prefix = Column(String(20), default='WHEEL', nullable=False)
    promo_validity_days = Column(Integer, default=7, nullable=False)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    prizes = relationship('WheelPrize', back_populates='config', cascade='all, delete-orphan')

    def __repr__(self) -> str:
        return f'<WheelConfig id={self.id} enabled={self.is_enabled} rtp={self.rtp_percent}%>'


class WheelPrize(Base):
    """Приз на колесе удачи."""

    __tablename__ = 'wheel_prizes'

    id = Column(Integer, primary_key=True, index=True)
    config_id = Column(Integer, ForeignKey('wheel_configs.id', ondelete='CASCADE'), nullable=False)

    # Тип и значение приза
    prize_type = Column(String(50), nullable=False)  # WheelPrizeType
    prize_value = Column(Integer, default=0, nullable=False)  # Дни/копейки/GB в зависимости от типа

    # Отображение
    display_name = Column(String(100), nullable=False)
    emoji = Column(String(10), default='🎁', nullable=False)
    color = Column(String(20), default='#3B82F6', nullable=False)  # HEX цвет сектора

    # Стоимость приза для расчета RTP (в копейках)
    prize_value_kopeks = Column(Integer, default=0, nullable=False)

    # Порядок и вероятность
    sort_order = Column(Integer, default=0, nullable=False)
    manual_probability = Column(Float, nullable=True)  # Если задано - игнорирует RTP расчет (0.0-1.0)
    is_active = Column(Boolean, default=True, nullable=False)

    # Настройки генерируемого промокода (только для prize_type=promocode)
    promo_balance_bonus_kopeks = Column(Integer, default=0)
    promo_subscription_days = Column(Integer, default=0)
    promo_traffic_gb = Column(Integer, default=0)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    config = relationship('WheelConfig', back_populates='prizes')
    spins = relationship('WheelSpin', back_populates='prize')

    def __repr__(self) -> str:
        return f"<WheelPrize id={self.id} type={self.prize_type} name='{self.display_name}'>"


class WheelSpin(Base):
    """История спинов колеса удачи."""

    __tablename__ = 'wheel_spins'
    __table_args__ = (Index('ix_wheel_spins_user_created', 'user_id', 'created_at'),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    prize_id = Column(Integer, ForeignKey('wheel_prizes.id', ondelete='SET NULL'), nullable=True)

    # Способ оплаты
    payment_type = Column(String(50), nullable=False)  # WheelSpinPaymentType
    payment_amount = Column(Integer, nullable=False)  # Stars или дни
    payment_value_kopeks = Column(Integer, nullable=False)  # Эквивалент в копейках для статистики

    # Результат
    prize_type = Column(String(50), nullable=False)  # Копируем из WheelPrize на момент спина
    prize_value = Column(Integer, nullable=False)
    prize_display_name = Column(String(100), nullable=False)
    prize_value_kopeks = Column(Integer, nullable=False)  # Стоимость приза в копейках

    # Сгенерированный промокод (если приз - промокод)
    generated_promocode_id = Column(Integer, ForeignKey('promocodes.id'), nullable=True)

    # Telegram Stars charge id — идемпотентность: Telegram доставляет successful_payment
    # «как минимум один раз», поэтому при повторной доставке апдейта спин по этому charge_id
    # не должен начислить приз второй раз. Уникальный индекс — гарантия на уровне БД.
    telegram_charge_id = Column(String(255), nullable=True, unique=True)

    # Флаг успешного начисления
    is_applied = Column(Boolean, default=False, nullable=False)
    applied_at = Column(AwareDateTime(), nullable=True)

    created_at = Column(AwareDateTime(), default=func.now())

    user = relationship('User', backref='wheel_spins')
    prize = relationship('WheelPrize', back_populates='spins')
    generated_promocode = relationship('PromoCode')

    @property
    def prize_value_rubles(self) -> float:
        """Стоимость приза в рублях."""
        return self.prize_value_kopeks / 100

    @property
    def payment_value_rubles(self) -> float:
        """Стоимость оплаты в рублях."""
        return self.payment_value_kopeks / 100

    def __repr__(self) -> str:
        return f"<WheelSpin id={self.id} user_id={self.user_id} prize='{self.prize_display_name}'>"


class TicketNotification(Base):
    """Уведомления о тикетах для кабинета (веб-интерфейс)."""

    __tablename__ = 'ticket_notifications'
    __table_args__ = (
        Index('ix_ticket_notifications_user_read', 'user_id', 'is_read'),
        Index('ix_ticket_notifications_admin_read', 'is_for_admin', 'is_read'),
    )

    id = Column(Integer, primary_key=True, index=True)
    ticket_id = Column(Integer, ForeignKey('tickets.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)

    # Тип уведомления: new_ticket, admin_reply, user_reply
    notification_type = Column(String(50), nullable=False)

    # Текст уведомления
    message = Column(Text, nullable=True)

    # Для админа или для пользователя
    is_for_admin = Column(Boolean, default=False, nullable=False)

    # Прочитано ли уведомление
    is_read = Column(Boolean, default=False, nullable=False)

    created_at = Column(AwareDateTime(), default=func.now())
    read_at = Column(AwareDateTime(), nullable=True)

    ticket = relationship('Ticket', backref='notifications')
    user = relationship('User', backref='ticket_notifications')

    def __repr__(self) -> str:
        return f'<TicketNotification id={self.id} type={self.notification_type} for_admin={self.is_for_admin}>'


# ==================== PAYMENT METHOD CONFIG ====================


class PaymentMethodConfig(Base):
    """Конфигурация отображения платёжных методов в кабинете."""

    __tablename__ = 'payment_method_configs'

    id = Column(Integer, primary_key=True, index=True)

    # Уникальный идентификатор метода (совпадает с PaymentMethod enum: 'yookassa', 'cryptobot' и т.д.)
    method_id = Column(String(50), unique=True, nullable=False, index=True)

    # Порядок отображения (меньше = выше)
    sort_order = Column(Integer, nullable=False, default=0, index=True)

    # Включён/выключен (дополнительно к env-переменным)
    is_enabled = Column(Boolean, nullable=False, default=True)

    # Переопределение отображаемого имени (null = использовать из env)
    display_name = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)

    # Под-опции включения/выключения (JSON): {"card": true, "sbp": false}
    # Для методов с вариантами: yookassa, pal24, platega
    sub_options = Column(JSON, nullable=True, default=None)

    quick_amounts = Column(JSON, nullable=True, default=None)

    # Переопределение мин/макс сумм (null = из env)
    min_amount_kopeks = Column(Integer, nullable=True)
    max_amount_kopeks = Column(Integer, nullable=True)

    # --- Условия отображения ---

    # Фильтр по типу пользователя: 'all', 'telegram', 'email'
    user_type_filter = Column(String(20), nullable=False, default='all')

    # Фильтр по первому пополнению: 'any', 'yes' (делал), 'no' (не делал)
    first_topup_filter = Column(String(10), nullable=False, default='any')

    # Режим фильтра промо-групп: 'all' (все видят), 'selected' (только выбранные)
    promo_group_filter_mode = Column(String(20), nullable=False, default='all')

    # M2M связь с промогруппами
    allowed_promo_groups = relationship(
        'PromoGroup',
        secondary=payment_method_promo_groups,
        lazy='selectin',
    )

    # Если True — кабинет, получив payment_url от провайдера, сразу делает
    # window.location.href вместо показа панели "Нажмите чтобы открыть ссылку
    # оплаты". Внутри Telegram MiniApp это даёт seamless flow — провайдер
    # открывается в том же WebView, после оплаты return_url возвращает на
    # /balance/top-up/result. Для t.me/ URL (Telegram Stars, CryptoBot) флаг
    # игнорируется — такие ссылки всегда идут через нативный handler.
    # По умолчанию False (классическое поведение со ссылкой) — backwards-compat.
    open_url_direct = Column(Boolean, nullable=False, default=False)

    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    def __repr__(self) -> str:
        return f"<PaymentMethodConfig method_id='{self.method_id}' order={self.sort_order} enabled={self.is_enabled}>"


class RequiredChannel(Base):
    """Channels that users must subscribe to in order to use the bot."""

    __tablename__ = 'required_channels'

    id = Column(Integer, primary_key=True, autoincrement=True)
    channel_id = Column(String(100), unique=True, nullable=False)  # -100xxx numeric format (always string)
    channel_link = Column(String(500), nullable=True)  # https://t.me/xxx
    title = Column(String(255), nullable=True)  # Display name
    is_active = Column(Boolean, nullable=False, server_default='true')
    sort_order = Column(Integer, nullable=False, server_default='0')
    disable_trial_on_leave = Column(Boolean, nullable=False, server_default='true')
    disable_paid_on_leave = Column(Boolean, nullable=False, server_default='false')
    created_at = Column(AwareDateTime(), nullable=False, server_default=func.now())
    updated_at = Column(AwareDateTime(), nullable=True, onupdate=func.now())

    def __repr__(self) -> str:
        return f'<RequiredChannel id={self.id} channel_id={self.channel_id!r} active={self.is_active}>'


class UserChannelSubscription(Base):
    """Cache of user subscription status per required channel."""

    __tablename__ = 'user_channel_subscriptions'

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_id = Column(BigInteger, nullable=False)
    channel_id = Column(String(100), nullable=False)  # matches RequiredChannel.channel_id
    is_member = Column(Boolean, nullable=False, server_default='false')
    checked_at = Column(AwareDateTime(), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint('telegram_id', 'channel_id', name='uq_user_channel_sub'),
        # UniqueConstraint creates its own index; only add telegram_id index for
        # "get all subs for user" queries
        Index('ix_user_channel_sub_telegram_id', 'telegram_id'),
        # Standalone channel_id index for delete_channel() bulk DELETE
        Index('ix_user_channel_sub_channel_id', 'channel_id'),
    )

    def __repr__(self) -> str:
        return (
            f'<UserChannelSubscription telegram_id={self.telegram_id}'
            f' channel={self.channel_id!r} member={self.is_member}>'
        )


# ── RBAC / ABAC models ──────────────────────────────────────────────────


class AdminRole(Base):
    """Role definition with permission groups for admin cabinet RBAC."""

    __tablename__ = 'admin_roles'

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), unique=True, nullable=False)
    description = Column(Text, nullable=True)
    level = Column(Integer, default=0, nullable=False)
    permissions = Column(JSONB, default=list, nullable=False)
    color = Column(String(7), nullable=True)
    icon = Column(String(50), nullable=True)
    is_system = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), server_default=func.now())
    updated_at = Column(AwareDateTime(), server_default=func.now(), onupdate=func.now())

    creator = relationship('User', foreign_keys=[created_by])
    user_roles = relationship('UserRole', back_populates='role')

    def __repr__(self) -> str:
        return f'<AdminRole id={self.id} name={self.name!r} level={self.level}>'


class UserRole(Base):
    """M2M assignment of users to admin roles."""

    __tablename__ = 'user_roles'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    role_id = Column(Integer, ForeignKey('admin_roles.id', ondelete='CASCADE'), nullable=False)
    assigned_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    assigned_at = Column(AwareDateTime(), server_default=func.now())
    expires_at = Column(AwareDateTime(), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    # Источник revoke: 'env' (bootstrap снял по ADMIN_IDS/ADMIN_EMAILS),
    # 'ui' (senior-админ вручную отозвал через кабинет), NULL (legacy строки
    # до миграции 0078 или активная запись). Bootstrap reactivates только env/NULL.
    revocation_source = Column(String(20), nullable=True)

    __table_args__ = (UniqueConstraint('user_id', 'role_id', name='uq_user_role'),)

    user = relationship('User', foreign_keys=[user_id], back_populates='admin_roles_rel')
    role = relationship('AdminRole', back_populates='user_roles')
    assigner = relationship('User', foreign_keys=[assigned_by])

    def __repr__(self) -> str:
        return f'<UserRole id={self.id} user_id={self.user_id} role_id={self.role_id}>'


class AccessPolicy(Base):
    """ABAC attribute-based access policy."""

    __tablename__ = 'access_policies'

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    role_id = Column(Integer, ForeignKey('admin_roles.id', ondelete='CASCADE'), nullable=True)
    priority = Column(Integer, default=0, nullable=False)
    effect = Column(String(10), nullable=False)  # "allow" / "deny"
    conditions = Column(JSONB, default=dict, nullable=False)
    resource = Column(String(100), nullable=False)
    actions = Column(JSONB, default=list, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), server_default=func.now())
    updated_at = Column(AwareDateTime(), server_default=func.now(), onupdate=func.now())

    role = relationship('AdminRole')
    creator = relationship('User', foreign_keys=[created_by])

    def __repr__(self) -> str:
        return f'<AccessPolicy id={self.id} name={self.name!r} effect={self.effect!r}>'


class AdminAuditLog(Base):
    """Immutable audit log for admin actions."""

    __tablename__ = 'admin_audit_log'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    action = Column(String(100), nullable=False)
    resource_type = Column(String(50), nullable=True)
    resource_id = Column(String(100), nullable=True)
    details = Column(JSONB, nullable=True)
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(Text, nullable=True)
    status = Column(String(20), nullable=False)
    request_method = Column(String(10), nullable=True)
    request_path = Column(Text, nullable=True)
    created_at = Column(AwareDateTime(), server_default=func.now())

    __table_args__ = (
        Index('ix_admin_audit_user_created', 'user_id', 'created_at'),
        Index('ix_admin_audit_resource', 'resource_type', 'resource_id'),
        Index('ix_admin_audit_created', 'created_at'),
    )

    user = relationship('User', foreign_keys=[user_id])

    def __repr__(self) -> str:
        return f'<AdminAuditLog id={self.id} action={self.action!r} status={self.status!r}>'


class LandingPage(Base):
    """Public quick-purchase landing page configuration."""

    __tablename__ = 'landing_pages'
    __table_args__ = (
        CheckConstraint(
            'discount_percent IS NULL OR (discount_percent >= 1 AND discount_percent <= 99)',
            name='chk_landing_discount_percent_range',
        ),
        CheckConstraint(
            'discount_starts_at IS NULL OR discount_ends_at IS NULL OR discount_starts_at < discount_ends_at',
            name='chk_landing_discount_dates_order',
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String(100), unique=True, nullable=False, index=True)
    is_active = Column(Boolean, nullable=False, default=True)
    title = Column(JSON, nullable=False, default=dict)
    subtitle = Column(JSON, nullable=True)
    features = Column(JSON, nullable=False, default=list)
    footer_text = Column(JSON, nullable=True)
    allowed_tariff_ids = Column(JSON, nullable=False, default=list)
    allowed_periods = Column(JSON, nullable=False, default=dict)
    payment_methods = Column(JSON, nullable=False, default=list)
    gift_enabled = Column(Boolean, nullable=False, default=True)
    custom_css = Column(Text, nullable=True)
    meta_title = Column(JSON, nullable=True)
    meta_description = Column(JSON, nullable=True)
    display_order = Column(Integer, nullable=False, default=0)
    discount_percent = Column(Integer, nullable=True)  # 1-99, global discount for all tariffs
    discount_overrides = Column(JSON, nullable=True)  # {"tariff_id": percent} per-tariff override
    discount_starts_at = Column(AwareDateTime(), nullable=True)
    discount_ends_at = Column(AwareDateTime(), nullable=True)
    discount_badge_text = Column(JSON, nullable=True)  # LocaleDict {"ru": "...", "en": "..."}
    background_config = Column(
        JSON, nullable=True
    )  # AnimationConfig: {enabled, type, settings, opacity, blur, reducedOnMobile}
    # Sticky pay button on mobile (full-width fixed bottom)
    sticky_pay_button = Column(Boolean, nullable=False, default=False, server_default=text('false'))
    # Yandex Metrika landing-level conversion goals
    analytics_view_enabled = Column(Boolean, nullable=False, default=False, server_default=text('false'))
    analytics_view_goal = Column(String(64), nullable=True)
    analytics_click_enabled = Column(Boolean, nullable=False, default=False, server_default=text('false'))
    analytics_click_goal = Column(String(64), nullable=True)
    created_at = Column(AwareDateTime(), server_default=func.now())
    updated_at = Column(AwareDateTime(), server_default=func.now(), onupdate=func.now())

    guest_purchases = relationship('GuestPurchase', back_populates='landing', lazy='noload')

    def __repr__(self) -> str:
        return f"<LandingPage slug='{self.slug}' active={self.is_active}>"


class GuestPurchaseStatus(StrEnum):
    PENDING = 'pending'
    PAID = 'paid'
    DELIVERED = 'delivered'
    PENDING_ACTIVATION = 'pending_activation'
    FAILED = 'failed'
    EXPIRED = 'expired'


class GuestPurchase(Base):
    """Guest (unauthenticated) purchase record."""

    __tablename__ = 'guest_purchases'
    __table_args__ = (
        Index('ix_guest_purchases_status', 'status'),
        Index('ix_guest_purchases_contact', 'contact_type', 'contact_value'),
        Index('ix_guest_purchases_landing_status_paid', 'landing_id', 'status', 'paid_at'),
        Index('ix_guest_purchases_source', 'source'),
        Index('ix_guest_purchases_user_gift_status', 'user_id', 'is_gift', 'status'),
        Index('ix_guest_purchases_status_paid_at', 'status', 'paid_at'),
        Index('ix_guest_purchases_buyer_user_id', 'buyer_user_id'),
        Index('ux_guest_purchases_idempotency_key', 'idempotency_key', unique=True),
    )

    id = Column(Integer, primary_key=True, index=True)
    token = Column(String(64), unique=True, nullable=False, index=True)
    landing_id = Column(Integer, ForeignKey('landing_pages.id', ondelete='SET NULL'), nullable=True)
    contact_type = Column(String(20), nullable=False)  # 'email' or 'telegram'
    contact_value = Column(String(255), nullable=False)
    is_gift = Column(Boolean, nullable=False, default=False)
    source = Column(
        String(20), nullable=False, default='landing', server_default='landing'
    )  # 'landing', 'cabinet', 'bot'
    buyer_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    gift_recipient_type = Column(String(20), nullable=True)
    gift_recipient_value = Column(String(255), nullable=True)
    gift_message = Column(Text, nullable=True)
    tariff_id = Column(Integer, ForeignKey('tariffs.id', ondelete='SET NULL'), nullable=True)
    period_days = Column(Integer, nullable=False)
    amount_kopeks = Column(Integer, nullable=False)
    # Сколько из покупки провайдер вернул (возврат до или после выдачи). Транзакция покупки
    # создаётся при активации с этой долей, а билеты подарка считаются по остатку.
    refunded_kopeks = Column(Integer, nullable=False, default=0, server_default='0')
    currency = Column(String(3), nullable=False, default='RUB')
    payment_method = Column(String(50), nullable=True)
    payment_id = Column(String(255), nullable=True)
    status = Column(String(20), nullable=False, default=GuestPurchaseStatus.PENDING.value)
    subscription_url = Column(Text, nullable=True)
    subscription_crypto_link = Column(Text, nullable=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), server_default=func.now())
    paid_at = Column(AwareDateTime(), nullable=True)
    delivered_at = Column(AwareDateTime(), nullable=True)
    cabinet_password = Column(Text, nullable=True)
    auto_login_token = Column(Text, nullable=True)
    recipient_warning = Column(String(50), nullable=True)
    retry_count = Column(Integer, nullable=False, default=0, server_default='0')
    receipt_uuid = Column(String(255), nullable=True, index=True)
    receipt_created_at = Column(AwareDateTime(), nullable=True)
    # Yandex Metrika offline conversions: client identifier + traffic source tags
    yandex_cid = Column(String(128), nullable=True)
    subid = Column(String(255), nullable=True)
    referrer = Column(String(500), nullable=True)
    # Слаг рекламной кампании (``advertising_campaigns.start_parameter``).
    # Оплату подтверждает вебхук платёжки, где куки и сессии покупателя уже
    # нет, поэтому источник атрибуции хранится в самой покупке.
    campaign_slug = Column(String(64), nullable=True)
    # Идемпотентность покупки (checkout id / idempotency key). Уникальный
    # индекс ux_guest_purchases_idempotency_key предотвращает повторные списания.
    idempotency_key = Column(String(64), nullable=True)

    landing = relationship('LandingPage', back_populates='guest_purchases', lazy='selectin')
    tariff = relationship('Tariff', lazy='selectin')
    user = relationship('User', foreign_keys=[user_id], lazy='selectin')
    buyer = relationship('User', foreign_keys=[buyer_user_id], lazy='selectin')

    def __repr__(self) -> str:
        return f"<GuestPurchase id={self.id} status='{self.status}'>"


class NewsArticle(Base):
    """News article for the cabinet news section."""

    __tablename__ = 'news_articles'
    __table_args__ = (
        # Covers the main public list query: WHERE is_published = true ORDER BY published_at DESC
        Index('ix_news_articles_published_at_published', 'is_published', 'published_at'),
        # Covers the category-filtered public list: WHERE is_published = true AND category = ?
        Index('ix_news_articles_published_category', 'is_published', 'category'),
        # Covers the admin list query: ORDER BY created_at DESC
        Index('ix_news_articles_created_at', 'created_at'),
    )

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(500), nullable=False)
    slug = Column(String(500), unique=True, nullable=False, index=True)
    content = Column(Text, nullable=False, default='', server_default='')
    excerpt = Column(Text, nullable=True)
    category = Column(String(100), nullable=False, default='', server_default='')
    category_color = Column(String(20), nullable=False, default='#00e5a0', server_default='#00e5a0')
    tag = Column(String(50), nullable=True)
    featured_image_url = Column(Text, nullable=True)
    is_published = Column(Boolean, nullable=False, default=False, server_default='false')
    is_featured = Column(Boolean, nullable=False, default=False, server_default='false')
    published_at = Column(AwareDateTime(), nullable=True)
    read_time_minutes = Column(Integer, nullable=False, default=1, server_default='1')
    views_count = Column(Integer, nullable=False, default=0, server_default='0')
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), server_default=func.now())
    updated_at = Column(AwareDateTime(), server_default=func.now(), onupdate=func.now())

    category_id = Column(Integer, ForeignKey('news_categories.id', ondelete='SET NULL'), nullable=True)
    tag_id = Column(Integer, ForeignKey('news_tags.id', ondelete='SET NULL'), nullable=True)

    author = relationship('User', backref='created_news_articles', foreign_keys=[created_by])
    category_obj = relationship('NewsCategory', foreign_keys=[category_id], lazy='noload')
    tag_obj = relationship('NewsTag', foreign_keys=[tag_id], lazy='noload')

    def __repr__(self) -> str:
        return f"<NewsArticle id={self.id} slug='{self.slug}' published={self.is_published}>"


class NewsCategory(Base):
    """Managed news category with a display color."""

    __tablename__ = 'news_categories'
    __table_args__ = (Index('ix_news_categories_name_lower', text('lower(name)'), unique=True),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    color = Column(String(20), nullable=False, server_default='#00e5a0')
    created_at = Column(AwareDateTime(), server_default=func.now(), nullable=False)

    def __repr__(self) -> str:
        return f"<NewsCategory id={self.id} name='{self.name}'>"


class NewsTag(Base):
    """Managed news tag with a display color."""

    __tablename__ = 'news_tags'
    __table_args__ = (Index('ix_news_tags_name_lower', text('lower(name)'), unique=True),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(50), nullable=False)
    color = Column(String(20), nullable=False, server_default='#94a3b8')
    created_at = Column(AwareDateTime(), server_default=func.now(), nullable=False)

    def __repr__(self) -> str:
        return f"<NewsTag id={self.id} name='{self.name}'>"


class YandexClientIdMap(Base):
    """Yandex Metrika client identifier captured per user.

    Stores the mapping user_id -> yandex_cid so we can fire offline
    conversion events to mc.yandex.ru with the right CID even after
    the user leaves the landing/web flow. The ``subid`` column carries
    a pass-through traffic-source identifier for S2S postbacks.
    """

    __tablename__ = 'yandex_client_id_map'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), unique=True, nullable=False)
    yandex_cid = Column(String(128), nullable=False)
    source = Column(String(20), nullable=False, default='web', server_default='web')
    counter_id = Column(String(32), nullable=True)
    registration_sent = Column(Boolean, default=False, server_default=text('false'), nullable=False)
    trial_sent = Column(Boolean, default=False, server_default=text('false'), nullable=False)
    subid = Column(String(255), nullable=True)
    yclid = Column(String(64), nullable=True)
    created_at = Column(AwareDateTime(), server_default=func.now())
    updated_at = Column(AwareDateTime(), server_default=func.now(), onupdate=func.now())


class InfoPage(Base):
    """Static informational page with multilingual title/content (JSONB)."""

    __tablename__ = 'info_pages'
    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String(200), unique=True, nullable=False)
    title = Column(JSONB, nullable=False, server_default='{}')
    content = Column(JSONB, nullable=False, server_default='{}')
    page_type = Column(String(20), nullable=False, default='page', server_default='page')
    is_active = Column(Boolean, nullable=False, default=True, server_default='true')
    sort_order = Column(Integer, nullable=False, default=0, server_default='0')
    icon = Column(String(50), nullable=True)
    replaces_tab = Column(String(20), nullable=True)  # 'faq', 'rules', 'privacy', 'offer', or null
    display_mode = Column(String(10), nullable=False, default='both', server_default='both')
    created_at = Column(AwareDateTime(), server_default=func.now())
    updated_at = Column(AwareDateTime(), server_default=func.now(), onupdate=func.now())


class UserDeviceAlias(Base):
    """Local nickname for a RemnaWave HWID device.

    RemnaWave stores devices by HWID + platform + deviceModel. None of these
    are user-friendly («Android-SM-S908U», «iOS-iPhone15,2»…), so we let the
    end user assign a short alias («Жены iPhone», «Рабочий ноут»). The
    alias lives ONLY in our DB — it is never pushed back to the panel and
    only affects display in the bot / cabinet.

    Scope is per-(user, hwid): the same physical device shares the alias
    across all of a user's subscriptions in multi-tariff mode. ON DELETE
    CASCADE on user_id so aliases follow the account through deletion.
    """

    __tablename__ = 'user_device_aliases'
    __table_args__ = (
        UniqueConstraint('user_id', 'hwid', name='uq_user_device_aliases_user_hwid'),
        Index('ix_user_device_aliases_user_id', 'user_id'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    hwid = Column(String(255), nullable=False)
    alias = Column(String(64), nullable=False)
    created_at = Column(AwareDateTime(), server_default=func.now(), nullable=False)
    updated_at = Column(AwareDateTime(), server_default=func.now(), onupdate=func.now(), nullable=False)


class SystemErrorEvent(Base):
    """Ошибки уровня error/critical со статусом доставки в админ-чат.

    Пишется из ``TelegramNotifierProcessor`` ДО попытки отправки, поэтому
    запись остаётся даже когда все пути до Telegram недоступны. Раньше такие
    ошибки жили только в docker-логах: провал доставки намеренно логируется
    как warning (иначе получается петля усиления), и наружу не всплывал.
    """

    __tablename__ = 'system_error_events'
    __table_args__ = (
        Index('ix_system_error_events_status_created', 'delivery_status', 'created_at'),
        Index('ix_system_error_events_dedup_created', 'dedup_hash', 'created_at'),
    )

    id = Column(Integer, primary_key=True, index=True)

    # Клиентский идентификатор: строка пишется асинхронно, поэтому в момент
    # отправки id из БД ещё неизвестен — статус обновляется по event_uid.
    event_uid = Column(String(32), unique=True, nullable=False, index=True)

    created_at = Column(AwareDateTime(), server_default=func.now(), nullable=False, index=True)

    # Что произошло
    level = Column(String(16), nullable=False, default='error', index=True)
    logger_name = Column(String(255), nullable=True, index=True)
    event = Column(Text, nullable=False)
    error_type = Column(String(255), nullable=True, index=True)
    traceback = Column(Text, nullable=True)
    context = Column(JSON, nullable=True)

    # Telegram-id пользователя, если ошибка произошла в его контексте.
    # Намеренно без ForeignKey: ошибка может ссылаться на ещё не созданного
    # или уже удалённого пользователя, а падение записи об ошибке недопустимо.
    user_id = Column(BigInteger, nullable=True, index=True)

    dedup_hash = Column(String(32), nullable=True)

    # Доставка: pending -> sent | failed | suppressed | skipped
    delivery_status = Column(String(16), nullable=False, default='pending')
    delivery_attempts = Column(Integer, nullable=False, default=0)
    last_attempt_at = Column(AwareDateTime(), nullable=True)
    delivered_at = Column(AwareDateTime(), nullable=True)
    delivery_error = Column(Text, nullable=True)


class EmailQueueItem(Base):
    """Письма, которые не удалось отправить сразу — очередь повторных попыток.

    До этого ``send_email`` при ошибке просто возвращал False, и письмо
    пропадало: во время обрыва SMTP-канала 24 августа так потерялись
    уведомления, а в худшем случае теряется код подтверждения регистрации,
    и человек просто не может завести аккаунт.

    Массовые рассылки сюда НЕ попадают (``queue_on_failure=False`` на их
    стороне) — иначе один обрыв забил бы очередь тысячами писем.
    """

    __tablename__ = 'email_queue'
    __table_args__ = (Index('ix_email_queue_status_next_attempt', 'status', 'next_attempt_at'),)

    id = Column(Integer, primary_key=True, index=True)

    to_email = Column(String(320), nullable=False, index=True)
    subject = Column(Text, nullable=False)
    body_html = Column(Text, nullable=False)
    body_text = Column(Text, nullable=True)
    unsubscribe_url = Column(Text, nullable=True)
    # [{filename, mimetype, content_b64}] — с ограничением по суммарному размеру
    attachments_json = Column(JSON, nullable=True)

    # pending -> sent | dead
    status = Column(String(16), nullable=False, default='pending', index=True)
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(AwareDateTime(), nullable=True)
    last_error = Column(Text, nullable=True)

    # Докуда письмо вообще имеет смысл слать. У кода смены email жизнь 15 минут,
    # у ссылки сброса пароля — час: доставленное позже письмо выглядит настоящим,
    # но код в нём уже мёртвый, и это хуже, чем неприход. NULL = ограничения нет.
    expires_at = Column(AwareDateTime(), nullable=True)

    created_at = Column(AwareDateTime(), server_default=func.now(), nullable=False, index=True)
    sent_at = Column(AwareDateTime(), nullable=True)


class ReachabilityBatch(Base):
    """Проверка многих серверов одной кнопкой: ⌈N/10⌉ задач probe, идут не более трёх одновременно.

    Статус выводится из задач (все завершены → done / failed / cancelled), цена — их сумма.
    """

    __tablename__ = 'reachability_batches'

    id = Column(Integer, primary_key=True, index=True)
    status = Column(String(16), nullable=False, default='pending', index=True)  # pending|running|done|failed|cancelled
    phase = Column(String(32), nullable=True)  # cancelling
    started_by_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    scope = Column(JSON, nullable=False)  # {'kind': problems|stale|all|manual, 'host_refs': [...]}
    request = Column(JSON, nullable=False)  # шаблон чашек: units, dpi, probes, sni_hosts
    total_targets = Column(Integer, nullable=False, default=0)
    estimated_kopeks = Column(Integer, nullable=True)
    cost_kopeks = Column(Integer, nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    started_at = Column(AwareDateTime(), nullable=True)
    finished_at = Column(AwareDateTime(), nullable=True)
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    jobs = relationship('ReachabilityJob', back_populates='batch', order_by='ReachabilityJob.id')
    started_by = relationship('User', backref='reachability_batches')


class ReachabilityJob(Base):
    """Задача проверки достижимости через bschekbot (probe / vless / scan).

    Хранит запрос байт в байт и ключ идемпотентности: любой повтор к API идёт
    только с ними (иначе списание повторится). ``result`` — сырой итоговый ответ.
    """

    __tablename__ = 'reachability_jobs'
    __table_args__ = (Index('ix_reachability_jobs_kind_created', 'kind', 'created_at'),)

    id = Column(Integer, primary_key=True, index=True)
    kind = Column(String(16), nullable=False)  # probe | vless | scan
    status = Column(String(16), nullable=False, default='pending', index=True)
    phase = Column(String(32), nullable=True)  # submitting | waiting | retrieving | polling | cancelling
    trigger = Column(String(16), nullable=False, default='manual')  # manual | scheduled (v2)
    started_by_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)

    batch_id = Column(Integer, ForeignKey('reachability_batches.id', ondelete='SET NULL'), nullable=True, index=True)
    idempotency_key = Column(String(64), unique=True, nullable=False)
    external_id = Column(Integer, nullable=True, index=True)  # scan_id / test_id
    last_request_id = Column(String(64), nullable=True)

    request = Column(JSON, nullable=False)
    targets = Column(JSON, nullable=False)
    units_requested = Column(JSON, nullable=True)
    units_resolved = Column(JSON, nullable=True)
    units_effective = Column(JSON, nullable=True)
    skipped = Column(JSON, nullable=True)
    dpi = Column(String(8), nullable=False, default='on')

    estimated_kopeks = Column(Integer, nullable=True)
    estimate_is_exact = Column(Boolean, nullable=False, default=True)
    cost_kopeks = Column(Integer, nullable=True)
    refunded_kopeks = Column(Integer, nullable=True)

    result = Column(JSON, nullable=True)
    error_code = Column(String(64), nullable=True)
    error_message = Column(Text, nullable=True)
    retryable = Column(Boolean, nullable=True)
    attempts = Column(Integer, nullable=False, default=0)

    created_at = Column(AwareDateTime(), default=func.now())
    started_at = Column(AwareDateTime(), nullable=True)
    finished_at = Column(AwareDateTime(), nullable=True)
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    legs = relationship(
        'ReachabilityLeg', back_populates='job', cascade='all, delete-orphan', order_by='ReachabilityLeg.id'
    )
    started_by = relationship('User', backref='reachability_jobs')
    batch = relationship('ReachabilityBatch', back_populates='jobs')


class ReachabilityLeg(Base):
    """Пара цель × симка с вердиктом — из неё строится сводка. Только probe и vless."""

    __tablename__ = 'reachability_legs'
    __table_args__ = (Index('ix_reachability_legs_target_unit_time', 'target_key', 'op_key', 'checked_at'),)

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(Integer, ForeignKey('reachability_jobs.id', ondelete='CASCADE'), nullable=False, index=True)
    kind = Column(String(16), nullable=False)
    target_key = Column(String(255), nullable=False)  # адрес:порт в нижнем регистре
    target_kind = Column(String(32), nullable=True)  # host | node | subscription_config | custom
    target_ref = Column(String(255), nullable=True)  # uuid хоста / uuid ноды / shortUuid
    op_key = Column(String(64), nullable=False)
    operator = Column(String(32), nullable=True)
    region = Column(String(32), nullable=True)
    dpi = Column(String(8), nullable=True)
    verdict = Column(String(16), nullable=False)  # reachable | blocked | down | unknown | cancelled
    matches_expectation = Column(Boolean, nullable=True)
    raw = Column(JSON, nullable=True)
    checked_at = Column(AwareDateTime(), nullable=False)

    job = relationship('ReachabilityJob', back_populates='legs')


class ReachabilityTargetPref(Base):
    """Назначение цели (под Белый список / обычный) и её исключение из сводки — решение админа."""

    __tablename__ = 'reachability_target_prefs'
    __table_args__ = (UniqueConstraint('target_kind', 'target_ref', name='uq_reachability_target_prefs_target'),)

    id = Column(Integer, primary_key=True, index=True)
    target_kind = Column(String(32), nullable=False)  # host | node
    target_ref = Column(String(255), nullable=False)
    purpose = Column(String(16), nullable=False, default='unknown')  # bs | regular | unknown
    excluded = Column(Boolean, nullable=False, default=False)
    note = Column(Text, nullable=True)
    updated_by_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())


class DpiCheckerAction(Base):
    """Действие админа в DPI//CHECKER из кабинета: проверка, Зонд, Соседи или монитор.

    Результаты не копируются — они у сервиса по ``remote_id``. Здесь только то, чего у сервиса нет:
    кто запустил, что проверяли (источник в панели и имена ключей), сколько списано и вернули.
    """

    __tablename__ = 'dpichecker_actions'
    __table_args__ = (
        UniqueConstraint('kind', 'remote_id', name='uq_dpichecker_actions_kind_remote'),
        Index('ix_dpichecker_actions_kind_created', 'kind', 'created_at'),
    )

    id = Column(Integer, primary_key=True, index=True)
    kind = Column(String(16), nullable=False)  # check | probe | noisy | monitor
    check_type = Column(String(16), nullable=True)  # vpn | ip | mtproto
    remote_id = Column(Integer, nullable=True)
    status = Column(String(16), nullable=False, default='submitting')
    admin_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    location = Column(String(16), nullable=True)
    pop_count = Column(Integer, nullable=False, default=0)
    resource_count = Column(Integer, nullable=False, default=0)
    source = Column(
        String(24), nullable=False, default='paste'
    )  # paste | panel_subscription | panel_hosts | panel_nodes | site (монитор взят с сайта)
    source_ref = Column(String(128), nullable=True)
    label = Column(String(255), nullable=False, default='')
    targets = Column(JSON, nullable=False, default=list)  # [{"value": ..., "name": ...}]
    request = Column(JSON, nullable=False, default=dict)
    idempotency_key = Column(String(64), nullable=False, unique=True)
    cost_usd = Column(Numeric(12, 4), nullable=True)
    refunded_usd = Column(Numeric(12, 4), nullable=True)
    error_code = Column(String(64), nullable=True)
    delivery_ids = Column(JSON, nullable=False, default=list)  # последние обработанные X-DPIChecker-Delivery
    last_run_id = Column(Integer, nullable=True)  # монитор: последний прогон, о котором уже решено, сообщать ли
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())


class UserReminder(Base):
    """Напоминание пользователям: условия, каналы, частота, тексты. Создаёт админ в кабинете."""

    __tablename__ = 'user_reminders'

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(120), nullable=False)
    is_active = Column(Boolean, nullable=False, default=False, server_default='false')
    # Не null — встроенное (нельзя удалить); уникальность не даёт засеять дважды.
    builtin_key = Column(String(64), nullable=True, unique=True)
    channels = Column(String(16), nullable=False)  # bot | cabinet | both
    category = Column(String(16), nullable=False, default='service', server_default='service')
    conditions = Column(JSON, nullable=False, default=dict)
    repeat_every_days = Column(Integer, nullable=False, default=7, server_default='7')
    max_sends = Column(Integer, nullable=False, default=1, server_default='1')
    texts = Column(JSON, nullable=False, default=dict)  # {lang: {title, body, button}}
    button_kind = Column(String(16), nullable=False, default='none', server_default='none')
    button_target = Column(String(500), nullable=True)
    created_at = Column(AwareDateTime(), default=func.now())
    updated_at = Column(AwareDateTime(), default=func.now(), onupdate=func.now())

    @property
    def is_builtin(self) -> bool:
        return self.builtin_key is not None


class UserReminderState(Base):
    """Что с напоминанием у конкретного человека: отправки в бот и закрытие карточки."""

    __tablename__ = 'user_reminder_states'
    __table_args__ = (
        UniqueConstraint('reminder_id', 'user_id', name='uq_user_reminder_states_reminder_user'),
        Index('ix_user_reminder_states_reminder_last_sent', 'reminder_id', 'last_sent_at'),
    )

    id = Column(Integer, primary_key=True, index=True)
    reminder_id = Column(Integer, ForeignKey('user_reminders.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    sends_count = Column(Integer, nullable=False, default=0, server_default='0')
    # Последняя попытка (и успех, и неудача) — по ней окно повтора.
    last_sent_at = Column(AwareDateTime(), nullable=True)
    # Последний успех — по нему общий лимит «одно напоминание в сутки».
    last_success_at = Column(AwareDateTime(), nullable=True)
    dismissed_at = Column(AwareDateTime(), nullable=True)


class SubscriptionRenewalOperation(Base):
    """Durable result of one explicitly identified cabinet renewal."""

    __tablename__ = 'subscription_renewal_operations'
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    operation_id = Column(String(36), primary_key=True)
    subscription_id = Column(Integer, nullable=False)
    period_days = Column(Integer, nullable=False)
    expected_end_date = Column(DateTime(timezone=True), nullable=False)
    response = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ==================== RAFFLES ====================
#
# Розыгрыши призов за реальные платежи. Спека:
# .claude/specs/2026-12-24-raffle-module-spec.md. Модели совпадают с миграцией
# 0153_raffles и 0156_raffle_owner_decisions: свежая база ставится через create_all + stamp head.


class Raffle(Base):
    """Розыгрыш: период начисления, дата эфира, пороги, призы и настройки."""

    __tablename__ = 'raffles'
    __table_args__ = (
        CheckConstraint('accrual_ends_at > accrual_starts_at', name='ck_raffles_accrual_window'),
        CheckConstraint('draw_at >= accrual_ends_at', name='ck_raffles_draw_after_accrual'),
        CheckConstraint("status IN ('draft', 'active', 'frozen', 'completed', 'cancelled')", name='ck_raffles_status'),
        CheckConstraint("profile_mode IN ('none', 'before_draw', 'at_handover')", name='ck_raffles_profile_mode'),
        Index('ix_raffles_status_published', 'status', 'is_published'),
        Index('ix_raffles_accrual_window', 'accrual_starts_at', 'accrual_ends_at'),
    )

    id = Column(Integer, primary_key=True)
    status = Column(String(16), nullable=False, default='draft', server_default='draft')
    is_published = Column(Boolean, nullable=False, default=False, server_default=text('false'))
    title_i18n = Column(JSON, nullable=False, default=dict)
    description_i18n = Column(JSON, nullable=True)
    rules_i18n = Column(JSON, nullable=True)
    pd_consent_text_i18n = Column(JSON, nullable=True)
    banner_media_path = Column(String(500), nullable=True)
    accrual_starts_at = Column(AwareDateTime(), nullable=False)
    accrual_ends_at = Column(AwareDateTime(), nullable=False)
    draw_at = Column(AwareDateTime(), nullable=False)
    stream_url = Column(String(500), nullable=True)
    timezone = Column(String(64), nullable=False, default='UTC', server_default='UTC')
    profile_mode = Column(String(16), nullable=False, default='none', server_default='none')
    profile_fields = Column(JSON, nullable=False, default=dict)
    one_prize_per_user = Column(Boolean, nullable=False, default=True, server_default=text('true'))
    carry_over_mode = Column(String(8), nullable=False, default='burn', server_default='burn')
    winner_carry_over_mode = Column(String(8), nullable=False, default='burn', server_default='burn')
    carry_over_target_id = Column(Integer, ForeignKey('raffles.id', ondelete='SET NULL'), nullable=True)
    excluded_payment_methods = Column(JSON, nullable=False, default=lambda: ['apple_iap'])
    exclude_admins = Column(Boolean, nullable=False, default=True, server_default=text('true'))
    auto_freeze_minutes_before_draw = Column(Integer, nullable=True, default=30)
    publish_numbers_after_draw = Column(Boolean, nullable=False, default=False, server_default=text('false'))
    # Автосписания провайдеров (рекуррент) дают билеты — настройка розыгрыша (решение владельца №2).
    count_recurrent_payments = Column(Boolean, nullable=False, default=True, server_default=text('true'))
    # Лимит билетов на человека в розыгрыше; NULL — без лимита (решение №18).
    max_tickets_per_user = Column(Integer, nullable=True)
    # Когда розыгрыш сняли с публикации; при обратной публикации админ решает,
    # догонять ли платежи за время выключения (решение №17).
    unpublished_at = Column(AwareDateTime(), nullable=True)
    # Окна [start, end) без начисления: выключение без догонки. Список пар ISO-строк.
    accrual_gaps = Column(JSON, nullable=True)
    frozen_at = Column(AwareDateTime(), nullable=True)
    frozen_by_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    snapshot_hash = Column(String(64), nullable=True)
    frozen_entries_count = Column(Integer, nullable=True)
    completed_at = Column(AwareDateTime(), nullable=True)
    created_by_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())
    updated_at = Column(
        AwareDateTime(), nullable=False, default=func.now(), onupdate=func.now(), server_default=func.now()
    )
    version = Column(Integer, nullable=False, default=1, server_default='1')


class RaffleThreshold(Base):
    """Порог «от суммы X копеек → N билетов». За платёж берётся наибольший достигнутый."""

    __tablename__ = 'raffle_thresholds'
    __table_args__ = (
        UniqueConstraint('raffle_id', 'min_amount_kopeks', name='uq_raffle_thresholds_amount'),
        CheckConstraint('min_amount_kopeks > 0', name='ck_raffle_thresholds_amount_positive'),
        CheckConstraint('tickets_count > 0', name='ck_raffle_thresholds_tickets_positive'),
    )

    id = Column(Integer, primary_key=True)
    raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False)
    min_amount_kopeks = Column(Integer, nullable=False)
    tickets_count = Column(Integer, nullable=False)


class RafflePrize(Base):
    """Приз (только текст). Слоты нумеруются 1..quantity."""

    __tablename__ = 'raffle_prizes'
    __table_args__ = (
        CheckConstraint('quantity >= 1', name='ck_raffle_prizes_quantity'),
        Index('ix_raffle_prizes_raffle_position', 'raffle_id', 'position'),
    )

    id = Column(Integer, primary_key=True)
    raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False)
    position = Column(Integer, nullable=False, default=0, server_default='0')
    title_i18n = Column(JSON, nullable=False, default=dict)
    description_i18n = Column(JSON, nullable=True)
    quantity = Column(Integer, nullable=False, default=1, server_default='1')


class RafflePaymentAward(Base):
    """Начисление «платёж → розыгрыш → N билетов»: ровно одно на пару (розыгрыш, платёж)."""

    __tablename__ = 'raffle_payment_awards'
    __table_args__ = (
        UniqueConstraint('raffle_id', 'source_key', name='uq_raffle_payment_awards_source'),
        CheckConstraint("status IN ('active', 'annulled', 'late')", name='ck_raffle_payment_awards_status'),
        CheckConstraint("source_kind IN ('transaction', 'guest_gift')", name='ck_raffle_payment_awards_kind'),
        Index('ix_raffle_payment_awards_transaction', 'transaction_id'),
        Index('ix_raffle_payment_awards_guest_purchase', 'guest_purchase_id'),
        Index('ix_raffle_payment_awards_raffle_user', 'raffle_id', 'user_id'),
        Index('ix_raffle_payment_awards_raffle_created', 'raffle_id', 'created_at'),
    )

    id = Column(Integer, primary_key=True)
    raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    source_kind = Column(String(16), nullable=False)
    source_key = Column(String(300), nullable=False)
    transaction_id = Column(Integer, ForeignKey('transactions.id', ondelete='SET NULL'), nullable=True)
    guest_purchase_id = Column(Integer, ForeignKey('guest_purchases.id', ondelete='SET NULL'), nullable=True)
    payment_method = Column(String(50), nullable=True)
    amount_kopeks = Column(Integer, nullable=False)
    paid_at = Column(AwareDateTime(), nullable=False)
    threshold_min_kopeks = Column(Integer, nullable=True)
    # Пороги розыгрыша на момент начисления: [[min_amount_kopeks, tickets], ...].
    # По ним частичный возврат пересчитывает, сколько билетов оставить, даже если
    # пороги потом поменяли. NULL — начисление до появления колонки (берутся текущие).
    thresholds_snapshot = Column(JSON, nullable=True)
    tickets_count = Column(Integer, nullable=False, default=0, server_default='0')
    status = Column(String(16), nullable=False, default='active', server_default='active')
    annulled_at = Column(AwareDateTime(), nullable=True)
    annul_reason = Column(String(32), nullable=True)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())


class RaffleTicket(Base):
    """Билет: внутренний id и публичный код. Эфирный номер — в raffle_draw_entries."""

    __tablename__ = 'raffle_tickets'
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'pending_profile', 'won', 'burned', 'annulled', 'carried')",
            name='ck_raffle_tickets_status',
        ),
        Index('ix_raffle_tickets_raffle_status', 'raffle_id', 'status'),
        Index('ix_raffle_tickets_user_raffle', 'user_id', 'raffle_id'),
        Index('ix_raffle_tickets_award', 'award_id'),
    )

    id = Column(Integer, primary_key=True)
    public_code = Column(String(12), nullable=False, unique=True)
    raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False)
    origin_raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='SET NULL'), nullable=True)
    award_id = Column(Integer, ForeignKey('raffle_payment_awards.id', ondelete='SET NULL'), nullable=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    status = Column(String(16), nullable=False, default='active', server_default='active')
    issued_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())
    status_changed_at = Column(AwareDateTime(), nullable=True)


class RaffleDrawEntry(Base):
    """Неизменяемый снимок эфирной нумерации. Строки пишет только заморозка."""

    __tablename__ = 'raffle_draw_entries'
    __table_args__ = (UniqueConstraint('raffle_id', 'ticket_id', name='uq_raffle_draw_entries_ticket'),)

    raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='CASCADE'), primary_key=True)
    live_number = Column(Integer, primary_key=True, autoincrement=False)
    ticket_id = Column(Integer, ForeignKey('raffle_tickets.id', ondelete='SET NULL'), nullable=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    # Код билета в момент заморозки: по нему пересчитывается хэш снимка, даже
    # если сам билет позже удалён вместе с аккаунтом.
    public_code = Column(String(12), nullable=False)
    excluded_at = Column(AwareDateTime(), nullable=True)
    excluded_reason = Column(String(32), nullable=True)


class RaffleDrawEvent(Base):
    """Журнал эфира и доступа к ПДн. Только INSERT; строки сцеплены sha256.

    Ссылки (ticket/winner/prize/actor) — простые числа без внешних ключей:
    ``SET NULL`` при удалении изменил бы строку и порвал цепочку хэшей.
    """

    __tablename__ = 'raffle_draw_events'
    __table_args__ = (
        Index('ix_raffle_draw_events_raffle_id', 'raffle_id', 'id'),
        Index('ix_raffle_draw_events_actor_action', 'raffle_id', 'actor_user_id', 'action'),
    )

    id = Column(Integer, primary_key=True)
    raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False)
    actor_user_id = Column(Integer, nullable=True)
    action = Column(String(32), nullable=False)
    input_raw = Column(String(64), nullable=True)
    live_number = Column(Integer, nullable=True)
    result = Column(String(32), nullable=True)
    ticket_id = Column(Integer, nullable=True)
    winner_id = Column(Integer, nullable=True)
    prize_id = Column(Integer, nullable=True)
    details = Column(JSON, nullable=True)
    ip = Column(String(64), nullable=True)
    created_at = Column(AwareDateTime(), nullable=False)
    prev_hash = Column(String(64), nullable=True)
    hash = Column(String(64), nullable=False)


class RaffleWinner(Base):
    """Победа: приз (слот) ← эфирный номер ← билет ← пользователь."""

    __tablename__ = 'raffle_winners'
    __table_args__ = (
        CheckConstraint("status IN ('confirmed', 'revoked')", name='ck_raffle_winners_status'),
        CheckConstraint(
            "handover_status IN ('pending', 'contacted', 'handed_over', 'refused')",
            name='ck_raffle_winners_handover_status',
        ),
        Index(
            'uq_raffle_winners_confirmed_ticket',
            'raffle_id',
            'ticket_id',
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
            sqlite_where=text("status = 'confirmed'"),
        ),
        Index(
            'uq_raffle_winners_confirmed_slot',
            'prize_id',
            'slot_no',
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
            sqlite_where=text("status = 'confirmed'"),
        ),
        Index(
            'uq_raffle_winners_confirmed_user',
            'raffle_id',
            'unique_user_key',
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
            sqlite_where=text("status = 'confirmed'"),
        ),
        Index('ix_raffle_winners_raffle_status', 'raffle_id', 'status'),
    )

    id = Column(Integer, primary_key=True)
    raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False)
    prize_id = Column(Integer, ForeignKey('raffle_prizes.id', ondelete='CASCADE'), nullable=False)
    slot_no = Column(Integer, nullable=False)
    live_number = Column(Integer, nullable=False)
    ticket_id = Column(Integer, ForeignKey('raffle_tickets.id', ondelete='SET NULL'), nullable=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    # = user_id при one_prize_per_user, иначе NULL. Без внешнего ключа: после
    # удаления или слияния аккаунта ключ не меняется, и индекс не ломается.
    unique_user_key = Column(Integer, nullable=True)
    status = Column(String(16), nullable=False, default='confirmed', server_default='confirmed')
    revoked_reason = Column(String(32), nullable=True)
    needs_redraw = Column(Boolean, nullable=False, default=False, server_default=text('false'))
    lookup_id = Column(Integer, ForeignKey('raffle_draw_events.id', ondelete='SET NULL'), nullable=True)
    fixed_by_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    fixed_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())
    revoked_at = Column(AwareDateTime(), nullable=True)
    handover_status = Column(String(16), nullable=False, default='pending', server_default='pending')
    handover_note = Column(String(500), nullable=True)
    handed_over_at = Column(AwareDateTime(), nullable=True)
    handover_by_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)


class RaffleParticipantProfile(Base):
    """Анкета участника (ПДн). Одна на пользователя, общая для всех розыгрышей.

    Поля ФИО, телефон, ник и WhatsApp хранятся зашифрованными (``enc1:`` + Fernet,
    ``app/services/raffle/pii.py``). Читать их только через ``pii.view``.
    ``*_search_hash`` — HMAC нормализованного значения для точного поиска в админке.
    """

    __tablename__ = 'raffle_participant_profiles'
    __table_args__ = (
        Index('ix_raffle_profiles_phone_hash', 'phone_search_hash'),
        Index('ix_raffle_profiles_whatsapp_hash', 'whatsapp_search_hash'),
        Index('ix_raffle_profiles_last_name_hash', 'last_name_search_hash'),
    )

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    last_name = Column(String(512), nullable=True)
    first_name = Column(String(512), nullable=True)
    middle_name = Column(String(512), nullable=True)
    phone = Column(String(512), nullable=True)
    telegram_username = Column(String(512), nullable=True)
    whatsapp = Column(String(512), nullable=True)
    preferred_contact = Column(String(16), nullable=True)
    # Отпечаток ключа, которым зашифрована строка; NULL — старая открытая запись.
    pii_key_id = Column(String(16), nullable=True)
    # Отпечаток ключа поиска, которым посчитаны *_search_hash.
    search_key_id = Column(String(16), nullable=True)
    phone_search_hash = Column(String(64), nullable=True)
    whatsapp_search_hash = Column(String(64), nullable=True)
    last_name_search_hash = Column(String(64), nullable=True)
    pd_consent_at = Column(AwareDateTime(), nullable=True)
    pd_consent_source = Column(String(32), nullable=True)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())
    updated_at = Column(
        AwareDateTime(), nullable=False, default=func.now(), onupdate=func.now(), server_default=func.now()
    )


class AdminTestPayment(Base):
    """Метка тестового платежа админа (создаётся вместе со счётом): билетов розыгрышей нет."""

    __tablename__ = 'admin_test_payments'
    __table_args__ = (Index('ix_admin_test_payments_user_method', 'user_id', 'method'),)

    id = Column(Integer, primary_key=True)
    method = Column(String(32), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    # id строки провайдера (yookassa_payments.id и т. п.); NULL — сопоставление по окну.
    local_payment_id = Column(Integer, nullable=True)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())
    expires_at = Column(AwareDateTime(), nullable=False)


class RafflePiiKey(Base):
    """Ключи анкет, сгенерированные ботом (см. ``app/services/raffle/pii.py``).

    Строка ``id = 1`` создаётся при первой надобности, если ключа нет в окружении
    (``ON CONFLICT DO NOTHING`` — гонка даёт один ключ), и шифрует. Остальные
    строки — только для расшифровки (ключи из восстановленных бэкапов).
    Восстановление строки не перезаписывает. Ключи не логируются и не отдаются через API.
    """

    __tablename__ = 'raffle_pii_keys'
    __table_args__ = (UniqueConstraint('encryption_key', name='uq_raffle_pii_keys_encryption_key'),)

    id = Column(Integer, primary_key=True, autoincrement=False)
    encryption_key = Column(String(64), nullable=False)
    search_key = Column(String(64), nullable=False)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())


class RafflePdConsentPage(Base):
    """Текст согласия на обработку ПДн для анкеты розыгрыша (юридическая страница, по языкам)."""

    __tablename__ = 'raffle_pd_consent_pages'
    __table_args__ = (UniqueConstraint('language', name='uq_raffle_pd_consent_pages_language'),)

    id = Column(Integer, primary_key=True)
    language = Column(String(10), nullable=False)
    content = Column(Text, nullable=False)
    is_enabled = Column(Boolean, nullable=False, default=True, server_default=text('true'))
    created_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())
    updated_at = Column(
        AwareDateTime(), nullable=False, default=func.now(), onupdate=func.now(), server_default=func.now()
    )


class RaffleParticipation(Base):
    """Участие пользователя в розыгрыше и согласие с его правилами."""

    __tablename__ = 'raffle_participations'

    raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='CASCADE'), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    rules_accepted_at = Column(AwareDateTime(), nullable=True)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())


class RaffleNotificationRule(Base):
    """Правило уведомления розыгрыша. text_i18n = NULL → текст из локали."""

    __tablename__ = 'raffle_notification_rules'
    __table_args__ = (
        UniqueConstraint('raffle_id', 'event_key', 'offset_days', name='uq_raffle_notification_rules_event'),
    )

    id = Column(Integer, primary_key=True)
    raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False)
    event_key = Column(String(32), nullable=False)
    # 5/3/1/0 для reminder; у остальных событий — 0 (NOT NULL, чтобы UNIQUE работал).
    offset_days = Column(Integer, nullable=False, default=0, server_default='0')
    send_time = Column(Time(), nullable=True)
    enabled = Column(Boolean, nullable=False, default=True, server_default=text('true'))
    channel_telegram = Column(Boolean, nullable=False, default=True, server_default=text('true'))
    channel_email = Column(Boolean, nullable=False, default=True, server_default=text('true'))
    text_i18n = Column(JSON, nullable=True)


class RaffleNotificationLog(Base):
    """Очередь и журнал уведомлений розыгрыша. dedupe_key — защита от повторов."""

    __tablename__ = 'raffle_notification_log'
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'claimed', 'sent', 'failed', 'skipped')", name='ck_raffle_notification_log_status'
        ),
        Index('ix_raffle_notification_log_status_created', 'status', 'created_at'),
        Index('ix_raffle_notification_log_raffle_user', 'raffle_id', 'user_id'),
    )

    id = Column(Integer, primary_key=True)
    raffle_id = Column(Integer, ForeignKey('raffles.id', ondelete='CASCADE'), nullable=False)
    rule_id = Column(Integer, ForeignKey('raffle_notification_rules.id', ondelete='SET NULL'), nullable=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    event_key = Column(String(32), nullable=False)
    channel = Column(String(16), nullable=False)
    dedupe_key = Column(String(160), nullable=False, unique=True)
    status = Column(String(16), nullable=False, default='queued', server_default='queued')
    attempts = Column(Integer, nullable=False, default=0, server_default='0')
    error = Column(String(200), nullable=True)
    created_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())
    claimed_at = Column(AwareDateTime(), nullable=True)
    sent_at = Column(AwareDateTime(), nullable=True)


class RaffleAnnulRequest(Base):
    """Отложенное аннулирование (или отмена возврата) по платежу: одна строка на (платёж, причина).

    Платёжный код пишет строку в своём commit и не трогает строки розыгрышей;
    билеты аннулирует обработчик после commit и цикл сервиса (повтор до успеха).
    """

    __tablename__ = 'raffle_annul_requests'
    __table_args__ = (
        UniqueConstraint('transaction_id', 'reason', name='uq_raffle_annul_requests_tx_reason'),
        CheckConstraint("action IN ('annul', 'restore')", name='ck_raffle_annul_requests_action'),
        Index(
            'ix_raffle_annul_requests_pending',
            'id',
            postgresql_where=text('processed_at IS NULL'),
            sqlite_where=text('processed_at IS NULL'),
        ),
    )

    id = Column(Integer, primary_key=True)
    transaction_id = Column(Integer, ForeignKey('transactions.id', ondelete='CASCADE'), nullable=False)
    reason = Column(String(32), nullable=False)
    action = Column(String(16), nullable=False)
    version = Column(Integer, nullable=False, default=1, server_default='1')
    attempts = Column(Integer, nullable=False, default=0, server_default='0')
    last_error = Column(String(200), nullable=True)
    requested_at = Column(AwareDateTime(), nullable=False, default=func.now(), server_default=func.now())
    processed_at = Column(AwareDateTime(), nullable=True)
