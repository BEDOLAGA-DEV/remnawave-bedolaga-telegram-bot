"""Admin settings routes for cabinet - system configuration management."""

from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import User
from app.services import settings_access_policy
from app.services.system_settings_service import (
    ReadOnlySettingError,
    bot_configuration_service,
    normalize_settings_language,
)

from ..dependencies import get_cabinet_db, require_permission


logger = structlog.get_logger(__name__)

router = APIRouter(prefix='/admin/settings', tags=['Admin Settings'])

# Returned (HTTP 409) when an edit targets a key pinned in .env. Such a key's
# value shadows the DB, so writing it would be silently ignored — we reject the
# edit and tell the operator where the value actually lives.
_ENV_LOCKED_DETAIL = (
    "Setting '{key}' is fixed in the environment (.env) and cannot be changed here. "
    'Remove it from .env (and restart) to manage it from the cabinet.'
)

# Returned (HTTP 403) when a delegated admin targets an infrastructure/trust key.
_CRITICAL_DETAIL = (
    "Setting '{key}' controls infrastructure or trust and can only be changed by an owner listed in "
    'ADMIN_IDS/ADMIN_EMAILS.'
)


def _ensure_can_edit(admin: User, key: str) -> None:
    if not settings_access_policy.can_edit_setting(admin, key):
        logger.warning('Refused critical setting change', user_id=getattr(admin, 'id', None), key=key)
        raise HTTPException(status.HTTP_403_FORBIDDEN, _CRITICAL_DETAIL.format(key=key))


def _is_masked_echo(key: str, value: Any) -> bool:
    """The client sent back the masked form of the current value (field left untouched)."""
    if bot_configuration_service.is_secret_key(key) and value == bot_configuration_service.SECRET_MASK:
        return True
    if not isinstance(value, str):
        return False
    current = bot_configuration_service.get_current_value(key)
    masked = bot_configuration_service.mask_secret_value(key, current)
    return masked != current and value == masked


async def _sync_maintenance_mode_if_needed(key: str) -> None:
    if key != 'MAINTENANCE_MODE':
        return

    from app.services.maintenance_service import maintenance_service

    await maintenance_service.sync_with_settings()


# ============ Schemas ============


class SettingCategoryRef(BaseModel):
    """Reference to category."""

    key: str
    label: str


class SettingCategorySummary(BaseModel):
    """Category summary."""

    key: str
    label: str
    description: str = ''
    items: int


class SettingChoice(BaseModel):
    """Choice option for setting."""

    value: Any
    label: str
    description: str | None = None


class SettingHint(BaseModel):
    """Setting hints and guidance."""

    description: str = ''
    format: str = ''
    example: str = ''
    warning: str = ''


class SettingDefinition(BaseModel):
    """Full setting definition with current state."""

    key: str
    name: str
    category: SettingCategoryRef
    type: str
    is_optional: bool
    current: Any = Field(default=None)
    original: Any = Field(default=None)
    has_override: bool
    read_only: bool = Field(default=False)
    # True when the value is a secret (token/secret/password/key). The current/original
    # fields are masked for such keys; the frontend should render a secret input and
    # only send a new value when the admin actually changes it.
    is_secret: bool = Field(default=False)
    # True when the key is pinned in .env: its value shadows the DB, so it can be
    # viewed but not changed from the cabinet (edits would be silently discarded).
    env_locked: bool = Field(default=False)
    # True for infrastructure/trust keys that only owners from ADMIN_IDS/ADMIN_EMAILS
    # may change; for everyone else such a key is also reported as read_only.
    critical: bool = Field(default=False)
    choices: list[SettingChoice] = Field(default_factory=list)
    hint: SettingHint | None = None


class SettingUpdateRequest(BaseModel):
    """Request to update setting value."""

    value: Any


# ============ Helper Functions ============


