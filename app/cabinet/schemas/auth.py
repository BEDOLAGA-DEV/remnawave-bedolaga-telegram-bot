"""Authentication schemas for cabinet."""

from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, EmailStr, Field

from app.cabinet.auth.password_utils import MAX_PASSWORD_BYTES


def _password_fits_bcrypt(value: str) -> str:
    if len(value.encode('utf-8')) > MAX_PASSWORD_BYTES:
        raise ValueError(f'Password must be at most {MAX_PASSWORD_BYTES} bytes')
    return value


# bcrypt only reads 72 bytes and bcrypt 5 raises on more, so longer input is
# rejected up front instead of failing inside the hash call.
BcryptPassword = Annotated[str, AfterValidator(_password_fits_bcrypt)]


class TelegramAuthRequest(BaseModel):
    """Request for Telegram WebApp initData authentication."""

    init_data: str = Field(..., max_length=4096, description='Telegram WebApp initData string')
    campaign_slug: str | None = Field(
        None, min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$', description='Campaign slug from web link'
    )
    referral_code: str | None = Field(
        None, max_length=32, pattern=r'^[a-zA-Z0-9_-]+$', description='Referral code of inviter'
    )
    accepted_legal_documents: list[str] | None = Field(
        None,
        max_length=8,
        description=(
            'Ключи документов, с которыми пользователь согласился на экране первой авторизации '
            '(см. GET /cabinet/info/legal-consent). Нужны только при создании НОВОГО аккаунта; '
            'для существующего игнорируются.'
        ),
    )


class TelegramWidgetAuthRequest(BaseModel):
    """Request for Telegram Login Widget authentication."""

    id: int = Field(..., description='Telegram user ID')
    first_name: str = Field(..., max_length=64, description="User's first name")
    last_name: str | None = Field(None, max_length=64, description="User's last name")
    username: str | None = Field(None, max_length=32, description="User's username")
    photo_url: str | None = Field(None, max_length=512, description="User's photo URL")
    auth_date: int = Field(..., description='Unix timestamp of authentication')
    hash: str = Field(..., min_length=64, max_length=64, description='Authentication hash')
    campaign_slug: str | None = Field(
        None, min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$', description='Campaign slug from web link'
    )
    referral_code: str | None = Field(
        None, max_length=32, pattern=r'^[a-zA-Z0-9_-]+$', description='Referral code of inviter'
    )
    accepted_legal_documents: list[str] | None = Field(
        None,
        max_length=8,
        description=(
            'Ключи документов, с которыми пользователь согласился на экране первой авторизации '
            '(см. GET /cabinet/info/legal-consent). Нужны только при создании НОВОГО аккаунта; '
            'для существующего игнорируются.'
        ),
    )


class TelegramOIDCAuthRequest(BaseModel):
    """Request for Telegram OIDC authentication (popup flow)."""

    id_token: str = Field(..., max_length=4096, description='JWT id_token from Telegram OIDC popup')
    campaign_slug: str | None = Field(
        None, min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$', description='Campaign slug from web link'
    )
    referral_code: str | None = Field(
        None, max_length=32, pattern=r'^[a-zA-Z0-9_-]+$', description='Referral code of inviter'
    )
    accepted_legal_documents: list[str] | None = Field(
        None,
        max_length=8,
        description=(
            'Ключи документов, с которыми пользователь согласился на экране первой авторизации '
            '(см. GET /cabinet/info/legal-consent). Нужны только при создании НОВОГО аккаунта; '
            'для существующего игнорируются.'
        ),
    )


class EmailRegisterRequest(BaseModel):
    """Request to register/link email to existing Telegram account."""

    email: EmailStr = Field(..., description='Email address')
    password: BcryptPassword = Field(..., min_length=8, max_length=128, description='Password (min 8 chars)')


class EmailVerifyRequest(BaseModel):
    """Request to verify email with token."""

    token: str = Field(..., max_length=2048, description='Email verification token')
    campaign_slug: str | None = Field(
        None, min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$', description='Campaign slug from web link'
    )


class EmailLoginRequest(BaseModel):
    """Request to login with email and password."""

    email: EmailStr = Field(..., description='Email address')
    password: BcryptPassword = Field(..., min_length=1, max_length=128, description='Password')
    campaign_slug: str | None = Field(
        None, min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$', description='Campaign slug from web link'
    )


class RefreshTokenRequest(BaseModel):
    """Request to refresh access token."""

    refresh_token: str = Field(..., max_length=2048, description='Refresh token')
    rotate: bool = Field(
        default=False,
        description='The client stores the refresh token from the response; without it the token is not replaced',
    )


class VerificationResendRequest(BaseModel):
    """Request to resend the verification email from the «check your inbox» screen."""

    email: EmailStr = Field(..., description='Email address awaiting verification')


class PasswordForgotRequest(BaseModel):
    """Request to initiate password reset."""

    email: EmailStr = Field(..., description='Email address')


