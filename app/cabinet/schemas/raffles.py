"""Схемы API розыгрышей (кабинет пользователя и админка).

Ответы эфирной панели (``Live*``) — отдельные модели с ``extra='forbid'``: в них
нет и не может появиться ни одного поля с ПДн или внутренними id
(``user_id``, ``ticket_id``, суммы, способы оплаты и т. п.). Это проверяет
контрактный тест ``tests/cabinet/test_raffle_live_contract.py``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


# --- Общие ------------------------------------------------------------------------


class TicketSummary(BaseModel):
    total: int = 0
    active: int = 0
    pending_profile: int = 0
    won: int = 0


class ThresholdItem(BaseModel):
    min_amount_kopeks: int = Field(gt=0)
    tickets: int = Field(gt=0)


class ProfileFieldFlags(BaseModel):
    enabled: bool = False
    required: bool = False


# --- Пользователь -------------------------------------------------------------------


class RaffleBanner(BaseModel):
    """Баннер розыгрыша на главной кабинета (ближайший опубликованный active/frozen)."""

    id: int
    title: str
    status: str
    banner_url: str | None = None
    accrual_ends_at: datetime
    draw_at: datetime
    stream_url: str | None = None
    my_tickets: TicketSummary


class RaffleSummaryResponse(BaseModel):
    enabled: bool
    has_visible: bool
    active_id: int | None = None
    banner: RaffleBanner | None = None


class RaffleListItem(BaseModel):
    id: int
    title: str
    status: str
    banner_url: str | None = None
    accrual_starts_at: datetime
    accrual_ends_at: datetime
    draw_at: datetime
    my_tickets: TicketSummary


class UserPrize(BaseModel):
    title: str
    description: str | None = None
    quantity: int


class UserProfileBlock(BaseModel):
    mode: str
    required: bool
    complete: bool
    missing_fields: list[str]
    pd_consent: bool
    rules_accepted: bool


class RaffleCardResponse(BaseModel):
    id: int
    title: str
    description_html: str | None = None
    rules_html: str | None = None
    banner_url: str | None = None
    prizes: list[UserPrize]
    thresholds: list[ThresholdItem]
    accrual_starts_at: datetime
    accrual_ends_at: datetime
    draw_at: datetime
    timezone: str
    stream_url: str | None = None
    status: str
    profile: UserProfileBlock
    snapshot_hash: str | None = None
    frozen_entries_count: int | None = None
    numbers_published: bool = False
    my_tickets_summary: TicketSummary


class UserTicketItem(BaseModel):
    public_code: str
    live_number: int | None = None
    issued_at: datetime
    expires_at: datetime | None = None
    carry_over: bool
    status: str


class UserTicketsResponse(BaseModel):
    total: int
    by_status: dict[str, int]
    page: int
    limit: int
    items: list[UserTicketItem]
    snapshot_hash: str | None = None


class PublishedNumber(BaseModel):
    live_number: int
    public_code: str
    excluded: bool


class PublishedNumbersResponse(BaseModel):
    raffle_id: int
    snapshot_hash: str | None = None
    items: list[PublishedNumber]


class PublicNumbersResponse(PublishedNumbersResponse):
    """Публичная страница «эфирный номер → код» (без входа). Без ПДн и внутренних id."""

    model_config = ConfigDict(extra='forbid')

    title: str
    draw_at: datetime
    completed_at: datetime | None = None
    total: int


class RaffleRulesConsent(BaseModel):
    raffle_id: int
    title: str
    accepted_at: datetime | None = None
    pd_consent_text: str | None = None


class UserProfileResponse(BaseModel):
    fields_config: dict[str, ProfileFieldFlags]
    contact_channels: list[str]
    values: dict[str, str | None]
    exists: bool
    pd_consent_at: datetime | None = None
    # HTML юридической страницы «Согласие на ПДн (розыгрыши)»; null — текст по умолчанию из локали кабинета.
    pd_consent_text: str | None = None
    # false — ключ шифрования анкет не настроен, сохранить анкету нельзя (PUT ответит 503).
    storage_available: bool = True
    raffles_rules: list[RaffleRulesConsent]


class UserProfileUpdateRequest(BaseModel):
    values: dict[str, str | None] = Field(default_factory=dict)
    pd_consent: bool = False


class AcceptRulesResponse(BaseModel):
    accepted_at: datetime


# --- Админ: запросы -----------------------------------------------------------------


class RaffleWriteFields(BaseModel):
    """Поля розыгрыша для создания и PATCH. Даты — ISO; без смещения читаются в TZ розыгрыша."""

    model_config = ConfigDict(extra='forbid')

    title_i18n: dict[str, str] | None = None
    description_i18n: dict[str, str] | None = None
    rules_i18n: dict[str, str] | None = None
    pd_consent_text_i18n: dict[str, str] | None = None
    banner_media_path: str | None = None
    accrual_starts_at: datetime | None = None
    accrual_ends_at: datetime | None = None
    draw_at: datetime | None = None
    stream_url: str | None = None
    timezone: str | None = None
    profile_mode: Literal['none', 'before_draw', 'at_handover'] | None = None
    profile_fields: dict[str, ProfileFieldFlags] | None = None
    one_prize_per_user: bool | None = None
    carry_over_mode: Literal['burn', 'carry'] | None = None
    winner_carry_over_mode: Literal['burn', 'carry'] | None = None
    carry_over_target_id: int | None = None
    excluded_payment_methods: list[str] | None = None
    exclude_admins: bool | None = None
    auto_freeze_minutes_before_draw: int | None = None
    publish_numbers_after_draw: bool | None = None
    # Автосписания провайдеров дают билеты (по умолчанию true). null — не менять.
    count_recurrent_payments: bool | None = None
    # Лимит билетов на человека; null — без лимита. Действует на новые начисления.
    max_tickets_per_user: int | None = Field(default=None, ge=1, le=1_000_000)


class RaffleCreateRequest(RaffleWriteFields):
    title_i18n: dict[str, str]
    accrual_starts_at: datetime
    accrual_ends_at: datetime
    draw_at: datetime


class RafflePatchRequest(RaffleWriteFields):
    version: int


class PublishRequest(BaseModel):
    """Обратная публикация в период начисления: догонять ли платежи за время выключения."""

    model_config = ConfigDict(extra='forbid')

    catch_up_missed: bool | None = None


class CompleteRequest(BaseModel):
    carry_over_target_id: int | None = None


class ThresholdsRequest(BaseModel):
    items: list[ThresholdItem]


class PrizeWrite(BaseModel):
    id: int | None = None
    title_i18n: dict[str, str]
    description_i18n: dict[str, str] | None = None
    quantity: int = Field(default=1, ge=1, le=1000)


class PrizesRequest(BaseModel):
    items: list[PrizeWrite]


class NotificationRuleWrite(BaseModel):
    event_key: Literal[
        'tickets_accrued', 'reminder', 'numbers_assigned', 'winner', 'ticket_annulled', 'profile_missing'
    ]
    offset_days: int = 0
    send_time: str | None = Field(default=None, description='HH:MM, локальное время розыгрыша (reminder)')
    enabled: bool = True
    channel_telegram: bool = True
    channel_email: bool = True
    text_i18n: dict[str, str] | None = None


class NotificationRulesRequest(BaseModel):
    items: list[NotificationRuleWrite]


class NotificationTestRequest(BaseModel):
    event_key: Literal[
        'tickets_accrued', 'reminder', 'numbers_assigned', 'winner', 'ticket_annulled', 'profile_missing'
    ]
    offset_days: int = 0


class AnnulAwardRequest(BaseModel):
    reason: Literal['payment_refund', 'payment_disputed', 'admin'] = 'admin'


class HandoverRequest(BaseModel):
    handover_status: Literal['pending', 'contacted', 'handed_over', 'refused']
    note: str | None = Field(default=None, max_length=500)


class RevokeWinnerRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=200)


class LiveLookupRequest(BaseModel):
    input: str = Field(max_length=64)


class LiveFixWinnerRequest(BaseModel):
    lookup_id: int
    prize_id: int
    slot_no: int | None = None


# --- Админ: ответы ------------------------------------------------------------------


class AdminListResponse(BaseModel):
    items: list[dict[str, Any]]
    total: int
    page: int
    limit: int


class AdminRaffleDetail(BaseModel):
    """Карточка розыгрыша в админке (§3.1 + пороги, призы, правила, счётчики)."""

    model_config = ConfigDict(extra='allow')

    id: int
    version: int
    status: str
    is_published: bool
    title: str
    title_i18n: dict[str, str]
    accrual_starts_at: datetime
    accrual_ends_at: datetime
    draw_at: datetime
    timezone: str
    profile_mode: str
    thresholds: list[ThresholdItem]
    prizes: list[dict[str, Any]]
    notification_rules: list[dict[str, Any]]
    counters: dict[str, Any]
    count_recurrent_payments: bool = True
    max_tickets_per_user: int | None = None
    unpublished_at: datetime | None = None
    missed_while_unpublished: int | None = None
    accrual_gaps: list[dict[str, datetime]] = Field(default_factory=list)
    pii_encryption_ready: bool = True


class FreezeResponse(BaseModel):
    raffle_id: int
    entries_count: int
    snapshot_hash: str
    excluded_users: int
    reconciled: int


class CompleteResponse(BaseModel):
    raffle_id: int
    status: str
    moved: int
    burned: int


class AnnulResponse(BaseModel):
    awards_annulled: int
    tickets_annulled: int
    winners_revoked: list[int]


class DrawLogResponse(BaseModel):
    items: list[dict[str, Any]]
    total: int
    page: int
    limit: int
    chain_valid: bool


class MediaUploadResponse(BaseModel):
    banner_media_path: str
    url: str


# --- Эфирная панель: только номера, без ПДн -------------------------------------------


class LiveRange(BaseModel):
    model_config = ConfigDict(extra='forbid')

    min: int
    max: int


class LiveSlot(BaseModel):
    model_config = ConfigDict(extra='forbid')

    slot_no: int
    winner_id: int | None = None
    live_number: int | None = None
    needs_redraw: bool = False


class LivePrize(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: int
    title: str
    quantity: int
    slots: list[LiveSlot]


class LiveStateResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    raffle_id: int
    title: str
    status: str
    draw_at: datetime
    stream_url: str | None = None
    total_entries: int
    range: LiveRange
    excluded_numbers: list[int]
    snapshot_hash: str | None = None
    one_prize_per_user: bool
    prizes: list[LivePrize]


class LiveCard(BaseModel):
    model_config = ConfigDict(extra='forbid')

    live_number: int
    public_code: str


class LiveLookupResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    lookup_id: int
    input_normalized: str | None = None
    live_number: int | None = None
    result: Literal[
        'found',
        'out_of_range',
        'not_a_number',
        'excluded',
        'ticket_already_won',
        'owner_already_won',
        'owner_deleted',
        'not_frozen',
    ]
    card: LiveCard | None = None


class LiveWinnerResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    winner_id: int
    prize_id: int
    slot_no: int
    live_number: int


# Окно ведущего (контакты) — отдельный ответ, требует raffle:draw + raffle:pii.
class LiveContactsResponse(BaseModel):
    lookup_id: int
    live_number: int
    has_profile: bool
    profile: dict[str, Any] | None = None
    preferred_contact: str | None = None
    contact_links: dict[str, str | None]


class ProfileLinkResponse(BaseModel):
    url: str