def _coerce_value(key: str, value: Any) -> Any:
    """Convert and validate value for a setting."""
    definition = bot_configuration_service.get_definition(key)

    if value is None:
        if definition.is_optional:
            return None
        raise HTTPException(status.HTTP_400_BAD_REQUEST, 'Value is required')

    python_type = definition.python_type

    try:
        if python_type is bool:
            if isinstance(value, bool):
                normalized = value
            elif isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in {'true', '1', 'yes', 'on', 'да'}:
                    normalized = True
                elif lowered in {'false', '0', 'no', 'off', 'нет'}:
                    normalized = False
                else:
                    raise ValueError('invalid bool')
            else:
                raise ValueError('invalid bool')

        elif python_type is int:
            normalized = int(value)
        elif python_type is float:
            normalized = float(value)
        else:
            normalized = str(value)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, 'Invalid value type') from None

    # Сравнение через as_choice_key: варианты описаны строками, а значение уже
    # приведено к типу настройки. У булевой это True/False, и прямое сравнение
    # с 'true' не совпадало никогда — настройка с вариантами отвечала 400 на
    # любое значение, включая перечисленные в самих вариантах.
    if not bot_configuration_service.value_matches_choice(key, normalized):
        choices = bot_configuration_service.get_choice_options(key)
        readable = ', '.join(bot_configuration_service.format_value(opt.value) for opt in choices)
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f'Value must be one of: {readable}',
        )

    return normalized


def _serialize_definition(
    definition,
    include_choices: bool = True,
    language: str | None = None,
    viewer: User | None = None,
) -> SettingDefinition:
    """Serialize setting definition to response model."""
    raw_current = bot_configuration_service.get_current_value(definition.key)
    # SECURITY: never echo plaintext secrets (payment keys, SMTP/panel passwords, API
    # tokens) over the settings API. is_masked_secret gates on a non-empty *string* value so
    # numeric settings whose names merely contain TOKEN/KEY (e.g. *_EXPIRE_MINUTES) stay
    # visible and editable.
    is_secret = bot_configuration_service.is_masked_secret(definition.key, raw_current)
    current = bot_configuration_service.mask_secret_value(definition.key, raw_current)
    original = bot_configuration_service.mask_secret_value(
        definition.key, bot_configuration_service.get_original_value(definition.key)
    )
    has_override = bot_configuration_service.has_override(definition.key)
    critical = settings_access_policy.is_critical_setting(definition.key)

    choices: list[SettingChoice] = []
    if include_choices:
        choices = [
            SettingChoice(
                value=option.value,
                label=option.label,
                description=option.description,
            )
            for option in bot_configuration_service.get_choice_options(definition.key, language)
        ]

    # Get setting hints
    guidance = bot_configuration_service.get_setting_guidance(definition.key, language)
    hint = SettingHint(
        description=guidance.get('description', ''),
        format=guidance.get('format', ''),
        example=guidance.get('example', ''),
        warning=guidance.get('warning', ''),
    )

    return SettingDefinition(
        key=definition.key,
        name=definition.display_name,
        category=SettingCategoryRef(
            key=definition.category_key,
            label=bot_configuration_service.get_category_label(definition.category_key, language),
        ),
        type=definition.type_label,
        is_optional=definition.is_optional,
        current=current,
        original=original,
        has_override=has_override,
        read_only=bot_configuration_service.is_read_only(definition.key)
        or (critical and not settings_access_policy.is_env_admin(viewer)),
        is_secret=is_secret,
        env_locked=bot_configuration_service.is_env_locked(definition.key),
        critical=critical,
        choices=choices,
        hint=hint,
    )


# ============ Routes ============


@router.get('/categories', response_model=list[SettingCategorySummary])
async def list_categories(
    admin: User = Depends(require_permission('settings:read')),
    language: str | None = Query(default=None, max_length=32),
):
    """Get list of setting categories."""
    categories = bot_configuration_service.get_categories()
    return [
        SettingCategorySummary(
            key=key,
            label=bot_configuration_service.get_category_label(
                key, normalize_settings_language(language, getattr(admin, 'language', None))
            ),
            description=bot_configuration_service.get_category_description(
                key, normalize_settings_language(language, getattr(admin, 'language', None))
            ),
            items=count,
        )
        for key, label, count in categories
    ]