class PasswordResetRequest(BaseModel):
    """Request to reset password with token."""

    token: str = Field(..., max_length=2048, description='Password reset token')
    password: BcryptPassword = Field(..., min_length=8, max_length=128, description='New password (min 8 chars)')


class AutoLoginRequest(BaseModel):
    """Request for auto-login from guest purchase success page."""

    token: str = Field(..., max_length=2048, description='Auto-login JWT token')


class TokenResponse(BaseModel):
    """Token pair response."""

    access_token: str
    refresh_token: str
    token_type: str = 'bearer'
    expires_in: int = Field(..., description='Access token expiration in seconds')


class UserResponse(BaseModel):
    """User data response."""

    id: int
    telegram_id: int | None = None  # Nullable для email-only пользователей
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    email_verified: bool = False
    # Владение адресом подтверждено письмом (или Google/Discord). Пока False, а адрес
    # есть, кабинет предлагает подтвердить почту: /email/resend это разрешает даже при
    # email_verified=True.
    email_proven: bool = False
    balance_kopeks: int = 0
    balance_rubles: float = 0.0
    referral_code: str | None = None
    language: str = 'ru'
    created_at: datetime
    auth_type: str = 'telegram'  # "telegram" или "email"

    class Config:
        from_attributes = True


class UserAvatarResponse(BaseModel):
    """Фото профиля Telegram для шапки кабинета: подписанная ссылка на прокси медиа или null."""

    photo_url: str | None = None


class EmailRegisterStandaloneRequest(BaseModel):
    """Request to register new account with email (no Telegram required)."""

    email: EmailStr = Field(..., description='Email address')
    password: BcryptPassword = Field(..., min_length=8, max_length=128, description='Password (min 8 chars)')
    first_name: str | None = Field(None, max_length=64, description='First name')
    language: str = Field('ru', max_length=5, pattern=r'^[a-z]{2}$', description='Preferred language (ISO 639-1)')
    referral_code: str | None = Field(
        None, max_length=32, pattern=r'^[a-zA-Z0-9_-]+$', description='Referral code of inviter'
    )
    campaign_slug: str | None = Field(
        None, min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$', description='Campaign slug from web link'
    )
    accepted_legal_documents: list[str] | None = Field(
        None,
        max_length=8,
        description=(
            'Ключи документов, с которыми пользователь согласился на экране первой авторизации '
            '(см. GET /cabinet/info/legal-consent).'
        ),
    )


class CampaignBonusInfo(BaseModel):
    """Info about campaign bonus applied during auth."""

    campaign_name: str
    bonus_type: str
    balance_kopeks: int = 0
    subscription_days: int | None = None
    tariff_name: str | None = None


class AuthResponse(BaseModel):
    """Full authentication response with tokens and user."""

    access_token: str
    refresh_token: str
    token_type: str = 'bearer'
    expires_in: int
    user: UserResponse
    campaign_bonus: CampaignBonusInfo | None = None
    # Подтверждение адреса передало аккаунт владельцу ящика: пароль, заданный до
    # подтверждения, снят, новый задаётся через «Забыли пароль».
    password_cleared: bool = False


class RegisterResponse(BaseModel):
    """Response for email registration (before verification)."""

    message: str = Field(..., description='Success message')
    email: str = Field(..., description='Email address to verify')
    requires_verification: bool = Field(True, description='Whether email verification is required')


class EmailChangeRequest(BaseModel):
    """Request to initiate email change."""

    new_email: EmailStr = Field(..., description='New email address')


class EmailChangeVerifyRequest(BaseModel):
    """Request to verify email change with code."""

    code: str = Field(..., min_length=6, max_length=6, pattern=r'^\d{6}$', description='6-digit verification code')


class EmailMergeVerifyRequest(BaseModel):
    """Request to confirm an email account merge with the emailed code."""

    code: str = Field(..., min_length=6, max_length=6, pattern=r'^\d{6}$', description='6-digit confirmation code')


class EmailChangeResponse(BaseModel):
    """Response for email change initiation."""

    message: str = Field(..., description='Success message')
    new_email: str = Field(..., description='New email address pending verification')
    expires_in_minutes: int = Field(..., description='Code expiration time in minutes')


class DeepLinkTokenResponse(BaseModel):
    """Response with deep link auth token."""

    token: str = Field(..., description='One-time auth token')
    poll_secret: str = Field(..., description='Kept by the requesting browser; required to poll')
    bot_username: str = Field(..., description='Bot username for deep link')
    expires_in: int = Field(..., description='Token TTL in seconds')


class DeepLinkPollRequest(BaseModel):
    """Request to poll deep link auth status.

    Deep link auth is always for existing bot users — referral codes are not applicable here.
    Only campaign_slug is supported (campaign bonus can apply to existing users).
    """

    token: str = Field(..., min_length=16, max_length=128, description='Deep link auth token')
    poll_secret: str = Field(..., min_length=16, max_length=128, description='Secret issued with the token')
    campaign_slug: str | None = Field(
        None,
        min_length=1,
        max_length=64,
        pattern=r'^[a-zA-Z0-9_-]+$',
        description='Campaign slug captured from cabinet URL',
    )
