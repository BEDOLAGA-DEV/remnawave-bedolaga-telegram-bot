"""Branding routes for cabinet - logo, project name, and theme colors management."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Literal

import structlog
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.auth.email_auth_gate import EMAIL_AUTH_ENABLED_KEY, is_email_auth_enabled
from app.config import settings
from app.database.crud.system_setting import get_setting_value
from app.database.models import SystemSetting, User
from app.services.gift_purchase_service import GIFT_ENABLED_KEY, is_gift_enabled

from ..dependencies import get_cabinet_db, get_current_cabinet_user, require_permission
from ..utils import app_icon, brand_monogram, favicon_tile
from ..utils.brand_monogram import monogram_letter, monogram_svg


logger = structlog.get_logger(__name__)

router = APIRouter(prefix='/branding', tags=['Branding'])

# Directory for storing branding assets
BRANDING_DIR = Path('data/branding')
LOGO_EXTENSIONS = ['.png', '.jpg', '.jpeg', '.webp', '.svg']

# Settings keys
BRANDING_NAME_KEY = 'CABINET_BRANDING_NAME'
BRANDING_LOGO_KEY = 'CABINET_BRANDING_LOGO'  # Stores "custom" or "default"
THEME_COLORS_KEY = 'CABINET_THEME_COLORS'  # Stores JSON with theme colors
ENABLED_THEMES_KEY = 'CABINET_ENABLED_THEMES'  # Stores JSON with enabled themes {"dark": true, "light": false}
ANIMATION_ENABLED_KEY = 'CABINET_ANIMATION_ENABLED'  # Stores "true" or "false"
FULLSCREEN_ENABLED_KEY = 'CABINET_FULLSCREEN_ENABLED'  # Stores "true" or "false"
YANDEX_METRIKA_ID_KEY = 'CABINET_YANDEX_METRIKA_ID'  # Stores counter ID (numeric string)
GOOGLE_ADS_ID_KEY = 'CABINET_GOOGLE_ADS_ID'  # Stores conversion ID (e.g. "AW-123456789")
GOOGLE_ADS_LABEL_KEY = 'CABINET_GOOGLE_ADS_LABEL'  # Stores conversion label (alphanumeric)
LITE_MODE_ENABLED_KEY = 'CABINET_LITE_MODE_ENABLED'  # Stores "true" or "false"
ANIMATION_CONFIG_KEY = 'CABINET_ANIMATION_CONFIG'  # Stores JSON with animation config
SNOW_ENABLED_KEY = 'CABINET_SNOW_ENABLED'  # Stores "true" or "false"
TELEGRAM_WIDGET_SIZE_KEY = 'TELEGRAM_WIDGET_SIZE'
TELEGRAM_WIDGET_RADIUS_KEY = 'TELEGRAM_WIDGET_RADIUS'
TELEGRAM_WIDGET_USERPIC_KEY = 'TELEGRAM_WIDGET_USERPIC'
TELEGRAM_WIDGET_REQUEST_ACCESS_KEY = 'TELEGRAM_WIDGET_REQUEST_ACCESS'
TELEGRAM_OIDC_ENABLED_KEY = 'TELEGRAM_OIDC_ENABLED'
TELEGRAM_OIDC_CLIENT_ID_KEY = 'TELEGRAM_OIDC_CLIENT_ID'

# Default animation config
DEFAULT_ANIMATION_CONFIG = {
    'enabled': True,
    'type': 'aurora',
    'settings': {},
    'opacity': 1.0,
    'blur': 0,
    'reducedOnMobile': True,
}

# Allowed image types
ALLOWED_CONTENT_TYPES = {'image/png', 'image/jpeg', 'image/jpg', 'image/webp', 'image/svg+xml'}
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB for larger logos


# ============ Schemas ============


class BrandingResponse(BaseModel):
    """Current branding settings."""

    name: str
    logo_url: str | None = None
    logo_letter: str
    has_custom_logo: bool


class BrandingNameUpdate(BaseModel):
    """Request to update branding name."""

    name: str


class ThemeColorsResponse(BaseModel):
    """Theme colors settings."""

    accent: str = '#3b82f6'
    darkBackground: str = '#0a0f1a'
    darkSurface: str = '#0f172a'
    darkText: str = '#f1f5f9'
    darkTextSecondary: str = '#94a3b8'
    lightBackground: str = '#F7E7CE'
    lightSurface: str = '#FEF9F0'
    lightText: str = '#1F1A12'
    lightTextSecondary: str = '#7D6B48'
    success: str = '#22c55e'
    warning: str = '#f59e0b'
    error: str = '#ef4444'


class ThemeColorsUpdate(BaseModel):
    """Request to update theme colors (partial update allowed)."""

    accent: str | None = None
    darkBackground: str | None = None
    darkSurface: str | None = None
    darkText: str | None = None
    darkTextSecondary: str | None = None
    lightBackground: str | None = None
    lightSurface: str | None = None
    lightText: str | None = None
    lightTextSecondary: str | None = None
    success: str | None = None
    warning: str | None = None
    error: str | None = None


class EnabledThemesResponse(BaseModel):
    """Enabled themes settings."""

    dark: bool = True
    light: bool = True


class EnabledThemesUpdate(BaseModel):
    """Request to update enabled themes."""

    dark: bool | None = None
    light: bool | None = None


class AnimationEnabledResponse(BaseModel):
    """Animation enabled setting."""

    enabled: bool = True


class AnimationEnabledUpdate(BaseModel):
    """Request to update animation setting."""

    enabled: bool


class SnowEnabledResponse(BaseModel):
    """Snow layer enabled setting."""

    enabled: bool = False


class SnowEnabledUpdate(BaseModel):
    """Request to update snow layer setting."""

    enabled: bool


ALLOWED_BG_TYPES = (
    'aurora',
    'sparkles',
    'vortex',
    'shooting-stars',
    'background-beams',
    'background-beams-collision',
    'gradient-animation',
    'wavy',
    'background-lines',
    'boxes',
    'meteors',
    'grid',
    'dots',
    'spotlight',
    'ripple',
    'fireflies',
    'snowfall',
    'starfield',
    'matrix-rain',
    'liquid-gradient',
    'constellation',
    'none',
)

MAX_SETTINGS_KEYS = 20
MAX_SETTINGS_VALUE_LEN = 200


def _validate_settings(v: dict) -> dict:
    """Validate settings dict: flat structure, bounded size, no nested objects."""
    if len(v) > MAX_SETTINGS_KEYS:
        raise ValueError(f'Settings must have at most {MAX_SETTINGS_KEYS} keys')
    for key, val in v.items():
        if not isinstance(key, str) or len(key) > 50:
            raise ValueError('Setting keys must be strings under 50 characters')
        if isinstance(val, dict | list):
            raise ValueError('Nested objects/arrays not allowed in settings')
        if isinstance(val, str) and len(val) > MAX_SETTINGS_VALUE_LEN:
            raise ValueError(f'String setting values must be under {MAX_SETTINGS_VALUE_LEN} characters')
    return v


class AnimationConfigResponse(BaseModel):
    """Full animation config."""

    enabled: bool = True
    type: str = 'aurora'
    settings: dict = Field(default_factory=dict)
    opacity: float = Field(default=1.0, ge=0.0, le=1.0)
    blur: float = Field(default=0, ge=0, le=100)
    reducedOnMobile: bool = True


class AnimationConfigUpdate(BaseModel):
    """Request to update animation config (partial update)."""

    enabled: bool | None = None
    type: (
        Literal[
            'aurora',
            'sparkles',
            'vortex',
            'shooting-stars',
            'background-beams',
            'background-beams-collision',
            'gradient-animation',
            'wavy',
            'background-lines',
            'boxes',
            'meteors',
            'grid',
            'dots',
            'spotlight',
            'ripple',
            'fireflies',
            'snowfall',
            'starfield',
            'matrix-rain',
            'liquid-gradient',
            'constellation',
            'none',
        ]
        | None
    ) = None
    settings: dict | None = None
    opacity: float | None = Field(default=None, ge=0.0, le=1.0)
    blur: float | None = Field(default=None, ge=0, le=100)
    reducedOnMobile: bool | None = None

    @field_validator('settings')
    @classmethod
    def validate_settings(cls, v: dict | None) -> dict | None:
        if v is None:
            return v
        return _validate_settings(v)


class FullscreenEnabledResponse(BaseModel):
    """Fullscreen enabled setting."""

    enabled: bool = False


class FullscreenEnabledUpdate(BaseModel):
    """Request to update fullscreen setting."""

    enabled: bool


class EmailAuthEnabledResponse(BaseModel):
    """Email auth enabled setting."""

    enabled: bool = True
    verification_enabled: bool = True


class EmailAuthEnabledUpdate(BaseModel):
    """Request to update email auth setting."""

    enabled: bool


class TelegramWidgetConfigResponse(BaseModel):
    """Public Telegram Login Widget configuration."""

    bot_username: str
    size: Literal['large', 'medium', 'small'] = 'large'
    radius: int = Field(default=8, ge=0, le=20)
    userpic: bool = True
    request_access: bool = True

    # OIDC fields (frontend decides which flow to use)
    oidc_enabled: bool = False
    oidc_client_id: str = ''


class LiteModeEnabledResponse(BaseModel):
    """Lite mode enabled setting."""

    enabled: bool = False


class LiteModeEnabledUpdate(BaseModel):
    """Request to update lite mode setting."""

    enabled: bool


class GiftEnabledResponse(BaseModel):
    """Gift feature enabled setting."""

    enabled: bool = False


class GiftEnabledUpdate(BaseModel):
    """Request to update gift feature setting."""

    enabled: bool


class OfflineConvGoal(BaseModel):
    """Yandex Metrika offline conversion goal descriptor."""

    name: str
    event_id: str
    dedup: str


class AnalyticsCountersResponse(BaseModel):
    """Analytics counter settings."""

    yandex_metrika_id: str = ''
    google_ads_id: str = ''
    google_ads_label: str = ''
    offline_conv_enabled: bool = False
    offline_conv_counter_id: str = ''
    offline_conv_measurement_secret_masked: str = ''
    offline_conv_goals: list[OfflineConvGoal] = []


class AnalyticsCountersUpdate(BaseModel):
    """Request to update analytics counters (partial update allowed)."""

    yandex_metrika_id: str | None = None
    google_ads_id: str | None = None
    google_ads_label: str | None = None


# Default theme colors
DEFAULT_THEME_COLORS = {
    'accent': '#3b82f6',
    'darkBackground': '#0a0f1a',
    'darkSurface': '#0f172a',
    'darkText': '#f1f5f9',
    'darkTextSecondary': '#94a3b8',
    'lightBackground': '#F7E7CE',
    'lightSurface': '#FEF9F0',
    'lightText': '#1F1A12',
    'lightTextSecondary': '#7D6B48',
    'success': '#22c55e',
    'warning': '#f59e0b',
    'error': '#ef4444',
}


# ============ Helper Functions ============


def ensure_branding_dir():
    """Ensure branding directory exists."""
    BRANDING_DIR.mkdir(parents=True, exist_ok=True)


async def set_setting_value(db: AsyncSession, key: str, value: str):
    """Set a setting value in database."""
    result = await db.execute(select(SystemSetting).where(SystemSetting.key == key))
    setting = result.scalar_one_or_none()

    if setting:
        setting.value = value
    else:
        setting = SystemSetting(key=key, value=value)
        db.add(setting)

    await db.commit()


def get_logo_path() -> Path | None:
    """Get the path to the custom logo file (any supported format)."""
    if not BRANDING_DIR.exists():
        return None

    # Search for logo file with any supported extension
    for ext in LOGO_EXTENSIONS:
        logo_path = BRANDING_DIR / f'logo{ext}'
        if logo_path.exists():
            return logo_path

    return None


def has_custom_logo() -> bool:
    """Check if a custom logo exists."""
    return get_logo_path() is not None


# ============ Routes ============


_LOGO_MEDIA_TYPES = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.svg': 'image/svg+xml',
}
_LOGO_MAX_AGE_SECONDS = 3600
# Фавикон живёт в <link rel="icon"> кабинета, а Safari перезапрашивает иконку
# редко: кеш короткий, чтобы новый логотип из админки доехал без пересборки.
_FAVICON_MAX_AGE_SECONDS = 300


async def _resolve_branding_name(db: AsyncSession) -> str:
    """Имя из настроек; фолбэк только если оно не задано вовсе (пустая строка — значение)."""
    name = await get_setting_value(db, BRANDING_NAME_KEY)
    if name is None:
        name = getattr(settings, 'CABINET_BRANDING_NAME', None) or os.getenv('VITE_APP_NAME', 'Cabinet')
    return name


def _image_headers(max_age: int) -> dict[str, str]:
    return {
        'Cache-Control': f'public, max-age={max_age}',
        # Одну и ту же картинку браузер запрашивает двумя способами: <link rel="icon">
        # и <img> — без заголовка Origin, fetch() кабинета — с ним. CORS-заголовки
        # появляются только в ответ на Origin, и без Vary кеш отдаёт fetch()
        # ответ от no-cors запроса — браузер блокирует его как CORS-ошибку.
        'Vary': 'Origin',
        # The logo may be an SVG (admin-uploaded). Rendering via <img> never
        # runs SVG scripts, but opening /branding/logo as a top-level document
        # would. Block that XSS surface: nosniff + a sandboxed CSP that forbids
        # script execution. CSP on this image response is ignored when loaded
        # as an <img> subresource, so logo display is unaffected.
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; sandbox",
    }


def _logo_file_response(logo_path: Path, *, max_age: int) -> FileResponse:
    media_type = _LOGO_MEDIA_TYPES.get(logo_path.suffix.lower(), 'image/png')
    return FileResponse(logo_path, media_type=media_type, headers=_image_headers(max_age))


@router.get('', response_model=BrandingResponse)
async def get_branding(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get current branding settings.
    This is a public endpoint - no authentication required.
    """
    name = await _resolve_branding_name(db)
    custom_logo = has_custom_logo()

    return BrandingResponse(
        name=name,
        logo_url='/cabinet/branding/logo' if custom_logo else None,
        logo_letter=monogram_letter(name),
        has_custom_logo=custom_logo,
    )


