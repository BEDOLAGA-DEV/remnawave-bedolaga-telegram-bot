"""Глобальные фикстуры и настройки окружения для тестов."""

import asyncio
import inspect
import os
import sys
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest


# Add project root to Python path for imports
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

# Подменяем параметры подключения к БД, чтобы SQLAlchemy не требовал aiosqlite.
os.environ.setdefault('DATABASE_MODE', 'postgresql')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://user:pass@localhost/test_db')
os.environ.setdefault('BOT_TOKEN', 'test-token')

# Module-level singleton `backup_service = BackupService()` в backup_service.py
# при импорте делает `Path(settings.BACKUP_LOCATION).mkdir(parents=True)`.
# Дефолт `/app/data/backups` — это путь docker-контейнера, недоступный на dev.
# Подменяем на temp-директорию ещё до первого импорта приложения, чтобы тест-
# коллекция не падала с `OSError: Read-only file system: '/app'`.
import tempfile as _tempfile


os.environ.setdefault('BACKUP_LOCATION', _tempfile.mkdtemp(prefix='bedolaga_test_backups_'))

# Создаём заглушки для драйверов, которых может не быть в окружении тестов.
sys.modules.setdefault('asyncpg', types.ModuleType('asyncpg'))
sys.modules.setdefault('aiosqlite', types.ModuleType('aiosqlite'))

# Эмуляция redis.asyncio, чтобы модуль кеша мог импортироваться.
if 'redis.asyncio' not in sys.modules:
    redis_module = types.ModuleType('redis')
    redis_async_module = types.ModuleType('redis.asyncio')
    redis_exceptions_module = types.ModuleType('redis.exceptions')

    class _FakeRedisError(Exception):
        """Base Redis exception for tests."""

    class _FakeNoScriptError(_FakeRedisError):
        """Redis script cache miss exception for tests."""

    class _FakeRedisClient:
        async def ping(self):
            """Имитируем успешный ответ ping."""
            return True

        async def close(self):
            """Закрытие соединения ничего не делает."""

        async def get(self, key):
            return None

        async def set(self, key, value, ex=None):
            return True

        async def delete(self, *keys):
            return 0

        async def keys(self, pattern='*'):
            return []

        async def exists(self, key):
            return False

        async def expire(self, key, seconds):
            return True

        async def incr(self, key):
            return 1

    def _from_url(url, **kwargs):
        return _FakeRedisClient()

    # Политика повторов подключения: код создания клиента импортирует её жёстко,
    # чтобы смена пути в библиотеке была видна сразу, а не молча отключала повторы.
    redis_retry_module = types.ModuleType('redis.asyncio.retry')
    redis_backoff_module = types.ModuleType('redis.backoff')

    class _FakeRetry:
        def __init__(self, backoff, retries, supported_errors=()):
            self._backoff = backoff
            self._retries = retries
            self._supported_errors = supported_errors

    class _FakeBackoff:
        def __init__(self, base=0.008, cap=0.512):
            self.base = base
            self.cap = cap

    redis_retry_module.Retry = _FakeRetry
    redis_backoff_module.ExponentialWithJitterBackoff = _FakeBackoff

    redis_module.__path__ = []
    redis_async_module.__path__ = []
    redis_module.asyncio = redis_async_module
    redis_module.backoff = redis_backoff_module
    redis_async_module.retry = redis_retry_module
    redis_async_module.from_url = _from_url
    redis_async_module.Redis = _FakeRedisClient
    redis_exceptions_module.RedisError = _FakeRedisError
    redis_exceptions_module.NoScriptError = _FakeNoScriptError
    sys.modules['redis'] = redis_module
    sys.modules['redis.asyncio'] = redis_async_module
    sys.modules['redis.asyncio.retry'] = redis_retry_module
    sys.modules['redis.backoff'] = redis_backoff_module
    sys.modules['redis.exceptions'] = redis_exceptions_module

# Минимальная реализация SDK YooKassa, чтобы импорт сервисов не падал.
if 'yookassa' not in sys.modules:
    fake_yookassa = types.ModuleType('yookassa')

    class _FakeConfiguration:
        @staticmethod
        def configure(*args, **kwargs):
            """Конфигурация заглушки ничего не делает."""

    class _FakePayment:
        @staticmethod
        def create(*args, **kwargs):
            """Возвращает объект с минимально необходимыми атрибутами."""

            class _Response:
                id = 'yk_fake'
                status = 'pending'
                paid = False
                refundable = False
                metadata = {}
                amount = types.SimpleNamespace(value='0.00', currency='RUB')
                confirmation = types.SimpleNamespace(confirmation_url='https://example.com')
                created_at = datetime.now(UTC)
                description = ''
                test = False

            return _Response()

    fake_yookassa.Configuration = _FakeConfiguration
    fake_yookassa.Payment = _FakePayment
    sys.modules['yookassa'] = fake_yookassa

    # Подготавливаем вложенные пакеты, используемые сервисом.
    domain_module = types.ModuleType('yookassa.domain')
    request_module = types.ModuleType('yookassa.domain.request')
    payment_builder_module = types.ModuleType('yookassa.domain.request.payment_request_builder')
    common_module = types.ModuleType('yookassa.domain.common')
    confirmation_module = types.ModuleType('yookassa.domain.common.confirmation_type')

    class _FakePaymentRequestBuilder:
        def __init__(self):
            self.data: dict = {}

        def set_amount(self, value):
            self.data['amount'] = value
            return self

        def set_capture(self, value):
            self.data['capture'] = value
            return self

        def set_confirmation(self, value):
            self.data['confirmation'] = value
            return self

        def set_description(self, value):
            self.data['description'] = value
            return self

        def set_metadata(self, value):
            self.data['metadata'] = value
            return self

        def set_receipt(self, value):
            self.data['receipt'] = value
            return self

        def set_save_payment_method(self, value):
            self.data['save_payment_method'] = value
            return self

        def set_payment_method_data(self, value):
            self.data['payment_method_data'] = value
            return self

        def build(self):
            return self.data

    class _FakeConfirmationType:
        REDIRECT = 'redirect'

    payment_builder_module.PaymentRequestBuilder = _FakePaymentRequestBuilder
    confirmation_module.ConfirmationType = _FakeConfirmationType

    exceptions_module = types.ModuleType('yookassa.domain.exceptions')
    not_found_module = types.ModuleType('yookassa.domain.exceptions.not_found_error')

    class _FakeNotFoundError(Exception):
        pass

    not_found_module.NotFoundError = _FakeNotFoundError
    exceptions_module.not_found_error = not_found_module

    sys.modules['yookassa.domain'] = domain_module
    sys.modules['yookassa.domain.request'] = request_module
    sys.modules['yookassa.domain.request.payment_request_builder'] = payment_builder_module
    sys.modules['yookassa.domain.common'] = common_module
    sys.modules['yookassa.domain.common.confirmation_type'] = confirmation_module
    sys.modules['yookassa.domain.exceptions'] = exceptions_module
    sys.modules['yookassa.domain.exceptions.not_found_error'] = not_found_module


