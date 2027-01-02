from dataclasses import dataclass
from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic_settings.exceptions import SettingsError

from app.config import settings


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    name: str
    uploaded: bool
    detail: str = ''


class _S3Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file='.env',
        env_file_encoding='utf-8',
        env_prefix='BACKUP_S3_',
        dotenv_filtering='only_existing',
        extra='ignore',
        hide_input_in_errors=True,
        str_strip_whitespace=True,
    )


class _S3Count(_S3Settings):
    count: int = Field(default=1, ge=1, le=5)


class S3Target(_S3Settings):
    name: str = ''
    bucket: str = Field(min_length=1)
    access_key: SecretStr = Field(exclude=True, repr=False)
    secret_key: SecretStr = Field(exclude=True, repr=False)
    endpoint: str | None = None
    region: str = Field(default='us-east-1', min_length=1)
    prefix: str = 'bedolaga'
    retain_unit: Literal['days', 'count'] = 'days'
    retain_days: int = Field(default=30, ge=0)
    limit_gb: int = Field(default=0, ge=0)

    @field_validator('name')
    @classmethod
    def normalize_name(cls, value: str) -> str:
        # Имя нужно только для отчёта. Если оно непригодно, загрузчик подставит номер цели.
        return value if len(value) <= 64 and value.isprintable() else ''

    @field_validator('access_key', 'secret_key', mode='before')
    @classmethod
    def check_credential(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            raise ValueError('Пустой ключ S3')
        return value

    @field_validator('prefix')
    @classmethod
    def normalize_prefix(cls, value: str) -> str:
        return value.strip('/')

    @field_validator('limit_gb', mode='before')
    @classmethod
    def empty_limit(cls, value: object) -> object:
        return 0 if isinstance(value, str) and not value.strip() else value

    @field_validator('endpoint')
    @classmethod
    def check_endpoint(cls, value: str | None) -> str | None:
        if not value:
            return None
        if '\\' in value or '://' not in value or not value.isprintable():
            raise ValueError('Некорректный адрес S3')
        parsed = AnyHttpUrl(value)
        if parsed.username or parsed.password or parsed.query is not None or parsed.fragment is not None:
            raise ValueError('Укажите адрес S3 без учётных данных и параметров')
        if parsed.scheme != 'https' and parsed.host not in {'localhost', '127.0.0.1', '[::1]'}:
            raise ValueError('Для удалённого S3 требуется HTTPS')
        return str(parsed).rstrip('/')


def load_s3_targets() -> tuple[list[S3Target], list[DeliveryResult]]:
    """Синхронно читает цели из окружения и .env, не раскрывая исходные значения в ошибках."""
    if not settings.BACKUP_S3_ENABLED:
        return [], []
    try:
        count = _S3Count().count
    except (OSError, SettingsError, UnicodeError):
        return [], [DeliveryResult('S3', False, 'Не удалось прочитать настройки S3')]
    except ValueError:
        return [], [DeliveryResult('S3', False, 'BACKUP_S3_COUNT должен быть от 1 до 5')]

    targets: list[S3Target] = []
    errors: list[DeliveryResult] = []
    for index in range(1, count + 1):
        prefix = 'BACKUP_S3_' if index == 1 else f'BACKUP_S3_{index}_'
        label = f'S3 #{index}'
        try:
            target = S3Target(_env_prefix=prefix)
        except (OSError, SettingsError, ValueError):
            errors.append(DeliveryResult(label, False, 'Проверьте настройки хранилища'))
            continue
        target.name = target.name or label
        targets.append(target)
    return targets, errors
