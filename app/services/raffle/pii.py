"""Шифрование анкеты участника на уровне приложения (решение владельца №14).

Формат значения в БД: ``enc1:`` + токен Fernet (AES-128-CBC + HMAC-SHA256).

Связка ключей:
* ``RAFFLE_PII_ENCRYPTION_KEY`` (только из окружения) — ключи Fernet через запятую.
  Если задан, первый шифрует, а ключ поиска выводится из него (HKDF, фиксированная
  метка): в БД (и в бэкапах) нет ничего, чем можно перебрать хэши телефонов.
* ``raffle_pii_keys`` — ключи, сгенерированные ботом. Без ключа в окружении бот при
  первой надобности создаёт строку ``id = 1`` (вставка ``ON CONFLICT DO NOTHING`` —
  гонка первых обращений даёт один ключ): она шифрует и хранит ключ поиска.
  Остальные строки (и строка 1 при ключе в окружении) — только для расшифровки:
  например, ключи из бэкапа, добавленные при восстановлении. Восстановление
  строки не перезаписывает и не удаляет.

Бэкап с ``raffle_pii_keys`` расшифровывает анкеты, если ключ не задан в окружении.

У строки анкеты ``pii_key_id`` — отпечаток ключа шифрования, ``search_key_id`` —
отпечаток ключа поиска. Фоновый ``reencrypt_profiles`` переводит строки на текущие
ключи (идемпотентно), в том числе старые открытые строки (до 0156).

Синхронные функции работают с загруженной связкой: точки входа сначала вызывают
``await ensure_keyring(db)``. Поиск по ПДн — только точный, по ``*_search_hash``.
Значения анкеты и ключи никогда не логируются.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import RaffleParticipantProfile, RafflePiiKey


logger = structlog.get_logger(__name__)

PREFIX = 'enc1:'
ENCRYPTED_FIELDS = ('last_name', 'first_name', 'middle_name', 'phone', 'telegram_username', 'whatsapp')
REENCRYPT_BATCH = 200
KEY_ROW_ID = 1
_SEARCH_LABEL = b'bedolaga raffle pii search v1'


class PiiKeyMissing(RuntimeError):
    """Связка ключей анкет не загружена или строка зашифрована неизвестным ключом."""


class PiiDecryptError(RuntimeError):
    """Значение зашифровано ключом, которого нет в связке."""


@dataclass(frozen=True, slots=True)
class _Keys:
    fernet: Any
    key_id: str
    search_key: bytes
    search_key_id: str


# rows — [(id, encryption_key, search_key)] из raffle_pii_keys по возрастанию id;
# env — строка из окружения, по которой собрана текущая связка.
_cache: dict[str, Any] = {'rows': None, 'env': None, 'keys': None}


def reset_cache() -> None:
    """Сбросить загруженную связку (тесты: у каждого своя база; восстановление бэкапа)."""
    _cache.update(rows=None, env=None, keys=None)


def _env_source() -> str:
    from app.config import settings

    return (getattr(settings, 'RAFFLE_PII_ENCRYPTION_KEY', None) or '').strip()


def _valid_env_keys() -> list[bytes]:
    """Ключи окружения; битая строка — пусто (сам ключ не логируется)."""
    from cryptography.fernet import Fernet

    keys = [part.strip().encode() for part in _env_source().split(',') if part.strip()]
    try:
        for key in keys:
            Fernet(key)
    except Exception as error:
        logger.error(
            'RAFFLE_PII_ENCRYPTION_KEY задан неверно, используется ключ из БД', error_type=type(error).__name__
        )
        return []
    return keys


def derive_search_key(encryption_key: bytes) -> bytes:
    """Ключ поиска из ключа окружения: HKDF-SHA256 с фиксированной меткой."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_SEARCH_LABEL).derive(encryption_key)


def _fingerprint(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:16]


def _load_keys() -> _Keys | None:
    rows = _cache['rows']
    if rows is None:
        return None
    source = _env_source()
    if _cache['keys'] is not None and _cache['env'] == source:
        return _cache['keys']
    from cryptography.fernet import Fernet, MultiFernet

    env = _valid_env_keys()
    if not env and not rows:
        return None
    ring = [Fernet(key) for key in env] + [Fernet(row[1].encode()) for row in rows]
    if env:
        primary, search_key = env[0], derive_search_key(env[0])
    else:
        primary = rows[0][1].encode()
        search_key = base64.urlsafe_b64decode(rows[0][2].encode())
    keys = _Keys(
        fernet=MultiFernet(ring),
        key_id=_fingerprint(primary),
        search_key=search_key,
        search_key_id=_fingerprint(search_key),
    )
    _cache['env'] = source
    _cache['keys'] = keys
    return keys


async def ensure_keyring(db: AsyncSession) -> None:
    """Загружает ключи из ``raffle_pii_keys``; без ключа в окружении создаёт строку 1.

    Создание — в отдельной сессии с commit: откат транзакции вызывающего не должен
    унести ключ, которым уже что-то зашифровано. Повторные вызовы — из памяти.
    """
    if _cache['rows'] is not None:
        return
    from sqlalchemy.ext.asyncio import AsyncSession as _Session

    from .db import insert_ignore

    async with _Session(bind=db.bind, expire_on_commit=False) as own:
        rows = (await own.execute(select(RafflePiiKey).order_by(RafflePiiKey.id))).scalars().all()
        if not rows and not _valid_env_keys():
            from cryptography.fernet import Fernet

            await insert_ignore(
                own,
                RafflePiiKey.__table__,
                {
                    'id': KEY_ROW_ID,
                    'encryption_key': Fernet.generate_key().decode(),
                    'search_key': base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
                },
                conflict_columns=['id'],
                returning=None,
            )
            await own.commit()
            rows = (
                (
                    await own.execute(
                        select(RafflePiiKey).order_by(RafflePiiKey.id).execution_options(populate_existing=True)
                    )
                )
                .scalars()
                .all()
            )
            logger.info('Создан ключ шифрования анкет розыгрышей')
        _cache['rows'] = [(row.id, row.encryption_key, row.search_key) for row in rows]
        _cache['keys'] = None


async def merge_restored_keys(db: AsyncSession, records: list[dict[str, Any]]) -> int:
    """Ключи из бэкапа: добавить те, которых нет, только для расшифровки. Без commit.

    Существующие строки не трогаются — ключ, созданный после бэкапа, не теряется.
    Новые строки получают id после текущих (строка 1 остаётся основной).
    """
    added = 0
    for record in records:
        key = (record.get('encryption_key') or '').strip()
        search = (record.get('search_key') or '').strip()
        if not key or not search:
            continue
        exists_already = await db.scalar(select(RafflePiiKey.id).where(RafflePiiKey.encryption_key == key))
        if exists_already is not None:
            continue
        next_id = int(await db.scalar(select(func.coalesce(func.max(RafflePiiKey.id), 0))) or 0) + 1
        db.add(RafflePiiKey(id=next_id, encryption_key=key, search_key=search))
        await db.flush()
        added += 1
    reset_cache()
    return added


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
    profile.search_key_id = keys.search_key_id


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

    Идемпотентно: берёт строки, у которых ``pii_key_id`` или ``search_key_id`` не текущие.
    Строку, которую не расшифровать (ключ удалён из списка), пропускает — курсор
    по ``user_id`` не даёт ей застопорить остальные.
    """
    await ensure_keyring(db)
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
                            # Сменился ключ поиска (ключ окружения) — пересчитать хэши.
                            RaffleParticipantProfile.search_key_id.is_(None),
                            RaffleParticipantProfile.search_key_id != keys.search_key_id,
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
