import hashlib
import hmac
import html
import os
import re
from collections import defaultdict
from datetime import time
from pathlib import Path
from typing import ClassVar, Literal
from urllib.parse import quote as _url_quote, urlparse
from zoneinfo import ZoneInfo

import structlog
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


DEFAULT_DISPLAY_NAME_BANNED_KEYWORDS: list[str] = [
    # Пустой по умолчанию - администратор может добавить ключевые слова через DISPLAY_NAME_BANNED_KEYWORDS
    # Примеры: "tme", "joingroup", "support", "admin"
]

USER_TAG_PATTERN = re.compile(r'^[A-Z0-9_]{1,16}$')

# Транслитерация кириллицы для идентификаторов RemnaWave: панель принимает только
# [A-Za-z0-9_-], поэтому без неё кириллические имена выпадают из username целиком.
_CYRILLIC_TO_LATIN: dict[str, str] = {
    'а': 'a',
    'б': 'b',
    'в': 'v',
    'г': 'g',
    'д': 'd',
    'е': 'e',
    'ё': 'e',
    'ж': 'zh',
    'з': 'z',
    'и': 'i',
    'й': 'y',
    'к': 'k',
    'л': 'l',
    'м': 'm',
    'н': 'n',
    'о': 'o',
    'п': 'p',
    'р': 'r',
    'с': 's',
    'т': 't',
    'у': 'u',
    'ф': 'f',
    'х': 'kh',
    'ц': 'ts',
    'ч': 'ch',
    'ш': 'sh',
    'щ': 'shch',
    'ъ': '',
    'ы': 'y',
    'ь': '',
    'э': 'e',
    'ю': 'yu',
    'я': 'ya',
    'є': 'ie',
    'і': 'i',
    'ї': 'i',
    'ґ': 'g',
    'ў': 'u',
}


def transliterate_cyrillic(value: str) -> str:
    """Заменяет кириллические буквы латинскими, сохраняя регистр («Шмель» → «Shmel»)."""
    result: list[str] = []
    for char in value:
        mapped = _CYRILLIC_TO_LATIN.get(char.lower())
        if mapped is None:
            result.append(char)
        elif char.isupper():
            result.append(mapped.capitalize())
        else:
            result.append(mapped)
    return ''.join(result)


# Значения-заглушки из `.env.example` и документации. Токен CryptoBot — пример из
# репозитория: HMAC вебхука выводится из токена, и подпись подделал бы кто угодно.
_PLACEHOLDER_CREDENTIALS = frozenset(
    {
        '123456789:aazqczwqqqabsfgpnolr4fhc8doa4l7kryc',
        'your_webhook_secret_here',
        'your_api_key_here',
        'your_secret_here',
        'your_token_here',
        'changeme',
        'change_me',
    }
)