@router.get('', response_model=list[SettingDefinition])
async def list_settings(
    admin: User = Depends(require_permission('settings:read')),
    category: str | None = Query(default=None, alias='category_key'),
    language: str | None = Query(default=None, max_length=32),
):
    """Get list of all settings or settings for a specific category."""
    items: list[SettingDefinition] = []

    if category:
        definitions = bot_configuration_service.get_settings_for_category(category)
        items.extend(
            _serialize_definition(
                defn,
                language=normalize_settings_language(language, getattr(admin, 'language', None)),
                viewer=admin,
            )
            for defn in definitions
        )
        return items

    for category_key, _, _ in bot_configuration_service.get_categories():
        definitions = bot_configuration_service.get_settings_for_category(category_key)
        items.extend(
            _serialize_definition(
                defn,
                language=normalize_settings_language(language, getattr(admin, 'language', None)),
                viewer=admin,
            )
            for defn in definitions
        )

    return items


@router.get('/{key}', response_model=SettingDefinition)
async def get_setting(
    key: str,
    admin: User = Depends(require_permission('settings:read')),
    language: str | None = Query(default=None, max_length=32),
):
    """Get a specific setting by key."""
    try:
        definition = bot_configuration_service.get_definition(key)
    except KeyError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Setting not found') from error

    return _serialize_definition(
        definition,
        language=normalize_settings_language(language, getattr(admin, 'language', None)),
        viewer=admin,
    )


@router.put('/{key}', response_model=SettingDefinition)
async def update_setting(
    key: str,
    payload: SettingUpdateRequest,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
    language: str | None = Query(default=None, max_length=32),
):
    """Update a setting value."""
    try:
        definition = bot_configuration_service.get_definition(key)
    except KeyError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Setting not found') from error

    _ensure_can_edit(admin, key)

    if bot_configuration_service.is_env_locked(key):
        raise HTTPException(status.HTTP_409_CONFLICT, _ENV_LOCKED_DETAIL.format(key=key))

    # The masked form is what we return for secrets and credential-bearing URLs; if it
    # comes back unchanged the admin didn't edit the field, so preserve the stored value
    # instead of overwriting it with the mask.
    if _is_masked_echo(key, payload.value):
        return _serialize_definition(
            definition,
            language=normalize_settings_language(language, getattr(admin, 'language', None)),
            viewer=admin,
        )

    value = _coerce_value(key, payload.value)
    try:
        settings_access_policy.validate_critical_value(
            key, value, original=bot_configuration_service.get_original_value(key)
        )
    except settings_access_policy.CriticalSettingValueError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    try:
        await bot_configuration_service.set_value(db, key, value)
    except ReadOnlySettingError as error:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(error)) from error
    except ValueError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    await _sync_maintenance_mode_if_needed(key)
    await db.commit()

    # Never log secret values in plaintext.
    log_value = bot_configuration_service.mask_secret_value(key, value)
    if bot_configuration_service.is_secret_key(key):
        log_value = bot_configuration_service.SECRET_MASK
    logger.info('Admin updated setting to', telegram_id=admin.telegram_id, key=key, value=log_value)
    if settings_access_policy.is_critical_setting(key):
        await settings_access_policy.notify_env_admins_about_critical_change(key, admin, action='update')
    return _serialize_definition(
        definition,
        language=normalize_settings_language(language, getattr(admin, 'language', None)),
        viewer=admin,
    )


@router.delete('/{key}', response_model=SettingDefinition)
async def reset_setting(
    key: str,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
    language: str | None = Query(default=None, max_length=32),
):
    """Reset a setting to its default value."""
    try:
        definition = bot_configuration_service.get_definition(key)
    except KeyError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Setting not found') from error

    _ensure_can_edit(admin, key)

    if bot_configuration_service.is_env_locked(key):
        raise HTTPException(status.HTTP_409_CONFLICT, _ENV_LOCKED_DETAIL.format(key=key))

    try:
        await bot_configuration_service.reset_value(db, key)
    except ReadOnlySettingError as error:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(error)) from error
    except ValueError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    await _sync_maintenance_mode_if_needed(key)
    await db.commit()

    logger.info('Admin reset setting', telegram_id=admin.telegram_id, key=key)
    if settings_access_policy.is_critical_setting(key):
        await settings_access_policy.notify_env_admins_about_critical_change(key, admin, action='reset')
    return _serialize_definition(
        definition,
        language=normalize_settings_language(language, getattr(admin, 'language', None)),
        viewer=admin,
    )