def _drop_shared_remnawave_sessions() -> None:
    from app.external.remnawave_api import RemnaWaveAPI

    for session, _loop in RemnaWaveAPI._shared_sessions.values():
        if not session.closed:
            # Loop теста уже закрыт — закрыть транспорты нельзя, только отвязать коннектор.
            session.detach()
    RemnaWaveAPI._shared_sessions.clear()


@pytest.fixture(autouse=True)
def _isolate_shared_remnawave_sessions():
    """Общая HTTP-сессия RemnaWaveAPI привязана к loop, а у каждого теста свой loop."""
    _drop_shared_remnawave_sessions()
    yield
    _drop_shared_remnawave_sessions()


@pytest.fixture(autouse=True)
def _isolate_default_strategy_reconcile():
    """Ворота и флаги сверки общей стратегии сброса — состояние процесса, не теста."""
    from app.services import traffic_reset_strategy_change as change

    saved = (change._settled, change._managed_pending, change._kick)
    change._settled, change._managed_pending, change._kick = False, True, None
    yield
    change._settled, change._managed_pending, change._kick = saved


@pytest.fixture(autouse=True)
def _raffle_pii_keyring():
    """Связка ключей анкет кэшируется в памяти процесса, а база у каждого теста своя."""
    from app.services.raffle import pii

    pii.reset_cache()
    yield
    pii.reset_cache()


@pytest.fixture
def fixed_datetime() -> datetime:
    """Возвращает фиксированную отметку времени для воспроизводимых проверок."""
    return datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(scope='session')
def registered_paths() -> dict[str, set[str]]:
    """Карта `путь -> {HTTP-методы}` кабинетного роутера, как их реально
    обслуживает приложение.

    Раньше тесты обходили ``router.routes`` и читали ``route.path`` напрямую.
    Начиная со Starlette 1.x вложенные роутеры (``include_router``) хранятся
    лениво как ``_IncludedRouter`` без атрибута ``path``, поэтому такой обход
    ломается. Резолвим фактическую таблицу маршрутов через OpenAPI-схему
    приложения — это устойчиво между версиями Starlette/FastAPI.
    """
    from fastapi import FastAPI

    from app.cabinet.routes import router

    app = FastAPI()
    app.include_router(router)
    schema = app.openapi()
    return {path: {method.upper() for method in operations} for path, operations in schema.get('paths', {}).items()}


# Auto-load fixture modules so tests don't need explicit imports.
# Promocode/promo-group tests in tests/services/test_promocode_service.py,
# tests/crud/test_promocode_crud.py, and tests/integration/test_promocode_promo_group_flow.py
# all rely on these without importing them directly.
pytest_plugins = [
    'tests.fixtures.promocode_fixtures',
    # Даёт фикстуру postgres_database тестам на настоящем PostgreSQL.
    'tests.fixtures.postgres_db',
]


def _unwrap_test(obj):
    """Возвращает исходную функцию, снимая обёртки pytest и декораторов."""

    unwrapped = obj
    while hasattr(unwrapped, '__wrapped__'):
        unwrapped = unwrapped.__wrapped__
    return unwrapped


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> bool | None:
    """Позволяет запускать async def тесты без дополнительных плагинов."""

    # Пропускаем если pytest-asyncio уже обработал этот тест
    if hasattr(pyfuncitem, '_request') and hasattr(pyfuncitem._request, '_pyfuncitem'):
        markers = list(pyfuncitem.iter_markers())
        for marker in markers:
            if marker.name in ('asyncio', 'anyio'):
                # pytest-asyncio обработает этот тест
                return None

    test_func = _unwrap_test(pyfuncitem.obj)
    if not inspect.iscoroutinefunction(test_func):
        return None

    # Проверяем, не обработан ли уже тест плагином pytest-asyncio
    # Если pyfuncitem.obj не возвращает корутину - пропускаем
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        signature = inspect.signature(test_func)
        call_kwargs = {name: value for name, value in pyfuncitem.funcargs.items() if name in signature.parameters}
        coro = pyfuncitem.obj(**call_kwargs)
        if coro is None:
            # Уже обработано другим плагином
            return None
        loop.run_until_complete(coro)
    finally:
        asyncio.set_event_loop(None)
        loop.close()

    return True
