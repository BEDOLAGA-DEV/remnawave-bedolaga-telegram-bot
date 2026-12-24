"""Шифрование анкеты участника на уровне приложения (решение владельца №14).

Формат значения в БД: ``enc1:`` + токен Fernet (AES-128-CBC + HMAC-SHA256).
Ключ — ``RAFFLE_PII_ENCRYPTION_KEY`` (только из окружения): один или несколько
ключей Fernet через запятую, первый шифрует, остальные только расшифровывают
(ротация). ``pii_key_id`` строки — отпечаток ключа, которым она зашифрована.

Ключа нет — новые анкеты НЕ сохраняются (``PiiKeyMissing``): открытый текст в БД
не пишется, а выведенный из другого секрета ключ потерял бы данные при его смене.
Старые открытые строки (до миграции 0156) читаются как есть и шифруются
фоновым ``reencrypt_profiles`` (идемпотентно: по ``pii_key_id``).

Поиск по ПДн в админке — только точный, по ``*_search_hash``: HMAC от
нормализованного телефона или фамилии с ключом, выведенным из основного ключа.
Значения анкеты никогда не логируются.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import RaffleParticipantProfile


logger = structlog.get_logger(__name__)

PREFIX = 'enc1:'
ENCRYPTED_FIELDS = ('last_name', 'first_name', 'middle_name', 'phone', 'telegram_username', 'whatsapp')
REENCRYPT_BATCH = 200
_SEARCH_SALT = b'bedolaga-raffle-pii-search\x00'


class PiiKeyMissing(RuntimeError):
    """Ключ шифрования анкет не задан или неверен — анкету сохранить нельзя."""


class PiiDecryptError(RuntimeError):
    """Значение зашифровано ключом, которого нет в настройках."""


@dataclass(frozen=True, slots=True)
class _Keys:
    raw: tuple[bytes, ...]
    fernet: Any
    key_id: str
    search_key: bytes


_cache: dict[str, Any] = {'source': None, 'keys': None}


def _load_keys() -> _Keys | None:
    from app.config import settings

    source = (getattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None) or '').strip()
    if _cache['source'] == source:
        return _cache['keys']
    keys: _Keys | None = None
    if source:
        try:
            from cryptography.fernet import Fernet, MultiFernet

            raw = tuple(part.strip().encode() for part in source.split(',') if part.strip())
            fernet = MultiFernet([Fernet(key) for key in raw])
            keys = _Keys(
                raw=raw,
                fernet=fernet,
                key_id=hashlib.sha256(raw[0]).hexdigest()[:16],
                search_key=hashlib.sha256(_SEARCH_SALT + raw[0]).digest(),
            )
        except Exception as error:
            # Сам ключ не логируется: только тип ошибки.
            logger.error('RAFFLE_PII_ENCRYPTION_KEY задан неверно', error_type=type(error).__name__)
            keys = None
    _cache['source'] = source
    _cache['keys'] = keys
    return keys


def encryption_ready() -> bool:
    return _load_keys() is not None


def current_key_id() -> str | None:
    keys = _load_keys()
    return keys.key_id if keys is not None else None


def encrypt(value: str | None) -> str | None:
    if value is None or value == '':
        return None
    keys = _load_keys()
    if keys is None:
        raise PiiKeyMissing('raffle_pii_key_missing')
    return PREFIX + keys.fernet.encrypt(value.encode('utf-8')).decode('ascii')


def decrypt(value: str | None) -> str | None:
    """Открытый текст. Значение без префикса — старая открытая запись, отдаётся как есть."""
    if value is None or value == '':
        return None
    if not value.startswith(PREFIX):
        return value
    keys = _load_keys()
    if keys is None:
        raise PiiDecryptError('raffle_pii_key_missing')
    try:
        return keys.fernet.decrypt(value[len(PREFIX) :].encode('ascii')).decode('utf-8')
    except Exception as error:
        raise PiiDecryptError('raffle_pii_key_unknown') from error


def search_hash(kind: str, normalized: str | None) -> str | None:
    """HMAC нормализованного значения (``phone`` — E.164, ``last_name`` — casefold)."""
    if not normalized:
        return None
    keys = _load_keys()
    if keys is None:
        return None
    return hmac.new(keys.search_key, f'{kind}:{normalized}'.encode(), hashlib.sha256).hexdigest()


def normalize_last_name(value: str | None) -> str | None:
    if not value:
        return None
    return ' '.join(value.split()).casefold() or None


@dataclass(frozen=True, slots=True)
class ProfileView:
    """Расшифрованная анкета только для чтения (те же имена полей, что у модели)."""

    user_id: int | None
    last_name: str | None
    first_name: str | None
    middle_name: str | None
    phone: str | None
    telegram_username: str | None
    whatsapp: str | None
    preferred_contact: str | None
    pd_consent_at: datetime | None
    pd_consent_source: str | None
    unreadable: bool = False


def view(profile: RaffleParticipantProfile | ProfileView | None) -> ProfileView | None:
    """Расшифровывает анкету. Поле, которое не расшифровать (нет ключа), — ``None``."""
    if profile is None or isinstance(profile, ProfileView):
        return profile
    values: dict[str, str | None] = {}
    unreadable = False
    for field in ENCRYPTED_FIELDS:
        try:
            values[field] = decrypt(getattr(profile, field, None))
        except PiiDecryptError:
            values[field] = None
            unreadable = True
    user_id = getattr(profile, 'user_id', None)
    if unreadable:
        logger.warning('Анкету розыгрыша не удалось расшифровать', user_id=user_id)
    return ProfileView(
        user_id=user_id,
        preferred_contact=getattr(profile, 'preferred_contact', None),
        pd_consent_at=getattr(profile, 'pd_consent_at', None),
        pd_consent_source=getattr(profile, 'pd_consent_source', None),
        unreadable=unreadable,
        **values,
    )


def write_values(profile: RaffleParticipantProfile, plain: dict[str, str | None]) -> None:
    """Записывает открытые значения в строку: шифрует все поля и пересчитывает хэши поиска.

    ``plain`` — полный набор полей анкеты в открытом виде (уже нормализованных).
    Бросает ``PiiKeyMissing`` без ключа: открытый текст не пишется никогда.
    """
    keys = _load_keys()
    if keys is None:
        raise PiiKeyMissing('raffle_pii_key_missing')
    for field in ENCRYPTED_FIELDS:
        setattr(profile, field, encrypt(plain.get(field)))
    profile.phone_search_hash = search_hash('phone', plain.get('phone'))
    profile.whatsapp_search_hash = search_hash('phone', plain.get('whatsapp'))
    profile.last_name_search_hash = search_hash('last_name', normalize_last_name(plain.get('last_name')))
    profile.pii_key_id = keys.key_id


def search_conditions(needle: str) -> list[Any]:
    """Условия точного поиска по анкете: телефон или WhatsApp (E.164) и фамилия."""
    from .profile import normalize_phone

    conditions = []
    try:
        phone_hash = search_hash('phone', normalize_phone(needle))
    except ValueError:
        phone_hash = None
    if phone_hash:
        conditions.append(
            or_(
                RaffleParticipantProfile.phone_search_hash == phone_hash,
                RaffleParticipantProfile.whatsapp_search_hash == phone_hash,
            )
        )
    name_hash = search_hash('last_name', normalize_last_name(needle))
    if name_hash:
        conditions.append(RaffleParticipantProfile.last_name_search_hash == name_hash)
    return conditions


async def reencrypt_profiles(db: AsyncSession, *, batch: int = REENCRYPT_BATCH) -> int:
    """Шифрует старые открытые строки и перешифровывает строки старым ключом. С commit.

    Идемпотентно: берёт только строки, у которых ``pii_key_id`` не равен текущему.
    Строку, которую не расшифровать (ключ удалён из списка), пропускает — курсор
    по ``user_id`` не даёт ей застопорить остальные.
    """
    keys = _load_keys()
    if keys is None:
        return 0
    done = 0
    skipped = 0
    last_user_id = 0
    while True:
        rows = (
            (
                await db.execute(
                    select(RaffleParticipantProfile)
                    .where(
                        RaffleParticipantProfile.user_id > last_user_id,
                        or_(
                            RaffleParticipantProfile.pii_key_id.is_(None),
                            RaffleParticipantProfile.pii_key_id != keys.key_id,
                        ),
                    )
                    .order_by(RaffleParticipantProfile.user_id)
                    .limit(batch)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            break
        for profile in rows:
            last_user_id = profile.user_id
            try:
                plain = {field: decrypt(getattr(profile, field, None)) for field in ENCRYPTED_FIELDS}
            except PiiDecryptError:
                skipped += 1
                continue
            write_values(profile, plain)
            done += 1
        await db.commit()
        if len(rows) < batch:
            break
    if done:
        logger.info('Анкеты розыгрышей зашифрованы текущим ключом', rows=done)
    if skipped:
        logger.warning('Анкеты розыгрышей не расшифровать текущими ключами', rows=skipped)
    return done