@router.get('/logo')
async def get_logo():
    """
    Get the custom logo image.
    Returns 404 if no custom logo is set.
    """
    logo_path = get_logo_path()

    if logo_path is None or not await asyncio.to_thread(logo_path.exists):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='No custom logo set')

    return _logo_file_response(logo_path, max_age=_LOGO_MAX_AGE_SECONDS)


async def _logo_favicon_response(logo_path: Path) -> Response:
    """Скруглённая плитка из логотипа (как в шапке кабинета); SVG и нечитаемый файл — как есть."""
    if favicon_tile.is_raster_logo(logo_path):
        try:
            tile = await asyncio.to_thread(favicon_tile.cached_rounded_logo_tile, logo_path)
        except Exception:
            logger.warning(
                'Не удалось скруглить плитку фавикона из логотипа, отдаём файл как есть',
                path=str(logo_path),
                exc_info=True,
            )
        else:
            return Response(content=tile, media_type='image/png', headers=_image_headers(_FAVICON_MAX_AGE_SECONDS))
    return _logo_file_response(logo_path, max_age=_FAVICON_MAX_AGE_SECONDS)


@router.get('/favicon')
async def get_favicon(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Иконка для <link rel="icon"> кабинета: логотип из админки или монограмма.

    Safari берёт фавикон только при первой загрузке страницы и не замечает
    смену через JS (Chrome и Firefox замечают), поэтому статическая ссылка в
    index.html кабинета ведёт сюда, а не на монограмму сборки. Никогда не 404:
    на месте несуществующей иконки Safari показывает пустоту.

    Монограмма — PNG, не SVG: SVG-фавикон Safari рисует монохромной плиткой с
    буквой, теряя цвета. SVG остаётся запасным ответом, если PNG не отрисовался.
    """
    logo_path = get_logo_path()
    if logo_path is not None and await asyncio.to_thread(logo_path.exists):
        return await _logo_favicon_response(logo_path)

    name = await _resolve_branding_name(db)
    headers = _image_headers(_FAVICON_MAX_AGE_SECONDS)
    try:
        png = await asyncio.to_thread(brand_monogram.monogram_png, name)
    except Exception:
        logger.warning('Не удалось отрисовать PNG-монограмму фавикона, отдаём SVG', name=name, exc_info=True)
        return Response(content=monogram_svg(name), media_type='image/svg+xml', headers=headers)
    return Response(content=png, media_type='image/png', headers=headers)


# ============ Web app manifest ============
#
# Кабинет строит манифест у себя на canvas и отдаёт его ссылкой data:, вместе с
# иконками. iOS и десктоп так приложение ставят, а Chrome на Android собирает
# WebAPK на серверах Google: те скачивают манифест и иконки по адресам, data:
# им недоступен — и вместо приложения ставится ярлык во вкладке браузера.
# Поэтому манифест и его иконки отдаются здесь, по обычным URL.

_MANIFEST_MAX_AGE_SECONDS = 300
_MANIFEST_BASE_MAX_LENGTH = 200


def _manifest_base_path(base: str | None) -> str:
    """Путь, от которого открывается кабинет: только путь на том же сайте, иначе «/».

    Кабинет передаёт свой BASE_URL; чужой адрес (``https://…``, ``//host``) в
    ``start_url`` уводил бы установленное приложение на другой сайт.
    """
    if (
        not base
        or len(base) > _MANIFEST_BASE_MAX_LENGTH
        or not base.startswith('/')
        or base.startswith('//')
        or '\\' in base
        or any(ch.isspace() or ord(ch) < 0x20 for ch in base)
    ):
        return '/'
    return base if base.endswith('/') else f'{base}/'


async def _resolve_manifest_colors(db: AsyncSession) -> tuple[str, str]:
    """(фон, акцент) для манифеста и иконок из цветов темы кабинета.

    Фон — тёмной темы, если она включена (как по умолчанию у кабинета), иначе светлой.
    """
    colors = dict(DEFAULT_THEME_COLORS)
    colors_json = await get_setting_value(db, THEME_COLORS_KEY)
    if colors_json:
        try:
            stored = json.loads(colors_json)
        except (json.JSONDecodeError, TypeError):
            stored = None
        if isinstance(stored, dict):
            colors.update({key: value for key, value in stored.items() if app_icon.is_hex_color(value)})

    dark_enabled = DEFAULT_ENABLED_THEMES['dark']
    themes_json = await get_setting_value(db, ENABLED_THEMES_KEY)
    if themes_json:
        try:
            themes = json.loads(themes_json)
        except (json.JSONDecodeError, TypeError):
            themes = None
        if isinstance(themes, dict) and isinstance(themes.get('dark'), bool):
            dark_enabled = themes['dark']

    background = colors['darkBackground'] if dark_enabled else colors['lightBackground']
    return background, colors['accent']


def _existing_logo_path() -> Path | None:
    logo_path = get_logo_path()
    return logo_path if logo_path is not None and logo_path.exists() else None


@router.get('/manifest.webmanifest')
async def get_web_manifest(
    base: str = '/',
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Web app manifest кабинета: имя, цвета темы и иконки из брендинга.

    Адреса иконок относительные — разрешаются от адреса самого манифеста, поэтому
    работают при любом префиксе API у инсталляции. ``?v=`` меняется вместе с
    логотипом, именем и цветами: Chrome увидит новый адрес и обновит иконку уже
    установленного приложения.
    """
    name = (await _resolve_branding_name(db)).strip() or os.getenv('VITE_APP_NAME') or 'Cabinet'
    background, accent = await _resolve_manifest_colors(db)
    logo_path = await asyncio.to_thread(_existing_logo_path)
    letter = monogram_letter(name)
    fingerprint = await asyncio.to_thread(app_icon.logo_fingerprint, logo_path)
    version = hashlib.sha256(
        f'{app_icon.RENDER_REVISION}|{fingerprint}|{letter}|{background}|{accent}'.encode()
    ).hexdigest()[:12]

    icons = [
        {
            'src': f'app-icon/{variant}{size}.png?v={version}',
            'sizes': f'{size}x{size}',
            'type': 'image/png',
            'purpose': purpose,
        }
        for size in app_icon.APP_ICON_SIZES
        for variant, purpose in (('', 'any'), ('maskable/', 'maskable'))
    ]
    start = _manifest_base_path(base)
    manifest = {
        'name': name,
        'short_name': name,
        'start_url': start,
        'scope': start,
        'display': 'standalone',
        'background_color': background,
        'theme_color': background,
        'icons': icons,
    }
    return Response(
        content=json.dumps(manifest, ensure_ascii=False),
        media_type='application/manifest+json',
        headers={
            'Cache-Control': f'public, max-age={_MANIFEST_MAX_AGE_SECONDS}',
            'Vary': 'Origin',
            'X-Content-Type-Options': 'nosniff',
        },
    )


async def _app_icon_response(size: int, *, maskable: bool, db: AsyncSession) -> Response:
    if size not in app_icon.APP_ICON_SIZES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Unsupported icon size')

    name = await _resolve_branding_name(db)
    background, accent = await _resolve_manifest_colors(db)
    logo_path = await asyncio.to_thread(_existing_logo_path)
    render = {'letter': name, 'size': size, 'maskable': maskable, 'background': background, 'accent': accent}
    try:
        png = await asyncio.to_thread(app_icon.render_app_icon, logo_path=logo_path, **render)
    except Exception:
        if logo_path is None:
            raise
        logger.warning(
            'Не удалось отрисовать иконку приложения из логотипа, отдаём монограмму',
            path=str(logo_path),
            exc_info=True,
        )
        png = await asyncio.to_thread(app_icon.render_app_icon, logo_path=None, **render)
    return Response(content=png, media_type='image/png', headers=_image_headers(_FAVICON_MAX_AGE_SECONDS))


@router.get('/app-icon/{size}.png')
async def get_app_icon(
    size: int,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Иконка приложения для манифеста: непрозрачный квадрат ``size``×``size``."""
    return await _app_icon_response(size, maskable=False, db=db)


@router.get('/app-icon/maskable/{size}.png')
async def get_maskable_app_icon(
    size: int,
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Maskable-иконка для Android: содержимое в безопасной зоне, края под маску системы."""
    return await _app_icon_response(size, maskable=True, db=db)


_BOT_LOGO_MAX_BYTES = 10 * 1024 * 1024


def _detect_image_type(head: bytes) -> str | None:
    """Media type by signature: only PNG, JPEG and WebP are served as the bot logo."""
    if head.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if head.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if len(head) >= 12 and head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return 'image/webp'
    return None


def _resolve_bot_logo() -> tuple[Path, str] | None:
    """The logo file and its detected media type, or ``None`` if it must not be served.

    A LOGO_FILE written through the admin settings (a DB override) must stay inside the
    application directory and must not be a hidden file. A path from the environment is
    the operator's own choice and is taken as is. Either way only a real image is served.
    """
    from app.services.settings_access_policy import confine_path
    from app.services.system_settings_service import bot_configuration_service

    raw = settings.LOGO_FILE
    if not raw:
        return None
    if bot_configuration_service.has_override('LOGO_FILE'):
        logo_path = confine_path(raw)
        if logo_path is None:
            return None
    else:
        logo_path = Path(raw)
    try:
        if not logo_path.is_file() or logo_path.stat().st_size > _BOT_LOGO_MAX_BYTES:
            return None
        with logo_path.open('rb') as handle:
            head = handle.read(16)
    except OSError:
        return None
    media_type = _detect_image_type(head)
    if media_type is None:
        return None
    return logo_path, media_type


@router.get('/bot-logo')
async def get_bot_logo():
    """
    Get the BOT's menu logo (settings.LOGO_FILE, e.g. vpn_logo.png).

    Distinct from /logo (the cabinet WebApp branding logo uploaded via the admin
    UI): this serves the same local file the bot attaches to photo-mode menus, so
    the rich main menu can embed it by public URL (rich media accepts only
    HTTP(S) URLs). Public like /logo. 404 if the file is missing.
    """
    resolved = await asyncio.to_thread(_resolve_bot_logo)
    if resolved is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Bot logo is not configured')
    logo_path, media_type = resolved

    return FileResponse(
        logo_path,
        media_type=media_type,
        headers={
            'Cache-Control': 'public, max-age=3600',
            'X-Content-Type-Options': 'nosniff',
            'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        },
    )


class BotStartVideoResponse(BaseModel):
    """Состояние видео стартового меню бота."""

    has_video: bool
    file_id: str | None = None


@router.get('/bot-start-video', response_model=BotStartVideoResponse)
async def get_bot_start_video(
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Текущее видео стартового меню бота (Telegram file_id)."""
    from app.services.start_media_service import get_start_video_file_id

    file_id = await get_start_video_file_id(db)
    return BotStartVideoResponse(has_video=bool(file_id), file_id=file_id)


@router.post('/bot-start-video', response_model=BotStartVideoResponse)
async def upload_bot_start_video(
    file: UploadFile = File(...),
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Загружает видео, которое бот прикрепляет к стартовому меню.

    Файл один раз отправляется в Telegram, чтобы получить ``file_id``: дальше
    меню уходит по нему мгновенно и без повторной загрузки (тот же приём, что
    в ``/cabinet/media/upload``). Сам файл у нас не хранится.
    """
    content_type = (file.content_type or '').lower()
    if not content_type.startswith('video/'):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid file type. Expected a video')

    max_bytes = settings.MEDIA_MAX_VIDEO_SIZE_MB * 1024 * 1024
    # Читаем на байт больше лимита — чтобы отличить «ровно лимит» от «больше».
    content = await file.read(max_bytes + 1)
    if not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Empty file')
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'File too large. Maximum size: {settings.MEDIA_MAX_VIDEO_SIZE_MB} MB',
        )

    from aiogram.types import BufferedInputFile

    from app.bot_factory import create_bot
    from app.cabinet.routes.media import _resolve_target_chat_id
    from app.services.start_media_service import set_start_video_file_id

    target_chat_id = _resolve_target_chat_id()
    bot = create_bot()
    try:
        message = await bot.send_video(
            chat_id=target_chat_id,
            video=BufferedInputFile(content, filename=file.filename or 'start_video.mp4'),
            disable_notification=True,
        )
        file_id = message.video.file_id if message.video else None
        # Промежуточное сообщение удаляем — file_id живёт и после удаления.
        try:
            await bot.delete_message(chat_id=target_chat_id, message_id=message.message_id)
        except Exception as delete_error:
            # Не критично: file_id уже получен, видео загружено. Останется лишнее
            # сообщение в служебном чате — это не повод валить загрузку.
            logger.debug(
                'Не удалось удалить промежуточное сообщение с видео',
                message_id=message.message_id,
                error=str(delete_error),
            )
    except HTTPException:
        raise
    except Exception as error:
        logger.error('Не удалось загрузить видео стартового меню в Telegram', error=str(error))
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Telegram rejected the video',
        ) from error
    finally:
        await bot.session.close()

    if not file_id:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail='Telegram returned no file_id')

    await set_start_video_file_id(db, file_id)
    logger.info('Видео стартового меню обновлено', admin_id=admin.id)
    return BotStartVideoResponse(has_video=True, file_id=file_id)


@router.delete('/bot-start-video', response_model=BotStartVideoResponse)
async def delete_bot_start_video(
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Убирает видео — меню возвращается к фото-логотипу/тексту."""
    from app.services.start_media_service import set_start_video_file_id

    await set_start_video_file_id(db, None)
    logger.info('Видео стартового меню удалено', admin_id=admin.id)
    return BotStartVideoResponse(has_video=False, file_id=None)


@router.put('/name', response_model=BrandingResponse)
async def update_branding_name(
    payload: BrandingNameUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update the project name. Admin only. Empty name allowed (logo only mode)."""
    name = payload.name.strip() if payload.name else ''

    if len(name) > 50:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Name too long (max 50 characters)')

    await set_setting_value(db, BRANDING_NAME_KEY, name)

    logger.info('Admin updated branding name to', telegram_id=admin.telegram_id, name=name)

    # Return updated branding
    custom_logo = has_custom_logo()
    logo_letter = name[0].upper() if name else 'C'

    return BrandingResponse(
        name=name,
        logo_url='/cabinet/branding/logo' if custom_logo else None,
        logo_letter=logo_letter,
        has_custom_logo=custom_logo,
    )


@router.post('/logo', response_model=BrandingResponse)
async def upload_logo(
    file: UploadFile = File(...),
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Upload a custom logo. Admin only."""
    # Validate content type
    if file.content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid file type. Allowed: PNG, JPEG, WebP, SVG'
        )

    # Read at most one byte over the limit, never the whole upload.
    content = await file.read(MAX_FILE_SIZE + 1)

    # Validate file size
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'File too large. Maximum size: {MAX_FILE_SIZE // 1024 // 1024}MB',
        )

    # Ensure directory exists
    await asyncio.to_thread(ensure_branding_dir)

    # Determine file extension from content type
    ext_map = {
        'image/png': '.png',
        'image/jpeg': '.jpg',
        'image/jpg': '.jpg',
        'image/webp': '.webp',
        'image/svg+xml': '.svg',
    }
    extension = ext_map.get(file.content_type, '.png')

    # Remove old logo files with any extension
    for old_file in await asyncio.to_thread(lambda: list(BRANDING_DIR.glob('logo.*'))):
        await asyncio.to_thread(old_file.unlink)

    # Save new logo
    logo_path = BRANDING_DIR / f'logo{extension}'
    await asyncio.to_thread(logo_path.write_bytes, content)

    # Mark that we have a custom logo
    await set_setting_value(db, BRANDING_LOGO_KEY, 'custom')

    logger.info('Admin uploaded new logo', telegram_id=admin.telegram_id, logo_path=logo_path)

    # Get current name for response
    name = await get_setting_value(db, BRANDING_NAME_KEY)
    if name is None:  # Only use fallback if not set at all (empty string is valid)
        name = getattr(settings, 'CABINET_BRANDING_NAME', None) or os.getenv('VITE_APP_NAME', 'Cabinet')

    logo_letter = name[0].upper() if name else 'C'

    return BrandingResponse(
        name=name,
        logo_url='/cabinet/branding/logo',
        logo_letter=logo_letter,
        has_custom_logo=True,
    )


@router.delete('/logo', response_model=BrandingResponse)
async def delete_logo(
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Delete custom logo and revert to letter. Admin only."""
    # Remove logo files
    for old_file in await asyncio.to_thread(lambda: list(BRANDING_DIR.glob('logo.*'))):
        await asyncio.to_thread(old_file.unlink)

    # Update setting
    await set_setting_value(db, BRANDING_LOGO_KEY, 'default')

    logger.info('Admin deleted custom logo', telegram_id=admin.telegram_id)

    # Get current name for response
    name = await get_setting_value(db, BRANDING_NAME_KEY)
    if name is None:  # Only use fallback if not set at all (empty string is valid)
        name = getattr(settings, 'CABINET_BRANDING_NAME', None) or os.getenv('VITE_APP_NAME', 'Cabinet')

    logo_letter = name[0].upper() if name else 'C'

    return BrandingResponse(
        name=name,
        logo_url=None,
        logo_letter=logo_letter,
        has_custom_logo=False,
    )


# ============ Theme Colors Routes ============


def validate_hex_color(color: str) -> bool:
    """Validate hex color format."""
    if not color or not isinstance(color, str):
        return False
    if not color.startswith('#'):
        return False
    hex_part = color[1:]
    if len(hex_part) not in (3, 6):
        return False
    try:
        int(hex_part, 16)
        return True
    except ValueError:
        return False


@router.get('/colors', response_model=ThemeColorsResponse)
async def get_theme_colors(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get current theme colors.
    This is a public endpoint - no authentication required.
    """
    colors_json = await get_setting_value(db, THEME_COLORS_KEY)

    if colors_json:
        try:
            colors = json.loads(colors_json)
            # Merge with defaults to ensure all fields exist
            merged = {**DEFAULT_THEME_COLORS, **colors}
            return ThemeColorsResponse(**merged)
        except (json.JSONDecodeError, TypeError):
            pass

    return ThemeColorsResponse(**DEFAULT_THEME_COLORS)


@router.patch('/colors', response_model=ThemeColorsResponse)
async def update_theme_colors(
    payload: ThemeColorsUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update theme colors. Admin only. Partial update supported."""
    # Get current colors
    colors_json = await get_setting_value(db, THEME_COLORS_KEY)
    current_colors = DEFAULT_THEME_COLORS.copy()

    if colors_json:
        try:
            current_colors.update(json.loads(colors_json))
        except (json.JSONDecodeError, TypeError):
            pass

    # Update with new values (only non-None fields)
    update_data = payload.model_dump(exclude_none=True)

    # Validate hex colors
    for key, value in update_data.items():
        if not validate_hex_color(value):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f'Invalid hex color for {key}: {value}')

    current_colors.update(update_data)

    # Save to database
    await set_setting_value(db, THEME_COLORS_KEY, json.dumps(current_colors))

    logger.info('Admin updated theme colors', telegram_id=admin.telegram_id, value=list(update_data.keys()))

    return ThemeColorsResponse(**current_colors)


@router.post('/colors/reset', response_model=ThemeColorsResponse)
async def reset_theme_colors(
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Reset theme colors to defaults. Admin only."""
    # Save default colors
    await set_setting_value(db, THEME_COLORS_KEY, json.dumps(DEFAULT_THEME_COLORS))

    logger.info('Admin reset theme colors to defaults', telegram_id=admin.telegram_id)

    return ThemeColorsResponse(**DEFAULT_THEME_COLORS)


# ============ Enabled Themes Routes ============

DEFAULT_ENABLED_THEMES = {'dark': True, 'light': True}


@router.get('/themes', response_model=EnabledThemesResponse)
async def get_enabled_themes(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get which themes are enabled.
    This is a public endpoint - no authentication required.
    """
    themes_json = await get_setting_value(db, ENABLED_THEMES_KEY)

    if themes_json:
        try:
            themes = json.loads(themes_json)
            return EnabledThemesResponse(**themes)
        except (json.JSONDecodeError, TypeError):
            pass

    return EnabledThemesResponse(**DEFAULT_ENABLED_THEMES)


@router.patch('/themes', response_model=EnabledThemesResponse)
async def update_enabled_themes(
    payload: EnabledThemesUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update which themes are enabled. Admin only. At least one theme must be enabled."""
    # Get current settings
    themes_json = await get_setting_value(db, ENABLED_THEMES_KEY)
    current_themes = DEFAULT_ENABLED_THEMES.copy()

    if themes_json:
        try:
            current_themes.update(json.loads(themes_json))
        except (json.JSONDecodeError, TypeError):
            pass

    # Update with new values
    update_data = payload.model_dump(exclude_none=True)
    current_themes.update(update_data)

    # Ensure at least one theme is enabled
    if not current_themes.get('dark') and not current_themes.get('light'):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='At least one theme must be enabled')

    # Save to database
    await set_setting_value(db, ENABLED_THEMES_KEY, json.dumps(current_themes))

    logger.info('Admin updated enabled themes', telegram_id=admin.telegram_id, current_themes=current_themes)

    return EnabledThemesResponse(**current_themes)


# ============ Animation Routes ============


@router.get('/animation', response_model=AnimationEnabledResponse)
async def get_animation_enabled(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get animation enabled setting.
    This is a public endpoint - no authentication required.
    """
    animation_value = await get_setting_value(db, ANIMATION_ENABLED_KEY)

    if animation_value is not None:
        enabled = animation_value.lower() == 'true'
        return AnimationEnabledResponse(enabled=enabled)

    # Default: enabled
    return AnimationEnabledResponse(enabled=True)


@router.patch('/animation', response_model=AnimationEnabledResponse)
async def update_animation_enabled(
    payload: AnimationEnabledUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update animation enabled setting. Admin only."""
    await set_setting_value(db, ANIMATION_ENABLED_KEY, str(payload.enabled).lower())

    logger.info('Admin set animation enabled', telegram_id=admin.telegram_id, enabled=payload.enabled)

    return AnimationEnabledResponse(enabled=payload.enabled)


# ============ Animation Config Routes (new JSON-based) ============


@router.get('/animation-config', response_model=AnimationConfigResponse)
async def get_animation_config(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get full animation config. Public endpoint."""
    config_value = await get_setting_value(db, ANIMATION_CONFIG_KEY)

    if config_value is not None:
        try:
            config = json.loads(config_value)
            return AnimationConfigResponse(**config)
        except (json.JSONDecodeError, TypeError):
            pass

    # Auto-migrate from old ANIMATION_ENABLED_KEY
    old_value = await get_setting_value(db, ANIMATION_ENABLED_KEY)
    if old_value is not None:
        config = {**DEFAULT_ANIMATION_CONFIG, 'enabled': old_value.lower() == 'true'}
        await set_setting_value(db, ANIMATION_CONFIG_KEY, json.dumps(config))
        return AnimationConfigResponse(**config)

    return AnimationConfigResponse(**DEFAULT_ANIMATION_CONFIG)


@router.patch('/animation-config', response_model=AnimationConfigResponse)
async def update_animation_config(
    payload: AnimationConfigUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update animation config (partial update). Admin only."""
    # Get current config
    config_value = await get_setting_value(db, ANIMATION_CONFIG_KEY)
    if config_value:
        try:
            current = json.loads(config_value)
        except (json.JSONDecodeError, TypeError):
            current = dict(DEFAULT_ANIMATION_CONFIG)
    else:
        current = dict(DEFAULT_ANIMATION_CONFIG)

    # Merge only provided fields
    update_data = payload.model_dump(exclude_none=True)
    current.update(update_data)

    await set_setting_value(db, ANIMATION_CONFIG_KEY, json.dumps(current))

    # Also sync old key for backwards compat
    await set_setting_value(db, ANIMATION_ENABLED_KEY, str(current.get('enabled', True)).lower())

    logger.info(
        'Admin updated animation config',
        telegram_id=admin.telegram_id,
        type=current.get('type'),
        enabled=current.get('enabled'),
    )

    return AnimationConfigResponse(**current)


# ============ Snow Routes ============


@router.get('/snow', response_model=SnowEnabledResponse)
async def get_snow_enabled(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get snow layer enabled setting.
    This is a public endpoint - no authentication required.
    """
    snow_value = await get_setting_value(db, SNOW_ENABLED_KEY)

    if snow_value is not None:
        enabled = snow_value.lower() == 'true'
        return SnowEnabledResponse(enabled=enabled)

    # Default: disabled
    return SnowEnabledResponse(enabled=False)


@router.patch('/snow', response_model=SnowEnabledResponse)
async def update_snow_enabled(
    payload: SnowEnabledUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update snow layer enabled setting. Admin only."""
    await set_setting_value(db, SNOW_ENABLED_KEY, str(payload.enabled).lower())

    logger.info('Admin set snow enabled', telegram_id=admin.telegram_id, enabled=payload.enabled)

    return SnowEnabledResponse(enabled=payload.enabled)


# ============ Fullscreen Routes ============


@router.get('/fullscreen', response_model=FullscreenEnabledResponse)
async def get_fullscreen_enabled(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get fullscreen enabled setting.
    This is a public endpoint - no authentication required.
    """
    fullscreen_value = await get_setting_value(db, FULLSCREEN_ENABLED_KEY)

    if fullscreen_value is not None:
        enabled = fullscreen_value.lower() == 'true'
        return FullscreenEnabledResponse(enabled=enabled)

    # Default: disabled
    return FullscreenEnabledResponse(enabled=False)


@router.patch('/fullscreen', response_model=FullscreenEnabledResponse)
async def update_fullscreen_enabled(
    payload: FullscreenEnabledUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update fullscreen enabled setting. Admin only."""
    await set_setting_value(db, FULLSCREEN_ENABLED_KEY, str(payload.enabled).lower())

    logger.info('Admin set fullscreen enabled', telegram_id=admin.telegram_id, enabled=payload.enabled)

    return FullscreenEnabledResponse(enabled=payload.enabled)


# ============ Email Auth Routes ============


@router.get('/email-auth', response_model=EmailAuthEnabledResponse)
async def get_email_auth_enabled(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get email auth enabled setting.
    This is a public endpoint - no authentication required.
    Тот же резолвер, что гейтит email-роуты: кнопка и API не расходятся.
    """
    return EmailAuthEnabledResponse(
        enabled=await is_email_auth_enabled(db),
        verification_enabled=settings.is_cabinet_email_verification_enabled(),
    )


@router.patch('/email-auth', response_model=EmailAuthEnabledResponse)
async def update_email_auth_enabled(
    payload: EmailAuthEnabledUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update email auth enabled setting. Admin only."""
    await set_setting_value(db, EMAIL_AUTH_ENABLED_KEY, str(payload.enabled).lower())

    logger.info('Admin set email auth enabled', telegram_id=admin.telegram_id, enabled=payload.enabled)

    return EmailAuthEnabledResponse(
        enabled=payload.enabled,
        verification_enabled=settings.is_cabinet_email_verification_enabled(),
    )


# ============ Telegram Widget Config Routes ============


@router.get('/telegram-widget', response_model=TelegramWidgetConfigResponse)
async def get_telegram_widget_config(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get Telegram Login Widget configuration.
    This is a public endpoint - no authentication required.
    Returns widget display settings and bot username for the login page.
    """
    bot_username = settings.BOT_USERNAME or ''

    size_val = await get_setting_value(db, TELEGRAM_WIDGET_SIZE_KEY)
    radius_val = await get_setting_value(db, TELEGRAM_WIDGET_RADIUS_KEY)
    userpic_val = await get_setting_value(db, TELEGRAM_WIDGET_USERPIC_KEY)
    request_access_val = await get_setting_value(db, TELEGRAM_WIDGET_REQUEST_ACCESS_KEY)

    oidc_enabled_val = await get_setting_value(db, TELEGRAM_OIDC_ENABLED_KEY)
    oidc_client_id_val = await get_setting_value(db, TELEGRAM_OIDC_CLIENT_ID_KEY)
    oidc_client_id = oidc_client_id_val or settings.TELEGRAM_OIDC_CLIENT_ID
    oidc_enabled = (
        oidc_enabled_val.lower() == 'true' if oidc_enabled_val is not None else settings.TELEGRAM_OIDC_ENABLED
    ) and bool(oidc_client_id)

    return TelegramWidgetConfigResponse(
        bot_username=bot_username,
        size=size_val if size_val in ('large', 'medium', 'small') else settings.TELEGRAM_WIDGET_SIZE,
        radius=max(0, min(int(radius_val), 20))
        if radius_val and radius_val.isdigit()
        else settings.TELEGRAM_WIDGET_RADIUS,
        userpic=userpic_val.lower() == 'true' if userpic_val is not None else settings.TELEGRAM_WIDGET_USERPIC,
        request_access=request_access_val.lower() == 'true'
        if request_access_val is not None
        else settings.TELEGRAM_WIDGET_REQUEST_ACCESS,
        oidc_enabled=oidc_enabled,
        oidc_client_id=oidc_client_id if oidc_enabled else '',
    )


# ============ Analytics Counters Routes ============


@router.get('/analytics', response_model=AnalyticsCountersResponse)
async def get_analytics_counters(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get analytics counter settings.
    This is a public endpoint - no authentication required.
    """
    yandex_id = await get_setting_value(db, YANDEX_METRIKA_ID_KEY) or ''
    google_id = await get_setting_value(db, GOOGLE_ADS_ID_KEY) or ''
    google_label = await get_setting_value(db, GOOGLE_ADS_LABEL_KEY) or ''

    # Yandex Metrika offline conversions snapshot from Settings
    oc_enabled = bool(getattr(settings, 'YANDEX_OFFLINE_CONV_ENABLED', False))
    oc_counter = str(getattr(settings, 'YANDEX_OFFLINE_CONV_COUNTER_ID', '') or '')
    oc_secret = str(getattr(settings, 'YANDEX_OFFLINE_CONV_MEASUREMENT_SECRET', '') or '')
    oc_secret_masked = ('*' * 8 + oc_secret[-4:]) if len(oc_secret) > 4 else ('***' if oc_secret else '')
    oc_goals: list[OfflineConvGoal] = []
    if oc_enabled:
        oc_goals = [
            OfflineConvGoal(name='Registration', event_id='registration', dedup='user_id'),
            OfflineConvGoal(name='Trial', event_id='trial-add', dedup='user_id'),
            OfflineConvGoal(name='Purchase', event_id='purchase', dedup='order_id'),
        ]

    return AnalyticsCountersResponse(
        yandex_metrika_id=yandex_id,
        google_ads_id=google_id,
        google_ads_label=google_label,
        offline_conv_enabled=oc_enabled,
        offline_conv_counter_id=oc_counter,
        offline_conv_measurement_secret_masked=oc_secret_masked,
        offline_conv_goals=oc_goals,
    )


@router.patch('/analytics', response_model=AnalyticsCountersResponse)
async def update_analytics_counters(
    payload: AnalyticsCountersUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update analytics counter settings. Admin only. Partial update supported."""
    if payload.yandex_metrika_id is not None:
        value = payload.yandex_metrika_id.strip()
        if value and not value.isdigit():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Yandex Metrika counter ID must be numeric',
            )
        await set_setting_value(db, YANDEX_METRIKA_ID_KEY, value)

    if payload.google_ads_id is not None:
        value = payload.google_ads_id.strip()
        if value and not value.startswith('AW-'):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Google Ads conversion ID must start with AW-',
            )
        await set_setting_value(db, GOOGLE_ADS_ID_KEY, value)

    if payload.google_ads_label is not None:
        await set_setting_value(db, GOOGLE_ADS_LABEL_KEY, payload.google_ads_label.strip())

    logger.info('Admin updated analytics counters', telegram_id=admin.telegram_id)

    # Return current state
    yandex_id = await get_setting_value(db, YANDEX_METRIKA_ID_KEY) or ''
    google_id = await get_setting_value(db, GOOGLE_ADS_ID_KEY) or ''
    google_label = await get_setting_value(db, GOOGLE_ADS_LABEL_KEY) or ''

    oc_enabled = bool(getattr(settings, 'YANDEX_OFFLINE_CONV_ENABLED', False))
    oc_counter = str(getattr(settings, 'YANDEX_OFFLINE_CONV_COUNTER_ID', '') or '')
    oc_secret = str(getattr(settings, 'YANDEX_OFFLINE_CONV_MEASUREMENT_SECRET', '') or '')
    oc_secret_masked = ('*' * 8 + oc_secret[-4:]) if len(oc_secret) > 4 else ('***' if oc_secret else '')
    oc_goals: list[OfflineConvGoal] = []
    if oc_enabled:
        oc_goals = [
            OfflineConvGoal(name='Registration', event_id='registration', dedup='user_id'),
            OfflineConvGoal(name='Trial', event_id='trial-add', dedup='user_id'),
            OfflineConvGoal(name='Purchase', event_id='purchase', dedup='order_id'),
        ]

    return AnalyticsCountersResponse(
        yandex_metrika_id=yandex_id,
        google_ads_id=google_id,
        google_ads_label=google_label,
        offline_conv_enabled=oc_enabled,
        offline_conv_counter_id=oc_counter,
        offline_conv_measurement_secret_masked=oc_secret_masked,
        offline_conv_goals=oc_goals,
    )


# ============ Yandex CID Sync ============


class YandexCidRequest(BaseModel):
    cid: str = Field(max_length=128, pattern=r'^[A-Za-z0-9._:-]{4,128}$')


@router.post('/analytics/yandex-cid', status_code=204)
async def store_yandex_cid(
    body: YandexCidRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Store Yandex Metrika ClientID for the authenticated cabinet user."""
    try:
        from app.services import yandex_offline_conv_service as yandex_conv

        await yandex_conv.store_cid(db, user.id, body.cid, source='cabinet')
        await db.commit()
    except Exception as exc:
        logger.warning('Failed to store yandex_cid', user_id=user.id, exc=str(exc))
        try:
            await db.rollback()
        except Exception:
            pass


# ============ Lite Mode Routes ============


@router.get('/lite-mode', response_model=LiteModeEnabledResponse)
async def get_lite_mode_enabled(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """
    Get lite mode enabled setting.
    This is a public endpoint - no authentication required.
    When enabled, shows simplified dashboard with minimal features.
    """
    lite_mode_value = await get_setting_value(db, LITE_MODE_ENABLED_KEY)

    if lite_mode_value is not None:
        enabled = lite_mode_value.lower() == 'true'
        return LiteModeEnabledResponse(enabled=enabled)

    # Default: disabled
    return LiteModeEnabledResponse(enabled=False)


@router.patch('/lite-mode', response_model=LiteModeEnabledResponse)
async def update_lite_mode_enabled(
    payload: LiteModeEnabledUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update lite mode enabled setting. Admin only."""
    await set_setting_value(db, LITE_MODE_ENABLED_KEY, str(payload.enabled).lower())

    logger.info('Admin set lite mode enabled', telegram_id=admin.telegram_id, enabled=payload.enabled)

    return LiteModeEnabledResponse(enabled=payload.enabled)


# ============ Gift Feature Routes ============


@router.get('/gift-enabled', response_model=GiftEnabledResponse)
async def get_gift_enabled(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get gift feature enabled setting. Public endpoint."""
    enabled = await is_gift_enabled(db)
    return GiftEnabledResponse(enabled=enabled)


@router.patch('/gift-enabled', response_model=GiftEnabledResponse)
async def update_gift_enabled(
    payload: GiftEnabledUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update gift feature enabled setting. Admin only."""
    await set_setting_value(db, GIFT_ENABLED_KEY, str(payload.enabled).lower())
    logger.info('Admin set gift enabled', telegram_id=admin.telegram_id, enabled=payload.enabled)
    return GiftEnabledResponse(enabled=payload.enabled)


# ============ Legal Footer Routes (custom patch) ============

FOOTER_ENABLED_KEY = 'CABINET_FOOTER_ENABLED'  # Stores "true" or "false"


class FooterEnabledResponse(BaseModel):
    """Legal footer enabled setting."""

    enabled: bool = True


class FooterEnabledUpdate(BaseModel):
    """Request to update legal footer setting."""

    enabled: bool


@router.get('/footer-enabled', response_model=FooterEnabledResponse)
async def get_footer_enabled(
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get legal footer enabled setting. Public endpoint - no authentication required."""
    value = await get_setting_value(db, FOOTER_ENABLED_KEY)
    if value is not None:
        return FooterEnabledResponse(enabled=value.lower() == 'true')
    return FooterEnabledResponse(enabled=True)


@router.patch('/footer-enabled', response_model=FooterEnabledResponse)
async def update_footer_enabled(
    payload: FooterEnabledUpdate,
    admin: User = Depends(require_permission('settings:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Update legal footer enabled setting. Admin only."""
    await set_setting_value(db, FOOTER_ENABLED_KEY, str(payload.enabled).lower())
    logger.info('Admin set footer enabled', telegram_id=admin.telegram_id, enabled=payload.enabled)
    return FooterEnabledResponse(enabled=payload.enabled)