def _is_placeholder_credential(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in _PLACEHOLDER_CREDENTIALS:
        return True
    # <ID магазина>, <token> и т.п.
    return normalized.startswith('<') and normalized.endswith('>')


def _credentials_present(*values: object) -> bool:
    """Все учётные данные провайдера заданы и не пустые.

    Пустая строка или пробелы — это «не задано», а не «задано»: `.env.example`
    поставляет ключи провайдеров пустыми (`KEY=`), и pydantic оставляет там ''.
    Считать такое кредами нельзя — маршрут вебхука смонтировался бы у
    ненастроенной платёжки, а подпись с пустым секретом не защищает ничего.
    Заглушка из примера (`your_..._here`, `<...>`, токен-пример) — тоже «не задано».
    """
    for value in values:
        if value is None:
            return False
        if isinstance(value, str) and (not value.strip() or _is_placeholder_credential(value)):
            return False
    return True


logger = structlog.get_logger(__name__)


def _running_in_docker() -> bool:
    return os.getenv('DOCKER_ENV') == 'true' or os.path.exists('/.dockerenv')


class Settings(BaseSettings):
    BOT_TOKEN: str
    BOT_USERNAME: str | None = None
    ADMIN_IDS: str = ''
    ADMIN_EMAILS: str = ''  # Comma-separated admin emails for email-only users

    # Closed public registration. Existing users keep normal access.
    INVITE_ONLY_ENABLED: bool = False
    INVITE_ONLY_ALLOW_GIFT_LINKS: bool = True

    # Test email account for development/testing (bypasses email verification and SMTP)
    TEST_EMAIL: str = ''  # e.g., test@example.com
    TEST_EMAIL_PASSWORD: str = ''  # Password for test account

    SUPPORT_USERNAME: str = '@support'
    # Публичные контакты сервиса, которые кабинет отдаёт в GET /info/service.
    # До этого хендлер читал SUPPORT_EMAIL и WEBSITE_URL через getattr, но таких
    # полей в Settings никогда не было — эндпоинт всегда возвращал None.
    SUPPORT_EMAIL: str | None = None
    SERVICE_WEBSITE_URL: str | None = None
    SUPPORT_MENU_ENABLED: bool = True
    SUPPORT_SYSTEM_MODE: str = 'both'  # one of: tickets, contact, both
    # SLA for support tickets. Дефолты совпадают с .env.example: без него бот
    # поднимался с включённым SLA, порогом 5 минут и повтором раз в 15 — админам
    # летел спам напоминаний по каждому тикету.
    SUPPORT_TICKET_SLA_ENABLED: bool = False
    SUPPORT_TICKET_SLA_MINUTES: int = 60
    SUPPORT_TICKET_SLA_CHECK_INTERVAL_SECONDS: int = 300
    SUPPORT_TICKET_SLA_REMINDER_COOLDOWN_MINUTES: int = 30
    # Настройки поддержки из админки бота и кабинета. Хранятся в базе (system_settings), а не в файле.
    SUPPORT_ADMIN_TICKET_NOTIFICATIONS_ENABLED: bool = True
    SUPPORT_USER_TICKET_NOTIFICATIONS_ENABLED: bool = True
    SUPPORT_CABINET_USER_NOTIFICATIONS_ENABLED: bool = True
    SUPPORT_CABINET_ADMIN_NOTIFICATIONS_ENABLED: bool = True
    # Telegram ID модераторов поддержки через запятую, как ADMIN_IDS.
    SUPPORT_MODERATOR_IDS: str = ''
    # Текст «о поддержке» по языкам (HTML); пусто — текст локали.
    SUPPORT_INFO_TEXT_RU: str = ''
    SUPPORT_INFO_TEXT_EN: str = ''
    SUPPORT_INFO_TEXT_UA: str = ''
    SUPPORT_INFO_TEXT_ZH: str = ''
    SUPPORT_INFO_TEXT_FA: str = ''

    # MiniApp tickets settings
    MINIAPP_TICKETS_ENABLED: bool = True  # Enable/disable tickets section in miniapp
    MINIAPP_SUPPORT_TYPE: str = 'tickets'  # one of: tickets, profile, url
    MINIAPP_SUPPORT_URL: str = ''  # Custom URL to redirect when tickets disabled (only for url type)

    ADMIN_NOTIFICATIONS_ENABLED: bool = False
    # Rich-вид сообщений админ-чата (Bot API 10.1): заголовки, таблицы,
    # сворачиваемые трейсбеки в error-отчётах. При недоступности сервера
    # бот сам откатывается на классический вид до рестарта.
    ADMIN_NOTIFICATIONS_RICH_ENABLED: bool = True
    ADMIN_NOTIFICATIONS_CHAT_ID: str | None = None
    ADMIN_NOTIFICATIONS_TOPIC_ID: int | None = None
    ADMIN_NOTIFICATIONS_TICKET_TOPIC_ID: int | None = None
    ADMIN_NOTIFICATIONS_NALOG_TOPIC_ID: int | None = None

    # Раздельные топики для уведомлений (если не задано — fallback на ADMIN_NOTIFICATIONS_TOPIC_ID)
    ADMIN_NOTIFICATIONS_PURCHASES_TOPIC_ID: int | None = None  # Покупки подписок
    ADMIN_NOTIFICATIONS_RENEWALS_TOPIC_ID: int | None = None  # Продления
    ADMIN_NOTIFICATIONS_TRIALS_TOPIC_ID: int | None = None  # Триалы
    ADMIN_NOTIFICATIONS_BALANCE_TOPIC_ID: int | None = None  # Пополнение баланса
    ADMIN_NOTIFICATIONS_ADDONS_TOPIC_ID: int | None = None  # Докупка трафика/устройств/серверов
    ADMIN_NOTIFICATIONS_INFRASTRUCTURE_TOPIC_ID: int | None = None  # Ноды, техработы, статус панели
    ADMIN_NOTIFICATIONS_ERRORS_TOPIC_ID: int | None = None  # Ошибки бота
    ADMIN_NOTIFICATIONS_PROMO_TOPIC_ID: int | None = None  # Промокоды, кампании, промогруппы, персональные скидки
    ADMIN_NOTIFICATIONS_PARTNERS_TOPIC_ID: int | None = None  # Партнёрки, выводы, админ-действия
    ADMIN_NOTIFICATIONS_RAFFLES_TOPIC_ID: int | None = None  # Розыгрыши: заморозка, переразыгрыш

    # Per-category enable/disable (default True for backwards compatibility)
    ADMIN_NOTIFICATIONS_PURCHASES_ENABLED: bool = True
    ADMIN_NOTIFICATIONS_RENEWALS_ENABLED: bool = True
    ADMIN_NOTIFICATIONS_TRIALS_ENABLED: bool = True
    ADMIN_NOTIFICATIONS_BALANCE_ENABLED: bool = True
    ADMIN_NOTIFICATIONS_ADDONS_ENABLED: bool = True
    ADMIN_NOTIFICATIONS_INFRASTRUCTURE_ENABLED: bool = True
    ADMIN_NOTIFICATIONS_ERRORS_ENABLED: bool = True
    ADMIN_NOTIFICATIONS_PROMO_ENABLED: bool = True
    ADMIN_NOTIFICATIONS_PARTNERS_ENABLED: bool = True
    ADMIN_NOTIFICATIONS_TICKETS_ENABLED: bool = True

    # Настройки очереди чеков NaloGO
    NALOGO_QUEUE_CHECK_INTERVAL: int = 600  # Интервал проверки очереди (секунды, 10 мин)
    NALOGO_QUEUE_RECEIPT_DELAY: int = 3  # Задержка между отправкой чеков (секунды)
    NALOGO_QUEUE_MAX_ATTEMPTS: int = 72  # Максимум попыток отправки чека (72 × 10мин = 12 часов)

    ADMIN_REPORTS_ENABLED: bool = False
    ADMIN_REPORTS_CHAT_ID: str | None = None
    ADMIN_REPORTS_TOPIC_ID: int | None = None
    ADMIN_REPORTS_SEND_TIME: str | None = None

    CHANNEL_IS_REQUIRED_SUB: bool = False
    CHANNEL_DISABLE_TRIAL_ON_UNSUBSCRIBE: bool = True
    CHANNEL_REQUIRED_FOR_ALL: bool = False

    DATABASE_URL: str | None = None

    POSTGRES_HOST: str = 'postgres'
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = 'remnawave_bot'
    POSTGRES_USER: str = 'remnawave_user'
    POSTGRES_PASSWORD: str = 'secure_password_123'

    SQLITE_PATH: str = './data/bot.db'
    LOCALES_PATH: str = './locales'

    TIMEZONE: str = Field(default_factory=lambda: os.getenv('TZ', 'UTC'))

    # strftime pattern used to render datetime values that flow into
    # email templates (subscription_expiring, subscription_renewed,
    # autopay_success, etc). Default is locale-independent so it
    # renders identically on every system: '20.05.2026, 10:32'.
    # Admins who run a Docker image with the matching locale package
    # installed can switch to `'%d %B %Y, %H:%M'` for month names like
    # '20 мая 2026, 10:32', or to `'%Y-%m-%d %H:%M'` for ISO-ish.
    # See app/utils/timezone.py::format_email_datetime.
    EMAIL_DATE_FORMAT: str = '%d.%m.%Y, %H:%M'

    DATABASE_MODE: str = 'auto'

    # Параметры пула подключений к PostgreSQL. Раньше были захардкожены в
    # app/database/database.py — вынесены в .env, чтобы масштабировать пул под
    # нагрузку без пересборки образа. При нескольких воркерах каждый процесс
    # держит СВОЙ пул, поэтому суммарно ≈ WORKERS * (POOL_SIZE + MAX_OVERFLOW)
    # соединений — держите ниже max_connections PostgreSQL. Для SQLite не
    # применяются (там используется NullPool без пулинга).
    DATABASE_POOL_SIZE: int = 20
    DATABASE_MAX_OVERFLOW: int = 20
    DATABASE_POOL_TIMEOUT: int = 30

    REDIS_URL: str = 'redis://localhost:6379/0'
    # Пароль Redis (AUTH), если в REDIS_URL его нет. docker-compose поднимает Redis
    # с паролем из этой же переменной, поэтому REDIS_URL переписывать не нужно.
    REDIS_PASSWORD: str = ''
    # Размер пула соединений КАЖДОГО клиента Redis (FSM aiogram, кэш, корзины…).
    # redis-py 8 по умолчанию даёт 100, и всплеск параллельных апдейтов его выбирал:
    # «MaxConnectionsError: Too many connections». Держите ниже maxclients Redis.
    REDIS_MAX_CONNECTIONS: int = 200
    # Сколько секунд ждать свободное соединение, когда пул занят, прежде чем
    # вернуть ошибку. Всплеск переживается ожиданием, а не падением апдейта.
    REDIS_POOL_TIMEOUT: float = 10.0
    CART_TTL_SECONDS: int = 3600  # Время жизни корзины пользователя в Redis (1 час)
    # «Свежее намерение» пополнить ради сохранённой корзины. Тихая авто-покупка из
    # корзины после пополнения срабатывает ТОЛЬКО если в течение этого окна юзер
    # явно нажал «Корзина сохранена → выбрать оплату» (return_to_cart). Иначе
    # пополнение ради подарка / просто денег не должно молча тратиться на подписку.
    CART_AUTOPURCHASE_INTENT_TTL_SECONDS: int = 1800  # 30 минут (хватает на оплату, но не на «забытую» корзину)

    # Внешний антифрод: бот не видит подключений и сам ничего не считает,
    # только спрашивает и показывает. Не настроен — вопросов к клиенту нет.
    ABUSE_API_ENABLED: bool = False
    ABUSE_API_URL: str | None = None
    ABUSE_API_KEY: str | None = None
    ABUSE_API_TIMEOUT: int = 5

    REMNAWAVE_API_URL: str | None = None
    REMNAWAVE_API_KEY: str | None = None
    # Calendar of the panel process, independent of the bot UI timezone.
    REMNAWAVE_TRAFFIC_RESET_TIMEZONE: str = 'UTC'
    REMNAWAVE_SECRET_KEY: str | None = None

    # HTTP-таймауты запросов к панели RemnaWave (секунды). Self-hosted панели
    # бывают медленными на коннект: раньше connect был зашит в 10с, из-за чего
    # на медленной панели соединение рвалось (ConnectionTimeoutError). Транзиентные
    # таймауты логируются как WARNING, чтобы не спамить админ-чат ошибками.
    REMNAWAVE_API_CONNECT_TIMEOUT: int = 30
    REMNAWAVE_API_TOTAL_TIMEOUT: int = 60
    # Свой потолок запросов к панели в минуту (0 — без ограничения). Нужен, когда перед
    # панелью прокси с лимитом частоты (шаблонный Caddyfile: 100/мин на /api/*), а
    # исключить адрес бота из него нельзя: иначе массовая синхронизация ловит 429.
    REMNAWAVE_API_REQUESTS_PER_MINUTE: int = 0

    REMNAWAVE_USERNAME: str | None = None
    REMNAWAVE_PASSWORD: str | None = None
    REMNAWAVE_CADDY_TOKEN: str | None = None
    REMNAWAVE_AUTH_TYPE: str = 'api_key'  # api_key, basic, bearer, cookies, caddy
    REMNAWAVE_USER_DESCRIPTION_TEMPLATE: str = 'Bot user: {full_name} {username}'
    REMNAWAVE_USER_USERNAME_TEMPLATE: str = 'user_{telegram_id}'
    REMNAWAVE_USER_DELETE_MODE: str = 'delete'  # "delete" или "disable"
    REMNAWAVE_AUTO_SYNC_ENABLED: bool = False
    REMNAWAVE_AUTO_SYNC_TIMES: str = '03:00'
    CABINET_REMNA_SUB_CONFIG: str | None = None  # UUID конфига страницы подписки из RemnaWave

    # RemnaWave incoming webhooks (real-time event delivery from backend)
    REMNAWAVE_WEBHOOK_ENABLED: bool = False
    REMNAWAVE_WEBHOOK_PATH: str = '/remnawave-webhook'
    REMNAWAVE_WEBHOOK_SECRET: str | None = None  # HMAC-SHA256 shared secret (min 32 chars)
    REMNAWAVE_WEBHOOK_NOTIFY_NODE_CONNECTION_STATUS: bool = True
    # Coalescing knobs для burst'ов node.connection_lost / node.connection_restored.
    # Окно — сколько секунд буферим события одного типа перед отправкой одной
    # сводки. Cap — жёсткий лимит размера буфера на event_name (защита от
    # mem-DoS при компрометации webhook-секрета). См. RemnaWaveWebhookService.
    REMNAWAVE_WEBHOOK_NODE_COALESCE_WINDOW_SECONDS: float = 10.0
    REMNAWAVE_WEBHOOK_NODE_BUFFER_MAX: int = 500

    # Ограниченный grace-доступ для продления истёкшей подписки.
    # Режимы: false (выключено), observe (только журнал), true (активно),
    # drain (не выдавать новые grace-сессии, но завершать уже открытые).
    GRACE_ACCESS_MODE: Literal['false', 'observe', 'true', 'drain'] = 'false'
    GRACE_ACCESS_DURATION_HOURS: int = 72
    GRACE_ACCESS_EXPIRED_SQUAD_UUID: str = ''
    GRACE_ACCESS_LIMITED_SQUAD_UUID: str = ''
    # Внешний сквад для grace-доступа: пусто = сброс в None, 'keep' = сохранять текущий, либо UUID аварийного внешнего сквада
    GRACE_ACCESS_EXTERNAL_SQUAD_UUID: str = ''
    GRACE_ACCESS_TRAFFIC_GB: int = 1
    # Обнулять счётчик трафика при выдаче grace, чтобы панель и клиент показывали
    # «0 из N ГБ», а не «64.76 из 65.76 GiB». Только истёкшие подписки с безлимитом:
    # там счётчик чисто информационный. Расход до grace при этом теряется.
    GRACE_ACCESS_RESET_TRAFFIC_ON_START: bool = False
    GRACE_ACCESS_TRIAL_ENABLED: bool = False
    GRACE_ACCESS_DAILY_ENABLED: bool = False
    GRACE_ACCESS_FREE_ENABLED: bool = False
    # Уведомления о выдаче и завершении grace: админам в чат уведомлений (категория
    # «Продления») и самому человеку в бота. Молчаливая выдача — «втухлую» — оставляла
    # и админа, и человека в неведении, что доступ временный и только к Telegram.
    GRACE_ACCESS_NOTIFY_ADMINS: bool = True
    GRACE_ACCESS_NOTIFY_USER: bool = True
    # Что остаётся доступным во время grace — словами оператора для сообщений
    # человеку («Telegram», «Telegram и личный кабинет», «сайт проекта»…). Сквад
    # grace пропускает то, что настроено на нодах; бот об этом только сообщает.
    GRACE_ACCESS_ALLOWED_SERVICES: str = 'Telegram'
    GRACE_ACCESS_RECONCILE_INTERVAL_SECONDS: int = 60
    GRACE_ACCESS_RECONCILE_BATCH_SIZE: int = 200
    GRACE_ACCESS_CANDIDATE_LOOKBACK_MINUTES: int = 30

    # Webhook user notification toggles (what Telegram messages users receive from webhook events)
    WEBHOOK_NOTIFY_USER_ENABLED: bool = True
    WEBHOOK_NOTIFY_SUB_STATUS: bool = True
    WEBHOOK_NOTIFY_SUB_EXPIRED: bool = True
    WEBHOOK_NOTIFY_SUB_EXPIRING: bool = True
    WEBHOOK_NOTIFY_SUB_LIMITED: bool = True
    WEBHOOK_NOTIFY_TRAFFIC_RESET: bool = True
    WEBHOOK_NOTIFY_SUB_DELETED: bool = True
    WEBHOOK_NOTIFY_SUB_REVOKED: bool = True
    WEBHOOK_NOTIFY_FIRST_CONNECTED: bool = True
    WEBHOOK_NOTIFY_NOT_CONNECTED: bool = True
    WEBHOOK_NOTIFY_BANDWIDTH_THRESHOLD: bool = True
    WEBHOOK_NOTIFY_DEVICES: bool = True
    WEBHOOK_NOTIFY_TORRENT_DETECTED: bool = True

    TRIAL_DURATION_DAYS: int = 3
    TRIAL_TRAFFIC_LIMIT_GB: int = 10
    TRIAL_DEVICE_LIMIT: int = 2
    TRIAL_ADD_REMAINING_DAYS_TO_PAID: bool = False
    TRIAL_PAYMENT_ENABLED: bool = False
    TRIAL_ACTIVATION_PRICE: int = 0
    TRIAL_USER_TAG: str | None = None
    TRIAL_DISABLED_FOR: str = 'none'  # none, email, telegram, all
    DEFAULT_TRAFFIC_LIMIT_GB: int = 100
    DEFAULT_DEVICE_LIMIT: int = 1
    DEFAULT_TRAFFIC_RESET_STRATEGY: str = 'MONTH'
    RESET_TRAFFIC_ON_PAYMENT: bool = False
    RESET_TRAFFIC_ON_TARIFF_SWITCH: bool = True
    RESET_DEVICES_ON_RENEWAL: bool = False
    TARIFF_SWITCH_UPGRADE_ENABLED: bool = True
    TARIFF_SWITCH_DOWNGRADE_ENABLED: bool = True
    # Мастер-переключатель сброса бесплатного периода при переходе на платный.
    # При True остаток НЕ переносится ни для триала («бесплатная версия» бота),
    # ни для 0₽-тарифа — даже если TRIAL_ADD_REMAINING_DAYS_TO_PAID=true (сброс
    # перебивает перенос). Платные подписки переносят дни как обычно. Выключите,
    # чтобы разрешить перенос (тогда для триалов действует TRIAL_ADD_REMAINING_DAYS_TO_PAID).
    TARIFF_SWITCH_RESET_FREE_DAYS: bool = True
    MAX_DEVICES_LIMIT: int = 20
    # Разрешать ли опускать лимит устройств НИЖЕ включённого в тариф.
    # False (по умолчанию): нижняя граница уменьшения — device_limit тарифа.
    # Уменьшают почти всегда не ради самоограничения, а чтобы платить меньше,
    # либо промахиваются — и потом идут в поддержку с вопросом, почему устройств
    # меньше, чем положено по тарифу. True — прежнее поведение (минимум 1).
    ALLOW_DEVICES_BELOW_TARIFF_LIMIT: bool = False

    TRIAL_WARNING_HOURS: int = 2
    ENABLE_NOTIFICATIONS: bool = True
    # Уведомления истёкшим и отписавшимся от канала — переключатели меню «Уведомления пользователям»
    # в админке бота и раздела настроек кабинета. Хранятся в базе (system_settings), а не в файле.
    NOTIFICATION_TRIAL_CHANNEL_UNSUBSCRIBED_ENABLED: bool = True
    NOTIFICATION_EXPIRED_1D_ENABLED: bool = True
    NOTIFICATION_EXPIRED_WAVE2_ENABLED: bool = True
    NOTIFICATION_EXPIRED_WAVE2_DISCOUNT_PERCENT: int = 10
    NOTIFICATION_EXPIRED_WAVE2_VALID_HOURS: int = 24
    NOTIFICATION_EXPIRED_WAVE3_ENABLED: bool = True
    NOTIFICATION_EXPIRED_WAVE3_DISCOUNT_PERCENT: int = 20
    NOTIFICATION_EXPIRED_WAVE3_VALID_HOURS: int = 24
    NOTIFICATION_EXPIRED_WAVE3_TRIGGER_DAYS: int = 5

    SERVER_STATUS_MODE: str = 'disabled'
    SERVER_STATUS_EXTERNAL_URL: str | None = None
    SERVER_STATUS_METRICS_URL: str | None = None
    SERVER_STATUS_METRICS_USERNAME: str | None = None
    SERVER_STATUS_METRICS_PASSWORD: str | None = None
    SERVER_STATUS_METRICS_VERIFY_SSL: bool = True
    SERVER_STATUS_REQUEST_TIMEOUT: int = 10
    SERVER_STATUS_ITEMS_PER_PAGE: int = 10

    BASE_SUBSCRIPTION_PRICE: int = 50000
    AVAILABLE_SUBSCRIPTION_PERIODS: str = '14,30,60,90,180,360'
    AVAILABLE_RENEWAL_PERIODS: str = '30,90,180'
    PRICE_14_DAYS: int = 50000
    PRICE_30_DAYS: int = 99000
    PRICE_60_DAYS: int = 189000
    PRICE_90_DAYS: int = 269000
    PRICE_180_DAYS: int = 499000
    PRICE_360_DAYS: int = 899000
    PAID_SUBSCRIPTION_USER_TAG: str | None = None

    PRICE_TRAFFIC_5GB: int = 2000
    PRICE_TRAFFIC_10GB: int = 3500
    PRICE_TRAFFIC_25GB: int = 7000
    PRICE_TRAFFIC_50GB: int = 11000
    PRICE_TRAFFIC_100GB: int = 15000
    PRICE_TRAFFIC_250GB: int = 17000
    PRICE_TRAFFIC_500GB: int = 19000
    PRICE_TRAFFIC_1000GB: int = 19500
    PRICE_TRAFFIC_UNLIMITED: int = 20000

    TRAFFIC_PACKAGES_CONFIG: str = ''

    PRICE_PER_DEVICE: int = 5000
    DEVICES_SELECTION_ENABLED: bool = True
    DEVICES_SELECTION_DISABLED_AMOUNT: int | None = None

    BASE_PROMO_GROUP_PERIOD_DISCOUNTS_ENABLED: bool = False
    BASE_PROMO_GROUP_PERIOD_DISCOUNTS: str = ''
    # Сообщать человеку (в Telegram или на подтверждённую почту), что ему
    # автоматически назначена промогруппа за траты. Админ узнаёт об этом отдельно.
    PROMO_GROUP_AUTO_ASSIGN_NOTIFY_USER: bool = True

    # Режим выбора трафика:
    # - selectable: пользователь выбирает трафик при покупке и может докупать
    # - fixed: фиксированный лимит, без выбора и без докупки
    # - fixed_with_topup: фиксированный лимит при покупке, но докупка разрешена (при продлении сброс до лимита)
    TRAFFIC_SELECTION_MODE: str = 'selectable'
    FIXED_TRAFFIC_LIMIT_GB: int = 100
    BUY_TRAFFIC_BUTTON_VISIBLE: bool = True

    # Режим продаж подписок:
    # - classic: классический режим (выбор серверов, трафика, устройств, периода отдельно)
    # - tariffs: режим тарифов (готовые пакеты с фиксированными параметрами)
    SALES_MODE: str = 'tariffs'

    # Multi-tariff mode: allows users to purchase multiple tariffs simultaneously
    # Only works when SALES_MODE='tariffs'
    MULTI_TARIFF_ENABLED: bool = False
    MAX_ACTIVE_SUBSCRIPTIONS: int = 10

    # ID тарифа для триала в режиме тарифов (0 = использовать стандартные настройки триала)
    # Если указан ID тарифа, параметры триала берутся из тарифа (traffic_limit_gb, device_limit, allowed_squads)
    # Длительность триала всё равно берётся из TRIAL_DURATION_DAYS
    TRIAL_TARIFF_ID: int = 0

    # Настройки докупки трафика
    TRAFFIC_TOPUP_ENABLED: bool = True  # Включить/выключить функцию докупки трафика
    # Пакеты для докупки трафика (формат: "гб:цена:enabled", пустая строка = использовать TRAFFIC_PACKAGES_CONFIG)
    TRAFFIC_TOPUP_PACKAGES_CONFIG: str = ''

    # Настройки сброса трафика
    # Режимы расчета цены сброса:
    # "period" - фиксированная цена = стоимость периода 30 дней (старое поведение)
    # "traffic" - цена зависит от текущего лимита трафика (цена пакета трафика)
    # "traffic_with_purchased" - цена = базовый трафик + докупленный трафик (рекомендуется)
    TRAFFIC_RESET_PRICE_MODE: str = 'traffic_with_purchased'
    # Базовая цена сброса в копейках (используется если режим "period" или как минимальная цена)
    TRAFFIC_RESET_BASE_PRICE: int = 0  # 0 = использовать PERIOD_PRICES[30]

    REFERRAL_MINIMUM_TOPUP_KOPEKS: int = 10000
    REFERRAL_FIRST_TOPUP_BONUS_KOPEKS: int = 10000
    REFERRAL_INVITER_BONUS_KOPEKS: int = 10000
    REFERRAL_COMMISSION_PERCENT: int = 25
    REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT: int | None = None
    REFERRAL_RECURRING_COMMISSION_TIERS: str = ''  # Формат: "0:10,10:15,50:20,100:25"
    REFERRAL_MAX_COMMISSION_PAYMENTS: int = 0  # Макс. кол-во платежей реферала с комиссией (0 = без лимита)
    # Сколько рефералов одного реферера за сутки (скользящие 24 ч) получают бонус
    # за первое пополнение; сверх лимита начисляется только комиссия. 0 = без лимита.
    REFERRAL_DAILY_FIRST_TOPUP_BONUS_CAP: int = 0

    REFERRAL_PROGRAM_ENABLED: bool = True
    REFERRAL_NOTIFICATIONS_ENABLED: bool = True

    # Схема наград: 'legacy' — прежнее поведение на ключах REFERRAL_* выше,
    # 'levels' — таблица referral_reward_levels (деньги и/или дни, много уровней).
    # Значение по умолчанию менять нельзя: смена схемы обязана быть осознанным
    # действием админа, а не побочным эффектом обновления бота.
    REFERRAL_REWARD_SCHEME: str = 'legacy'
    # Насколько глубоко подниматься по цепочке пригласивших. Отдельный предохранитель
    # от обхода длинной цепочки на каждом пополнении, даже если уровней настроено больше.
    # Действует только в режиме 'chain': в режиме 'tiers' цепочки нет вовсе.
    REFERRAL_MAX_LEVEL_DEPTH: int = 3
    # Что означает номер уровня внутри многоуровневой схемы.
    # 'chain' — глубина в цепочке пригласивших: уровень 1 платит прямому, уровень 2 —
    #   его пригласившему, и так далее. За одно событие платят несколько уровней.
    # 'tiers' — ранг самого партнёра: платят ТОЛЬКО прямому пригласившему, и применяется
    #   ровно один уровень — старший из тех, чей порог required_referrals он набрал.
    # По умолчанию 'chain' — прежнее поведение схемы, чтобы обновление бота не
    # перекроило выплаты на установках, где уровни уже включены.
    REFERRAL_LEVELS_MODE: str = 'chain'
    # Разрешить пользователю самому выбирать, в какую подписку лягут дни награды.
    # Пока выключено, подписку подбирает бот — платную с самым поздним сроком.
    REFERRAL_ALLOW_DAYS_TARGET_CHOICE: bool = False
    # Разрешить пользователю выбирать, что получать по правилу, платящему и
    # деньгами, и днями: только деньги или только дни. Пока выключено, выдаётся
    # и то и другое, как правило и настроено.
    REFERRAL_ALLOW_REWARD_KIND_CHOICE: bool = False

    # Настройки вывода реферального баланса
    REFERRAL_WITHDRAWAL_ENABLED: bool = False  # Включить возможность вывода
    REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS: int = 100000  # Мин. сумма вывода (1000₽)
    REFERRAL_WITHDRAWAL_COOLDOWN_DAYS: int = 30  # Частота запросов на вывод
    REFERRAL_WITHDRAWAL_ONLY_REFERRAL_BALANCE: bool = True  # Только реф. баланс (False = реф + свой)
    REFERRAL_WITHDRAWAL_REQUISITES_TEXT: str = ''  # Текст-подсказка для реквизитов при выводе
    REFERRAL_WITHDRAWAL_NOTIFICATIONS_TOPIC_ID: int | None = None  # Топик для уведомлений
    # К выводу идут только начисления старше N дней (тратить их на подписку можно сразу). 0 — сразу.
    REFERRAL_WITHDRAWAL_EARNING_HOLD_DAYS: int = 0
    # Заявку с оценкой риска не ниже порога админ одобряет только с явным подтверждением. 0 — без подтверждения.
    REFERRAL_WITHDRAWAL_RISK_CONFIRM_THRESHOLD: int = 70
    # Напоминания о заявках на вывод без решения — аналог SLA тикетов (SUPPORT_TICKET_SLA_*).
    # Заявка в статусе pending старше REMINDER_MINUTES получает напоминание в админ-чат, повтор по
    # той же заявке — не чаще REMINDER_COOLDOWN_MINUTES; любое решение по заявке их останавливает.
    REFERRAL_WITHDRAWAL_REMINDER_ENABLED: bool = False
    REFERRAL_WITHDRAWAL_REMINDER_MINUTES: int = 60  # Сколько минут заявка ждёт до первого напоминания
    REFERRAL_WITHDRAWAL_REMINDER_COOLDOWN_MINUTES: int = 30  # Минимальный интервал между повторами
    REFERRAL_WITHDRAWAL_REMINDER_CHECK_INTERVAL_SECONDS: int = 300  # Период опроса заявок

    # Напоминания пользователям (раздел «Напоминания» в админке кабинета)
    USER_REMINDERS_CHECK_INTERVAL_MINUTES: int = 15  # Как часто бот отправляет напоминания в Telegram
    USER_REMINDERS_QUIET_HOURS_START: int = 21  # С этого часа (TIMEZONE) бот не пишет
    USER_REMINDERS_QUIET_HOURS_END: int = 10  # До этого часа (TIMEZONE) бот не пишет
    USER_REMINDERS_DAILY_LIMIT_ENABLED: bool = True  # Не больше одного напоминания в сутки на человека
    USER_REMINDERS_MAX_PER_PASS: int = 500  # Потолок сообщений за один проход
    REFERRAL_PARTNER_SECTION_VISIBLE: bool = True  # Показывать раздел партнёрки в кабинете

    # Настройки анализа на подозрительность
    REFERRAL_WITHDRAWAL_SUSPICIOUS_MIN_DEPOSIT_KOPEKS: int = 50000  # Мин. сумма от 1 реферала (500₽)
    REFERRAL_WITHDRAWAL_SUSPICIOUS_MAX_DEPOSITS_PER_MONTH: int = 10  # Макс. пополнений от 1 реферала/мес
    REFERRAL_WITHDRAWAL_SUSPICIOUS_NO_PURCHASES_RATIO: float = 2.0  # Пополнил в X раз больше чем потратил

    # Тестовый режим для вывода (позволяет админам вручную начислять реф. доход)
    REFERRAL_WITHDRAWAL_TEST_MODE: bool = False

    # Конкурсы (глобальный флаг, будет расширяться под разные типы)
    CONTESTS_ENABLED: bool = False
    CONTESTS_BUTTON_VISIBLE: bool = False
    # Для обратной совместимости со старыми конфигами
    REFERRAL_CONTESTS_ENABLED: bool = False

    # Розыгрыши за реальные платежи (модуль raffles)
    RAFFLES_ENABLED: bool = True
    RAFFLE_RECONCILE_INTERVAL_SECONDS: int = 120  # Сверка начислений по transactions/guest_purchases
    RAFFLE_FREEZE_GRACE_MINUTES: int = 15  # Заморозка не раньше конца начисления + grace
    RAFFLE_LOOKUP_TTL_MINUTES: int = 10  # Сколько живёт поиск ведущего для фиксации победителя
    # Ключ(и) Fernet для шифрования анкет розыгрышей, через запятую (первый шифрует).
    # Только из окружения. Не задан — бот создаёт ключ в БД (raffle_pii_keys). Потеря ключа = потеря анкет.
    RAFFLE_PII_ENCRYPTION_KEY: str | None = None

    BLACKLIST_CHECK_ENABLED: bool = False
    BLACKLIST_GITHUB_URL: str | None = None
    BLACKLIST_UPDATE_INTERVAL_HOURS: int = 24
    BLACKLIST_IGNORE_ADMINS: bool = True

    DISPOSABLE_EMAIL_CHECK_ENABLED: bool = True
    # Свои одноразовые домены поверх скачиваемого списка (через запятую, пробел или перенос строки).
    # Совпадение и по поддоменам: x.mail.tm ловится записью mail.tm. Работает и без скачанного списка.
    DISPOSABLE_EMAIL_EXTRA_DOMAINS: str = ''

    # Настройки перевыпуска подписки (revoke + regenerate link)
    SUBSCRIPTION_REVOKE_ENABLED: bool = True
    SUBSCRIPTION_REVOKE_COOLDOWN_SECONDS: int = 900  # 15 minutes

    # Настройки простой покупки
    SIMPLE_SUBSCRIPTION_ENABLED: bool = False
    SIMPLE_SUBSCRIPTION_PERIOD_DAYS: int = 30
    SIMPLE_SUBSCRIPTION_DEVICE_LIMIT: int = 1
    SIMPLE_SUBSCRIPTION_TRAFFIC_GB: int = 0  # 0 означает безлимит
    SIMPLE_SUBSCRIPTION_SQUAD_UUID: str | None = None

    # Настройки конструктора меню (API)
    MENU_LAYOUT_ENABLED: bool = False  # Включить управление меню через API

    # Настройки мониторинга трафика
    TRAFFIC_MONITORING_ENABLED: bool = False  # Глобальный переключатель (для обратной совместимости)
    TRAFFIC_THRESHOLD_GB_PER_DAY: float = 10.0  # Порог трафика в ГБ за сутки (для обратной совместимости)
    TRAFFIC_MONITORING_INTERVAL_HOURS: int = 24  # Интервал проверки в часах (для обратной совместимости)
    SUSPICIOUS_NOTIFICATIONS_TOPIC_ID: int | None = None

    # Новый мониторинг трафика v2
    # Быстрая проверка (текущий использованный трафик)
    TRAFFIC_FAST_CHECK_ENABLED: bool = False
    TRAFFIC_FAST_CHECK_INTERVAL_MINUTES: int = 10  # Интервал проверки в минутах
    TRAFFIC_FAST_CHECK_THRESHOLD_GB: float = 5.0  # Порог в ГБ для быстрой проверки

    # Суточная проверка (трафик за 24 часа)
    TRAFFIC_DAILY_CHECK_ENABLED: bool = False
    TRAFFIC_DAILY_CHECK_TIME: str = '00:00'  # Время суточной проверки (HH:MM)
    TRAFFIC_DAILY_THRESHOLD_GB: float = 50.0  # Порог суточного трафика в ГБ

    # Фильтрация по серверам (UUID нод через запятую)
    TRAFFIC_MONITORED_NODES: str = ''  # Только эти ноды (пусто = все)
    TRAFFIC_IGNORED_NODES: str = ''  # Исключить эти ноды
    TRAFFIC_EXCLUDED_USER_IDS: str = ''  # Исключить пользователей (id панели через запятую)

    # Параллельность и кулдаун
    TRAFFIC_CHECK_BATCH_SIZE: int = 1000  # Размер батча для получения пользователей
    TRAFFIC_CHECK_CONCURRENCY: int = 10  # Параллельных запросов
    TRAFFIC_NOTIFICATION_COOLDOWN_MINUTES: int = 60  # Кулдаун уведомлений (минуты)
    TRAFFIC_SNAPSHOT_TTL_HOURS: int = 24  # TTL для snapshot трафика в Redis (часы)
    # Настройки суточных подписок
    DAILY_SUBSCRIPTIONS_ENABLED: bool = True  # Включить автоматическое списание для суточных тарифов
    DAILY_SUBSCRIPTIONS_CHECK_INTERVAL_MINUTES: int = 30  # Интервал проверки в минутах

    AUTOPAY_WARNING_DAYS: str = '3,1'

    ENABLE_AUTOPAY: bool = False

    DEFAULT_AUTOPAY_ENABLED: bool = False
    DEFAULT_AUTOPAY_DAYS_BEFORE: int = 3
    # 0 → use the tariff's shortest (cheapest) period, as before.
    # >0 → autopay charges this many days each cycle by default (must be present in tariff/renewal periods).
    # Per-subscription override lives in Subscription.autopay_period_days.
    DEFAULT_AUTOPAY_PERIOD_DAYS: int = 0
    # Opt-in: without an explicit per-subscription choice, autopay renews for the last
    # purchased period (Subscription.last_purchased_period_days) before DEFAULT_AUTOPAY_PERIOD_DAYS.
    AUTOPAY_USE_LAST_PURCHASED_PERIOD: bool = False
    MIN_BALANCE_FOR_AUTOPAY_KOPEKS: int = 10000

    # ── Антиспам уведомлений об ошибке автоплатежа ──
    # Максимум уведомлений об ошибке списания за ОДИН цикл подписки (до следующего end_date).
    # 0 — не отправлять уведомления об ошибке вовсе.
    AUTOPAY_FAIL_MAX_NOTIFICATIONS: int = 2
    # За сколько часов до окончания подписки слать «финальное» напоминание. 0 — без финала.
    AUTOPAY_FAIL_FINAL_REMINDER_HOURS: int = 3
    # Периодические повторы между первым и финальным уведомлением, каждые N часов
    # (legacy-режим). 0 — без повторов (только первое + финальное).
    AUTOPAY_FAIL_REPEAT_INTERVAL_HOURS: int = 0

    SUBSCRIPTION_RENEWAL_BALANCE_THRESHOLD_KOPEKS: int = 20000

    MONITORING_INTERVAL: int = 60
    # Жёсткий per-send таймаут (сек) на отправку уведомлений из MonitoringService.
    # Дефолтный session timeout aiogram = 60s; при медленном канале до Telegram
    # или недоступном получателе один send_photo/send_message блокирует ВЕСЬ хвост
    # цикла мониторинга на минуты (последовательно по многим получателям, без
    # per-send логов). Этот таймаут даёт быстрый предсказуемый предел: на TimeoutError
    # получатель пропускается, цикл продолжается.
    MONITORING_NOTIFICATION_SEND_TIMEOUT: float = 20.0
    LOW_BALANCE_ALERT_EXPIRY_DAYS: int = 3  # Only alert when subscription expires within N days
    # Months of inactivity before a user row is soft-deleted (status=DELETED).
    # 12 months is conservative — VPN users are highly seasonal (vacations,
    # business trips, geo-blocking events). Aggressive defaults were
    # mass-deleting returning users; cabinet auto-revival makes the cost of
    # raising this low. See `app/services/user_revival_service.py`.
    INACTIVE_USER_DELETE_MONTHS: int = 12

    MAINTENANCE_MODE: bool = False
    MAINTENANCE_CHECK_INTERVAL: int = 30
    MAINTENANCE_AUTO_ENABLE: bool = True
    MAINTENANCE_MONITORING_ENABLED: bool = True
    MAINTENANCE_RETRY_ATTEMPTS: int = 1
    MAINTENANCE_MESSAGE: str = '🔧 Ведутся технические работы. Сервис временно недоступен. Попробуйте позже.'

    TELEGRAM_STARS_ENABLED: bool = True
    # ₽ per 1 ⭐. Matches Telegram's own cash-out rate (~0.95–1.0 ₽/⭐ as of
    # 2026-05) so an integer-ruble top-up round-trips losslessly:
    # rubles_to_stars(150) → 150 ⭐ → stars_to_rubles(150) → 150 ₽.
    # The previous 1.3 default undervalued stars by ~30% (bot quoted 115 ⭐
    # for a 150 ₽ top-up, credited only 149.50 ₽ back — a built-in
    # rounding loss visible on every payment).
    TELEGRAM_STARS_RATE_RUB: float = 1.0
    TELEGRAM_STARS_DISPLAY_NAME: str = 'Telegram Stars'

    # Telegram Login Widget (cabinet auth page)
    TELEGRAM_WIDGET_SIZE: Literal['large', 'medium', 'small'] = 'large'
    TELEGRAM_WIDGET_RADIUS: int = Field(default=8, ge=0, le=20)
    TELEGRAM_WIDGET_USERPIC: bool = True
    TELEGRAM_WIDGET_REQUEST_ACCESS: bool = True

    # Telegram Login OIDC (new system via oauth.telegram.org)
    TELEGRAM_OIDC_ENABLED: bool = False
    TELEGRAM_OIDC_CLIENT_ID: str = ''
    TELEGRAM_OIDC_CLIENT_SECRET: str = ''

    TRIBUTE_ENABLED: bool = False
    TRIBUTE_API_KEY: str | None = None
    TRIBUTE_DONATE_LINK: str | None = None
    TRIBUTE_WEBHOOK_PATH: str = '/tribute-webhook'
    TRIBUTE_WEBHOOK_HOST: str = '0.0.0.0'
    TRIBUTE_WEBHOOK_PORT: int = 8081

    YOOKASSA_ENABLED: bool = False
    YOOKASSA_DISPLAY_NAME: str = 'YooKassa'
    # HTTP socket timeouts for yookassa SDK requests. The SDK itself
    # ships with NO timeout, so a hanging YK endpoint will block a
    # worker thread forever (until TCP keep-alive eventually kills it,
    # hours later). app/services/yookassa_service.py monkey-patches
    # ApiClient.execute to pass these values to requests.Session, so
    # threads are guaranteed to unstick within ``read`` seconds.
    #
    # Read=10s catches P99.9 degradation while keeping pool-slot
    # occupancy bounded — at 4 workers, a degradation event can pin
    # the pool for at most 10s instead of 15s (33% faster recovery).
    # YK normal latency is ~500ms, so 10s read is still ~20× headroom.
    #
    # Operators floor at 1s — setting either to ``0`` silently falls
    # back to the default below to avoid disabling protection entirely.
    YOOKASSA_HTTP_CONNECT_TIMEOUT: int = 5
    YOOKASSA_HTTP_READ_TIMEOUT: int = 10

    # Bounded thread pool for synchronous yookassa SDK calls. Default 4
    # is a balance between burst capacity (~8 req/s normal, ~2 req/s
    # under degradation per Little's law) and memory footprint (~32MB
    # per worker stack). High-volume operators can raise this to 6-8
    # without splitting into polling vs webhook lanes — that split is
    # a separate refactor.
    YOOKASSA_MAX_CONCURRENT_REQUESTS: int = 4
    YOOKASSA_SHOP_ID: str | None = None
    YOOKASSA_SECRET_KEY: str | None = None
    YOOKASSA_RETURN_URL: str | None = None
    YOOKASSA_DEFAULT_RECEIPT_EMAIL: str | None = None
    YOOKASSA_VAT_CODE: int = 1
    YOOKASSA_SBP_ENABLED: bool = False
    YOOKASSA_PAYMENT_MODE: str = 'full_payment'
    YOOKASSA_PAYMENT_SUBJECT: str = 'service'
    YOOKASSA_WEBHOOK_PATH: str = '/yookassa-webhook'
    YOOKASSA_WEBHOOK_HOST: str = '0.0.0.0'
    YOOKASSA_WEBHOOK_PORT: int = 8082
    YOOKASSA_TRUSTED_PROXY_NETWORKS: str = ''
    # Отключает проверку IP-адреса отправителя вебхука (allowlist сетей YooKassa).
    # Нужно для развёртываний за Anti-DDoS/прокси, который НЕ пробрасывает реальный
    # IP клиента: до бота доходит только адрес прокси, и allowlist всегда отклоняет
    # вебхук как forbidden_ip. Флаг снимает только IP-гейт: подлинность платежа в любом
    # режиме подтверждается обязательным (fail-closed) запросом статуса в API YooKassa
    # внутри process_yookassa_webhook — без подтверждения баланс не начисляется.
    # По умолчанию выключен: IP-проверка остаётся первым барьером.
    YOOKASSA_SKIP_IP_CHECK: bool = False
    YOOKASSA_MIN_AMOUNT_KOPEKS: int = 5000
    YOOKASSA_MAX_AMOUNT_KOPEKS: int = 1000000
    YOOKASSA_RECURRENT_ENABLED: bool = False
    YOOKASSA_RECURRENT_REQUIRED: bool = False
    YOOKASSA_TEST_MODE: bool = False
    SUPPORT_TOPUP_ENABLED: bool = True
    PAYMENT_VERIFICATION_AUTO_CHECK_ENABLED: bool = False
    PAYMENT_VERIFICATION_AUTO_CHECK_INTERVAL_MINUTES: int = 10

    NALOGO_ENABLED: bool = False
    NALOGO_SEND_RECEIPT_TO_USER: bool = True
    NALOGO_INN: str | None = None
    NALOGO_PASSWORD: str | None = None
    NALOGO_DEVICE_ID: str | None = None
    NALOGO_STORAGE_PATH: str = './data/nalogo_tokens.json'
    NALOGO_PROXY_URL: str | None = None  # SOCKS proxy for nalog.ru; falls back to PROXY_URL if not set
    # Имя файла чека (без расширения) во вложении письма и в Telegram; {uuid} — id чека
    NALOGO_RECEIPT_FILENAME: str = 'receipt_{uuid}'
    # Типы писем, которые не отправлять (через запятую). Управляется переключателем
    # в редакторе email-шаблонов; см. app/cabinet/services/email_type_switch.py
    EMAIL_DISABLED_TYPES: str = ''

    AUTO_PURCHASE_AFTER_TOPUP_ENABLED: bool = False

    # Отключение превью ссылок в сообщениях бота
    DISABLE_WEB_PAGE_PREVIEW: bool = False
    ACTIVATE_BUTTON_VISIBLE: bool = False
    ACTIVATE_BUTTON_TEXT: str = 'активировать'
    PAYMENT_BALANCE_DESCRIPTION: str = 'Пополнение баланса'
    PAYMENT_SUBSCRIPTION_DESCRIPTION: str = 'Оплата подписки'
    PAYMENT_SERVICE_NAME: str = 'Интернет-сервис'
    PAYMENT_BALANCE_TEMPLATE: str = '{service_name} - {description}'
    PAYMENT_SUBSCRIPTION_TEMPLATE: str = '{service_name} - {description}'

    CRYPTOBOT_ENABLED: bool = False
    CRYPTOBOT_DISPLAY_NAME: str = 'CryptoBot'
    CRYPTOBOT_API_TOKEN: str | None = None
    CRYPTOBOT_WEBHOOK_SECRET: str | None = None
    CRYPTOBOT_BASE_URL: str = 'https://pay.crypt.bot'
    CRYPTOBOT_TESTNET: bool = False
    CRYPTOBOT_WEBHOOK_PATH: str = '/cryptobot-webhook'
    CRYPTOBOT_WEBHOOK_PORT: int = 8083
    CRYPTOBOT_DEFAULT_ASSET: str = 'USDT'
    CRYPTOBOT_ASSETS: str = 'USDT,TON,BTC,ETH'
    CRYPTOBOT_INVOICE_EXPIRES_HOURS: int = 24

    HELEKET_ENABLED: bool = False
    HELEKET_DISPLAY_NAME: str = 'Heleket Crypto'
    HELEKET_MERCHANT_ID: str | None = None
    HELEKET_API_KEY: str | None = None
    HELEKET_BASE_URL: str = 'https://api.heleket.com/v1'
    HELEKET_DEFAULT_CURRENCY: str = 'USDT'
    HELEKET_DEFAULT_NETWORK: str | None = None
    HELEKET_INVOICE_LIFETIME: int = 3600
    HELEKET_MARKUP_PERCENT: float = 0.0
    HELEKET_WEBHOOK_PATH: str = '/heleket-webhook'
    HELEKET_WEBHOOK_HOST: str = '0.0.0.0'
    HELEKET_WEBHOOK_PORT: int = 8086
    HELEKET_CALLBACK_URL: str | None = None
    HELEKET_RETURN_URL: str | None = None
    HELEKET_SUCCESS_URL: str | None = None

    MULENPAY_ENABLED: bool = False
    MULENPAY_API_KEY: str | None = None
    MULENPAY_SECRET_KEY: str | None = None
    MULENPAY_SHOP_ID: int | None = None
    MULENPAY_BASE_URL: str = 'https://mulenpay.ru/api'
    MULENPAY_WEBHOOK_PATH: str = '/mulenpay-webhook'
    MULENPAY_DISPLAY_NAME: str = 'Mulen Pay'
    MULENPAY_DESCRIPTION: str = 'Пополнение баланса'
    MULENPAY_LANGUAGE: str = 'ru'
    MULENPAY_VAT_CODE: int = 0

    DISPLAY_NAME_RESTRICTION_ENABLED: bool = True
    DISPLAY_NAME_BANNED_KEYWORDS: str = '\n'.join(DEFAULT_DISPLAY_NAME_BANNED_KEYWORDS)
    MULENPAY_PAYMENT_SUBJECT: int = 4
    MULENPAY_PAYMENT_MODE: int = 4
    MULENPAY_MIN_AMOUNT_KOPEKS: int = 10000
    MULENPAY_MAX_AMOUNT_KOPEKS: int = 10000000
    MULENPAY_IFRAME_EXPECTED_ORIGIN: str | None = None
    MULENPAY_WEBSITE_URL: str | None = None

    PAL24_ENABLED: bool = False
    PAL24_DISPLAY_NAME: str = 'PAL24'
    PAL24_API_TOKEN: str | None = None
    PAL24_SHOP_ID: str | None = None
    PAL24_SIGNATURE_TOKEN: str | None = None
    PAL24_BASE_URL: str = 'https://pal24.pro/api/v1/'
    PAL24_WEBHOOK_PATH: str = '/pal24-webhook'
    PAL24_PAYMENT_DESCRIPTION: str = 'Пополнение баланса'
    PAL24_MIN_AMOUNT_KOPEKS: int = 10000
    PAL24_MAX_AMOUNT_KOPEKS: int = 100000000
    PAL24_REQUEST_TIMEOUT: int = 30
    PAL24_SBP_BUTTON_TEXT: str | None = None
    PAL24_CARD_BUTTON_TEXT: str | None = None
    PAL24_SBP_BUTTON_VISIBLE: bool = True
    PAL24_CARD_BUTTON_VISIBLE: bool = True

    PLATEGA_ENABLED: bool = False
    PLATEGA_MERCHANT_ID: str | None = None
    PLATEGA_SECRET: str | None = None
    PLATEGA_DISPLAY_NAME: str = 'Platega'
    PLATEGA_BASE_URL: str = 'https://app.platega.io'
    # 'v1' — документированный POST /transaction/process с обязательным paymentMethod
    # (ответ несёт ссылку в поле `redirect`); 'v2' — POST /v2/transaction/process
    # (ссылка в поле `url`), нужен мерчантам, у которых карточные каскады доступны
    # только в v2 (#2934: v1 отдаёт 400 «No available card cascades» для карт).
    PLATEGA_API_VERSION: str = 'v1'
    PLATEGA_RETURN_URL: str | None = None
    PLATEGA_FAILED_URL: str | None = None
    PLATEGA_CURRENCY: str = 'RUB'
    PLATEGA_ACTIVE_METHODS: str = '2,11,12,13'
    PLATEGA_INLINE_METHODS: bool = True
    PLATEGA_MIN_AMOUNT_KOPEKS: int = 10000
    PLATEGA_MAX_AMOUNT_KOPEKS: int = 100000000
    PLATEGA_WEBHOOK_PATH: str = '/platega-webhook'
    PLATEGA_WEBHOOK_HOST: str = '0.0.0.0'
    PLATEGA_WEBHOOK_PORT: int = 8086
    PLATEGA_RECURRENT_ENABLED: bool = False  # Рекуррентные СБП-подписки Platega (автопродление)

    # PayHot production hosted RUB checkout.
    PAYHOT_ENABLED: bool = False
    PAYHOT_RECURRENT_ENABLED: bool = False
    PAYHOT_DISPLAY_NAME: str = 'PayHot'
    PAYHOT_API_URL: str = 'https://app.pay.hot/api/v2'
    PAYHOT_API_KEY: str | None = None
    PAYHOT_WEBHOOK_SECRET: str | None = None
    PAYHOT_PREVIOUS_WEBHOOK_SECRET: str | None = None
    PAYHOT_PAYMENT_METHODS: str = 'card,sbp,sberpay,crypto,applepay,googlepay'
    PAYHOT_MIN_AMOUNT_KOPEKS: int = 10000
    PAYHOT_MAX_AMOUNT_KOPEKS: int = 100000000
    PAYHOT_REQUEST_TIMEOUT: int = 30
    PAYHOT_WEBHOOK_PATH: str = '/payhot-webhook'
    PAYHOT_SUCCESS_URL: str | None = None
    PAYHOT_FAIL_URL: str | None = None

    # Anore hosted checkout (RUB). Limits below are local operator policy.
    ANORE_ENABLED: bool = False
    ANORE_DISPLAY_NAME: str = 'Anore'
    ANORE_API_URL: str = 'https://api.anore.cc/v1'
    ANORE_API_KEY: str | None = None
    ANORE_SECRET_KEY: str | None = None
    ANORE_SHOP_ID: int | None = None
    ANORE_PAYMENT_METHODS: str = 'sbp,card,yoomoney,crypto'
    ANORE_MIN_AMOUNT_KOPEKS: int = 10000
    ANORE_MAX_AMOUNT_KOPEKS: int = 100000000
    ANORE_REQUEST_TIMEOUT: int = 30
    ANORE_WEBHOOK_PATH: str = '/anore-webhook'
    ANORE_SUCCESS_URL: str | None = None
    ANORE_FAIL_URL: str | None = None
    # user_identity в счёте: telegram_id Anore сопоставляет между магазинами.
    ANORE_SEND_USER_IDENTITY: bool = True

    WATA_ENABLED: bool = False
    WATA_DISPLAY_NAME: str = 'Wata'
    WATA_BASE_URL: str = 'https://api.wata.pro/api/h2h'
    WATA_ACCESS_TOKEN: str | None = None
    WATA_TERMINAL_PUBLIC_ID: str | None = None
    WATA_PAYMENT_DESCRIPTION: str = 'Пополнение баланса'
    WATA_PAYMENT_TYPE: str = 'OneTime'
    WATA_SUCCESS_REDIRECT_URL: str | None = None
    WATA_FAIL_REDIRECT_URL: str | None = None
    WATA_LINK_TTL_MINUTES: int | None = None
    WATA_MIN_AMOUNT_KOPEKS: int = 10000
    WATA_MAX_AMOUNT_KOPEKS: int = 100000000
    WATA_REQUEST_TIMEOUT: int = 30
    WATA_WEBHOOK_PATH: str = '/wata-webhook'
    WATA_WEBHOOK_HOST: str = '0.0.0.0'
    WATA_WEBHOOK_PORT: int = 8085
    WATA_PUBLIC_KEY_URL: str | None = None
    WATA_PUBLIC_KEY_CACHE_SECONDS: int = 3600

    # CloudPayments
    CLOUDPAYMENTS_ENABLED: bool = False
    CLOUDPAYMENTS_DISPLAY_NAME: str = 'CloudPayments'
    CLOUDPAYMENTS_PUBLIC_ID: str | None = None
    CLOUDPAYMENTS_API_SECRET: str | None = None
    CLOUDPAYMENTS_API_URL: str = 'https://api.cloudpayments.ru'
    CLOUDPAYMENTS_WIDGET_URL: str = 'https://widget.cloudpayments.ru/show'
    CLOUDPAYMENTS_DESCRIPTION: str = 'Пополнение баланса'
    CLOUDPAYMENTS_CURRENCY: str = 'RUB'
    CLOUDPAYMENTS_MIN_AMOUNT_KOPEKS: int = 5000
    CLOUDPAYMENTS_MAX_AMOUNT_KOPEKS: int = 10000000
    CLOUDPAYMENTS_WEBHOOK_PATH: str = '/cloudpayments-webhook'
    CLOUDPAYMENTS_WEBHOOK_HOST: str = '0.0.0.0'
    CLOUDPAYMENTS_WEBHOOK_PORT: int = 8087
    CLOUDPAYMENTS_RETURN_URL: str | None = None
    CLOUDPAYMENTS_SKIN: str = 'mini'  # mini, classic, modern
    CLOUDPAYMENTS_REQUIRE_EMAIL: bool = False
    CLOUDPAYMENTS_TEST_MODE: bool = False

    # Freekassa
    FREEKASSA_ENABLED: bool = False
    FREEKASSA_SHOP_ID: int | None = None
    FREEKASSA_API_KEY: str | None = None
    FREEKASSA_SECRET_WORD_1: str | None = None  # Для формы оплаты
    FREEKASSA_SECRET_WORD_2: str | None = None  # Для webhook
    FREEKASSA_DISPLAY_NAME: str = 'Freekassa'
    FREEKASSA_CURRENCY: str = 'RUB'
    FREEKASSA_MIN_AMOUNT_KOPEKS: int = 10000  # 100 руб
    FREEKASSA_MAX_AMOUNT_KOPEKS: int = 100000000  # 1 000 000 руб
    FREEKASSA_PAYMENT_TIMEOUT_SECONDS: int = 3600
    FREEKASSA_WEBHOOK_PATH: str = '/freekassa-webhook'
    FREEKASSA_WEBHOOK_HOST: str = '0.0.0.0'
    FREEKASSA_WEBHOOK_PORT: int = 8088
    # Способ оплаты: None = форма выбора, 42 = обычный СБП, 44 = NSPK СБП
    FREEKASSA_PAYMENT_SYSTEM_ID: int | None = None
    # Использовать API для создания заказов (нужно для NSPK СБП)
    FREEKASSA_USE_API: bool = False
    # Публичный IP сервера для Freekassa API (если не задан - определяется автоматически)
    SERVER_PUBLIC_IP: str | None = None
    # Раздельные методы оплаты Freekassa (отображаются как отдельные кнопки)
    FREEKASSA_SBP_ENABLED: bool = False  # СБП (QR код) — i=44
    FREEKASSA_SBP_DISPLAY_NAME: str = 'СБП (QR код)'
    FREEKASSA_CARD_ENABLED: bool = False  # Карты РФ — i=36
    FREEKASSA_CARD_DISPLAY_NAME: str = 'Карта РФ'

    # KassaAI (api.fk.life) - отдельная платёжка
    KASSA_AI_ENABLED: bool = False
    KASSA_AI_SHOP_ID: int | None = None
    KASSA_AI_API_KEY: str | None = None
    KASSA_AI_SECRET_WORD_2: str | None = None  # Для webhook
    KASSA_AI_DISPLAY_NAME: str = 'KassaAI'
    KASSA_AI_CURRENCY: str = 'RUB'
    KASSA_AI_MIN_AMOUNT_KOPEKS: int = 10000  # 100 руб
    KASSA_AI_MAX_AMOUNT_KOPEKS: int = 100000000  # 1 000 000 руб
    KASSA_AI_WEBHOOK_PATH: str = '/kassa-ai-webhook'
    KASSA_AI_WEBHOOK_HOST: str = '0.0.0.0'
    KASSA_AI_WEBHOOK_PORT: int = 8089
    # Способ оплаты: 44 = СБП (QR код), 36 = Карты РФ, 43 = SberPay
    KASSA_AI_PAYMENT_SYSTEM_ID: int = 44
    # Раздельные методы оплаты KassaAI (отображаются как отдельные кнопки)
    KASSA_AI_SBP_ENABLED: bool = False  # СБП — payment_system_id=44
    KASSA_AI_SBP_DISPLAY_NAME: str = 'СБП (KassaAI)'
    KASSA_AI_CARD_ENABLED: bool = False  # Карты РФ — payment_system_id=36
    KASSA_AI_CARD_DISPLAY_NAME: str = 'Карта (KassaAI)'
    KASSA_AI_SBERPAY_ENABLED: bool = False  # SberPay — payment_system_id=43
    KASSA_AI_SBERPAY_DISPLAY_NAME: str = 'SberPay (KassaAI)'

    # ── Yandex Metrika offline conversions (server → mc.yandex.ru/collect) ──
    YANDEX_OFFLINE_CONV_ENABLED: bool = False
    YANDEX_OFFLINE_CONV_COUNTER_ID: str = ''
    YANDEX_OFFLINE_CONV_MEASUREMENT_SECRET: str = ''
    YANDEX_OFFLINE_CONV_START_PREFIX: str = 'utm_ya_'
    YANDEX_OFFLINE_CONV_DL: str = ''
    YANDEX_OFFLINE_CONV_DT: str = ''
    YANDEX_OFFLINE_CONV_CURRENCY: str = 'RUB'
    # Offline Conversions API (mc.yandex.ru via OAuth, yclid-keyed)
    YANDEX_OFFLINE_CONV_OAUTH_TOKEN: str = ''
    YANDEX_OFFLINE_CONV_PURCHASE_GOAL_ID: str = ''

    # ── S2S Postback (server-to-server affiliate notifications) ──
    S2S_POSTBACK_ENABLED: bool = False
    S2S_POSTBACK_REGISTRATION_URL: str = ''
    S2S_POSTBACK_TRIAL_URL: str = ''
    S2S_POSTBACK_PURCHASE_URL: str = ''

    # RioPay (api.riopay.online) v2.0.1
    RIOPAY_ENABLED: bool = False
    RIOPAY_API_TOKEN: str | None = None  # x-api-token header
    RIOPAY_WEBHOOK_SECRET: str | None = None  # HMAC-SHA512 ключ для вебхуков (по умолчанию = API_TOKEN)
    RIOPAY_DISPLAY_NAME: str = 'RioPay'
    RIOPAY_CURRENCY: str = 'RUB'
    RIOPAY_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    RIOPAY_MAX_AMOUNT_KOPEKS: int = 100000000  # 1 000 000₽
    RIOPAY_WEBHOOK_PATH: str = '/riopay-webhook'
    RIOPAY_SUCCESS_URL: str | None = None
    RIOPAY_FAIL_URL: str | None = None

    # SeverPay (severpay.io)
    SEVERPAY_ENABLED: bool = False
    SEVERPAY_MID: int | None = None  # Merchant ID
    SEVERPAY_TOKEN: str | None = None  # Secret token for HMAC-SHA256
    SEVERPAY_DISPLAY_NAME: str = 'SeverPay'
    SEVERPAY_CURRENCY: str = 'RUB'
    SEVERPAY_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    SEVERPAY_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    SEVERPAY_WEBHOOK_PATH: str = '/severpay-webhook'
    SEVERPAY_RETURN_URL: str | None = None
    SEVERPAY_LIFETIME: int = 1440  # minutes, 30-4320

    # Apple In-App Purchase
    APPLE_IAP_ENABLED: bool = False
    APPLE_IAP_KEY_ID: str | None = None
    APPLE_IAP_ISSUER_ID: str | None = None
    APPLE_IAP_BUNDLE_ID: str = 'com.app.client'
    APPLE_IAP_APP_APPLE_ID: int | None = None
    APPLE_IAP_PRIVATE_KEY: str | None = None  # .p8 key contents (PEM)
    APPLE_IAP_PRIVATE_KEY_PATH: str | None = None  # Alternative: path to .p8 file
    APPLE_IAP_ENVIRONMENT: str = 'Production'  # 'Sandbox' or 'Production'
    APPLE_IAP_WEBHOOK_PATH: str = '/apple-iap-webhook'
    APPLE_IAP_ROOT_CERTS_PATHS: str = ''  # Comma-separated Apple root certificate files for SignedDataVerifier
    APPLE_IAP_ENABLE_ONLINE_CERT_CHECKS: bool = True
    APPLE_IAP_ALLOW_SANDBOX_ON_PRODUCTION: bool = False
    APPLE_IAP_PURCHASE_RATE_LIMIT_PER_MINUTE: int = 10
    APPLE_IAP_PURCHASE_FAILURE_LIMIT_PER_HOUR: int = 20
    APPLE_IAP_RATE_LIMIT_FAIL_OPEN: bool = False
    APPLE_IAP_PRODUCTS: str = (
        '{"com.app.client.topup.100":10000,"com.app.client.topup.300":30000,"com.app.client.topup.500":50000}'
    )

    # RollyPay (rollypay.io)
    ROLLYPAY_ENABLED: bool = False
    ROLLYPAY_API_KEY: str | None = None  # X-API-Key header
    ROLLYPAY_SIGNING_SECRET: str | None = None  # HMAC webhook verification
    ROLLYPAY_DISPLAY_NAME: str = 'RollyPay'
    ROLLYPAY_CURRENCY: str = 'RUB'
    ROLLYPAY_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    ROLLYPAY_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    ROLLYPAY_WEBHOOK_PATH: str = '/rollypay-webhook'
    ROLLYPAY_RETURN_URL: str | None = None

    # Overpay (pay.overpay.io)
    OVERPAY_ENABLED: bool = False
    OVERPAY_API_URL: str = 'https://api.overpay.io'
    OVERPAY_USERNAME: str | None = None
    OVERPAY_PASSWORD: str | None = None
    OVERPAY_PROJECT_ID: str | None = None
    OVERPAY_P12_PATH: str | None = None
    OVERPAY_P12_PASSPHRASE: str | None = None
    OVERPAY_DISPLAY_NAME: str = 'Overpay'
    OVERPAY_CURRENCY: str = 'RUB'
    OVERPAY_MIN_AMOUNT_KOPEKS: int = 10000
    OVERPAY_MAX_AMOUNT_KOPEKS: int = 10000000
    OVERPAY_WEBHOOK_PATH: str = '/overpay-webhook'
    OVERPAY_RETURN_URL: str | None = None
    OVERPAY_LIFETIME_MINUTES: int = 1440
    OVERPAY_PAYMENT_METHODS: str = 'card,fps'
    OVERPAY_SBP_TERMINAL_ID: str | None = None
    OVERPAY_CARD_TERMINAL_ID: str | None = None
    OVERPAY_INT_TERMINAL_ID: str | None = None
    OVERPAY_SBP_DIRECT_QR: bool = False
    OVERPAY_INT_ENABLED: bool = False
    OVERPAY_INT_MIN_EUR: float = 5.0
    OVERPAY_RUB_PER_EUR: float = 0.0
    OVERPAY_SERVER_IP: str | None = None

    # AuraPay (aurapay.tech)
    AURAPAY_ENABLED: bool = False
    AURAPAY_API_KEY: str | None = None  # X-ApiKey header
    AURAPAY_SHOP_ID: str | None = None  # X-ShopId header (UUID)
    AURAPAY_SECRET_KEY: str | None = None  # Secret key #2 for webhook HMAC
    AURAPAY_DISPLAY_NAME: str = 'AuraPay'
    AURAPAY_CURRENCY: str = 'RUB'
    AURAPAY_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    AURAPAY_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    AURAPAY_WEBHOOK_PATH: str = '/aurapay-webhook'
    AURAPAY_RETURN_URL: str | None = None
    AURAPAY_PAYMENT_LIFETIME_MINUTES: int = 60
    AURAPAY_SBP_ENABLED: bool = False
    AURAPAY_SBP_DISPLAY_NAME: str = 'СБП (AuraPay)'
    AURAPAY_CARD_ENABLED: bool = False
    AURAPAY_CARD_DISPLAY_NAME: str = 'Карта (AuraPay)'

    # Antilopay (lk.antilopay.com)
    ANTILOPAY_ENABLED: bool = False
    ANTILOPAY_SECRET_ID: str | None = None
    ANTILOPAY_PRIVATE_KEY: str | None = None
    ANTILOPAY_PUBLIC_KEY: str | None = None
    ANTILOPAY_PROJECT_ID: str | None = None
    ANTILOPAY_DISPLAY_NAME: str = 'Antilopay'
    ANTILOPAY_PRODUCT_NAME: str = 'VPN подписка'
    ANTILOPAY_PRODUCT_TYPE: str = 'services'
    ANTILOPAY_CURRENCY: str = 'RUB'
    ANTILOPAY_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    ANTILOPAY_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    ANTILOPAY_WEBHOOK_PATH: str = '/antilopay-webhook'
    ANTILOPAY_RETURN_URL: str | None = None
    ANTILOPAY_PAYMENT_LIFETIME_MINUTES: int = 60
    ANTILOPAY_SBP_ENABLED: bool = False
    ANTILOPAY_SBP_DISPLAY_NAME: str = 'СБП (Antilopay)'
    ANTILOPAY_CARD_ENABLED: bool = False
    ANTILOPAY_CARD_DISPLAY_NAME: str = 'Карта (Antilopay)'
    # Antilopay требует подтвердить владение сайтом одним из двух способов:
    #   (1) META-тегом `<meta name="apay-tag" content="...">` в <head> главной страницы;
    #   (2) файлом `apay-meta-file.txt` в корне сайта.
    # Кабинет автоматически отрендерит meta-тег и отдаст текстовый файл, если
    # сюда положить выданное Antilopay значение (см. lk.antilopay.com → Проект →
    # Верификация). Пустая строка/None — фича отключена.
    ANTILOPAY_APAY_VERIFICATION_TAG: str | None = None

    ANTILOPAY_SBERPAY_ENABLED: bool = False
    ANTILOPAY_SBERPAY_DISPLAY_NAME: str = 'SberPay (Antilopay)'

    # Jupiter (FPGate P2P v2.1, app.juppiter.tech)
    JUPITER_ENABLED: bool = False
    JUPITER_TOKEN: str | None = None
    JUPITER_SECRET: str | None = None
    JUPITER_BASE_URL: str = 'https://app.juppiter.tech'
    JUPITER_METHOD_ID: str | None = None
    JUPITER_METHOD_DESCRIPTION: str = 'SBP'
    JUPITER_DISPLAY_NAME: str = 'Jupiter'
    JUPITER_CURRENCY: str = 'RUB'
    JUPITER_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    JUPITER_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    JUPITER_WEBHOOK_PATH: str = '/jupiter-webhook'
    JUPITER_RETURN_URL: str | None = None
    JUPITER_PAYMENT_LIFETIME_MINUTES: int = 60
    JUPITER_FALLBACK_EMAIL: str = 'user@vpn.bot'
    JUPITER_FALLBACK_PHONE: str = '0000000000'
    JUPITER_FALLBACK_NAME: str = 'User'
    JUPITER_SBP_ENABLED: bool = False
    JUPITER_SBP_DISPLAY_NAME: str = 'СБП (Jupiter)'

    # Donut (Donut P2P, gw.donut.business)
    DONUT_ENABLED: bool = False
    DONUT_TOKEN: str | None = None
    DONUT_SECRET: str | None = None
    DONUT_BASE_URL: str = 'https://gw.donut.business'
    DONUT_METHOD_ID: str | None = None
    DONUT_DISPLAY_NAME: str = 'Donut'
    DONUT_CURRENCY: str = 'RUB'
    DONUT_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    DONUT_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    DONUT_WEBHOOK_PATH: str = '/donut-webhook'
    DONUT_RETURN_URL: str | None = None
    DONUT_PAYMENT_LIFETIME_MINUTES: int = 60
    # Sub-методы Donut (description в PayIn запросе)
    DONUT_CARD_ENABLED: bool = False
    DONUT_CARD_DISPLAY_NAME: str = 'Карта (Donut)'
    DONUT_SBP_ENABLED: bool = False
    DONUT_SBP_DISPLAY_NAME: str = 'СБП (Donut)'
    DONUT_SBP_QR_ENABLED: bool = False
    DONUT_SBP_QR_DISPLAY_NAME: str = 'СБП QR (Donut)'

    # cisPay (H2H merchant API, api.cispay.app)
    CISPAY_RECURRENT_ENABLED: bool = False
    CISPAY_ENABLED: bool = False
    CISPAY_SHOP_ID: str | None = None  # X-Shop-ID — UUID магазина
    CISPAY_API_KEY: str | None = None  # X-Api-Key — секретный ключ (cis_sec_...)
    CISPAY_BASE_URL: str = 'https://api.cispay.app'
    CISPAY_DISPLAY_NAME: str = 'CisPay'
    CISPAY_CURRENCY: str = 'RUB'
    CISPAY_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    CISPAY_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    CISPAY_WEBHOOK_PATH: str = '/cispay-webhook'
    # Legacy setting retained for compatibility; expiration comes from provider response.
    CISPAY_PAYMENT_LIFETIME_MINUTES: int = 30
    # Sub-методы cisPay (payment_method в запросе создания платежа)
    CISPAY_CARD_ENABLED: bool = False
    CISPAY_CARD_DISPLAY_NAME: str = 'Карта (CisPay)'
    CISPAY_SBP_ENABLED: bool = False
    CISPAY_SBP_DISPLAY_NAME: str = 'СБП (CisPay)'
    CISPAY_CRYPTO_ENABLED: bool = False
    CISPAY_CRYPTO_DISPLAY_NAME: str = 'Криптовалюта (CisPay)'

    # Cashera (api.cashera.cash, server-to-server; расчёты мерчанту в USDT, приём — только RUB)
    CASHERA_ENABLED: bool = False
    CASHERA_API_KEY: str | None = None  # X-Api-Key — публичный ключ (pk_...)
    CASHERA_API_SECRET: str | None = None  # секрет (sk_...) — сверяется с X-Secret вебхука
    CASHERA_BASE_URL: str = 'https://api.cashera.cash/api/v1'
    CASHERA_DISPLAY_NAME: str = 'Cashera'
    # Коды методов через запятую: sbp, card, mastercard, crypto, cryptobot. Набор должен
    # совпадать с «Методами приёма» в кабинете Cashera — выключенный там метод даст 422.
    CASHERA_ACTIVE_METHODS: str = 'sbp,card'
    # Методы кнопками прямо на экране способов пополнения (иначе — одна кнопка и выбор внутри)
    CASHERA_INLINE_METHODS: bool = False
    # Свой экран оплаты (H2H): QR СБП / реквизиты прямо в боте и кабинете вместо перехода
    # на страницу Cashera. Только для sbp, card и crypto; остальные методы — всегда ссылкой.
    CASHERA_H2H_ENABLED: bool = False
    # Автопродление подписки через подписки Cashera (sbp_recurring: клиент один раз
    # подтверждает, дальше Cashera списывает сама). Метод sbp_recurring должен быть
    # подключён к мерчанту в кабинете Cashera.
    CASHERA_RECURRENT_ENABLED: bool = False
    CASHERA_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽ — минимум Cashera для карт
    CASHERA_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    CASHERA_WEBHOOK_PATH: str = '/cashera-webhook'
    CASHERA_RETURN_URL: str | None = None
    CASHERA_FAILED_URL: str | None = None

    # TabPay (tabpay.org, СБП и карты с 3-D Secure)
    TABPAY_ENABLED: bool = False
    # X-Api-Key магазина (tp_...). Показывается в кабинете один раз, перевыпуск отзывает старый.
    TABPAY_API_KEY: str | None = None
    # «Секрет подписи» из вкладки Webhook — ключ HMAC для X-Signature-V2.
    TABPAY_WEBHOOK_SECRET: str | None = None
    TABPAY_BASE_URL: str = 'https://tabpay.org/api'
    TABPAY_DISPLAY_NAME: str = 'TabPay'
    TABPAY_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    TABPAY_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    TABPAY_WEBHOOK_PATH: str = '/tabpay-webhook'
    # Окно свежести X-Timestamp: защищает от переигрывания перехваченного вебхука.
    # Требует синхронных часов на сервере (NTP), иначе свежие вебхуки не пройдут.
    TABPAY_WEBHOOK_MAX_AGE_SECONDS: int = 300
    # Sub-методы TabPay (поле method в запросе создания платежа)
    TABPAY_CARD_ENABLED: bool = False
    TABPAY_CARD_DISPLAY_NAME: str = 'Карта (TabPay)'
    TABPAY_SBP_ENABLED: bool = False
    TABPAY_SBP_DISPLAY_NAME: str = 'СБП (TabPay)'

    # ParityPay (api.paritypay.net, v2)
    PARITYPAY_ENABLED: bool = False
    PARITYPAY_SHOP_ID: str | None = None  # X-ShopId — UUID кассы
    PARITYPAY_SECRET_KEY: str | None = None  # X-SecretKey — секретный ключ №1, запросы к API
    # Секретный ключ №2 — только для проверки подписи HTTP-уведомлений (X-SIGNATURE).
    # Отдельный от ключа запросов: утечка одного не даёт подделать другое.
    PARITYPAY_CALLBACK_SECRET: str | None = None
    PARITYPAY_BASE_URL: str = 'https://api.paritypay.net'
    PARITYPAY_DISPLAY_NAME: str = 'ParityPay'
    PARITYPAY_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    PARITYPAY_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    PARITYPAY_WEBHOOK_PATH: str = '/paritypay-webhook'
    # Время жизни счёта в минутах, поле expire; у провайдера по умолчанию 60
    PARITYPAY_INVOICE_LIFETIME_MINUTES: int = 60

    # Lolzteam Market Invoice API (prod-api.lzt.market/invoice)
    LOLZTEAM_ENABLED: bool = False
    # OAuth/API Bearer-токен с правами (scope) invoice
    LOLZTEAM_API_TOKEN: str | None = None
    # ID мерчанта из кабинета lzt.market/merchants
    LOLZTEAM_MERCHANT_ID: str | None = None
    # Секретный ключ мерчанта (проверка заголовка x-secret-key в вебхуке)
    LOLZTEAM_SECRET_KEY: str | None = None
    LOLZTEAM_BASE_URL: str = 'https://prod-api.lzt.market'
    # Валюта счёта в LZT API (rub, usd, eur, uah, kzt, byn, gbp, cny и др.)
    LOLZTEAM_CURRENCY: str = 'rub'
    LOLZTEAM_DISPLAY_NAME: str = 'Lolzteam'
    LOLZTEAM_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    LOLZTEAM_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    # Время жизни счёта в секундах (по API LZT от 300 до 43200)
    LOLZTEAM_INVOICE_LIFETIME: int = 3600
    LOLZTEAM_RETURN_URL: str | None = None
    LOLZTEAM_WEBHOOK_PATH: str = '/lolzteam-webhook'
    # Опциональный явный URL вебхука (если не задан, собирается из WEBHOOK_URL + LOLZTEAM_WEBHOOK_PATH)
    LOLZTEAM_WEBHOOK_URL: str | None = None
    LOLZTEAM_IS_TEST: bool = False
    # Sub-методы ParityPay (поле service при создании счёта)
    PARITYPAY_CARD_ENABLED: bool = False
    PARITYPAY_CARD_DISPLAY_NAME: str = 'Карта (ParityPay)'
    PARITYPAY_SBP_ENABLED: bool = False
    PARITYPAY_SBP_DISPLAY_NAME: str = 'СБП (ParityPay)'

    # Lava (Lava Business API, api.lava.ru)
    LAVA_ENABLED: bool = False
    LAVA_BASE_URL: str = 'https://api.lava.ru'
    LAVA_SHOP_ID: str | None = None  # UUID проекта
    LAVA_SECRET_KEY: str | None = None  # secret_key — для подписи запросов
    LAVA_WEBHOOK_SECRET: str | None = None  # secret_key_2 — для проверки подписи webhook
    LAVA_DISPLAY_NAME: str = 'Lava'
    LAVA_CURRENCY: str = 'RUB'
    LAVA_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    LAVA_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    LAVA_WEBHOOK_PATH: str = '/lava-webhook'
    LAVA_RETURN_URL: str | None = None
    LAVA_PAYMENT_LIFETIME_MINUTES: int = 60  # макс 7200 минут (5 дней)
    # Sub-методы Lava (фильтр через includeService/excludeService на стороне Lava)
    LAVA_CARD_ENABLED: bool = False
    LAVA_CARD_DISPLAY_NAME: str = 'Карта (Lava)'
    LAVA_SBP_ENABLED: bool = False
    LAVA_SBP_DISPLAY_NAME: str = 'СБП (Lava)'

    # Рекуррентные подписки Lava. Подписка оформляется на ПРОДУКТ из кабинета Lava
    # (цена и период заданы там), поэтому тарифу нужно проставить lava_product_id.
    LAVA_RECURRENT_ENABLED: bool = False

    # Etoplatezhi (paymentpage.etoplatezhi.ru)
    ETOPLATEZHI_ENABLED: bool = False
    ETOPLATEZHI_PROJECT_ID: int | None = None
    ETOPLATEZHI_SECRET_KEY: str | None = None
    ETOPLATEZHI_DISPLAY_NAME: str = 'Etoplatezhi'
    ETOPLATEZHI_CURRENCY: str = 'RUB'
    ETOPLATEZHI_MIN_AMOUNT_KOPEKS: int = 10000  # 100₽
    ETOPLATEZHI_MAX_AMOUNT_KOPEKS: int = 10000000  # 100 000₽
    ETOPLATEZHI_WEBHOOK_PATH: str = '/etoplatezhi-webhook'
    ETOPLATEZHI_RETURN_URL: str | None = None
    ETOPLATEZHI_PAYMENT_LIFETIME_MINUTES: int = 60
    ETOPLATEZHI_SBP_ENABLED: bool = False
    ETOPLATEZHI_SBP_DISPLAY_NAME: str = 'СБП (Etoplatezhi)'
    ETOPLATEZHI_CARD_ENABLED: bool = False
    ETOPLATEZHI_CARD_DISPLAY_NAME: str = 'Карта (Etoplatezhi)'

    MAIN_MENU_MODE: str = 'default'  # 'default' | 'cabinet'
    # Rich-меню (Bot API 10.1): заголовки, таблица подписок, details-блоки, tg-time.
    # Требует telegram-bot-api с Bot API 10.1+; при недоступности бот сам откатывается
    # на классический рендер до рестарта. В rich-режиме главное меню идёт без логотипа.
    MAIN_MENU_RICH_ENABLED: bool = True
    # Эффект сообщения при отправке rich-меню (только личные чаты). Известные id:
    # 🎉 5046509860389126442, ❤️ 5044134455711629726, 🔥 5104841245755180586,
    # 👍 5107584321108051014, 👎 5104858069142078462, 💩 5046589136895476101.
    # Пусто — без эффекта. При отказе сервера эффект отключается сам до рестарта.
    MAIN_MENU_RICH_EFFECT_ID: str = '5046509860389126442'
    # Сворачивать таблицу подписок в раскрываемый details-блок, когда у юзера
    # больше одной подписки (мультитариф) — меню компактнее.
    MAIN_MENU_RICH_SUBSCRIPTIONS_COLLAPSIBLE: bool = True
    # Bot API 10.3: кнопки живут внутри полотна rich-сообщения (<tg-button-row>),
    # а не отдельной клавиатурой под ним. Клавиатура при этом не дублируется.
    MAIN_MENU_RICH_INLINE_BUTTONS: bool = False
    # Живое меню: фон перерисовывает последнее rich-меню пользователя, когда меняются
    # трафик (из панели), статус, лимит устройств или баланс. Раз в 15 мин, при нагрузке реже (до 360).
    MAIN_MENU_LIVE_ENABLED: bool = False
    # Пользовательские уведомления rich-сообщением. Действует только при
    # включённом rich-меню: иначе сервер про rich может не знать вовсе.
    USER_NOTIFICATIONS_RICH_ENABLED: bool = True
    # Публичный HTTPS-URL картинки-логотипа в шапке rich-меню. Пусто — авто-режим:
    # при заданном WEBHOOK_URL и существующем LOGO_FILE логотип отдаётся своим
    # эндпоинтом {origin WEBHOOK_URL}/cabinet/branding/bot-logo. Если Telegram не
    # сможет скачать картинку, меню продолжит отправляться без логотипа до рестарта.
    # `none` (а также off/no/false/disabled/-) — rich-меню БЕЗ логотипа: пустая
    # строка занята под авто-режим, поэтому при своём LOGO_FILE шапку иначе не убрать.
    MAIN_MENU_RICH_LOGO_URL: str = ''

    # Лог действий пользователя (нажатия кнопок в боте + мутационные запросы в
    # кабинете) в button_click_logs — источник таймлайна «Активность» в карточке
    # юзера админ-кабинета.
    USER_ACTION_LOG_ENABLED: bool = True
    # Сколько дней хранить записи логов действий (0 = не чистить).
    USER_ACTION_LOG_RETENTION_DAYS: int = 90
    # Стиль кнопок Cabinet: primary (синий), success (зелёный), danger (красный), '' (по умолчанию для каждой секции)
    CABINET_BUTTON_STYLE: str = ''
    CONNECT_BUTTON_MODE: str = 'miniapp_subscription'
    # Trusted alternate subscription origins: Label|https://mirror.example;Label2|https://other.example
    SUBSCRIPTION_MIRROR_LINKS: str = ''
    MINIAPP_CUSTOM_URL: str = ''
    MINIAPP_STATIC_PATH: str = 'miniapp'
    # Короткое имя Telegram Mini App (BotFather → /newapp), напр. 'cabinet'.
    # Нужно только для диплинков t.me/<bot>/<app>?startapp=… которые открывают
    # кабинет из ГРУППОВЫХ чатов (web_app-кнопки в группах не работают). В личке
    # достаточно MINIAPP_CUSTOM_URL. Пусто → в группах кнопка кабинета не строится.
    MINIAPP_APP_SHORT_NAME: str = ''

    # Нижняя кнопка «Меню» в Telegram → открытие веб-кабинета (WebApp).
    # Бот при этом продолжает работать через обычные сообщения/кнопки. При
    # выключенной опции существующая кнопка меню не трогается.
    MENU_BUTTON_WEBAPP_ENABLED: bool = False
    MENU_BUTTON_WEBAPP_TEXT: str = 'Кабинет'
    MENU_BUTTON_WEBAPP_URL: str = ''  # пусто → берётся MINIAPP_CUSTOM_URL

    # Media upload settings (news article images/videos)
    MEDIA_UPLOAD_DIR: str = './uploads'
    MEDIA_MAX_IMAGE_SIZE_MB: int = 10
    MEDIA_MAX_VIDEO_SIZE_MB: int = 50
    MEDIA_IMAGE_MAX_DIMENSION: int = 2048
    MEDIA_JPEG_QUALITY: int = 85
    MINIAPP_PURCHASE_URL: str = ''
    MINIAPP_SERVICE_NAME_EN: str = 'Bedolaga VPN'
    MINIAPP_SERVICE_NAME_RU: str = 'Bedolaga VPN'
    MINIAPP_SERVICE_DESCRIPTION_EN: str = 'Secure & Fast Connection'
    MINIAPP_SERVICE_DESCRIPTION_RU: str = 'Безопасное и быстрое подключение'
    CONNECT_BUTTON_HAPP_DOWNLOAD_ENABLED: bool = False
    HAPP_CRYPTOLINK_REDIRECT_TEMPLATE: str | None = None
    # Remnawave 2.8.0 удалил /api/system/tools/happ/encrypt — недостающие crypt-ссылки
    # генерируются локально (RSA публичным ключом Happ, как на subpage панели ->
    # happ://crypt4/...). Выключатель на случай ротации ключа Happ: тогда до обновления
    # бота ссылки поедут через панель/внешний API.
    HAPP_CRYPTOLINK_LOCAL_ENCRYPTION_ENABLED: bool = True
    # Запасной путь — официальный Happ API (crypto.happ.su -> happ://crypt5/...).
    # Выключатель на случай проблем с внешним сервисом.
    HAPP_CRYPTOLINK_API_FALLBACK_ENABLED: bool = True
    HAPP_DOWNLOAD_LINK_IOS: str | None = None
    HAPP_DOWNLOAD_LINK_ANDROID: str | None = None
    HAPP_DOWNLOAD_LINK_MACOS: str | None = None
    HAPP_DOWNLOAD_LINK_WINDOWS: str | None = None
    HAPP_DOWNLOAD_LINK_PC: str | None = None
    # У INCY есть свой формат шифрованных ссылок (incy://crypt1/...) — без него ссылка
    # подписки уезжает в открытом виде, в отличие от happ-cryptolink. Выключатель на
    # случай ротации ключа INCY: тогда кнопки вернутся к обычным incy://import/...
    INCY_CRYPTOLINK_ENABLED: bool = True
    # Необязательное имя провайдера внутри зашифрованной ссылки (поле "n"): INCY
    # показывает его пользователю при добавлении подписки.
    INCY_CRYPTOLINK_PROVIDER_NAME: str | None = None
    HIDE_SUBSCRIPTION_LINK: bool = False
    ENABLE_LOGO_MODE: bool = True
    LOGO_FILE: str = 'vpn_logo.png'
    SKIP_RULES_ACCEPT: bool = False
    SKIP_REFERRAL_CODE: bool = False

    DEFAULT_LANGUAGE: str = 'ru'
    AVAILABLE_LANGUAGES: str = 'ru,en,ua,zh,fa'
    LANGUAGE_SELECTION_ENABLED: bool = True

    PRIVACY_POLICY_DISPLAY_MODE: str = 'both'
    PUBLIC_OFFER_DISPLAY_MODE: str = 'both'
    RECURRENT_PAYMENTS_DISPLAY_MODE: str = 'both'
    SERVICE_RULES_DISPLAY_MODE: str = 'both'
    FAQ_DISPLAY_MODE: str = 'both'

    # Округление цен при отображении (≤50 коп вниз, >50 коп вверх)
    PRICE_ROUNDING_ENABLED: bool = True

    LOG_LEVEL: str = 'INFO'
    LOG_FILE: str = 'logs/bot.log'
    LOG_COLORS: bool = True  # ANSI-цвета в консоли (false для plain-text вывода)

    # === Log Rotation Settings ===
    LOG_ROTATION_ENABLED: bool = False  # По умолчанию старое поведение
    LOG_ROTATION_TIME: str = '00:00'  # Время ротации (HH:MM)
    LOG_ROTATION_KEEP_DAYS: int = 7  # Хранить архивы N дней
    LOG_ROTATION_COMPRESS: bool = True  # Сжимать архивы gzip
    LOG_ROTATION_SEND_TO_TELEGRAM: bool = False  # Отправлять в канал
    LOG_ROTATION_CHAT_ID: str | None = None  # Канал для логов (или BACKUP_SEND_CHAT_ID)
    LOG_ROTATION_TOPIC_ID: int | None = None  # Топик в канале

    # Пути к лог-файлам (при LOG_ROTATION_ENABLED=true)
    LOG_DIR: str = 'logs'
    LOG_INFO_FILE: str = 'info.log'
    LOG_WARNING_FILE: str = 'warning.log'
    LOG_ERROR_FILE: str = 'error.log'
    LOG_PAYMENTS_FILE: str = 'payments.log'

    # === Ban Notification Messages ===

    # Сообщение о блокировке за превышение лимита устройств
    # Переменные: {ip_count}, {limit}, {ban_minutes}, {node_info}
    BAN_MSG_PUNISHMENT: str = (
        '🚫 <b>АККАУНТ ЗАБЛОКИРОВАН</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '❌ <b>Причина:</b> Превышен лимит устройств\n'
        '{node_info}\n'
        '📊 <b>Детали нарушения:</b>\n'
        '├ 📱 Устройств подключено: <b>{ip_count}</b>\n'
        '├ 📋 Разрешено по тарифу: <b>{limit}</b>\n'
        '└ ⏱ Время блокировки: <b>{ban_minutes} мин</b>\n\n'
        '━━━━━━━━━━━━━━━━━━━━━\n'
        '💡 <b>Что делать:</b>\n'
        '1. Отключите лишние устройства от VPN\n'
        '2. Дождитесь окончания блокировки\n'
        '3. Подключитесь заново\n\n'
        '🔄 Доступ восстановится автоматически'
    )

    BAN_MSG_REVOKE: str = (
        '🔑 <b>КЛЮЧИ ДОСТУПА ОБНОВЛЕНЫ</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '❌ <b>Причина:</b> Превышен лимит устройств\n'
        '{node_info}\n'
        '📊 <b>Детали нарушения:</b>\n'
        '├ 📱 Устройств подключено: <b>{ip_count}</b>\n'
        '└ 📋 Разрешено по тарифу: <b>{limit}</b>\n\n'
        'Отключите лишние устройства и заново получите актуальный ключ подключения в боте.'
    )

    # Сообщение о разблокировке
    BAN_MSG_ENABLED: str = (
        '✅ <b>АККАУНТ РАЗБЛОКИРОВАН</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '🎉 Ваш аккаунт успешно разблокирован!\n\n'
        'Теперь вы можете снова пользоваться VPN.\n\n'
        '━━━━━━━━━━━━━━━━━━━━━\n'
        '⚠️ <b>Рекомендации:</b>\n'
        '• Следите за количеством устройств\n'
        '• Отключайте VPN когда не используете\n'
        '• Не превышайте лимит по тарифу'
    )

    # Сообщение о блокировке за WiFi
    # Переменные: {ban_minutes}, {network_info}, {node_info}
    BAN_MSG_WIFI: str = (
        '🚫 <b>АККАУНТ ЗАБЛОКИРОВАН</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '❌ <b>Причина:</b> Использование WiFi сети\n'
        '{node_info}\n'
        '📊 <b>Детали:</b>\n'
        '├ 📶 Тип подключения: <b>WiFi</b>\n'
        '{network_info}'
        '└ ⏱ Время блокировки: <b>{ban_minutes} мин</b>\n\n'
        '━━━━━━━━━━━━━━━━━━━━━\n'
        '💡 <b>Что делать:</b>\n'
        '1. Отключитесь от WiFi\n'
        '2. Используйте мобильный интернет\n'
        '3. Дождитесь окончания блокировки\n\n'
        '🔄 Доступ восстановится автоматически'
    )

    # Сообщение о блокировке за мобильную сеть
    # Переменные: {ban_minutes}, {network_info}, {node_info}
    BAN_MSG_MOBILE: str = (
        '🚫 <b>АККАУНТ ЗАБЛОКИРОВАН</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '❌ <b>Причина:</b> Использование мобильной сети\n'
        '{node_info}\n'
        '📊 <b>Детали:</b>\n'
        '├ 📱 Тип подключения: <b>Мобильная сеть</b>\n'
        '{network_info}'
        '└ ⏱ Время блокировки: <b>{ban_minutes} мин</b>\n\n'
        '━━━━━━━━━━━━━━━━━━━━━\n'
        '💡 <b>Что делать:</b>\n'
        '1. Подключитесь к WiFi\n'
        '2. Дождитесь окончания блокировки\n'
        '3. Используйте VPN только через WiFi\n\n'
        '🔄 Доступ восстановится автоматически'
    )

    # Сообщения о типизированных ручных банах BanHammer.
    # Переменные: {ban_minutes}, {reason}, {node_info}
    BAN_MSG_TORRENT: str = (
        '🚫 <b>АККАУНТ ЗАБЛОКИРОВАН</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '❌ <b>Причина:</b> Обнаружена torrent-активность\n'
        '{node_info}\n'
        '📝 <b>Детали:</b> {reason}\n'
        '⏱ <b>Время блокировки:</b> {ban_minutes} мин\n\n'
        '🔄 Доступ восстановится автоматически после окончания блокировки.'
    )
    BAN_MSG_HWID_LIMIT: str = (
        '🚫 <b>АККАУНТ ЗАБЛОКИРОВАН</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '❌ <b>Причина:</b> Превышен лимит устройств\n'
        '{node_info}\n'
        '📝 <b>Детали:</b> {reason}\n'
        '⏱ <b>Время блокировки:</b> {ban_minutes} мин\n\n'
        '🔄 Доступ восстановится автоматически после окончания блокировки.'
    )
    BAN_MSG_SUSPICIOUS_DESTINATION: str = (
        '🚫 <b>АККАУНТ ЗАБЛОКИРОВАН</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '❌ <b>Причина:</b> Подключение к запрещённому ресурсу\n'
        '{node_info}\n'
        '📝 <b>Детали:</b> {reason}\n'
        '⏱ <b>Время блокировки:</b> {ban_minutes} мин\n\n'
        '🔄 Доступ восстановится автоматически после окончания блокировки.'
    )
    BAN_MSG_TRAFFIC_LIMIT: str = (
        '🚫 <b>АККАУНТ ЗАБЛОКИРОВАН</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '❌ <b>Причина:</b> Превышен допустимый объём трафика\n'
        '{node_info}\n'
        '📝 <b>Детали:</b> {reason}\n'
        '⏱ <b>Время блокировки:</b> {ban_minutes} мин\n\n'
        '🔄 Доступ восстановится автоматически после окончания блокировки.'
    )
    BAN_MSG_MANUAL: str = (
        '🚫 <b>АККАУНТ ЗАБЛОКИРОВАН</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '❌ <b>Причина:</b> Нарушение правил сервиса\n'
        '{node_info}\n'
        '📝 <b>Детали:</b> {reason}\n'
        '⏱ <b>Время блокировки:</b> {ban_minutes} мин\n\n'
        '🔄 Доступ восстановится автоматически после окончания блокировки.'
    )

    # Сообщение-предупреждение
    # Переменные: {warning_message}
    BAN_MSG_WARNING: str = (
        '⚠️ <b>ПРЕДУПРЕЖДЕНИЕ</b>\n'
        '━━━━━━━━━━━━━━━━━━━━━\n\n'
        '{warning_message}\n\n'
        '━━━━━━━━━━━━━━━━━━━━━\n'
        '❗ При повторном нарушении аккаунт будет заблокирован'
    )

    DEBUG: bool = False
    WEBHOOK_URL: str | None = None
    WEBHOOK_PATH: str = '/webhook'
    WEBHOOK_SECRET_TOKEN: str | None = None
    WEBHOOK_IP: str | None = None  # IP адрес для setWebhook, чтобы Telegram не резолвил домен
    WEBHOOK_DROP_PENDING_UPDATES: bool = True
    WEBHOOK_MAX_QUEUE_SIZE: int = 1024
    WEBHOOK_WORKERS: int = 4
    WEBHOOK_ENQUEUE_TIMEOUT: float = 0.1
    WEBHOOK_WORKER_SHUTDOWN_TIMEOUT: float = 30.0
    BOT_RUN_MODE: str = 'polling'

    WEB_API_ENABLED: bool = False
    WEB_API_HOST: str = '0.0.0.0'
    WEB_API_PORT: int = 8080
    WEB_API_WORKERS: int = 1
    WEB_API_ALLOWED_ORIGINS: str = '*'
    WEB_API_DOCS_ENABLED: bool = False
    WEB_API_TITLE: str = 'Remnawave Bot Admin API'
    WEB_API_VERSION: str = '1.0.0'
    WEB_API_DEFAULT_TOKEN: str | None = None
    WEB_API_DEFAULT_TOKEN_NAME: str = 'Bootstrap Token'
    WEB_API_TOKEN_HASH_ALGORITHM: str = 'sha256'
    WEB_API_TOKEN_HMAC_SECRET: str | None = None
    WEB_API_REQUEST_LOGGING: bool = True
    # Потолок ОДНОЙ операции ручного пополнения через POST /users/{id}/deposit.
    # Эндпоинт рассчитан на автоматизацию (AI-агент поддержки), поэтому у него есть
    # предохранитель: агент, ошибшийся на два нуля, упрётся в лимит, а не подарит
    # человеку годовую подписку. 0 — без ограничения.
    WEB_API_MANUAL_DEPOSIT_MAX_KOPEKS: int = 1_000_000

    ENABLE_DEEP_LINKS: bool = True
    APP_CONFIG_CACHE_TTL: int = 3600

    VERSION_CHECK_ENABLED: bool = True
    VERSION_CHECK_REPO: str = 'fr1ngg/remnawave-bedolaga-telegram-bot'
    VERSION_CHECK_INTERVAL_HOURS: int = 1

    BACKUP_AUTO_ENABLED: bool = True
    BACKUP_INTERVAL_HOURS: int = 24
    BACKUP_TIME: str = '03:00'
    BACKUP_MAX_KEEP: int = 7
    BACKUP_COMPRESSION: bool = True
    BACKUP_INCLUDE_LOGS: bool = False
    BACKUP_LOCATION: str = '/app/data/backups'
    BACKUP_SEND_ENABLED: bool = False
    BACKUP_SEND_CHAT_ID: str | None = None
    BACKUP_SEND_TOPIC_ID: int | None = None
    BACKUP_ARCHIVE_PASSWORD: str | None = None

    # Cabinet (Personal Account) settings
    CABINET_ENABLED: bool = False
    CABINET_JWT_SECRET: str | None = None
    CABINET_ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    CABINET_REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    CABINET_ALLOWED_ORIGINS: str = ''
    CABINET_EMAIL_VERIFICATION_ENABLED: bool = True
    CABINET_EMAIL_VERIFICATION_EXPIRE_HOURS: int = 24
    CABINET_PASSWORD_RESET_EXPIRE_HOURS: int = 1
    CABINET_EMAIL_CHANGE_CODE_EXPIRE_MINUTES: int = 15  # Email change verification code expiration
    CABINET_EMAIL_AUTH_ENABLED: bool = True  # Enable email registration/login in cabinet
    # Регистрация по email с одного IP. Минутное окно ловит всплеск; часовое и суточное —
    # скрипт, который ждёт минуту и продолжает (волна одноразовых почт за триалами). 0 выключает окно.
    CABINET_EMAIL_REGISTER_LIMIT_PER_MINUTE: int = 5
    CABINET_EMAIL_REGISTER_LIMIT_PER_HOUR: int = 10
    CABINET_EMAIL_REGISTER_LIMIT_PER_DAY: int = 30
    # Повторная отправка письма подтверждения с экрана «Проверьте почту» (без входа).
    # Лимит по IP защищает от рассылки чужими руками, лимит по адресу — от заваливания
    # одного ящика письмами с разных адресов. 0 выключает окно.
    CABINET_EMAIL_RESEND_LIMIT_PER_MINUTE: int = 2
    CABINET_EMAIL_RESEND_LIMIT_PER_HOUR: int = 10
    CABINET_EMAIL_RESEND_PER_ADDRESS_PER_HOUR: int = 5
    # Согласие с офертой и политикой при ПЕРВОЙ авторизации в кабинете (для новых юзеров).
    # False — чекбоксы не показываются и ничего не требуется (прежнее поведение).
    # Гейт сам собой отключается, если ни оферта, ни политика не включены для веба:
    # требовать согласие с несуществующим документом бессмысленно.
    CABINET_REQUIRE_LEGAL_CONSENT: bool = True
    # True — чекбоксы показываются уже отмеченными (пользователю остаётся не снимать).
    # Юридически слабее явной галочки, поэтому по умолчанию выключено.
    CABINET_LEGAL_CONSENT_PRECHECKED: bool = False
    CABINET_URL: str = 'https://example.com/cabinet'  # Base URL for cabinet (used in verification emails)
    CABINET_TRUSTED_PROXIES: str = (
        ''  # Comma-separated IPs/CIDRs of trusted reverse proxies (e.g. '127.0.0.1,10.0.0.0/8')
    )

    # OAuth 2.0 provider settings for cabinet
    OAUTH_GOOGLE_CLIENT_ID: str = ''
    OAUTH_GOOGLE_CLIENT_SECRET: str = ''
    OAUTH_GOOGLE_ENABLED: bool = False

    OAUTH_YANDEX_CLIENT_ID: str = ''
    OAUTH_YANDEX_CLIENT_SECRET: str = ''
    OAUTH_YANDEX_ENABLED: bool = False

    OAUTH_DISCORD_CLIENT_ID: str = ''
    OAUTH_DISCORD_CLIENT_SECRET: str = ''
    OAUTH_DISCORD_ENABLED: bool = False

    OAUTH_VK_CLIENT_ID: str = ''
    OAUTH_VK_CLIENT_SECRET: str = ''
    OAUTH_VK_ENABLED: bool = False

    # SMTP settings for cabinet email
    SMTP_HOST: str | None = None
    SMTP_PORT: int = 587
    SMTP_USER: str | None = None
    SMTP_PASSWORD: str | None = None
    SMTP_FROM_EMAIL: str | None = None
    SMTP_FROM_NAME: str = 'VPN Service'
    # Куда должны падать ответы клиентов. Отправитель часто живёт на поддомене
    # без MX (noreply@mail.example.com у Resend/SES) — ответ на такое письмо
    # отбивается, и человек, нажавший «Ответить», уходит в никуда.
    SMTP_REPLY_TO: str = ''
    SMTP_USE_TLS: bool = True
    # Implicit TLS (SMTPS) — required for port 465. Auto-enabled when SMTP_PORT == 465.
    SMTP_USE_SSL: bool = False

    # Отписка от маркетинговых писем (winback, промопредложения, email-рассылки).
    # Gmail/Yahoo для bulk-отправителей требуют one-click unsubscribe (RFC 8058),
    # а жалобы «Спам» вместо отписки бьют по репутации домена.
    EMAIL_UNSUBSCRIBE_ENABLED: bool = True
    # Публичный URL эндпоинта отписки. Пусто → CABINET_URL + /api/cabinet/public/unsubscribe.
    # Задавать явно, если API кабинета проксируется не через /api.
    EMAIL_UNSUBSCRIBE_BASE_URL: str = ''
    # Необязательный mailto-вариант в List-Unsubscribe для клиентов без HTTP one-click.
    EMAIL_UNSUBSCRIBE_MAILTO: str = ''

    # Ban System Integration (BedolagaBan monitoring)
    BAN_SYSTEM_ENABLED: bool = False
    BAN_SYSTEM_API_URL: str | None = None  # e.g., http://ban-server:8000
    BAN_SYSTEM_API_TOKEN: str | None = None
    BAN_SYSTEM_REQUEST_TIMEOUT: int = 30

    # bschekbot — BSCHEKER: проверка хостов глазами мобильных операторов
    BSCHEK_ENABLED: bool = False
    BSCHEK_API_URL: str = 'https://bsbord.com/v1'
    BSCHEK_API_KEY: str | None = None  # bsk_live_…, выпускается вручную в кабинете bschekbot
    BSCHEK_REQUEST_TIMEOUT: int = 200  # синхронный probe идёт до нескольких минут
    BSCHEK_REFERENCE_SUBSCRIPTION: str | None = None  # shortUuid эталонной подписки панели
    BSCHEK_JOB_COST_LIMIT_KOPEKS: int = 0  # потолок цены одной задачи, 0 — без потолка

    # DPI//CHECKER (dpichecker.st): проверки VPN/IP/MTProto из сетей РФ, Китая, Ирана, Туркменистана — только кабинет
    DPICHECKER_ENABLED: bool = False
    DPICHECKER_API_URL: str = 'https://dpichecker.st/api/v1'
    DPICHECKER_API_KEY: str | None = (
        None  # X-API-Key; выпускается в боте DPI//CHECKER (Главное меню → API) или на сайте
    )
    DPICHECKER_REQUEST_TIMEOUT: int = 30  # обычный запрос; long-poll ожидания результата — свой, длиннее
    DPICHECKER_REFERENCE_SUBSCRIPTION: str | None = None  # VPN «из панели»: ссылка подписки или shortUuid панели

    # SOCKS5 proxy for routing bot traffic to Telegram API
    # Format: socks5://user:password@host:port or socks5://host:port
    PROXY_URL: str | None = None

    # Custom Telegram Bot API server URL (for regions where api.telegram.org is blocked)
    # Examples: Cloudflare Worker proxy, self-hosted telegram-bot-api (tdlib), nginx reverse proxy
    TELEGRAM_API_URL: str | None = None

    @field_validator('PROXY_URL', 'NALOGO_PROXY_URL', mode='before')
    @classmethod
    def validate_proxy_url(cls, value: str | None) -> str | None:
        if not value:
            return None
        from urllib.parse import urlparse

        parsed = urlparse(value)
        if parsed.scheme not in ('socks5', 'socks5h', 'socks4'):
            raise ValueError(
                f'Proxy URL must use socks5://, socks5h://, or socks4:// scheme, got: {parsed.scheme!r}. '
                'HTTP proxies are not supported for security reasons.'
            )
        if not parsed.hostname:
            raise ValueError('Proxy URL must contain a hostname')
        return value

    @field_validator('MAIN_MENU_MODE', mode='before')
    @classmethod
    def normalize_main_menu_mode(cls, value: str | None) -> str:
        if not value:
            return 'default'

        normalized = str(value).strip().lower()
        aliases = {
            'classic': 'default',
            'default': 'default',
            'full': 'default',
            'standard': 'default',
            'cabinet': 'cabinet',
            'text': 'cabinet',
            'text_only': 'cabinet',
            'textual': 'cabinet',
            'minimal': 'cabinet',
        }

        mode = aliases.get(normalized, normalized)
        if mode not in {'default', 'cabinet'}:
            raise ValueError('MAIN_MENU_MODE must be one of: default, cabinet')
        return mode

    @field_validator('GRACE_ACCESS_MODE', mode='before')
    @classmethod
    def normalize_grace_access_mode(cls, value: str | None) -> str:
        normalized = str(value or 'false').strip().lower()
        if normalized not in {'false', 'observe', 'true', 'drain'}:
            raise ValueError('GRACE_ACCESS_MODE must be one of: false, observe, true, drain')
        return normalized

    @field_validator(
        'GRACE_ACCESS_DURATION_HOURS',
        'GRACE_ACCESS_RECONCILE_INTERVAL_SECONDS',
        'GRACE_ACCESS_RECONCILE_BATCH_SIZE',
        'GRACE_ACCESS_CANDIDATE_LOOKBACK_MINUTES',
        mode='before',
    )
    @classmethod
    def ensure_positive_grace_access_value(cls, value: int | str) -> int:
        parsed = int(value)
        if parsed < 1:
            raise ValueError('Grace access duration, intervals, batch size and lookback must be positive')
        return parsed

    @field_validator('GRACE_ACCESS_TRAFFIC_GB', mode='before')
    @classmethod
    def ensure_nonnegative_grace_access_traffic(cls, value: int | str) -> int:
        parsed = int(value)
        if parsed < 0:
            raise ValueError('Grace access traffic must not be negative')
        return parsed

    @field_validator('SERVER_STATUS_MODE', mode='before')
    @classmethod
    def normalize_server_status_mode(cls, value: str | None) -> str:
        if not value:
            return 'disabled'

        normalized = str(value).strip().lower()
        aliases = {
            'off': 'disabled',
            'none': 'disabled',
            'disabled': 'disabled',
            'external': 'external_link',
            'link': 'external_link',
            'url': 'external_link',
            'external_link': 'external_link',
            'miniapp': 'external_link_miniapp',
            'mini_app': 'external_link_miniapp',
            'mini-app': 'external_link_miniapp',
            'webapp': 'external_link_miniapp',
            'web_app': 'external_link_miniapp',
            'web-app': 'external_link_miniapp',
            'external_link_miniapp': 'external_link_miniapp',
            'xray': 'xray',
            'xraychecker': 'xray',
            'xray_metrics': 'xray',
            'metrics': 'xray',
        }

        mode = aliases.get(normalized, normalized)
        if mode not in {'disabled', 'external_link', 'external_link_miniapp', 'xray'}:
            raise ValueError('SERVER_STATUS_MODE must be one of: disabled, external_link, external_link_miniapp, xray')
        return mode

    @field_validator('SERVER_STATUS_ITEMS_PER_PAGE', mode='before')
    @classmethod
    def ensure_positive_server_status_page_size(cls, value: int | None) -> int:
        try:
            if value is None:
                return 10
            value_int = int(value)
            return max(1, value_int)
        except (TypeError, ValueError):
            return 10

    @field_validator('SERVER_STATUS_REQUEST_TIMEOUT', mode='before')
    @classmethod
    def ensure_positive_server_status_timeout(cls, value: int | None) -> int:
        try:
            if value is None:
                return 10
            value_int = int(value)
            return max(1, value_int)
        except (TypeError, ValueError):
            return 10

    @field_validator('REDIS_MAX_CONNECTIONS', mode='before')
    @classmethod
    def ensure_positive_redis_max_connections(cls, value: int | None) -> int:
        try:
            if value is None or value == '':
                return 200
            return max(1, int(value))
        except (TypeError, ValueError):
            return 200

    @field_validator('REDIS_POOL_TIMEOUT', mode='before')
    @classmethod
    def ensure_positive_redis_pool_timeout(cls, value: float | None) -> float:
        try:
            if value is None or value == '':
                return 10.0
            return max(0.1, float(value))
        except (TypeError, ValueError):
            return 10.0

    @field_validator('DATABASE_POOL_SIZE', mode='before')
    @classmethod
    def ensure_positive_database_pool_size(cls, value: int | None) -> int:
        # pool_size=0 в SQLAlchemy QueuePool означает «без лимита» — это footgun,
        # который легко исчерпает max_connections PostgreSQL, поэтому держим >= 1.
        try:
            if value is None or value == '':
                return 20
            return max(1, int(value))
        except (TypeError, ValueError):
            return 20

    @field_validator('DATABASE_MAX_OVERFLOW', mode='before')
    @classmethod
    def ensure_nonnegative_database_max_overflow(cls, value: int | None) -> int:
        try:
            if value is None or value == '':
                return 20
            return max(0, int(value))
        except (TypeError, ValueError):
            return 20

    @field_validator('DATABASE_POOL_TIMEOUT', mode='before')
    @classmethod
    def ensure_positive_database_pool_timeout(cls, value: int | None) -> int:
        try:
            if value is None or value == '':
                return 30
            return max(1, int(value))
        except (TypeError, ValueError):
            return 30

    @field_validator('LOG_FILE', mode='before')
    @classmethod
    def ensure_log_dir(cls, v):
        log_path = Path(v)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        return str(log_path)

    def get_database_url(self) -> str:
        if self.DATABASE_URL and self.DATABASE_URL.strip():
            return self.DATABASE_URL

        mode = self.DATABASE_MODE.lower()

        if mode == 'sqlite':
            return self._get_sqlite_url()
        if mode == 'postgresql':
            return self._get_postgresql_url()
        if mode == 'auto':
            if os.getenv('DOCKER_ENV') == 'true' or os.path.exists('/.dockerenv'):
                return self._get_postgresql_url()
            return self._get_sqlite_url()
        return self._get_auto_database_url()

    def _get_sqlite_url(self) -> str:
        sqlite_path = Path(self.SQLITE_PATH)
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        return f'sqlite+aiosqlite:///{sqlite_path.absolute()}'

    def _get_postgresql_url(self) -> str:
        return (
            f'postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}'
            f'@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}'
        )

    def _get_auto_database_url(self) -> str:
        if os.getenv('DOCKER_ENV') == 'true' or os.path.exists('/.dockerenv'):
            return self._get_postgresql_url()
        return self._get_sqlite_url()

    def is_postgresql(self) -> bool:
        """Проверяет, используется ли PostgreSQL"""
        return 'postgresql' in self.get_database_url()

    def is_sqlite(self) -> bool:
        """Проверяет, используется ли SQLite"""
        return 'sqlite' in self.get_database_url()

    def get_proxy_url(self) -> str | None:
        """Return SOCKS5 proxy URL or None."""
        return self.PROXY_URL or None

    def get_telegram_api_url(self) -> str | None:
        """Return custom Telegram Bot API server URL or None."""
        return self.TELEGRAM_API_URL or None

    def get_nalogo_proxy_url(self) -> str | None:
        """Return SOCKS proxy URL for nalogo or None.

        Uses NALOGO_PROXY_URL if set, otherwise falls back to PROXY_URL.
        """
        return self.NALOGO_PROXY_URL or self.PROXY_URL

    def is_admin(self, telegram_id: int | None = None, email: str | None = None) -> bool:
        """
        Check if user is admin by telegram_id or email.

        Args:
            telegram_id: Telegram user ID
            email: User email address

        Returns:
            True if user is admin
        """
        if telegram_id and telegram_id in self.get_admin_ids():
            return True
        if email and email.lower() in [e.lower() for e in self.get_admin_emails()]:
            return True
        return False

    def get_admin_ids(self) -> list[int]:
        try:
            admin_ids = self.ADMIN_IDS

            if isinstance(admin_ids, str):
                if not admin_ids.strip():
                    return []
                return [int(x.strip()) for x in admin_ids.split(',') if x.strip()]

            return []

        except (ValueError, AttributeError):
            return []

    def get_admin_emails(self) -> list[str]:
        """Get list of admin emails for email-only users."""
        try:
            admin_emails = self.ADMIN_EMAILS

            if isinstance(admin_emails, str):
                if not admin_emails.strip():
                    return []
                return [e.strip().lower() for e in admin_emails.split(',') if e.strip()]

            return []

        except (ValueError, AttributeError):
            return []

    def get_test_email(self) -> str | None:
        """Get test email for development/testing."""
        email = (self.TEST_EMAIL or '').strip().lower()
        return email or None

    def get_test_email_password(self) -> str | None:
        """Get test email password."""
        password = (self.TEST_EMAIL_PASSWORD or '').strip()
        return password or None

    def is_test_email(self, email: str) -> bool:
        """Check if email is the configured test email."""
        test_email = self.get_test_email()
        if not test_email:
            return False
        return email.lower().strip() == test_email

    def validate_test_email_password(self, email: str, password: str) -> bool:
        """Validate test email credentials."""
        if not self.is_test_email(email):
            return False
        test_password = self.get_test_email_password()
        if not test_password:
            return False
        return password == test_password

    def get_remnawave_auth_params(self) -> dict[str, str | None]:
        return {
            'base_url': self.REMNAWAVE_API_URL,
            'api_key': self.REMNAWAVE_API_KEY,
            'secret_key': self.REMNAWAVE_SECRET_KEY,
            'username': self.REMNAWAVE_USERNAME,
            'password': self.REMNAWAVE_PASSWORD,
            'caddy_token': self.REMNAWAVE_CADDY_TOKEN,
            'auth_type': self.REMNAWAVE_AUTH_TYPE,
        }

    def get_pal24_sbp_button_text(self, fallback: str) -> str:
        value = (self.PAL24_SBP_BUTTON_TEXT or '').strip()
        return value or fallback

    def get_pal24_card_button_text(self, fallback: str) -> str:
        value = (self.PAL24_CARD_BUTTON_TEXT or '').strip()
        return value or fallback

    def is_pal24_sbp_button_visible(self) -> bool:
        return self.PAL24_SBP_BUTTON_VISIBLE

    def is_pal24_card_button_visible(self) -> bool:
        return self.PAL24_CARD_BUTTON_VISIBLE

    def get_remnawave_user_delete_mode(self) -> str:
        """Возвращает режим удаления пользователей: 'delete' или 'disable'"""
        mode = self.REMNAWAVE_USER_DELETE_MODE.lower().strip()
        return mode if mode in ['delete', 'disable'] else 'delete'

    def format_remnawave_user_description(
        self,
        *,
        full_name: str,
        username: str | None,
        telegram_id: int | None,
        email: str | None = None,
        user_id: int | None = None,
    ) -> str:
        """
        Форматирует описание пользователя для RemnaWave.

        Поддерживает как Telegram-пользователей, так и email-only пользователей.
        """
        template = self.REMNAWAVE_USER_DESCRIPTION_TEMPLATE or 'Bot user: {full_name} {username}'
        template_for_formatting = template.replace('@{username}', '{username}')

        username_clean = (username or '').lstrip('@')

        # Формируем идентификатор для description
        identifier_parts = []
        if telegram_id:
            identifier_parts.append(f'TG: {telegram_id}')
        if email:
            identifier_parts.append(f'Email: {email}')
        if user_id and not identifier_parts:
            identifier_parts.append(f'ID: {user_id}')

        values = defaultdict(
            str,
            {
                'full_name': full_name,
                'username': f'@{username_clean}' if username_clean else '',
                'username_clean': username_clean,
                'telegram_id': str(telegram_id) if telegram_id else '',
                'email': email or '',
                'user_id': str(user_id) if user_id else '',
                'identifier': ' | '.join(identifier_parts),
            },
        )

        description = template_for_formatting.format_map(values)

        if not username_clean:
            description = re.sub(r'@(?=\W|$)', '', description)
            description = re.sub(r'\(\s*\)', '', description)

        description = re.sub(r'\s+', ' ', description).strip()
        return description

    # RemnaWave API enforces `username` length: 3..36 chars inclusive.
    # ClassVar — это константы кода, а не env-tunable поля Settings.
    REMNAWAVE_USERNAME_MAX_LENGTH: ClassVar[int] = 36
    REMNAWAVE_USERNAME_MIN_LENGTH: ClassVar[int] = 3

    def format_remnawave_username(
        self,
        *,
        full_name: str,
        username: str | None,
        telegram_id: int | None,
        email: str | None = None,
        user_id: int | None = None,
        reserve_suffix_chars: int = 0,
    ) -> str:
        """
        Форматирует username для RemnaWave.

        Для email-пользователей (telegram_id=None) использует email prefix + user_id.

        ``reserve_suffix_chars`` резервирует место для суффикса, который caller
        собирается приклеить (например, `_<remnawave_short_id>`). Truncate
        происходит ДО конкатенации, чтобы итоговая строка точно влезала в
        REMNAWAVE_USERNAME_MAX_LENGTH. Дефолт 0 — обратная совместимость.
        """
        template = self.REMNAWAVE_USER_USERNAME_TEMPLATE or 'user_{telegram_id}'

        username_clean = (username or '').lstrip('@')
        full_name_value = full_name or ''

        # Remnawave разрешает только буквы, цифры, подчёркивания и дефисы;
        # кириллицу переводим в латиницу, чтобы имя не выпадало из username целиком.
        def _sanitize(value: str) -> str:
            result = re.sub(r'[^0-9A-Za-z_-]+', '_', transliterate_cyrillic(value))
            return re.sub(r'_+', '_', result).strip('_-')

        # Для email-пользователей формируем уникальный identifier
        if telegram_id:
            identifier = str(telegram_id)
        elif email:
            email_prefix = _sanitize(email.split('@')[0][:10])
            identifier = _sanitize(f'email_{email_prefix}_{user_id}' if user_id else f'email_{email_prefix}')
        elif user_id:
            identifier = f'id_{user_id}'
        else:
            identifier = 'unknown'

        # NB: для email-only users слот {telegram_id} заполняется identifier'ом
        # (legacy fallback для шаблонов, не использующих {identifier}). Это
        # может приводить к дублированию email-префикса, если шаблон ссылается
        # одновременно на {email} И {telegram_id} — финальный length cap ниже
        # обрезает строку, но семантическая дупликация остаётся. Рекомендуемый
        # шаблон для смешанных деплоев: `{username_clean}_{identifier}`.
        values = defaultdict(
            str,
            {
                'full_name': full_name_value,
                'username': username_clean,
                'username_clean': username_clean,
                'telegram_id': str(telegram_id) if telegram_id else identifier,
                'identifier': identifier,
                'email': _sanitize(email.split('@')[0]) if email else '',
                'user_id': str(user_id) if user_id else '',
            },
        )

        raw_username = template.format_map(values).strip()
        sanitized_username = _sanitize(raw_username)

        # Degenerate render: ни одна переменная шаблона не дала уникального
        # значения. Напр. шаблон `user_{username}` для email-only юзера (у
        # которого нет Telegram-username) рендерится в `user` — одинаково для
        # ВСЕХ таких юзеров → RemnaWave отвечает 409 "username already exists"
        # на каждую регистрацию после первой. `skeleton` — тот же шаблон с
        # пустыми переменными; равенство ему значит «шаблон ничего не дал».
        skeleton = _sanitize(template.format_map(defaultdict(str)))
        if not sanitized_username or sanitized_username == skeleton:
            sanitized_username = _sanitize(f'user_{identifier}')

        # Резервируем место под caller-suffix, не опускаясь ниже минимальной длины.
        max_len = max(
            self.REMNAWAVE_USERNAME_MIN_LENGTH, self.REMNAWAVE_USERNAME_MAX_LENGTH - max(0, reserve_suffix_chars)
        )
        result = sanitized_username[:max_len].strip('_-') or 'user'

        # RemnaWave требует username минимум 3 символа
        if len(result) < self.REMNAWAVE_USERNAME_MIN_LENGTH:
            result = f'{result}_{identifier}'[:max_len].strip('_-')

        return result or 'user'

    def build_remnawave_subscription_username(
        self,
        *,
        full_name: str,
        username: str | None,
        telegram_id: int | None,
        email: str | None,
        user_id: int | None,
        suffix: str,
    ) -> str:
        """Build a RemnaWave username with a known suffix, guaranteed within the API limit.

        `suffix` is expected pre-formatted with its separator (e.g. '_49883b').
        Резервируем место под suffix в base, делаем belt-and-suspenders финальное
        ограничение длины. Используется в multi-tariff create-paths, где к base
        приклеивается `_<remnawave_short_id>`.
        """
        base = self.format_remnawave_username(
            full_name=full_name,
            username=username,
            telegram_id=telegram_id,
            email=email,
            user_id=user_id,
            reserve_suffix_chars=len(suffix),
        )
        result = f'{base}{suffix}'
        if len(result) > self.REMNAWAVE_USERNAME_MAX_LENGTH:
            # Suffix критичен (уникален per-subscription) — режем base.
            # max(0, ...) защищает от ситуации, когда suffix сам длиннее лимита:
            # без флора base[:-N] молча возвращал бы хвост строки.
            keep_for_base = max(0, self.REMNAWAVE_USERNAME_MAX_LENGTH - len(suffix))
            result = f'{base[:keep_for_base].rstrip("_-")}{suffix}'
            # Final clamp на случай, когда suffix всё-таки превышает лимит.
            result = result[: self.REMNAWAVE_USERNAME_MAX_LENGTH]
        return result

    @staticmethod
    def parse_daily_time_list(raw_value: str | None) -> list[time]:
        if not raw_value:
            return []

        segments = re.split(r'[\s,;]+', raw_value.strip())
        seen: set[tuple[int, int]] = set()
        parsed: list[time] = []

        for segment in segments:
            if not segment:
                continue

            try:
                hours_str, minutes_str = segment.split(':', 1)
                hours = int(hours_str)
                minutes = int(minutes_str)
            except (ValueError, AttributeError):
                continue

            if not (0 <= hours < 24 and 0 <= minutes < 60):
                continue

            key = (hours, minutes)
            if key in seen:
                continue

            seen.add(key)
            parsed.append(time(hour=hours, minute=minutes))

        parsed.sort()
        return parsed

    def get_remnawave_auto_sync_times(self) -> list[time]:
        return self.parse_daily_time_list(self.REMNAWAVE_AUTO_SYNC_TIMES)

    def is_remnawave_webhook_enabled(self) -> bool:
        return (
            self.REMNAWAVE_WEBHOOK_ENABLED
            and bool(self.REMNAWAVE_WEBHOOK_SECRET)
            and len(self.REMNAWAVE_WEBHOOK_SECRET or '') >= 32
        )

    def get_traffic_monitored_nodes(self) -> list[str]:
        """Возвращает список UUID нод для мониторинга (пусто = все)"""
        if not self.TRAFFIC_MONITORED_NODES:
            return []
        # Убираем комментарии (все после #)
        value = self.TRAFFIC_MONITORED_NODES.split('#')[0].strip()
        if not value:
            return []
        return [n.strip() for n in value.split(',') if n.strip()]

    def get_traffic_ignored_nodes(self) -> list[str]:
        """Возвращает список UUID нод для исключения из мониторинга"""
        if not self.TRAFFIC_IGNORED_NODES:
            return []
        # Убираем комментарии (все после #)
        value = self.TRAFFIC_IGNORED_NODES.split('#')[0].strip()
        if not value:
            return []
        return [n.strip() for n in value.split(',') if n.strip()]

    def get_email_disabled_types(self) -> set[str]:
        """Типы писем, отключённые админом в редакторе шаблонов."""
        raw = (self.EMAIL_DISABLED_TYPES or '').split('#')[0]
        return {item.strip() for item in raw.split(',') if item.strip()}

    def get_traffic_excluded_user_ids(self) -> list[int]:
        """Возвращает список id пользователей панели для исключения из мониторинга

        (например, тунельные/служебные). В Remnawave 3.0.0 пользователь панели
        идентифицируется числовым id, поэтому нечисловые значения (протухшие
        UUID из старого конфига) молча отбрасываются — сравнивать их не с чем.
        """
        if not self.TRAFFIC_EXCLUDED_USER_IDS:
            return []
        # Убираем комментарии (все после #)
        value = self.TRAFFIC_EXCLUDED_USER_IDS.split('#')[0].strip()
        if not value:
            return []
        excluded: list[int] = []
        dropped: list[str] = []
        for raw in value.split(','):
            candidate = raw.strip()
            if not candidate:
                continue
            try:
                excluded.append(int(candidate))
            except ValueError:
                dropped.append(candidate)
        if dropped:
            # Скорее всего в конфиге остались UUID из версии до 3.0.0. Молча их
            # отбросить нельзя: оператор считает, что служебные аккаунты
            # исключены, а суточная проверка начнёт слать по ним алерты.
            logger.warning(
                'TRAFFIC_EXCLUDED_USER_IDS: нечисловые значения отброшены '
                '(в Remnawave 3.0.0 пользователь панели адресуется числовым id, не UUID)',
                dropped=dropped[:10],
                dropped_total=len(dropped),
            )
        return excluded

    def get_traffic_daily_check_time(self) -> time | None:
        """Возвращает время суточной проверки трафика"""
        times = self.parse_daily_time_list(self.TRAFFIC_DAILY_CHECK_TIME)
        return times[0] if times else None

    def get_display_name_banned_keywords(self) -> list[str]:
        raw_value = self.DISPLAY_NAME_BANNED_KEYWORDS
        if raw_value is None:
            return []

        if isinstance(raw_value, str):
            candidates = re.split(r'[\n,]+', raw_value)
        else:
            candidates = list(raw_value)

        unique: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            normalized = str(candidate).strip().lower()
            if not normalized:
                continue
            if normalized in seen:
                continue
            seen.add(normalized)
            unique.append(normalized)

        return unique

    def get_autopay_warning_days(self) -> list[int]:
        try:
            days = self.AUTOPAY_WARNING_DAYS
            if isinstance(days, str):
                if not days.strip():
                    return [3, 1]
                return [int(x.strip()) for x in days.split(',') if x.strip()]
            return [3, 1]
        except (ValueError, AttributeError):
            return [3, 1]

    def is_autopay_enabled_by_default(self) -> bool:
        value = getattr(self, 'DEFAULT_AUTOPAY_ENABLED', True)

        if isinstance(value, str):
            normalized = value.strip().lower()
            return normalized in {'1', 'true', 'yes', 'on'}

        return bool(value)

    def is_auto_purchase_after_topup_enabled(self) -> bool:
        value = getattr(self, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', False)

        if isinstance(value, str):
            normalized = value.strip().lower()
            return normalized in {'1', 'true', 'yes', 'on'}

        return bool(value)

    def get_available_languages(self) -> list[str]:
        defaults = ['ru', 'en', 'ua', 'zh', 'fa']

        try:
            langs = self.AVAILABLE_LANGUAGES
        except AttributeError:
            return defaults

        candidates: list[str]

        if isinstance(langs, str):
            if not langs.strip():
                return defaults
            candidates = [chunk.strip() for chunk in langs.split(',')]
        elif isinstance(langs, (list, tuple, set)):
            candidates = [str(item).strip() for item in langs]
        else:
            return defaults

        cleaned: list[str] = []
        seen: set[str] = set()

        for code in candidates:
            if not code:
                continue

            normalized = code.lower()

            if normalized in seen:
                continue

            seen.add(normalized)
            cleaned.append(code)

        return cleaned or defaults

    def is_language_selection_enabled(self) -> bool:
        return bool(getattr(self, 'LANGUAGE_SELECTION_ENABLED', True))

    def format_price(self, price_kopeks: int, round_kopeks: bool | None = None) -> str:
        """
        Форматирует цену в копейках для отображения пользователю.

        Args:
            price_kopeks: Сумма в копейках
            round_kopeks: Если True, округляет копейки (≤50 вниз, >50 вверх).
                         Если None, использует настройку PRICE_ROUNDING_ENABLED.

        Returns:
            Отформатированная строка цены (например, "150 ₽")
        """
        # Используем настройку если не передано явно
        should_round = round_kopeks if round_kopeks is not None else self.PRICE_ROUNDING_ENABLED

        sign = '-' if price_kopeks < 0 else ''
        abs_kopeks = abs(price_kopeks)
        rubles, kopeks = divmod(abs_kopeks, 100)

        if should_round:
            # Округление: ≤50 коп вниз, >50 коп вверх
            if kopeks > 50:
                rubles += 1
            return f'{sign}{rubles} ₽'

        # Без округления - показываем точное значение
        if kopeks:
            value = f'{sign}{rubles}.{kopeks:02d}'.rstrip('0').rstrip('.')
            return f'{value} ₽'

        return f'{sign}{rubles} ₽'

    def get_reports_chat_id(self) -> str | None:
        if self.ADMIN_REPORTS_CHAT_ID:
            return self.ADMIN_REPORTS_CHAT_ID
        return self.ADMIN_NOTIFICATIONS_CHAT_ID

    def get_reports_topic_id(self) -> int | None:
        return self.ADMIN_REPORTS_TOPIC_ID or None

    def get_reports_send_time(self) -> time | None:
        value = self.ADMIN_REPORTS_SEND_TIME
        if not value:
            return None

        try:
            hours_str, minutes_str = value.strip().split(':', 1)
            hours = int(hours_str)
            minutes = int(minutes_str)
            if not (0 <= hours <= 23 and 0 <= minutes <= 59):
                raise ValueError
            return time(hour=hours, minute=minutes)
        except (ValueError, AttributeError):
            logger.warning('Некорректное значение ADMIN_REPORTS_SEND_TIME', send_time_value=value)
            return None

    def kopeks_to_rubles(self, kopeks: int) -> float:
        return kopeks / 100

    def rubles_to_kopeks(self, rubles: float) -> int:
        return int(rubles * 100)

    @staticmethod
    def _normalize_user_tag(value: str | None, setting_name: str) -> str | None:
        if value is None:
            return None

        cleaned = str(value).strip().upper()
        if not cleaned:
            return None

        if len(cleaned) > 16:
            logger.warning(
                'Некорректная длина : максимум 16 символов, получено',
                setting_name=setting_name,
                cleaned_count=len(cleaned),
            )
            return None

        if not USER_TAG_PATTERN.fullmatch(cleaned):
            logger.warning('Некорректный формат : допустимы только A-Z, 0-9 и подчёркивание', setting_name=setting_name)
            return None

        return cleaned

    def get_trial_warning_hours(self) -> int:
        return self.TRIAL_WARNING_HOURS

    def get_trial_user_tag(self) -> str | None:
        return self._normalize_user_tag(self.TRIAL_USER_TAG, 'TRIAL_USER_TAG')

    def is_trial_disabled_for_user(self, auth_type: str | None) -> bool:
        disabled_for = self.TRIAL_DISABLED_FOR
        if disabled_for == 'all':
            return True
        # 'email' means all non-Telegram users (email, google, yandex, discord, vk, etc.)
        if disabled_for == 'email' and auth_type not in (None, 'telegram'):
            return True
        if disabled_for == 'telegram' and (auth_type is None or auth_type == 'telegram'):
            return True
        return False

    def get_paid_subscription_user_tag(self) -> str | None:
        return self._normalize_user_tag(
            self.PAID_SUBSCRIPTION_USER_TAG,
            'PAID_SUBSCRIPTION_USER_TAG',
        )

    def get_bot_username(self) -> str | None:
        username = getattr(self, 'BOT_USERNAME', None)
        if not username:
            return None
        normalized = str(username).strip().lstrip('@')
        return normalized or None

    def is_notifications_enabled(self) -> bool:
        return self.ENABLE_NOTIFICATIONS

    def get_main_menu_mode(self) -> str:
        return getattr(self, 'MAIN_MENU_MODE', 'default')

    def is_cabinet_mode(self) -> bool:
        return self.get_main_menu_mode() == 'cabinet'

    def is_text_main_menu_mode(self) -> bool:
        """Backward-compatible alias for :meth:`is_cabinet_mode`."""
        return self.is_cabinet_mode()

    def get_main_menu_miniapp_url(self) -> str | None:
        for candidate in [self.MINIAPP_CUSTOM_URL, self.MINIAPP_PURCHASE_URL]:
            value = (candidate or '').strip()
            if value:
                return value
        return None

    _CABINET_URL_DEFAULT = 'https://example.com/cabinet'

    def _encode_referral_code(self, referral_code: str) -> str:
        """Validate and URL-encode a referral code."""
        if not referral_code:
            raise ValueError('referral_code must not be empty or None')
        return _url_quote(referral_code, safe='')

    def _normalized_cabinet_url(self) -> str | None:
        """Return normalized cabinet URL, or None if not configured."""
        cabinet_url = (self.CABINET_URL or '').strip().rstrip('/')
        if not cabinet_url or cabinet_url == self._CABINET_URL_DEFAULT:
            return None
        return cabinet_url

    def get_referral_link(self, referral_code: str, bot_username: str | None = None) -> str:
        """Build a referral link pointing to the web cabinet.

        Falls back to a Telegram bot deep link when CABINET_URL is not configured.
        """
        cabinet_link = self.get_cabinet_referral_link(referral_code)
        if cabinet_link:
            return cabinet_link
        return self.get_bot_referral_link(referral_code, bot_username)

    def get_bot_referral_link(self, referral_code: str, bot_username: str | None = None) -> str:
        """Always return the Telegram bot deep link for a referral code."""
        safe_code = self._encode_referral_code(referral_code)
        username = bot_username or self.get_bot_username() or 'bot'
        return f'https://t.me/{username}?start={safe_code}'

    def get_cabinet_referral_link(self, referral_code: str) -> str | None:
        """Return the cabinet referral link, or None if cabinet is not configured."""
        cabinet_url = self._normalized_cabinet_url()
        if not cabinet_url:
            return None
        safe_code = self._encode_referral_code(referral_code)
        sep = '&' if '?' in cabinet_url else '?'
        return f'{cabinet_url}{sep}ref={safe_code}'

    def is_deep_links_enabled(self) -> bool:
        return self.ENABLE_DEEP_LINKS

    def get_miniapp_branding(self) -> dict[str, dict[str, str | None]]:
        def _clean(value: str | None) -> str | None:
            if value is None:
                return None
            value_str = str(value).strip()
            return value_str or None

        name_en = _clean(self.MINIAPP_SERVICE_NAME_EN)
        name_ru = _clean(self.MINIAPP_SERVICE_NAME_RU)
        desc_en = _clean(self.MINIAPP_SERVICE_DESCRIPTION_EN)
        desc_ru = _clean(self.MINIAPP_SERVICE_DESCRIPTION_RU)

        default_name = name_en or name_ru or 'RemnaWave VPN'
        default_description = desc_en or desc_ru or 'Secure & Fast Connection'

        return {
            'service_name': {
                'default': default_name,
                'en': name_en,
                'ru': name_ru,
            },
            'service_description': {
                'default': default_description,
                'en': desc_en,
                'ru': desc_ru,
            },
        }

    def get_app_config_cache_ttl(self) -> int:
        return self.APP_CONFIG_CACHE_TTL

    def is_traffic_selectable(self) -> bool:
        return self.TRAFFIC_SELECTION_MODE.lower() == 'selectable'

    def is_traffic_fixed(self) -> bool:
        """Возвращает True если выбор трафика отключён (fixed или fixed_with_topup)"""
        return self.TRAFFIC_SELECTION_MODE.lower() in ('fixed', 'fixed_with_topup')

    def is_traffic_topup_blocked(self) -> bool:
        """Возвращает True если докупка трафика полностью заблокирована (только fixed)"""
        return self.TRAFFIC_SELECTION_MODE.lower() == 'fixed'

    def get_fixed_traffic_limit(self) -> int:
        return self.FIXED_TRAFFIC_LIMIT_GB

    def is_traffic_topup_enabled(self) -> bool:
        return self.TRAFFIC_TOPUP_ENABLED

    def get_traffic_topup_packages(self) -> list[dict]:
        """Возвращает пакеты для докупки трафика. Если не настроены - использует TRAFFIC_PACKAGES_CONFIG."""
        config_str = self.TRAFFIC_TOPUP_PACKAGES_CONFIG.strip()

        if not config_str:
            # Если не настроены отдельные пакеты для докупки - используем основные
            return self.get_traffic_packages()

        packages = []
        for package_config in config_str.split(','):
            package_config = package_config.strip()
            if not package_config:
                continue

            parts = package_config.split(':')
            if len(parts) >= 2:
                try:
                    gb = int(parts[0])
                    price = int(parts[1])
                    enabled = parts[2].lower() == 'true' if len(parts) > 2 else True
                    packages.append({'gb': gb, 'price': price, 'enabled': enabled})
                except (ValueError, IndexError):
                    continue

        return packages or self.get_traffic_packages()

    def get_traffic_topup_price(self, gb: int | None) -> int:
        """Возвращает цену докупки для указанного количества ГБ."""
        packages = self.get_traffic_topup_packages()
        enabled_packages = [pkg for pkg in packages if pkg['enabled']]

        if not enabled_packages:
            return 0

        # Ищем точное совпадение
        for pkg in enabled_packages:
            if pkg['gb'] == gb:
                return pkg['price']

        # Если не нашли - возвращаем 0
        return 0

    def get_traffic_reset_price_mode(self) -> str:
        return self.TRAFFIC_RESET_PRICE_MODE.lower()

    def get_traffic_reset_base_price(self) -> int:
        return self.TRAFFIC_RESET_BASE_PRICE

    def is_devices_selection_enabled(self) -> bool:
        return self.DEVICES_SELECTION_ENABLED

    def get_devices_selection_disabled_amount(self) -> int | None:
        raw_value = self.DEVICES_SELECTION_DISABLED_AMOUNT

        if raw_value in (None, ''):
            return None

        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            logger.warning('Некорректное значение DEVICES_SELECTION_DISABLED_AMOUNT', raw_value=raw_value)
            return None

        if value <= 0:
            return None

        return value

    def get_disabled_mode_device_limit(self) -> int | None:
        return self.get_devices_selection_disabled_amount()

    def is_subscription_revoke_enabled(self) -> bool:
        """Проверяет, включен ли перевыпуск подписки."""
        return self.SUBSCRIPTION_REVOKE_ENABLED

    def is_multi_tariff_enabled(self) -> bool:
        """Проверяет, включен ли мультитарифный режим."""
        return self.MULTI_TARIFF_ENABLED and self.SALES_MODE == 'tariffs'

    def get_max_active_subscriptions(self) -> int:
        """Максимальное число одновременных подписок (>1 только в multi-tariff)."""
        return self.MAX_ACTIVE_SUBSCRIPTIONS if self.is_multi_tariff_enabled() else 1

    def is_tariffs_mode(self) -> bool:
        """Проверяет, включен ли режим продаж 'Тарифы'."""
        return self.SALES_MODE == 'tariffs'

    def is_classic_mode(self) -> bool:
        """Проверяет, включен ли классический режим продаж."""
        return self.SALES_MODE != 'tariffs'

    def get_sales_mode(self) -> str:
        """Возвращает текущий режим продаж."""
        return self.SALES_MODE if self.SALES_MODE in ('classic', 'tariffs') else 'tariffs'

    def get_trial_tariff_id(self) -> int:
        """Возвращает ID тарифа для триала (0 = использовать стандартные настройки)."""
        return max(0, self.TRIAL_TARIFF_ID)

    def is_trial_paid_activation_enabled(self) -> bool:
        # TRIAL_PAYMENT_ENABLED - главный переключатель платной активации
        # Если выключен - триал бесплатный, независимо от цены
        if not self.TRIAL_PAYMENT_ENABLED:
            return False
        # Если включен - проверяем что цена > 0
        return self.TRIAL_ACTIVATION_PRICE > 0

    def get_trial_activation_price(self) -> int:
        try:
            value = int(self.TRIAL_ACTIVATION_PRICE)
        except (TypeError, ValueError):
            logger.warning(
                'Некорректное значение TRIAL_ACTIVATION_PRICE', TRIAL_ACTIVATION_PRICE=self.TRIAL_ACTIVATION_PRICE
            )
            return 0

        if value < 0:
            return 0

        return value

    def is_yookassa_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.YOOKASSA_SHOP_ID, self.YOOKASSA_SECRET_KEY)

    def is_yookassa_enabled(self) -> bool:
        return bool(self.YOOKASSA_ENABLED) and self.is_yookassa_configured()

    def get_yookassa_display_name(self) -> str:
        name = (self.YOOKASSA_DISPLAY_NAME or '').strip()
        return name or 'YooKassa'

    def is_nalogo_enabled(self) -> bool:
        return self.NALOGO_ENABLED and self.NALOGO_INN is not None and self.NALOGO_PASSWORD is not None

    def is_support_topup_enabled(self) -> bool:
        return bool(self.SUPPORT_TOPUP_ENABLED)

    def get_yookassa_return_url(self) -> str:
        if self.YOOKASSA_RETURN_URL:
            return self.YOOKASSA_RETURN_URL
        if self.WEBHOOK_URL:
            return f'{self.WEBHOOK_URL}/payment-success'
        return 'https://t.me/'

    def is_cryptobot_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.CRYPTOBOT_API_TOKEN)

    def is_cryptobot_enabled(self) -> bool:
        return bool(self.CRYPTOBOT_ENABLED) and self.is_cryptobot_configured()

    def get_cryptobot_display_name(self) -> str:
        name = (self.CRYPTOBOT_DISPLAY_NAME or '').strip()
        return name or 'CryptoBot'

    def is_heleket_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.HELEKET_MERCHANT_ID, self.HELEKET_API_KEY)

    def is_heleket_enabled(self) -> bool:
        return bool(self.HELEKET_ENABLED) and self.is_heleket_configured()

    def get_heleket_display_name(self) -> str:
        name = (self.HELEKET_DISPLAY_NAME or '').strip()
        return name or 'Heleket Crypto'

    def is_mulenpay_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.MULENPAY_API_KEY, self.MULENPAY_SECRET_KEY, self.MULENPAY_SHOP_ID)

    def is_tribute_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.TRIBUTE_API_KEY)

    def is_mulenpay_enabled(self) -> bool:
        return bool(self.MULENPAY_ENABLED) and self.is_mulenpay_configured()

    def get_mulenpay_display_name(self) -> str:
        name = (self.MULENPAY_DISPLAY_NAME or '').strip()
        if not name:
            return 'Mulen Pay'
        return name

    def get_mulenpay_display_name_html(self) -> str:
        return html.escape(self.get_mulenpay_display_name())

    def get_mulenpay_expected_origin(self) -> str | None:
        override = (self.MULENPAY_IFRAME_EXPECTED_ORIGIN or '').strip()
        if override:
            return override

        base_url = (self.MULENPAY_BASE_URL or '').strip()
        if not base_url:
            return None

        parsed = urlparse(base_url)
        if parsed.scheme and parsed.netloc:
            return f'{parsed.scheme}://{parsed.netloc}'
        return None

    def is_pal24_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.PAL24_API_TOKEN, self.PAL24_SHOP_ID)

    def is_pal24_enabled(self) -> bool:
        return bool(self.PAL24_ENABLED) and self.is_pal24_configured()

    def get_pal24_display_name(self) -> str:
        name = (self.PAL24_DISPLAY_NAME or '').strip()
        return name or 'PAL24'

    def is_platega_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.PLATEGA_MERCHANT_ID, self.PLATEGA_SECRET)

    def is_platega_enabled(self) -> bool:
        return bool(self.PLATEGA_ENABLED) and self.is_platega_configured()

    def is_platega_recurrent_enabled(self) -> bool:
        return self.is_platega_enabled() and self.PLATEGA_RECURRENT_ENABLED

    def get_platega_display_name(self) -> str:
        name = (self.PLATEGA_DISPLAY_NAME or '').strip()
        if not name:
            return 'Platega'
        return name

    def get_platega_display_name_html(self) -> str:
        return html.escape(self.get_platega_display_name())

    def get_platega_return_url(self) -> str | None:
        if self.PLATEGA_RETURN_URL:
            return self.PLATEGA_RETURN_URL
        if self.WEBHOOK_URL:
            return f'{self.WEBHOOK_URL}/payment-success'
        return None

    def get_platega_failed_url(self) -> str | None:
        if self.PLATEGA_FAILED_URL:
            return self.PLATEGA_FAILED_URL
        if self.WEBHOOK_URL:
            return f'{self.WEBHOOK_URL}/payment-failed'
        return None

    def get_platega_active_methods(self) -> list[int]:
        raw_value = str(self.PLATEGA_ACTIVE_METHODS or '')
        normalized = raw_value.replace(';', ',')
        methods: list[int] = []
        seen: set[int] = set()
        for part in normalized.split(','):
            part = part.strip()
            if not part:
                continue
            try:
                method_code = int(part)
            except ValueError:
                logger.warning('Некорректный код метода Platega', part=part)
                continue
            if method_code in {2, 11, 12, 13} and method_code not in seen:
                methods.append(method_code)
                seen.add(method_code)

        if not methods:
            return [2]

        return methods

    @staticmethod
    def get_platega_method_definitions() -> dict[int, dict[str, str]]:
        return {
            2: {'name': 'СБП (QR)', 'title': '🏦 СБП (QR)'},
            11: {'name': 'Карты (RUB)', 'title': '💳 Карты (RUB)'},
            12: {'name': 'Международные карты', 'title': '🌍 Международные карты'},
            13: {'name': 'Криптовалюта', 'title': '🪙 Криптовалюта'},
        }

    def get_platega_method_display_name(self, method_code: int) -> str:
        definitions = self.get_platega_method_definitions()
        info = definitions.get(method_code)
        if info and info.get('name'):
            return info['name']
        return f'Метод {method_code}'

    def get_platega_method_display_title(self, method_code: int) -> str:
        definitions = self.get_platega_method_definitions()
        info = definitions.get(method_code)
        if not info:
            return f'Platega {method_code}'
        return info.get('title') or info.get('name') or f'Platega {method_code}'

    def is_wata_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.WATA_ACCESS_TOKEN)

    def is_wata_enabled(self) -> bool:
        return bool(self.WATA_ENABLED) and self.is_wata_configured()

    def get_wata_display_name(self) -> str:
        name = (self.WATA_DISPLAY_NAME or '').strip()
        return name or 'Wata'

    def is_cloudpayments_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.CLOUDPAYMENTS_PUBLIC_ID, self.CLOUDPAYMENTS_API_SECRET)

    def is_cloudpayments_enabled(self) -> bool:
        return bool(self.CLOUDPAYMENTS_ENABLED) and self.is_cloudpayments_configured()

    def get_cloudpayments_display_name(self) -> str:
        name = (self.CLOUDPAYMENTS_DISPLAY_NAME or '').strip()
        return name or 'CloudPayments'

    def is_freekassa_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(
            self.FREEKASSA_SHOP_ID,
            self.FREEKASSA_API_KEY,
            self.FREEKASSA_SECRET_WORD_1,
            self.FREEKASSA_SECRET_WORD_2,
        )

    def is_freekassa_enabled(self) -> bool:
        return bool(self.FREEKASSA_ENABLED) and self.is_freekassa_configured()

    def get_freekassa_display_name(self) -> str:
        name = (self.FREEKASSA_DISPLAY_NAME or '').strip()
        return name or 'Freekassa'

    def get_freekassa_display_name_html(self) -> str:
        return html.escape(self.get_freekassa_display_name())

    def is_freekassa_sbp_enabled(self) -> bool:
        return self.FREEKASSA_SBP_ENABLED and self.is_freekassa_enabled()

    def get_freekassa_sbp_display_name(self) -> str:
        name = (self.FREEKASSA_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (QR код)'

    def get_freekassa_sbp_display_name_html(self) -> str:
        return html.escape(self.get_freekassa_sbp_display_name())

    def is_freekassa_card_enabled(self) -> bool:
        return self.FREEKASSA_CARD_ENABLED and self.is_freekassa_enabled()

    def get_freekassa_card_display_name(self) -> str:
        name = (self.FREEKASSA_CARD_DISPLAY_NAME or '').strip()
        return name or 'Карта РФ'

    def get_freekassa_card_display_name_html(self) -> str:
        return html.escape(self.get_freekassa_card_display_name())

    def is_kassa_ai_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.KASSA_AI_SHOP_ID, self.KASSA_AI_API_KEY, self.KASSA_AI_SECRET_WORD_2)

    def is_kassa_ai_enabled(self) -> bool:
        return bool(self.KASSA_AI_ENABLED) and self.is_kassa_ai_configured()

    def get_kassa_ai_display_name(self) -> str:
        name = (self.KASSA_AI_DISPLAY_NAME or '').strip()
        return name or 'KassaAI'

    def get_kassa_ai_display_name_html(self) -> str:
        return html.escape(self.get_kassa_ai_display_name())

    def is_riopay_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.RIOPAY_API_TOKEN)

    def is_riopay_enabled(self) -> bool:
        return bool(self.RIOPAY_ENABLED) and self.is_riopay_configured()

    def get_riopay_display_name(self) -> str:
        name = (self.RIOPAY_DISPLAY_NAME or '').strip()
        return name or 'RioPay'

    def get_riopay_display_name_html(self) -> str:
        return html.escape(self.get_riopay_display_name())

    def is_severpay_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.SEVERPAY_MID, self.SEVERPAY_TOKEN)

    def is_severpay_enabled(self) -> bool:
        return bool(self.SEVERPAY_ENABLED) and self.is_severpay_configured()

    def get_severpay_display_name(self) -> str:
        name = (self.SEVERPAY_DISPLAY_NAME or '').strip()
        return name or 'SeverPay'

    def get_severpay_display_name_html(self) -> str:
        return html.escape(self.get_severpay_display_name())

    def is_apple_iap_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        environment = self.get_apple_iap_environment()
        return (
            bool((self.APPLE_IAP_KEY_ID or '').strip())
            and bool((self.APPLE_IAP_ISSUER_ID or '').strip())
            and bool((self.APPLE_IAP_BUNDLE_ID or '').strip())
            and environment in {'Sandbox', 'Production'}
            and (environment != 'Production' or self.APPLE_IAP_APP_APPLE_ID is not None)
            and bool(self.get_apple_iap_root_cert_paths())
            and bool(self.get_apple_iap_private_key())
        )

    def is_apple_iap_enabled(self) -> bool:
        environment = self.get_apple_iap_environment()
        return (
            self.APPLE_IAP_ENABLED
            and bool((self.APPLE_IAP_KEY_ID or '').strip())
            and bool((self.APPLE_IAP_ISSUER_ID or '').strip())
            and bool((self.APPLE_IAP_BUNDLE_ID or '').strip())
            and environment in {'Sandbox', 'Production'}
            and (environment != 'Production' or self.APPLE_IAP_APP_APPLE_ID is not None)
            and bool(self.get_apple_iap_root_cert_paths())
            and bool(self.get_apple_iap_private_key())
        )

    def get_apple_iap_environment(self) -> Literal['Sandbox', 'Production']:
        environment = (self.APPLE_IAP_ENVIRONMENT or '').strip()
        if environment == 'Sandbox':
            return 'Sandbox'
        return 'Production'

    def get_apple_iap_root_cert_paths(self) -> list[Path]:
        return [Path(path.strip()) for path in (self.APPLE_IAP_ROOT_CERTS_PATHS or '').split(',') if path.strip()]

    def get_apple_iap_products(self) -> dict[str, int]:
        """Return mapping of Apple product ID -> kopeks amount."""
        import json as _json

        try:
            products = _json.loads(self.APPLE_IAP_PRODUCTS)
            if not isinstance(products, dict):
                return {}
            normalized: dict[str, int] = {}
            for product_id, amount_kopeks in products.items():
                try:
                    amount = int(amount_kopeks)
                except (TypeError, ValueError):
                    continue
                product = str(product_id).strip()
                if product and amount > 0:
                    normalized[product] = amount
            return normalized
        except (TypeError, _json.JSONDecodeError):
            return {}

    def get_apple_iap_private_key(self) -> str | None:
        """Return the .p8 private key contents."""
        if self.APPLE_IAP_PRIVATE_KEY:
            return self.APPLE_IAP_PRIVATE_KEY
        if self.APPLE_IAP_PRIVATE_KEY_PATH:
            key_path = Path(self.APPLE_IAP_PRIVATE_KEY_PATH)
            try:
                return key_path.read_text().strip()
            except (OSError, UnicodeDecodeError) as error:
                logger.error(
                    'Failed to load Apple IAP private key file',
                    path=str(key_path),
                    error=str(error),
                    exc_info=True,
                )
                return None
        return None

    def is_rollypay_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.ROLLYPAY_API_KEY, self.ROLLYPAY_SIGNING_SECRET)

    def is_rollypay_enabled(self) -> bool:
        return bool(self.ROLLYPAY_ENABLED) and self.is_rollypay_configured()

    def get_rollypay_display_name(self) -> str:
        name = (self.ROLLYPAY_DISPLAY_NAME or '').strip()
        return name or 'RollyPay'

    def get_rollypay_display_name_html(self) -> str:
        return html.escape(self.get_rollypay_display_name())

    def is_overpay_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.OVERPAY_USERNAME, self.OVERPAY_PASSWORD, self.OVERPAY_PROJECT_ID)

    def is_overpay_enabled(self) -> bool:
        return bool(self.OVERPAY_ENABLED) and self.is_overpay_configured()

    def get_overpay_display_name(self) -> str:
        name = (self.OVERPAY_DISPLAY_NAME or '').strip()
        return name or 'Overpay'

    def get_overpay_display_name_html(self) -> str:
        return html.escape(self.get_overpay_display_name())

    def get_overpay_terminal_id(self, option: str | None = None) -> str | None:
        terminals = {
            'fps': self.OVERPAY_SBP_TERMINAL_ID,
            'card': self.OVERPAY_CARD_TERMINAL_ID,
            'int': self.OVERPAY_INT_TERMINAL_ID,
        }
        return terminals.get(option or '') or self.OVERPAY_PROJECT_ID

    def is_overpay_int_enabled(self) -> bool:
        return self.is_overpay_enabled() and self.OVERPAY_INT_ENABLED and self.OVERPAY_RUB_PER_EUR > 0

    def is_overpay_sbp_direct_qr_enabled(self) -> bool:
        return self.OVERPAY_SBP_DIRECT_QR and bool((self.OVERPAY_SERVER_IP or '').strip())

    def is_aurapay_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.AURAPAY_API_KEY, self.AURAPAY_SHOP_ID, self.AURAPAY_SECRET_KEY)

    def is_aurapay_enabled(self) -> bool:
        return bool(self.AURAPAY_ENABLED) and self.is_aurapay_configured()

    def get_aurapay_display_name(self) -> str:
        name = (self.AURAPAY_DISPLAY_NAME or '').strip()
        return name or 'AuraPay'

    def get_aurapay_display_name_html(self) -> str:
        return html.escape(self.get_aurapay_display_name())

    def is_aurapay_sbp_enabled(self) -> bool:
        return self.AURAPAY_SBP_ENABLED and self.is_aurapay_enabled()

    def get_aurapay_sbp_display_name(self) -> str:
        name = (self.AURAPAY_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (AuraPay)'

    def get_aurapay_sbp_display_name_html(self) -> str:
        return html.escape(self.get_aurapay_sbp_display_name())

    def is_aurapay_card_enabled(self) -> bool:
        return self.AURAPAY_CARD_ENABLED and self.is_aurapay_enabled()

    def get_aurapay_card_display_name(self) -> str:
        name = (self.AURAPAY_CARD_DISPLAY_NAME or '').strip()
        return name or 'Карта (AuraPay)'

    def get_aurapay_card_display_name_html(self) -> str:
        return html.escape(self.get_aurapay_card_display_name())

    def is_antilopay_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(
            self.ANTILOPAY_SECRET_ID,
            self.ANTILOPAY_PRIVATE_KEY,
            self.ANTILOPAY_PUBLIC_KEY,
            self.ANTILOPAY_PROJECT_ID,
        )

    def is_antilopay_enabled(self) -> bool:
        return bool(self.ANTILOPAY_ENABLED) and self.is_antilopay_configured()

    def get_antilopay_display_name(self) -> str:
        name = (self.ANTILOPAY_DISPLAY_NAME or '').strip()
        return name or 'Antilopay'

    def get_antilopay_display_name_html(self) -> str:
        return html.escape(self.get_antilopay_display_name())

    def is_antilopay_sbp_enabled(self) -> bool:
        return self.ANTILOPAY_SBP_ENABLED and self.is_antilopay_enabled()

    def get_antilopay_sbp_display_name(self) -> str:
        name = (self.ANTILOPAY_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (Antilopay)'

    def get_antilopay_sbp_display_name_html(self) -> str:
        return html.escape(self.get_antilopay_sbp_display_name())

    def is_antilopay_card_enabled(self) -> bool:
        return self.ANTILOPAY_CARD_ENABLED and self.is_antilopay_enabled()

    def get_antilopay_card_display_name(self) -> str:
        name = (self.ANTILOPAY_CARD_DISPLAY_NAME or '').strip()
        return name or 'Карта (Antilopay)'

    def get_antilopay_card_display_name_html(self) -> str:
        return html.escape(self.get_antilopay_card_display_name())

    def is_antilopay_sberpay_enabled(self) -> bool:
        return self.ANTILOPAY_SBERPAY_ENABLED and self.is_antilopay_enabled()

    def get_antilopay_sberpay_display_name(self) -> str:
        name = (self.ANTILOPAY_SBERPAY_DISPLAY_NAME or '').strip()
        return name or 'SberPay (Antilopay)'

    def get_antilopay_sberpay_display_name_html(self) -> str:
        return html.escape(self.get_antilopay_sberpay_display_name())

    def is_jupiter_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.JUPITER_TOKEN, self.JUPITER_SECRET)

    def is_jupiter_enabled(self) -> bool:
        return bool(self.JUPITER_ENABLED) and self.is_jupiter_configured()

    def get_jupiter_display_name(self) -> str:
        name = (self.JUPITER_DISPLAY_NAME or '').strip()
        return name or 'Jupiter'

    def get_jupiter_display_name_html(self) -> str:
        return html.escape(self.get_jupiter_display_name())

    def is_jupiter_sbp_enabled(self) -> bool:
        return self.JUPITER_SBP_ENABLED and self.is_jupiter_enabled()

    def get_jupiter_sbp_display_name(self) -> str:
        name = (self.JUPITER_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (Jupiter)'

    def get_jupiter_sbp_display_name_html(self) -> str:
        return html.escape(self.get_jupiter_sbp_display_name())

    def is_cispay_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.CISPAY_SHOP_ID, self.CISPAY_API_KEY)

    def is_cispay_enabled(self) -> bool:
        # Пустая строка так же непригодна, как None: с пустым ключом HMAC вебхука
        # тривиально подделывается, поэтому включаем только при непустых значениях.
        return bool(self.CISPAY_ENABLED) and self.is_cispay_configured() and self.CISPAY_CURRENCY.upper() == 'RUB'

    def get_cispay_display_name(self) -> str:
        name = (self.CISPAY_DISPLAY_NAME or '').strip()
        return name or 'CisPay'

    def get_cispay_display_name_html(self) -> str:
        return html.escape(self.get_cispay_display_name())

    def get_cispay_methods(self) -> list[str]:
        # Legacy generic setup permits fiat only; crypto always requires opt-in.
        methods = []
        if self.CISPAY_CARD_ENABLED:
            methods.append('card')
        if self.CISPAY_SBP_ENABLED:
            methods.append('sbp')
        if not methods:
            methods = ['card', 'sbp']
        if self.CISPAY_CRYPTO_ENABLED:
            methods.append('crypto')
        return methods

    def is_cispay_crypto_enabled(self) -> bool:
        return self.CISPAY_CRYPTO_ENABLED and self.is_cispay_enabled()

    def get_cispay_crypto_display_name(self) -> str:
        return (self.CISPAY_CRYPTO_DISPLAY_NAME or '').strip() or 'Криптовалюта (CisPay)'

    def is_cispay_card_enabled(self) -> bool:
        return self.CISPAY_CARD_ENABLED and self.is_cispay_enabled()

    def get_cispay_card_display_name(self) -> str:
        name = (self.CISPAY_CARD_DISPLAY_NAME or '').strip()
        return name or 'Карта (CisPay)'

    def get_cispay_card_display_name_html(self) -> str:
        return html.escape(self.get_cispay_card_display_name())

    def is_cispay_sbp_enabled(self) -> bool:
        return self.CISPAY_SBP_ENABLED and self.is_cispay_enabled()

    def get_cispay_sbp_display_name(self) -> str:
        name = (self.CISPAY_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (CisPay)'

    def get_cispay_sbp_display_name_html(self) -> str:
        return html.escape(self.get_cispay_sbp_display_name())

    def is_cashera_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.CASHERA_API_KEY, self.CASHERA_API_SECRET)

    def is_cashera_enabled(self) -> bool:
        # Секрет обязателен наравне с ключом: вебхук подтверждается сравнением X-Secret,
        # и с пустым секретом его подделал бы кто угодно.
        return bool(self.CASHERA_ENABLED) and self.is_cashera_configured()

    def get_cashera_display_name(self) -> str:
        name = (self.CASHERA_DISPLAY_NAME or '').strip()
        return name or 'Cashera'

    def get_cashera_display_name_html(self) -> str:
        return html.escape(self.get_cashera_display_name())

    def is_cashera_recurrent_enabled(self) -> bool:
        return self.is_cashera_enabled() and self.CASHERA_RECURRENT_ENABLED

    @staticmethod
    def get_cashera_method_definitions() -> dict[str, dict[str, str]]:
        return {
            'sbp': {'name': 'СБП', 'title': '🏦 СБП'},
            'card': {'name': 'Банковская карта', 'title': '💳 Банковская карта'},
            'mastercard': {'name': 'Зарубежная карта', 'title': '🌍 Зарубежная карта'},
            'crypto': {'name': 'Криптовалюта', 'title': '🪙 Криптовалюта'},
            'cryptobot': {'name': 'CryptoBot', 'title': '🤖 CryptoBot'},
        }

    def get_cashera_active_methods(self) -> list[str]:
        known = self.get_cashera_method_definitions()
        methods: list[str] = []
        for part in str(self.CASHERA_ACTIVE_METHODS or '').replace(';', ',').split(','):
            code = part.strip().lower()
            if not code:
                continue
            if code not in known:
                logger.warning('Некорректный код метода Cashera', part=part)
                continue
            if code not in methods:
                methods.append(code)
        return methods or ['sbp']

    def get_cashera_method_display_name(self, method_code: str) -> str:
        info = self.get_cashera_method_definitions().get(method_code)
        return info['name'] if info else method_code

    def get_cashera_method_display_title(self, method_code: str) -> str:
        info = self.get_cashera_method_definitions().get(method_code)
        return info['title'] if info else f'Cashera {method_code}'

    def get_cashera_return_url(self) -> str | None:
        if self.CASHERA_RETURN_URL:
            return self.CASHERA_RETURN_URL
        if self.WEBHOOK_URL:
            return f'{self.WEBHOOK_URL}/payment-success'
        return None

    def get_cashera_failed_url(self) -> str | None:
        if self.CASHERA_FAILED_URL:
            return self.CASHERA_FAILED_URL
        if self.WEBHOOK_URL:
            return f'{self.WEBHOOK_URL}/payment-failed'
        return None

    def get_cashera_callback_url(self) -> str | None:
        """Адрес вебхука: Cashera требует HTTPS на публичном хосте, иначе 422.

        Без WEBHOOK_URL не передаём ничего — тогда Cashera берёт адрес из настроек
        мерчанта (если и там пусто, платёж не создастся: 403).
        """
        if not self.WEBHOOK_URL:
            return None
        return f'{self.WEBHOOK_URL.rstrip("/")}{self.CASHERA_WEBHOOK_PATH}'

    def is_payhot_configured(self) -> bool:
        return _credentials_present(self.PAYHOT_API_KEY, self.PAYHOT_WEBHOOK_SECRET)

    def is_payhot_enabled(self) -> bool:
        return self.PAYHOT_ENABLED and self.is_payhot_configured() and bool(self.get_payhot_methods())

    def get_payhot_methods(self) -> list[str]:
        allowed = {'card', 'sbp', 'sberpay', 'crypto', 'applepay', 'googlepay'}
        return list(
            dict.fromkeys(
                method.strip().lower()
                for method in self.PAYHOT_PAYMENT_METHODS.split(',')
                if method.strip().lower() in allowed
            )
        )

    def get_payhot_display_name(self) -> str:
        from app.services.payment_method_config_service import get_display_name_override

        return get_display_name_override('payhot') or (self.PAYHOT_DISPLAY_NAME or '').strip() or 'PayHot'

    def get_payhot_display_name_html(self) -> str:
        return html.escape(self.get_payhot_display_name())

    def is_anore_configured(self) -> bool:
        account_key = (self.ANORE_API_KEY or '').startswith('an_')
        return _credentials_present(self.ANORE_API_KEY, self.ANORE_SECRET_KEY) and (
            not account_key or (self.ANORE_SHOP_ID is not None and self.ANORE_SHOP_ID > 0)
        )

    def is_anore_enabled(self) -> bool:
        return self.ANORE_ENABLED and self.is_anore_configured() and bool(self.get_anore_methods())

    def get_anore_methods(self) -> list[str]:
        allowed = {'sbp', 'card', 'yoomoney', 'crypto'}
        return list(
            dict.fromkeys(
                method.strip().lower()
                for method in self.ANORE_PAYMENT_METHODS.split(',')
                if method.strip().lower() in allowed
            )
        )

    def get_anore_display_name(self) -> str:
        from app.services.payment_method_config_service import get_display_name_override

        return get_display_name_override('anore') or (self.ANORE_DISPLAY_NAME or '').strip() or 'Anore'

    def get_anore_display_name_html(self) -> str:
        return html.escape(self.get_anore_display_name())

    def is_tabpay_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.TABPAY_API_KEY, self.TABPAY_WEBHOOK_SECRET)

    def is_tabpay_enabled(self) -> bool:
        # Секрет вебхука обязателен наравне с API-ключом: без него подпись
        # X-Signature-V2 не проверить, и вебхук пришлось бы принимать вслепую.
        return bool(self.TABPAY_ENABLED) and self.is_tabpay_configured()

    def get_tabpay_display_name(self) -> str:
        name = (self.TABPAY_DISPLAY_NAME or '').strip()
        return name or 'TabPay'

    def get_tabpay_display_name_html(self) -> str:
        return html.escape(self.get_tabpay_display_name())

    def is_tabpay_card_enabled(self) -> bool:
        return self.TABPAY_CARD_ENABLED and self.is_tabpay_enabled()

    def get_tabpay_card_display_name(self) -> str:
        name = (self.TABPAY_CARD_DISPLAY_NAME or '').strip()
        return name or 'Карта (TabPay)'

    def get_tabpay_card_display_name_html(self) -> str:
        return html.escape(self.get_tabpay_card_display_name())

    def is_tabpay_sbp_enabled(self) -> bool:
        return self.TABPAY_SBP_ENABLED and self.is_tabpay_enabled()

    def get_tabpay_sbp_display_name(self) -> str:
        name = (self.TABPAY_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (TabPay)'

    def get_tabpay_sbp_display_name_html(self) -> str:
        return html.escape(self.get_tabpay_sbp_display_name())

    def is_paritypay_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.PARITYPAY_SHOP_ID, self.PARITYPAY_SECRET_KEY, self.PARITYPAY_CALLBACK_SECRET)

    def is_paritypay_enabled(self) -> bool:
        # Ключ уведомлений обязателен наравне с ключом запросов: без него подпись
        # X-SIGNATURE не проверить, и уведомление пришлось бы принимать вслепую.
        return bool(self.PARITYPAY_ENABLED) and self.is_paritypay_configured()

    def get_paritypay_display_name(self) -> str:
        name = (self.PARITYPAY_DISPLAY_NAME or '').strip()
        return name or 'ParityPay'

    def get_paritypay_display_name_html(self) -> str:
        return html.escape(self.get_paritypay_display_name())

    def is_lolzteam_configured(self) -> bool:
        """Есть ли учётные данные Lolzteam Market — без учёта флага включения."""
        return _credentials_present(self.LOLZTEAM_API_TOKEN, self.LOLZTEAM_MERCHANT_ID, self.LOLZTEAM_SECRET_KEY)

    def is_lolzteam_enabled(self) -> bool:
        return bool(self.LOLZTEAM_ENABLED) and self.is_lolzteam_configured()

    def get_lolzteam_display_name(self) -> str:
        name = (self.LOLZTEAM_DISPLAY_NAME or '').strip()
        return name or 'Lolzteam'

    def get_lolzteam_display_name_html(self) -> str:
        return html.escape(self.get_lolzteam_display_name())

    def get_lolzteam_currency(self) -> str:
        currency = (self.LOLZTEAM_CURRENCY or 'rub').strip().lower()
        return currency or 'rub'

    def get_lolzteam_return_url(self) -> str | None:
        if self.LOLZTEAM_RETURN_URL:
            return self.LOLZTEAM_RETURN_URL
        if self.WEBHOOK_URL:
            return f'{self.WEBHOOK_URL.rstrip("/")}/payment-success'
        return None

    def get_lolzteam_callback_url(self) -> str | None:
        if self.LOLZTEAM_WEBHOOK_URL:
            return self.LOLZTEAM_WEBHOOK_URL.strip() or None
        if not self.WEBHOOK_URL:
            return None
        return f'{self.WEBHOOK_URL.rstrip("/")}{self.LOLZTEAM_WEBHOOK_PATH}'

    def is_paritypay_card_enabled(self) -> bool:
        return self.PARITYPAY_CARD_ENABLED and self.is_paritypay_enabled()

    def get_paritypay_card_display_name(self) -> str:
        name = (self.PARITYPAY_CARD_DISPLAY_NAME or '').strip()
        return name or 'Карта (ParityPay)'

    def get_paritypay_card_display_name_html(self) -> str:
        return html.escape(self.get_paritypay_card_display_name())

    def is_paritypay_sbp_enabled(self) -> bool:
        return self.PARITYPAY_SBP_ENABLED and self.is_paritypay_enabled()

    def get_paritypay_sbp_display_name(self) -> str:
        name = (self.PARITYPAY_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (ParityPay)'

    def get_paritypay_sbp_display_name_html(self) -> str:
        return html.escape(self.get_paritypay_sbp_display_name())

    def is_donut_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.DONUT_TOKEN, self.DONUT_SECRET)

    def is_donut_enabled(self) -> bool:
        return bool(self.DONUT_ENABLED) and self.is_donut_configured()

    def get_donut_display_name(self) -> str:
        name = (self.DONUT_DISPLAY_NAME or '').strip()
        return name or 'Donut'

    def get_donut_display_name_html(self) -> str:
        return html.escape(self.get_donut_display_name())

    def is_donut_card_enabled(self) -> bool:
        return self.DONUT_CARD_ENABLED and self.is_donut_enabled()

    def get_donut_card_display_name(self) -> str:
        name = (self.DONUT_CARD_DISPLAY_NAME or '').strip()
        return name or 'Карта (Donut)'

    def get_donut_card_display_name_html(self) -> str:
        return html.escape(self.get_donut_card_display_name())

    def is_donut_sbp_enabled(self) -> bool:
        return self.DONUT_SBP_ENABLED and self.is_donut_enabled()

    def get_donut_sbp_display_name(self) -> str:
        name = (self.DONUT_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (Donut)'

    def get_donut_sbp_display_name_html(self) -> str:
        return html.escape(self.get_donut_sbp_display_name())

    def is_donut_sbp_qr_enabled(self) -> bool:
        return self.DONUT_SBP_QR_ENABLED and self.is_donut_enabled()

    def get_donut_sbp_qr_display_name(self) -> str:
        name = (self.DONUT_SBP_QR_DISPLAY_NAME or '').strip()
        return name or 'СБП QR (Donut)'

    def get_donut_sbp_qr_display_name_html(self) -> str:
        return html.escape(self.get_donut_sbp_qr_display_name())

    def is_lava_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.LAVA_SHOP_ID, self.LAVA_SECRET_KEY, self.LAVA_WEBHOOK_SECRET)

    def is_lava_enabled(self) -> bool:
        return bool(self.LAVA_ENABLED) and self.is_lava_configured()

    def get_lava_display_name(self) -> str:
        name = (self.LAVA_DISPLAY_NAME or '').strip()
        return name or 'Lava'

    def get_lava_display_name_html(self) -> str:
        return html.escape(self.get_lava_display_name())

    def is_lava_card_enabled(self) -> bool:
        return self.LAVA_CARD_ENABLED and self.is_lava_enabled()

    def get_lava_card_display_name(self) -> str:
        name = (self.LAVA_CARD_DISPLAY_NAME or '').strip()
        return name or 'Карта (Lava)'

    def get_lava_card_display_name_html(self) -> str:
        return html.escape(self.get_lava_card_display_name())

    def is_lava_sbp_enabled(self) -> bool:
        return self.LAVA_SBP_ENABLED and self.is_lava_enabled()

    def get_lava_sbp_display_name(self) -> str:
        name = (self.LAVA_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (Lava)'

    def get_lava_sbp_display_name_html(self) -> str:
        return html.escape(self.get_lava_sbp_display_name())

    def is_lava_recurrent_enabled(self) -> bool:
        return self.LAVA_RECURRENT_ENABLED and self.is_lava_enabled()

    def is_etoplatezhi_configured(self) -> bool:
        """Есть ли учётные данные провайдера — без учёта флага включения."""
        return _credentials_present(self.ETOPLATEZHI_PROJECT_ID, self.ETOPLATEZHI_SECRET_KEY)

    def is_etoplatezhi_enabled(self) -> bool:
        return bool(self.ETOPLATEZHI_ENABLED) and self.is_etoplatezhi_configured()

    def get_etoplatezhi_display_name(self) -> str:
        name = (self.ETOPLATEZHI_DISPLAY_NAME or '').strip()
        return name or 'Etoplatezhi'

    def get_etoplatezhi_display_name_html(self) -> str:
        return html.escape(self.get_etoplatezhi_display_name())

    def is_etoplatezhi_sbp_enabled(self) -> bool:
        return self.ETOPLATEZHI_SBP_ENABLED and self.is_etoplatezhi_enabled()

    def get_etoplatezhi_sbp_display_name(self) -> str:
        name = (self.ETOPLATEZHI_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (Etoplatezhi)'

    def get_etoplatezhi_sbp_display_name_html(self) -> str:
        return html.escape(self.get_etoplatezhi_sbp_display_name())

    def is_etoplatezhi_card_enabled(self) -> bool:
        return self.ETOPLATEZHI_CARD_ENABLED and self.is_etoplatezhi_enabled()

    def get_etoplatezhi_card_display_name(self) -> str:
        name = (self.ETOPLATEZHI_CARD_DISPLAY_NAME or '').strip()
        return name or 'Карта (Etoplatezhi)'

    def get_etoplatezhi_card_display_name_html(self) -> str:
        return html.escape(self.get_etoplatezhi_card_display_name())

    def is_kassa_ai_sbp_enabled(self) -> bool:
        return self.KASSA_AI_SBP_ENABLED and self.is_kassa_ai_enabled()

    def get_kassa_ai_sbp_display_name(self) -> str:
        name = (self.KASSA_AI_SBP_DISPLAY_NAME or '').strip()
        return name or 'СБП (KassaAI)'

    def get_kassa_ai_sbp_display_name_html(self) -> str:
        return html.escape(self.get_kassa_ai_sbp_display_name())

    def is_kassa_ai_card_enabled(self) -> bool:
        return self.KASSA_AI_CARD_ENABLED and self.is_kassa_ai_enabled()

    def get_kassa_ai_card_display_name(self) -> str:
        name = (self.KASSA_AI_CARD_DISPLAY_NAME or '').strip()
        return name or 'Карта (KassaAI)'

    def get_kassa_ai_card_display_name_html(self) -> str:
        return html.escape(self.get_kassa_ai_card_display_name())

    def is_kassa_ai_sberpay_enabled(self) -> bool:
        return self.KASSA_AI_SBERPAY_ENABLED and self.is_kassa_ai_enabled()

    def get_kassa_ai_sberpay_display_name(self) -> str:
        name = (self.KASSA_AI_SBERPAY_DISPLAY_NAME or '').strip()
        return name or 'SberPay (KassaAI)'

    def get_kassa_ai_sberpay_display_name_html(self) -> str:
        return html.escape(self.get_kassa_ai_sberpay_display_name())

    def is_payment_verification_auto_check_enabled(self) -> bool:
        return self.PAYMENT_VERIFICATION_AUTO_CHECK_ENABLED

    def get_payment_verification_auto_check_interval(self) -> int:
        try:
            minutes = int(self.PAYMENT_VERIFICATION_AUTO_CHECK_INTERVAL_MINUTES)
        except (TypeError, ValueError):  # pragma: no cover - защитная проверка конфигурации
            minutes = 10

        if minutes <= 0:
            logger.warning(
                'Некорректный интервал автопроверки платежей: . Используется значение по умолчанию 10 минут.',
                PAYMENT_VERIFICATION_AUTO_CHECK_INTERVAL_MINUTES=self.PAYMENT_VERIFICATION_AUTO_CHECK_INTERVAL_MINUTES,
            )
            return 10

        return minutes

    def get_cryptobot_base_url(self) -> str:
        if self.CRYPTOBOT_TESTNET:
            return 'https://testnet-pay.crypt.bot'
        return self.CRYPTOBOT_BASE_URL

    def get_cryptobot_assets(self) -> list[str]:
        try:
            assets = self.CRYPTOBOT_ASSETS.strip()
            if not assets:
                return ['USDT', 'TON']
            return [asset.strip() for asset in assets.split(',') if asset.strip()]
        except (ValueError, AttributeError):
            return ['USDT', 'TON']

    def get_cryptobot_invoice_expires_seconds(self) -> int:
        return self.CRYPTOBOT_INVOICE_EXPIRES_HOURS * 3600

    def get_heleket_markup_percent(self) -> float:
        try:
            return float(self.HELEKET_MARKUP_PERCENT)
        except (TypeError, ValueError):
            return 0.0

    def get_heleket_lifetime(self) -> int:
        try:
            value = int(self.HELEKET_INVOICE_LIFETIME)
        except (TypeError, ValueError):
            value = 3600
        return max(300, min(43200, value))

    def get_heleket_callback_url(self) -> str | None:
        if self.HELEKET_CALLBACK_URL:
            return self.HELEKET_CALLBACK_URL
        if self.WEBHOOK_URL:
            return f'{self.WEBHOOK_URL}{self.HELEKET_WEBHOOK_PATH}'
        return None

    def is_happ_cryptolink_mode(self) -> bool:
        return self.CONNECT_BUTTON_MODE == 'happ_cryptolink'

    def is_happ_download_button_enabled(self) -> bool:
        return self.is_happ_cryptolink_mode() and self.CONNECT_BUTTON_HAPP_DOWNLOAD_ENABLED

    def should_hide_subscription_link(self) -> bool:
        """Returns True when subscription links must be hidden from the interface."""

        if self.is_happ_cryptolink_mode():
            return False
        return self.HIDE_SUBSCRIPTION_LINK

    def is_contests_enabled(self) -> bool:
        if getattr(self, 'CONTESTS_ENABLED', False):
            return True
        # legacy fallback
        return bool(getattr(self, 'REFERRAL_CONTESTS_ENABLED', False))

    def is_referral_contests_enabled(self) -> bool:
        # kept for backward compatibility
        return self.is_contests_enabled()

    def get_happ_cryptolink_redirect_template(self) -> str | None:
        template = (self.HAPP_CRYPTOLINK_REDIRECT_TEMPLATE or '').strip()
        return template or None

    def get_incy_provider_name(self) -> str | None:
        name = (self.INCY_CRYPTOLINK_PROVIDER_NAME or '').strip()
        return name or None

    def get_happ_download_link(self, platform: str) -> str | None:
        platform_key = platform.lower()

        if platform_key == 'pc':
            platform_key = 'windows'

        links = {
            'ios': (self.HAPP_DOWNLOAD_LINK_IOS or '').strip(),
            'android': (self.HAPP_DOWNLOAD_LINK_ANDROID or '').strip(),
            'macos': (self.HAPP_DOWNLOAD_LINK_MACOS or '').strip(),
            'windows': ((self.HAPP_DOWNLOAD_LINK_WINDOWS or '').strip() or (self.HAPP_DOWNLOAD_LINK_PC or '').strip()),
        }
        link = links.get(platform_key)
        return link or None

    def is_maintenance_mode(self) -> bool:
        return self.MAINTENANCE_MODE

    def get_maintenance_message(self) -> str:
        return self.MAINTENANCE_MESSAGE

    def get_maintenance_check_interval(self) -> int:
        return self.MAINTENANCE_CHECK_INTERVAL

    def get_maintenance_retry_attempts(self) -> int:
        try:
            attempts = int(self.MAINTENANCE_RETRY_ATTEMPTS)
        except (TypeError, ValueError):
            attempts = 1
        return max(1, attempts)

    def is_base_promo_group_period_discount_enabled(self) -> bool:
        return self.BASE_PROMO_GROUP_PERIOD_DISCOUNTS_ENABLED

    def get_base_promo_group_period_discounts(self) -> dict[int, int]:
        try:
            config_str = (self.BASE_PROMO_GROUP_PERIOD_DISCOUNTS or '').strip()
            if not config_str:
                return {}

            discounts: dict[int, int] = {}
            for part in config_str.split(','):
                part = part.strip()
                if not part:
                    continue

                period_and_discount = part.split(':')
                if len(period_and_discount) != 2:
                    continue

                period_str, discount_str = period_and_discount
                try:
                    period_days = int(period_str.strip())
                    discount_percent = int(discount_str.strip())
                except ValueError:
                    continue

                discounts[period_days] = max(0, min(100, discount_percent))

            return discounts
        except Exception:
            return {}

    def get_base_promo_group_period_discount(self, period_days: int | None) -> int:
        if not period_days or not self.is_base_promo_group_period_discount_enabled():
            return 0

        discounts = self.get_base_promo_group_period_discounts()
        return discounts.get(period_days, 0)

    def is_maintenance_auto_enable(self) -> bool:
        return self.MAINTENANCE_AUTO_ENABLE

    def is_maintenance_monitoring_enabled(self) -> bool:
        return self.MAINTENANCE_MONITORING_ENABLED

    def get_available_subscription_periods(self) -> list[int]:
        """
        Возвращает доступные периоды подписки.
        Использует AVAILABLE_SUBSCRIPTION_PERIODS для фильтрации.
        Не фильтрует по цене, т.к. в режиме classic базовая цена может быть 0.
        """

        # Получаем разрешённые периоды из настройки
        try:
            periods_str = self.AVAILABLE_SUBSCRIPTION_PERIODS
            if not periods_str or not periods_str.strip():
                allowed_periods = {14, 30, 60, 90, 180, 360}
            else:
                allowed_periods = set()
                for period_str in periods_str.split(','):
                    period_str = period_str.strip()
                    if period_str:
                        allowed_periods.add(int(period_str))
        except (ValueError, AttributeError):
            allowed_periods = {14, 30, 60, 90, 180, 360}

        # Возвращаем только разрешённые периоды (без фильтрации по цене,
        # т.к. в режиме classic цена складывается из серверов/трафика/устройств)
        periods = sorted(allowed_periods)

        return periods or [30, 90, 180]

    def get_available_renewal_periods(self) -> list[int]:
        """
        Возвращает доступные периоды продления.
        Использует AVAILABLE_RENEWAL_PERIODS для фильтрации.
        Не фильтрует по цене, т.к. в режиме classic базовая цена может быть 0.
        """
        # Получаем разрешённые периоды из настройки
        try:
            periods_str = self.AVAILABLE_RENEWAL_PERIODS
            if not periods_str or not periods_str.strip():
                allowed_periods = {30, 60, 90, 180, 360}
            else:
                allowed_periods = set()
                for period_str in periods_str.split(','):
                    period_str = period_str.strip()
                    if period_str:
                        allowed_periods.add(int(period_str))
        except (ValueError, AttributeError):
            allowed_periods = {30, 60, 90, 180, 360}

        # Возвращаем только разрешённые периоды (без фильтрации по цене)
        periods = sorted(allowed_periods)

        return periods or [30, 90, 180]

    def get_configured_subscription_periods(self) -> list[int]:
        """
        Возвращает настроенные периоды подписки из AVAILABLE_SUBSCRIPTION_PERIODS.
        БЕЗ фильтрации по ценам - используется для админки.
        """
        try:
            periods_str = self.AVAILABLE_SUBSCRIPTION_PERIODS
            if not periods_str or not periods_str.strip():
                return [14, 30, 60, 90, 180, 360]

            periods = []
            for period_str in periods_str.split(','):
                period_str = period_str.strip()
                if period_str:
                    periods.append(int(period_str))
            return sorted(periods) if periods else [14, 30, 60, 90, 180, 360]
        except (ValueError, AttributeError):
            return [14, 30, 60, 90, 180, 360]

    def get_configured_renewal_periods(self) -> list[int]:
        """
        Возвращает настроенные периоды продления из AVAILABLE_RENEWAL_PERIODS.
        БЕЗ фильтрации по ценам - используется для админки.
        """
        try:
            periods_str = self.AVAILABLE_RENEWAL_PERIODS
            if not periods_str or not periods_str.strip():
                return [30, 60, 90, 180, 360]

            periods = []
            for period_str in periods_str.split(','):
                period_str = period_str.strip()
                if period_str:
                    periods.append(int(period_str))
            return sorted(periods) if periods else [30, 60, 90, 180, 360]
        except (ValueError, AttributeError):
            return [30, 60, 90, 180, 360]

    def get_balance_payment_description(
        self, amount_kopeks: int, telegram_user_id: int | None = None, user_db_id: int | None = None
    ) -> str:
        # Базовое описание
        description = f'{self.PAYMENT_BALANCE_DESCRIPTION} на {self.format_price(amount_kopeks)}'

        # Добавляем идентификатор пользователя (TG ID приоритет, fallback на DB ID)
        if telegram_user_id is not None:
            description += f' (ID {telegram_user_id})'
        elif user_db_id is not None:
            description += f' (U{user_db_id})'

        # Формируем финальную строку по шаблону
        return self.PAYMENT_BALANCE_TEMPLATE.format(service_name=self.PAYMENT_SERVICE_NAME, description=description)

    def get_subscription_payment_description(self, period_days: int, amount_kopeks: int) -> str:
        return self.PAYMENT_SUBSCRIPTION_TEMPLATE.format(
            service_name=self.PAYMENT_SERVICE_NAME,
            description=f'{self.PAYMENT_SUBSCRIPTION_DESCRIPTION} на {period_days} дней',
        )

    def get_custom_payment_description(self, description: str) -> str:
        return self.PAYMENT_BALANCE_TEMPLATE.format(service_name=self.PAYMENT_SERVICE_NAME, description=description)

    def get_stars_rate(self) -> float:
        return self.TELEGRAM_STARS_RATE_RUB

    def get_telegram_stars_display_name(self) -> str:
        name = (self.TELEGRAM_STARS_DISPLAY_NAME or '').strip()
        return name or 'Telegram Stars'

    def stars_to_rubles(self, stars: int) -> float:
        return stars * self.get_stars_rate()

    def rubles_to_stars(self, rubles: float) -> int:
        rate = self.get_stars_rate()
        if rate <= 0:
            raise ValueError('Stars rate must be positive')
        return max(1, round(rubles / rate))

    def get_admin_notifications_chat_id(self) -> int | None:
        if not self.ADMIN_NOTIFICATIONS_CHAT_ID:
            return None

        try:
            return int(self.ADMIN_NOTIFICATIONS_CHAT_ID)
        except (ValueError, TypeError):
            return None

    def is_admin_notifications_enabled(self) -> bool:
        return self.ADMIN_NOTIFICATIONS_ENABLED and self.get_admin_notifications_chat_id() is not None

    def get_backup_send_chat_id(self) -> int | None:
        if not self.BACKUP_SEND_CHAT_ID:
            return None

        try:
            return int(self.BACKUP_SEND_CHAT_ID)
        except (ValueError, TypeError):
            return None

    def is_backup_send_enabled(self) -> bool:
        return self.BACKUP_SEND_ENABLED and self.get_backup_send_chat_id() is not None

    def get_backup_archive_password(self) -> str | None:
        password = (self.BACKUP_ARCHIVE_PASSWORD or '').strip()
        return password or None

    # === Log Rotation Methods ===

    def is_log_rotation_enabled(self) -> bool:
        """Проверить, включена ли новая система ротации логов."""
        return self.LOG_ROTATION_ENABLED

    def get_log_rotation_chat_id(self) -> int | None:
        """Получить ID канала для отправки логов.

        Если LOG_ROTATION_CHAT_ID не задан, использует BACKUP_SEND_CHAT_ID.
        """
        chat_id = self.LOG_ROTATION_CHAT_ID or self.BACKUP_SEND_CHAT_ID
        if not chat_id:
            return None

        try:
            return int(chat_id)
        except (ValueError, TypeError):
            return None

    def get_log_rotation_topic_id(self) -> int | None:
        """Получить ID топика для отправки логов.

        Если LOG_ROTATION_TOPIC_ID не задан, использует BACKUP_SEND_TOPIC_ID.
        """
        topic_id = self.LOG_ROTATION_TOPIC_ID
        if topic_id is not None:
            return topic_id
        return self.BACKUP_SEND_TOPIC_ID

    def get_referral_settings(self) -> dict:
        return {
            'program_enabled': self.is_referral_program_enabled(),
            'minimum_topup_kopeks': self.REFERRAL_MINIMUM_TOPUP_KOPEKS,
            'first_topup_bonus_kopeks': self.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS,
            'inviter_bonus_kopeks': self.REFERRAL_INVITER_BONUS_KOPEKS,
            'commission_percent': self.REFERRAL_COMMISSION_PERCENT,
            'first_payment_commission_percent': self.REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT,
            'recurring_commission_tiers': self.REFERRAL_RECURRING_COMMISSION_TIERS,
            'notifications_enabled': self.REFERRAL_NOTIFICATIONS_ENABLED,
            'reward_scheme': self.REFERRAL_REWARD_SCHEME,
            'levels_mode': self.get_referral_levels_mode(),
            'allow_days_target_choice': self.is_referral_days_target_choice_enabled(),
            'allow_reward_kind_choice': self.is_referral_reward_kind_choice_enabled(),
            # Через геттер, а не сырым полем: сырое отдавало бы 999 или 0 —
            # значения, которые расчёт всё равно приводит к границам, так что
            # потребители видели бы не ту глубину, по которой бот платит.
            'max_level_depth': self.get_referral_max_level_depth(),
            'withdrawal_enabled': self.REFERRAL_WITHDRAWAL_ENABLED,
            'withdrawal_min_amount_kopeks': self.REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS,
            'withdrawal_cooldown_days': self.REFERRAL_WITHDRAWAL_COOLDOWN_DAYS,
        }

    def is_referral_withdrawal_enabled(self) -> bool:
        """Проверяет, включена ли функция вывода реферального баланса."""
        return self.is_referral_program_enabled() and self.REFERRAL_WITHDRAWAL_ENABLED

    def is_referral_levels_scheme(self) -> bool:
        """Включена ли многоуровневая схема наград."""
        return str(self.REFERRAL_REWARD_SCHEME or '').strip().lower() == 'levels'

    def get_referral_levels_mode(self) -> str:
        """Что означает номер уровня: глубина цепочки ('chain') или ранг ('tiers').

        Неизвестное значение трактуется как 'chain', а не как ошибка: опечатка в
        .env не должна менять схему выплат на ту, которую админ не выбирал.
        """
        from app.referral_levels import LEVELS_MODE_CHAIN, LEVELS_MODE_TIERS

        value = str(self.REFERRAL_LEVELS_MODE or '').strip().lower()
        return LEVELS_MODE_TIERS if value == LEVELS_MODE_TIERS else LEVELS_MODE_CHAIN

    def is_referral_days_target_choice_enabled(self) -> bool:
        """Может ли пользователь сам выбрать подписку для дней награды.

        Смысл есть только под уровневой схемой: в классической дни наградой не
        выдаются вовсе, и выбирать было бы нечего.
        """
        return self.is_referral_levels_scheme() and bool(self.REFERRAL_ALLOW_DAYS_TARGET_CHOICE)

    def is_referral_reward_kind_choice_enabled(self) -> bool:
        """Может ли пользователь выбрать, деньги или дни, когда правило даёт оба."""
        return self.is_referral_levels_scheme() and bool(self.REFERRAL_ALLOW_REWARD_KIND_CHOICE)

    def is_referral_tier_levels(self) -> bool:
        """Включён ли режим рангов: один уровень, только прямому пригласившему.

        Проверяется вместе со схемой: режим — это уточнение внутри 'levels', и
        сам по себе, при классической схеме, он ничего не значит.
        """
        from app.referral_levels import LEVELS_MODE_TIERS

        return self.is_referral_levels_scheme() and self.get_referral_levels_mode() == LEVELS_MODE_TIERS

    def get_referral_max_level_depth(self) -> int:
        """Глубина обхода цепочки, ограниченная числом поддерживаемых уровней.

        Верхняя граница обязательна: значение выше числа заводимых уровней ничего
        не добавляет, зато заставляет обходить цепочку вхолостую на каждом
        пополнении — по одному запросу пользователя на пустое звено.

        Значение здесь — всегда настроенная глубина ЦЕПОЧКИ, даже в режиме рангов,
        где она не применяется. Это намеренно: тот же вызов используется как фильтр
        «какие уровни вообще способны заплатить», и подмена его на 1 в режиме рангов
        молча спрятала бы все ранги выше первого. Для фильтра есть отдельный
        get_referral_effective_max_level(), а показывать глубину пользователю в
        режиме рангов не нужно вовсе — там её нет.
        """
        from app.referral_levels import MAX_SUPPORTED_LEVEL

        return max(1, min(MAX_SUPPORTED_LEVEL, int(self.REFERRAL_MAX_LEVEL_DEPTH or 1)))

    def get_referral_effective_max_level(self) -> int:
        """Наибольший номер уровня, который вообще способен что-то начислить.

        В режиме цепочки это глубина обхода: уровень глубже неё не встречается, и
        описывать его пользователю значит обещать награду, которая не придёт.
        В режиме рангов ограничения нет — ранг не обходится, а выбирается по числу
        рефералов, поэтому работают все заведённые уровни.
        """
        from app.referral_levels import MAX_SUPPORTED_LEVEL

        if self.is_referral_tier_levels():
            return MAX_SUPPORTED_LEVEL

        return self.get_referral_max_level_depth()

    def is_referral_program_enabled(self) -> bool:
        return bool(self.REFERRAL_PROGRAM_ENABLED)

    def is_referral_notifications_enabled(self) -> bool:
        return self.REFERRAL_NOTIFICATIONS_ENABLED

    def get_traffic_packages(self) -> list[dict]:
        try:
            packages = []
            config_str = self.TRAFFIC_PACKAGES_CONFIG.strip()

            if not config_str:
                return self._get_fallback_traffic_packages()

            for package_config in config_str.split(','):
                package_config = package_config.strip()
                if not package_config:
                    continue

                parts = package_config.split(':')
                if len(parts) != 3:
                    continue

                try:
                    gb = int(parts[0])
                    price = int(parts[1])
                    enabled = parts[2].lower() == 'true'

                    packages.append({'gb': gb, 'price': price, 'enabled': enabled})
                except ValueError:
                    continue

            return packages or self._get_fallback_traffic_packages()

        except Exception as e:
            logger.warning('ERROR PARSING CONFIG', error=e)
            return self._get_fallback_traffic_packages()

    def is_version_check_enabled(self) -> bool:
        return self.VERSION_CHECK_ENABLED

    def get_version_check_repo(self) -> str:
        return self.VERSION_CHECK_REPO

    def get_version_check_interval(self) -> int:
        return self.VERSION_CHECK_INTERVAL_HOURS

    def _get_fallback_traffic_packages(self) -> list[dict]:
        try:
            if self.TRAFFIC_PACKAGES_CONFIG.strip():
                packages = []
                for package_config in self.TRAFFIC_PACKAGES_CONFIG.split(','):
                    package_config = package_config.strip()
                    if not package_config:
                        continue

                    parts = package_config.split(':')
                    if len(parts) != 3:
                        continue

                    try:
                        gb = int(parts[0])
                        price = int(parts[1])
                        enabled = parts[2].lower() == 'true'

                        packages.append({'gb': gb, 'price': price, 'enabled': enabled})
                    except ValueError:
                        continue

                if packages:
                    return packages
        except Exception:
            pass

        return [
            {'gb': 5, 'price': self.PRICE_TRAFFIC_5GB, 'enabled': True},
            {'gb': 10, 'price': self.PRICE_TRAFFIC_10GB, 'enabled': True},
            {'gb': 25, 'price': self.PRICE_TRAFFIC_25GB, 'enabled': True},
            {'gb': 50, 'price': self.PRICE_TRAFFIC_50GB, 'enabled': True},
            {'gb': 100, 'price': self.PRICE_TRAFFIC_100GB, 'enabled': True},
            {'gb': 250, 'price': self.PRICE_TRAFFIC_250GB, 'enabled': True},
            {'gb': 500, 'price': self.PRICE_TRAFFIC_500GB, 'enabled': True},
            {'gb': 1000, 'price': self.PRICE_TRAFFIC_1000GB, 'enabled': True},
            {'gb': 0, 'price': self.PRICE_TRAFFIC_UNLIMITED, 'enabled': True},
        ]

    def get_traffic_price(self, gb: int | None) -> int:
        packages = self.get_traffic_packages()
        enabled_packages = [pkg for pkg in packages if pkg['enabled']]

        if not enabled_packages:
            return 0

        if gb is None:
            gb = 0

        for package in enabled_packages:
            if package['gb'] == gb:
                return package['price']

        unlimited_package = next((pkg for pkg in enabled_packages if pkg['gb'] == 0), None)

        if gb <= 0:
            return unlimited_package['price'] if unlimited_package else 0

        finite_packages = [pkg for pkg in enabled_packages if pkg['gb'] > 0]

        if not finite_packages:
            return unlimited_package['price'] if unlimited_package else 0

        max_package = max(finite_packages, key=lambda x: x['gb'])

        if gb >= max_package['gb']:
            return unlimited_package['price'] if unlimited_package else max_package['price']

        suitable_packages = [pkg for pkg in finite_packages if pkg['gb'] >= gb]

        if suitable_packages:
            nearest_package = min(suitable_packages, key=lambda x: x['gb'])
            return nearest_package['price']

        return unlimited_package['price'] if unlimited_package else 0

    def _clean_support_contact(self) -> str:
        return (self.SUPPORT_USERNAME or '').strip()

    def get_support_contact_url(self) -> str | None:
        contact = self._clean_support_contact()

        if not contact:
            return None

        if contact.startswith(('http://', 'https://', 'tg://')):
            return contact

        contact_without_prefix = contact.lstrip('@')

        if contact_without_prefix.startswith(('t.me/', 'telegram.me/', 'telegram.dog/')):
            return f'https://{contact_without_prefix}'

        if contact.startswith(('t.me/', 'telegram.me/', 'telegram.dog/')):
            return f'https://{contact}'

        if '.' in contact_without_prefix:
            return f'https://{contact_without_prefix}'

        if contact_without_prefix:
            return f'https://t.me/{contact_without_prefix}'

        return None

    def is_support_contact_telegram(self) -> bool:
        """Резолвнутый контакт поддержки ведёт в Telegram, а не на внешний хелпдеск.

        SUPPORT_USERNAME принимает и @username, и произвольный URL, поэтому клиенту
        нужен явный признак: телеграм-ссылку открывают через openTelegramLink,
        внешнюю — обычным переходом.
        """
        url = self.get_support_contact_url()

        if not url:
            return False

        if url.startswith('tg://'):
            return True

        host = (urlparse(url).hostname or '').lower().removeprefix('www.')

        return host in {'t.me', 'telegram.me', 'telegram.dog'}

    def get_support_contact_display(self) -> str:
        contact = self._clean_support_contact()

        if not contact:
            return ''

        if contact.startswith('@'):
            return contact

        if contact.startswith(('http://', 'https://', 'tg://')):
            return contact

        if contact.startswith(('t.me/', 'telegram.me/', 'telegram.dog/')):
            url = self.get_support_contact_url()
            return url or contact

        contact_without_prefix = contact.lstrip('@')

        if '.' in contact_without_prefix:
            url = self.get_support_contact_url()
            return url or contact

        if re.fullmatch(r'[A-Za-z0-9_]{3,}', contact_without_prefix):
            return f'@{contact_without_prefix}'

        return contact

    def get_support_contact_display_html(self) -> str:
        return html.escape(self.get_support_contact_display())

    def get_server_status_mode(self) -> str:
        return self.SERVER_STATUS_MODE

    def is_server_status_enabled(self) -> bool:
        return self.get_server_status_mode() != 'disabled'

    def get_server_status_external_url(self) -> str | None:
        url = (self.SERVER_STATUS_EXTERNAL_URL or '').strip()
        return url or None

    def get_server_status_metrics_url(self) -> str | None:
        url = (self.SERVER_STATUS_METRICS_URL or '').strip()
        return url or None

    def get_server_status_metrics_auth(self) -> tuple[str, str] | None:
        username = (self.SERVER_STATUS_METRICS_USERNAME or '').strip()
        password_raw = self.SERVER_STATUS_METRICS_PASSWORD

        if not username:
            return None

        password = '' if password_raw is None else str(password_raw)
        return username, password

    def get_server_status_items_per_page(self) -> int:
        return max(1, self.SERVER_STATUS_ITEMS_PER_PAGE)

    def get_server_status_request_timeout(self) -> int:
        return max(1, self.SERVER_STATUS_REQUEST_TIMEOUT)

    def is_web_api_enabled(self) -> bool:
        return bool(self.WEB_API_ENABLED)

    def get_web_api_allowed_origins(self) -> list[str]:
        # Пустое значение — «дополнительных доменов нет», а не «все»: раньше оно
        # превращалось в '*' и открывало CORS всего сервера. Все домены — явная '*'.
        raw = (self.WEB_API_ALLOWED_ORIGINS or '').split(',')
        return [origin.strip() for origin in raw if origin.strip()]

    def get_web_api_docs_config(self) -> dict[str, str | None]:
        if self.WEB_API_DOCS_ENABLED:
            return {
                'docs_url': '/docs',
                'redoc_url': '/redoc',
                'openapi_url': '/openapi.json',
            }

        return {'docs_url': None, 'redoc_url': None, 'openapi_url': None}

    def get_support_system_mode(self) -> str:
        mode = (self.SUPPORT_SYSTEM_MODE or 'both').strip().lower()
        return mode if mode in {'tickets', 'contact', 'both'} else 'both'

    def is_support_tickets_enabled(self) -> bool:
        return self.get_support_system_mode() in {'tickets', 'both'}

    def is_support_contact_enabled(self) -> bool:
        return self.get_support_system_mode() in {'contact', 'both'}

    # MiniApp tickets settings
    def is_miniapp_tickets_enabled(self) -> bool:
        """Check if tickets are enabled in miniapp."""
        return bool(self.MINIAPP_TICKETS_ENABLED)

    def get_miniapp_support_type(self) -> str:
        """Get miniapp support type: tickets, profile, or url."""
        support_type = (self.MINIAPP_SUPPORT_TYPE or 'tickets').strip().lower()
        return support_type if support_type in {'tickets', 'profile', 'url'} else 'tickets'

    def get_miniapp_support_url(self) -> str:
        """Get custom support URL for miniapp (when type is 'url')."""
        return (self.MINIAPP_SUPPORT_URL or '').strip()

    def get_bot_run_mode(self) -> str:
        mode = (self.BOT_RUN_MODE or 'polling').strip().lower()
        if mode not in {'polling', 'webhook'}:
            return 'polling'
        return mode

    def get_telegram_webhook_path(self) -> str:
        raw_path = (self.WEBHOOK_PATH or '/webhook').strip()
        if not raw_path:
            raw_path = '/webhook'
        if not raw_path.startswith('/'):
            raw_path = '/' + raw_path
        return raw_path

    def get_webhook_queue_maxsize(self) -> int:
        try:
            size = int(self.WEBHOOK_MAX_QUEUE_SIZE)
        except (TypeError, ValueError):
            size = 1024
        return max(1, size)

    def get_webhook_worker_count(self) -> int:
        try:
            workers = int(self.WEBHOOK_WORKERS)
        except (TypeError, ValueError):
            workers = 1
        return max(1, workers)

    def get_webhook_enqueue_timeout(self) -> float:
        try:
            timeout = float(self.WEBHOOK_ENQUEUE_TIMEOUT)
        except (TypeError, ValueError):
            timeout = 0.0
        return max(0.0, timeout)

    def get_webhook_shutdown_timeout(self) -> float:
        try:
            timeout = float(self.WEBHOOK_WORKER_SHUTDOWN_TIMEOUT)
        except (TypeError, ValueError):
            timeout = 30.0
        return max(1.0, timeout)

    def get_telegram_webhook_secret(self) -> str:
        """Секрет заголовка X-Telegram-Bot-Api-Secret-Token. Никогда не пустой.

        Без секрета эндпоинт вебхука принимает любой POST как апдейт от Telegram,
        включая поддельный successful_payment. Если WEBHOOK_SECRET_TOKEN не задан,
        секрет выводится из BOT_TOKEN: одинаков между рестартами (setWebhook и
        проверка совпадают), а без токена бота снаружи его не вычислить.
        """
        configured = self.WEBHOOK_SECRET_TOKEN or ''
        if configured.strip():
            return configured
        return hmac.new(
            (self.BOT_TOKEN or '').encode('utf-8'),
            b'bedolaga-telegram-webhook-secret',
            hashlib.sha256,
        ).hexdigest()

    def get_telegram_webhook_url(self) -> str | None:
        base_url = (self.WEBHOOK_URL or '').strip()
        if not base_url:
            return None
        path = self.get_telegram_webhook_path()
        return f'{base_url.rstrip("/")}{path}'

    def get_miniapp_static_path(self) -> Path:
        raw_path = (self.MINIAPP_STATIC_PATH or 'miniapp').strip()
        if not raw_path:
            raw_path = 'miniapp'
        return Path(raw_path)

    def get_media_upload_path(self) -> Path:
        return Path(self.MEDIA_UPLOAD_DIR)

    # Cabinet methods
    def is_cabinet_enabled(self) -> bool:
        return bool(self.CABINET_ENABLED)

    def get_cabinet_jwt_secret(self) -> str:
        if self.CABINET_JWT_SECRET:
            return self.CABINET_JWT_SECRET
        import warnings

        warnings.warn(
            'CABINET_JWT_SECRET is not set, falling back to BOT_TOKEN. '
            'Set CABINET_JWT_SECRET to a unique secret in production: '
            'python -c "import secrets; print(secrets.token_urlsafe(64))"',
            UserWarning,
            stacklevel=2,
        )
        return self.BOT_TOKEN

    def get_cabinet_jwt_secret_error(self) -> str | None:
        """Why the configured CABINET_JWT_SECRET must not be used; None when it is acceptable.

        Checked at startup with the cabinet enabled. An unset secret still falls back to
        BOT_TOKEN with a warning (see ``collect_insecure_default_warnings``); a secret that
        is set explicitly must be a separate value of at least 32 bytes.
        """
        if not self.is_cabinet_enabled() or not self.CABINET_JWT_SECRET:
            return None
        secret = self.CABINET_JWT_SECRET
        fix = 'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(64))"'
        if self.BOT_TOKEN and hmac.compare_digest(secret.strip().encode(), self.BOT_TOKEN.strip().encode()):
            return (
                'CABINET_JWT_SECRET equals BOT_TOKEN: anyone who has the bot token could sign '
                f'cabinet sessions for any user. Set a separate secret. {fix}'
            )
        if len(secret.encode()) < 32:
            return (
                f'CABINET_JWT_SECRET is {len(secret.encode())} bytes long; at least 32 bytes are '
                f'required, a shorter secret can be cracked offline from any issued token. {fix}'
            )
        return None

    def collect_insecure_default_warnings(self) -> list[str]:
        """Return warnings about insecure default/secret configuration.

        Surfaced once at startup (via the structured logger) so operators notice when the
        bot runs with shipped defaults that must be changed before production.
        """
        messages: list[str] = []

        if self.POSTGRES_PASSWORD == 'secure_password_123' and 'postgresql' in self.get_database_url():
            messages.append(
                'POSTGRES_PASSWORD is the shipped default ("secure_password_123"). '
                'Set a unique strong password before exposing this deployment.'
            )

        if self.is_cabinet_enabled() and not self.CABINET_JWT_SECRET:
            messages.append(
                'CABINET_JWT_SECRET is not set — cabinet JWTs are signed with BOT_TOKEN, which is '
                'widely exposed (Telegram API, payment-provider configs). A BOT_TOKEN leak would let '
                'anyone forge cabinet sessions. Set CABINET_JWT_SECRET to a unique value: '
                'python -c "import secrets; print(secrets.token_urlsafe(64))"'
            )

        if self.is_cabinet_enabled() and not self.get_cabinet_trusted_proxies() and _running_in_docker():
            messages.append(
                'CABINET_TRUSTED_PROXIES is empty while running in Docker. Behind a reverse proxy in another '
                'container every client shares the proxy address, so one client can exhaust the per-IP login '
                'limits for everyone. Set CABINET_TRUSTED_PROXIES to the proxy address or subnet '
                '(e.g. 172.16.0.0/12) and make the proxy set X-Forwarded-For. Cloudflare edges in front of '
                'that proxy are recognised automatically; list the Cloudflare ranges only if Cloudflare '
                'connects to the bot directly.'
            )

        return messages

    def get_cabinet_access_token_expire_minutes(self) -> int:
        return max(1, self.CABINET_ACCESS_TOKEN_EXPIRE_MINUTES)

    def get_cabinet_refresh_token_expire_days(self) -> int:
        return max(1, self.CABINET_REFRESH_TOKEN_EXPIRE_DAYS)

    def get_cabinet_allowed_origins(self) -> list[str]:
        if not self.CABINET_ALLOWED_ORIGINS:
            return []
        return [o.strip() for o in self.CABINET_ALLOWED_ORIGINS.split(',') if o.strip()]

    def is_cabinet_email_verification_enabled(self) -> bool:
        return bool(self.CABINET_EMAIL_VERIFICATION_ENABLED)

    def get_cabinet_email_verification_expire_hours(self) -> int:
        return max(1, self.CABINET_EMAIL_VERIFICATION_EXPIRE_HOURS)

    def get_cabinet_password_reset_expire_hours(self) -> int:
        return max(1, self.CABINET_PASSWORD_RESET_EXPIRE_HOURS)

    def get_cabinet_email_change_code_expire_minutes(self) -> int:
        return max(1, self.CABINET_EMAIL_CHANGE_CODE_EXPIRE_MINUTES)

    def is_cabinet_email_auth_enabled(self) -> bool:
        return bool(self.CABINET_EMAIL_AUTH_ENABLED)

    def get_cabinet_trusted_proxies(self) -> set[str]:
        """Parse CABINET_TRUSTED_PROXIES into a set of IP strings/CIDRs."""
        if not self.CABINET_TRUSTED_PROXIES:
            return set()
        return {p.strip() for p in self.CABINET_TRUSTED_PROXIES.split(',') if p.strip()}

    def is_smtp_configured(self) -> bool:
        # For servers without AUTH, only host and from_email are required
        has_from = bool(self.SMTP_FROM_EMAIL or self.SMTP_USER)
        return bool(self.SMTP_HOST and has_from)

    def get_smtp_from_email(self) -> str | None:
        if self.SMTP_FROM_EMAIL:
            return self.SMTP_FROM_EMAIL
        return self.SMTP_USER

    # OAuth helpers
    def get_oauth_providers_config(self) -> dict[str, dict[str, str | bool]]:
        """Return config for all OAuth providers (enabled or not)."""
        return {
            'google': {
                'client_id': self.OAUTH_GOOGLE_CLIENT_ID,
                'client_secret': self.OAUTH_GOOGLE_CLIENT_SECRET,
                'enabled': self.OAUTH_GOOGLE_ENABLED,
                'display_name': 'Google',
            },
            'yandex': {
                'client_id': self.OAUTH_YANDEX_CLIENT_ID,
                'client_secret': self.OAUTH_YANDEX_CLIENT_SECRET,
                'enabled': self.OAUTH_YANDEX_ENABLED,
                'display_name': 'Yandex',
            },
            'discord': {
                'client_id': self.OAUTH_DISCORD_CLIENT_ID,
                'client_secret': self.OAUTH_DISCORD_CLIENT_SECRET,
                'enabled': self.OAUTH_DISCORD_ENABLED,
                'display_name': 'Discord',
            },
            'vk': {
                'client_id': self.OAUTH_VK_CLIENT_ID,
                'client_secret': self.OAUTH_VK_CLIENT_SECRET,
                'enabled': self.OAUTH_VK_ENABLED,
                'display_name': 'VK',
            },
        }

    def get_enabled_oauth_provider_names(self) -> list[str]:
        """Return list of enabled OAuth provider names."""
        return [name for name, cfg in self.get_oauth_providers_config().items() if cfg['enabled']]

    # Ban System helpers
    def is_ban_system_enabled(self) -> bool:
        return bool(self.BAN_SYSTEM_ENABLED)

    def is_ban_system_configured(self) -> bool:
        return bool(self.BAN_SYSTEM_API_URL and self.BAN_SYSTEM_API_TOKEN)

    def get_ban_system_api_url(self) -> str | None:
        if self.BAN_SYSTEM_API_URL:
            return self.BAN_SYSTEM_API_URL.rstrip('/')
        return None

    def get_ban_system_api_token(self) -> str | None:
        return self.BAN_SYSTEM_API_TOKEN

    def get_ban_system_request_timeout(self) -> int:
        return max(1, self.BAN_SYSTEM_REQUEST_TIMEOUT)

    # bschekbot helpers
    def is_bschek_enabled(self) -> bool:
        return bool(self.BSCHEK_ENABLED)

    def is_bschek_configured(self) -> bool:
        return bool(self.BSCHEK_API_KEY)

    def is_dpichecker_enabled(self) -> bool:
        return bool(self.DPICHECKER_ENABLED)

    def is_dpichecker_configured(self) -> bool:
        return bool(self.DPICHECKER_API_KEY)

    def get_dpichecker_webhook_url(self) -> str | None:
        """Куда DPI//CHECKER шлёт события; без внешнего адреса бота — никуда."""
        if not self.WEBHOOK_URL:
            return None
        return f'{self.WEBHOOK_URL.rstrip("/")}/dpichecker/webhook'

    def get_bschek_api_url(self) -> str:
        return (self.BSCHEK_API_URL or 'https://bsbord.com/v1').rstrip('/')

    model_config = {'env_file': '.env', 'env_file_encoding': 'utf-8', 'extra': 'ignore'}

    @field_validator('TIMEZONE', 'REMNAWAVE_TRAFFIC_RESET_TIMEZONE')
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except Exception as exc:  # pragma: no cover - defensive validation
            raise ValueError(f'Некорректный идентификатор часового пояса: {value}') from exc
        return value


settings = Settings()
ENV_OVERRIDE_KEYS = set(settings.model_fields_set)

_PERIOD_PRICE_FIELDS: dict[int, str] = {
    14: 'PRICE_14_DAYS',
    30: 'PRICE_30_DAYS',
    60: 'PRICE_60_DAYS',
    90: 'PRICE_90_DAYS',
    180: 'PRICE_180_DAYS',
    360: 'PRICE_360_DAYS',
}

# Хранилище периодов/цен из БД (приоритет над .env)
_DB_PERIOD_PRICES: dict[int, int] | None = None


def set_period_prices_from_db(period_prices: dict[int, int]) -> None:
    """
    Устанавливает периоды/цены из БД.
    Вызывается после синхронизации тарифов при запуске бота.
    """
    global _DB_PERIOD_PRICES
    _DB_PERIOD_PRICES = period_prices.copy() if period_prices else None
    refresh_period_prices()


def get_db_period_prices() -> dict[int, int] | None:
    """Возвращает периоды/цены из БД если они загружены."""
    return _DB_PERIOD_PRICES


def clear_db_period_prices() -> None:
    """Очищает кеш цен из тарифов (при переключении в classic mode)."""
    global _DB_PERIOD_PRICES
    _DB_PERIOD_PRICES = None


def refresh_period_prices() -> None:
    """
    Rebuild cached period price mapping.
    В режиме tariffs: приоритет у _DB_PERIOD_PRICES (из таблицы Tariff).
    В режиме classic: ВСЕГДА используются settings.PRICE_*_DAYS.
    """
    PERIOD_PRICES.clear()

    if _DB_PERIOD_PRICES and settings.is_tariffs_mode():
        # Используем цены из БД тарифов (только в режиме tariffs)
        PERIOD_PRICES.update(_DB_PERIOD_PRICES)
    else:
        # Classic mode или нет цен в БД — берём из settings
        PERIOD_PRICES.update(
            {days: getattr(settings, field_name, 0) for days, field_name in _PERIOD_PRICE_FIELDS.items()}
        )


PERIOD_PRICES: dict[int, int] = {}
refresh_period_prices()


def _build_classic_period_prices() -> dict[int, int]:
    """Build classic-mode period prices directly from PRICE_*_DAYS settings.

    Unlike PERIOD_PRICES (which may use DB tariff prices in tariffs mode),
    this always reflects the env/settings values — the canonical prices for
    classic (non-tariff) subscriptions.
    """
    return {days: getattr(settings, field_name, 0) for days, field_name in _PERIOD_PRICE_FIELDS.items()}


CLASSIC_PERIOD_PRICES: dict[int, int] = _build_classic_period_prices()


def refresh_classic_period_prices() -> None:
    """Rebuild CLASSIC_PERIOD_PRICES from current settings."""
    CLASSIC_PERIOD_PRICES.clear()
    CLASSIC_PERIOD_PRICES.update(_build_classic_period_prices())


def get_traffic_prices() -> dict[int, int]:
    packages = settings.get_traffic_packages()
    return {package['gb']: package['price'] for package in packages}


TRAFFIC_PRICES = get_traffic_prices()


def refresh_traffic_prices():
    global TRAFFIC_PRICES
    TRAFFIC_PRICES = get_traffic_prices()


refresh_traffic_prices()

settings._original_database_url = settings.DATABASE_URL
settings.DATABASE_URL = settings.get_database_url()
