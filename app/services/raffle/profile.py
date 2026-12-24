"""Анкета участника: настройка полей, валидация, полнота, согласия и удаление.

Значения полей анкеты — персональные данные. Они никогда не попадают в логи:
structlog получает только ``user_id`` и имена изменённых полей.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    LegalConsent,
    Raffle,
    RaffleParticipantProfile,
    RaffleParticipation,
    RaffleTicket,
    User,
)

from . import pii
from .constants import (
    CONTACT_CHANNEL_FIELD,
    CONTACT_CHANNELS,
    DEFAULT_PROFILE_FIELDS,
    PD_CONSENT_DOCUMENT,
    PD_WITHDRAWN_DOCUMENT,
    PROFILE_FIELDS,
    PROFILE_MODE_BEFORE_DRAW,
    PROFILE_MODE_NONE,
    RAFFLE_ACTIVE,
    RAFFLE_DRAFT,
    RAFFLE_FROZEN,
    TICKET_ACTIVE,
    TICKET_PENDING_PROFILE,
    rules_consent_document,
)


logger = structlog.get_logger(__name__)

_NAME_RE = re.compile(r'[^\W\d_]+(?:[ -][^\W\d_]+)*')
_USERNAME_RE = re.compile(r'[A-Za-z0-9_]{5,32}')
_NAME_FIELDS = ('last_name', 'first_name', 'middle_name')
_PHONE_FIELDS = ('phone', 'whatsapp')


class ProfileValidationError(ValueError):
    """Поле анкеты не прошло проверку. ``field`` и ``code`` — для API и бота."""

    def __init__(self, field: str, code: str):
        super().__init__(f'{field}: {code}')
        self.field = field
        self.code = code


# --- Настройка полей -----------------------------------------------------------


def field_config(raffle: Raffle | None) -> dict[str, dict[str, bool]]:
    """Конфиг полей розыгрыша ``{field: {enabled, required}}`` с дефолтами для пропущенных."""
    raw = (getattr(raffle, 'profile_fields', None) or {}) if raffle is not None else {}
    config: dict[str, dict[str, bool]] = {}
    for field in PROFILE_FIELDS:
        base = dict(DEFAULT_PROFILE_FIELDS[field])
        override = raw.get(field) if isinstance(raw, Mapping) else None
        if isinstance(override, Mapping):
            base['enabled'] = bool(override.get('enabled', base['enabled']))
            base['required'] = bool(override.get('required', base['required']))
        if not base['enabled']:
            base['required'] = False
        config[field] = base
    return config


def merged_field_config(raffles: Iterable[Raffle]) -> dict[str, dict[str, bool]]:
    """Объединение по розыгрышам с анкетой: поле включено/обязательно, если так хоть в одном."""
    configs = [field_config(raffle) for raffle in raffles if raffle.profile_mode != PROFILE_MODE_NONE]
    if not configs:
        return field_config(None)
    merged: dict[str, dict[str, bool]] = {}
    for field in PROFILE_FIELDS:
        merged[field] = {
            'enabled': any(config[field]['enabled'] for config in configs),
            'required': any(config[field]['required'] for config in configs),
        }
    return merged


def validate_profile_fields_config(raw: Any) -> dict[str, dict[str, bool]]:
    """Проверка конфига полей из админки. Неизвестные поля — ошибка."""
    if raw is None:
        return {field: dict(value) for field, value in DEFAULT_PROFILE_FIELDS.items()}
    if not isinstance(raw, Mapping):
        raise ProfileValidationError('profile_fields', 'invalid')
    unknown = set(raw) - set(PROFILE_FIELDS)
    if unknown:
        raise ProfileValidationError(min(unknown), 'unknown_field')
    result: dict[str, dict[str, bool]] = {}
    for field in PROFILE_FIELDS:
        value = raw.get(field, DEFAULT_PROFILE_FIELDS[field])
        if not isinstance(value, Mapping):
            raise ProfileValidationError(field, 'invalid')
        enabled = bool(value.get('enabled', False))
        result[field] = {'enabled': enabled, 'required': enabled and bool(value.get('required', False))}
    return result


# --- Валидация значений --------------------------------------------------------


def normalize_phone(value: str) -> str:
    """E.164: ``+`` и 10–15 цифр. 11 цифр с ведущей ``8`` без ``+`` читаются как ``+7``."""
    raw = value.strip()
    has_plus = raw.startswith('+')
    digits = re.sub(r'[\s\-()\.]', '', raw.removeprefix('+'))
    if not digits.isascii() or not digits.isdigit() or not 10 <= len(digits) <= 15:
        raise ValueError('phone')
    if not has_plus and len(digits) == 11 and digits.startswith('8'):
        digits = '7' + digits[1:]
    return '+' + digits


def normalize_username(value: str) -> str:
    candidate = value.strip().removeprefix('@')
    if not _USERNAME_RE.fullmatch(candidate):
        raise ValueError('username')
    return candidate


def normalize_name(value: str) -> str:
    candidate = ' '.join(value.split())
    if not 1 <= len(candidate) <= 64 or not _NAME_RE.fullmatch(candidate):
        raise ValueError('name')
    return candidate


def normalize_field(field: str, value: Any, config: Mapping[str, Mapping[str, bool]]) -> str | None:
    """Нормализованное значение поля или ``None`` (очистка). Ошибка → ``ProfileValidationError``."""
    if field not in PROFILE_FIELDS:
        raise ProfileValidationError(field, 'unknown_field')
    if not config.get(field, {}).get('enabled', False):
        raise ProfileValidationError(field, 'disabled')
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise ProfileValidationError(field, 'invalid')
    try:
        if field in _NAME_FIELDS:
            return normalize_name(value)
        if field in _PHONE_FIELDS:
            return normalize_phone(value)
        if field == 'telegram_username':
            return normalize_username(value)
    except ValueError as error:
        raise ProfileValidationError(field, 'invalid') from error
    # preferred_contact
    channel = value.strip().lower()
    if channel not in CONTACT_CHANNELS:
        raise ProfileValidationError(field, 'invalid')
    if not config.get(CONTACT_CHANNEL_FIELD[channel], {}).get('enabled', False):
        raise ProfileValidationError(field, 'channel_disabled')
    return channel


def allowed_contact_channels(config: Mapping[str, Mapping[str, bool]]) -> list[str]:
    return [channel for channel in CONTACT_CHANNELS if config.get(CONTACT_CHANNEL_FIELD[channel], {}).get('enabled')]


# --- Полнота ---------------------------------------------------------------------


@dataclass(slots=True)
class ProfileStatus:
    complete: bool
    missing_fields: list[str]
    pd_consent: bool
    rules_accepted: bool


def profile_status(
    raffle: Raffle,
    profile: RaffleParticipantProfile | None,
    participation: RaffleParticipation | None,
) -> ProfileStatus:
    """«Анкета полна для R»: обязательные поля R, согласие на ПДн и согласие с правилами R."""
    rules_accepted = bool(participation is not None and participation.rules_accepted_at is not None)
    pd_consent = bool(profile is not None and profile.pd_consent_at is not None)
    if raffle.profile_mode == PROFILE_MODE_NONE:
        return ProfileStatus(complete=True, missing_fields=[], pd_consent=pd_consent, rules_accepted=rules_accepted)
    config = field_config(raffle)
    missing = [
        field
        for field, flags in config.items()
        if flags['enabled'] and flags['required'] and not (profile is not None and getattr(profile, field, None))
    ]
    complete = not missing and pd_consent and rules_accepted
    return ProfileStatus(
        complete=complete, missing_fields=missing, pd_consent=pd_consent, rules_accepted=rules_accepted
    )


async def get_profile(db: AsyncSession, user_id: int) -> RaffleParticipantProfile | None:
    return await db.get(RaffleParticipantProfile, user_id)


async def get_participation(db: AsyncSession, raffle_id: int, user_id: int) -> RaffleParticipation | None:
    return await db.get(RaffleParticipation, (raffle_id, user_id))


async def is_complete_for(db: AsyncSession, raffle: Raffle, user_id: int) -> bool:
    if raffle.profile_mode == PROFILE_MODE_NONE:
        return True
    profile = await get_profile(db, user_id)
    participation = await get_participation(db, raffle.id, user_id)
    return profile_status(raffle, profile, participation).complete


def initial_ticket_status(raffle: Raffle, complete: bool) -> str:
    if raffle.profile_mode == PROFILE_MODE_BEFORE_DRAW and not complete:
        return TICKET_PENDING_PROFILE
    return TICKET_ACTIVE


async def recompute_user_tickets(db: AsyncSession, user_id: int) -> int:
    """Переводит билеты пользователя ``pending_profile`` ↔ ``active`` в незамороженных розыгрышах.

    Только режим ``before_draw``. Розыгрыш блокируется ``FOR SHARE`` (по
    возрастанию id) и перепроверяется: заморозка держит ``FOR UPDATE``, поэтому
    билет не станет активным в уже снятом снимке. Без commit.
    """
    raffle_ids = sorted(
        set(
            (
                await db.execute(
                    select(RaffleTicket.raffle_id)
                    .join(Raffle, Raffle.id == RaffleTicket.raffle_id)
                    .where(
                        RaffleTicket.user_id == user_id,
                        RaffleTicket.status.in_((TICKET_ACTIVE, TICKET_PENDING_PROFILE)),
                        Raffle.status.in_((RAFFLE_DRAFT, RAFFLE_ACTIVE)),
                        Raffle.profile_mode == PROFILE_MODE_BEFORE_DRAW,
                    )
                )
            )
            .scalars()
            .all()
        )
    )
    changed = 0
    now = datetime.now(UTC)
    for raffle_id in raffle_ids:
        raffle = await db.scalar(
            select(Raffle)
            .where(Raffle.id == raffle_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if raffle is None or raffle.status not in (RAFFLE_DRAFT, RAFFLE_ACTIVE):
            continue
        complete = await is_complete_for(db, raffle, user_id)
        source, target = (
            (TICKET_PENDING_PROFILE, TICKET_ACTIVE) if complete else (TICKET_ACTIVE, TICKET_PENDING_PROFILE)
        )
        result = await db.execute(
            update(RaffleTicket)
            .where(
                RaffleTicket.raffle_id == raffle_id,
                RaffleTicket.user_id == user_id,
                RaffleTicket.status == source,
            )
            .values(status=target, status_changed_at=now)
        )
        changed += result.rowcount or 0
    return changed


# --- Изменения -------------------------------------------------------------------


async def visible_profile_raffles(db: AsyncSession) -> list[Raffle]:
    """Опубликованные розыгрыши с анкетой, для которых её ещё можно заполнить."""
    result = await db.execute(
        select(Raffle)
        .where(
            Raffle.is_published.is_(True),
            Raffle.status.in_((RAFFLE_ACTIVE, RAFFLE_FROZEN)),
            Raffle.profile_mode != PROFILE_MODE_NONE,
        )
        .order_by(Raffle.id)
    )
    return list(result.scalars().all())


async def save_profile(
    db: AsyncSession,
    user: User,
    values: Mapping[str, Any],
    *,
    pd_consent: bool,
    source: str,
    ip_address: str | None = None,
    config: Mapping[str, Mapping[str, bool]] | None = None,
) -> RaffleParticipantProfile:
    """Создаёт или меняет анкету и пересчитывает статусы билетов. Без commit.

    ``values`` — частичное обновление: поля, которых нет в словаре, не меняются.
    Согласие на ПДн обязательно при первом сохранении.
    """
    if config is None:
        config = merged_field_config(await visible_profile_raffles(db))
    normalized = {field: normalize_field(field, value, config) for field, value in values.items()}
    if not pii.encryption_ready():
        # Открытый текст ПДн в БД не пишется (решение владельца №14).
        raise pii.PiiKeyMissing('raffle_pii_key_missing')

    profile = await db.get(RaffleParticipantProfile, user.id, with_for_update=True)
    now = datetime.now(UTC)
    if profile is None:
        if not pd_consent:
            raise ProfileValidationError('pd_consent', 'required')
        profile = RaffleParticipantProfile(user_id=user.id, created_at=now)
        if 'telegram_username' not in normalized and config.get('telegram_username', {}).get('enabled'):
            # При первом заполнении подставляется ник из Telegram.
            try:
                normalized['telegram_username'] = normalize_username(user.username) if user.username else None
            except ValueError:
                normalized['telegram_username'] = None
        db.add(profile)
        current: dict[str, str | None] = {}
    else:
        existing = pii.view(profile)
        if existing.unreadable:
            # Старая запись зашифрована ключом, которого нет: не затираем её пустыми полями.
            raise pii.PiiKeyMissing('raffle_pii_key_unknown')
        current = {field: getattr(existing, field) for field in pii.ENCRYPTED_FIELDS}
    plain = {**current, **{k: v for k, v in normalized.items() if k in pii.ENCRYPTED_FIELDS}}
    pii.write_values(profile, plain)
    if 'preferred_contact' in normalized:
        profile.preferred_contact = normalized['preferred_contact']
    if profile.preferred_contact and profile.preferred_contact not in allowed_contact_channels(config):
        profile.preferred_contact = None
    profile.updated_at = now
    if pd_consent and profile.pd_consent_at is None:
        profile.pd_consent_at = now
        profile.pd_consent_source = source[:32]
        db.add(LegalConsent(user_id=user.id, document=PD_CONSENT_DOCUMENT, source=source[:32], ip_address=ip_address))
    await db.flush()
    await recompute_user_tickets(db, user.id)
    logger.info('Анкета розыгрыша сохранена', user_id=user.id, fields=sorted(normalized))
    return profile


async def accept_rules(
    db: AsyncSession, user: User, raffle: Raffle, *, source: str, ip_address: str | None = None
) -> RaffleParticipation:
    """Согласие с правилами розыгрыша: participation + запись в legal_consents. Без commit."""
    participation = await db.get(RaffleParticipation, (raffle.id, user.id), with_for_update=True)
    now = datetime.now(UTC)
    if participation is None:
        participation = RaffleParticipation(raffle_id=raffle.id, user_id=user.id, created_at=now)
        db.add(participation)
    if participation.rules_accepted_at is None:
        participation.rules_accepted_at = now
        db.add(
            LegalConsent(
                user_id=user.id, document=rules_consent_document(raffle.id), source=source[:32], ip_address=ip_address
            )
        )
    await db.flush()
    await recompute_user_tickets(db, user.id)
    return participation


async def delete_profile(db: AsyncSession, user: User, *, source: str, ip_address: str | None = None) -> bool:
    """Физически удаляет анкету и отзывает согласие на ПДн. Без commit.

    Незамороженные розыгрыши ``before_draw``: ``active`` → ``pending_profile``.
    Замороженные не трогаются: эфирный номер остаётся (решение владельца №11),
    но для вручения приза анкету придётся заполнить снова.
    """
    profile = await db.get(RaffleParticipantProfile, user.id, with_for_update=True)
    if profile is None:
        return False
    await db.delete(profile)
    db.add(LegalConsent(user_id=user.id, document=PD_WITHDRAWN_DOCUMENT, source=source[:32], ip_address=ip_address))
    await db.flush()
    await recompute_user_tickets(db, user.id)
    logger.info('Анкета розыгрыша удалена пользователем', user_id=user.id)
    return True


def mask_phone(value: str | None) -> str | None:
    """``+79991234567`` → ``+7 *** ***-45-67`` для показа без раскрытия номера."""
    if not value:
        return None
    digits = value.removeprefix('+')
    if len(digits) < 6:
        return '***'
    return f'+{digits[: len(digits) - 10] or digits[0]} *** ***-{digits[-4:-2]}-{digits[-2:]}'


def mask_name(value: str | None) -> str | None:
    if not value:
        return None
    return value[0] + '*' * max(1, len(value) - 1)
