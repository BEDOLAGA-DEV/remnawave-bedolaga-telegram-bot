"""Раздел «Розыгрыш» в боте: карточка, правила, «Мои билеты» и анкета диалогом.

Управление розыгрышами — только в кабинете. Хендлеры не коммитят:
``AuthMiddleware`` фиксирует сессию после хендлера. Значения анкеты не
логируются (это ПДн).
"""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import nh3
import structlog
from aiogram import Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import FSInputFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.keyboards import raffles as kb
from app.localization.texts import get_texts
from app.services.raffle import consent_page, menu_cache, pii, profile as profile_service, views
from app.services.raffle.constants import (
    PROFILE_FIELD_CODES,
    PROFILE_FIELDS,
    PROFILE_MODE_AT_HANDOVER,
    PROFILE_MODE_NONE,
    RAFFLE_ACTIVE,
    RAFFLE_FROZEN,
    TICKET_STATUSES,
)
from app.services.raffle.i18n import pick_text
from app.states import RaffleProfileStates
from app.utils.decorators import auth_required, error_handler


logger = structlog.get_logger(__name__)

TICKETS_PAGE_SIZE = 20
RULES_PAGE_CHARS = 3500
CAPTION_LIMIT = 1024
_SOURCE = 'bot'
_CLEAR_VALUE = '-'

# Telegram понимает только узкий набор тегов. Блочные теги превращаются в переводы строк.
_TG_TAGS = {'b', 'strong', 'i', 'em', 'u', 's', 'a', 'code', 'pre', 'blockquote'}
_BLOCK_BREAK_RE = re.compile(r'<\s*(br|/p|/h[1-6]|/li|/blockquote|hr)\s*/?>', re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r'<\s*li[^>]*>', re.IGNORECASE)


# --- Форматирование ----------------------------------------------------------------


def telegram_html(value: str | None) -> str:
    """HTML правил/описания (уже санитизирован nh3 на входе) → безопасный HTML Telegram."""
    if not value:
        return ''
    text = _BLOCK_BREAK_RE.sub('\n', value)
    text = _LIST_ITEM_RE.sub('• ', text)
    text = nh3.clean(
        text, tags=_TG_TAGS, attributes={'a': {'href'}}, url_schemes={'http', 'https', 'tel', 'mailto'}, link_rel=None
    )
    text = text.replace('&nbsp;', ' ')
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def paginate_html(value: str, limit: int = RULES_PAGE_CHARS) -> list[str]:
    """Режет текст по строкам; каждую страницу nh3 закрывает от незакрытых тегов."""
    pages: list[str] = []
    current = ''
    for line in value.split('\n'):
        while len(line) > limit:
            if current:
                pages.append(current)
                current = ''
            pages.append(line[:limit])
            line = line[limit:]
        candidate = f'{current}\n{line}' if current else line
        if len(candidate) > limit:
            pages.append(current)
            current = line
        else:
            current = candidate
    if current.strip():
        pages.append(current)
    return [nh3.clean(page, tags=_TG_TAGS, attributes={'a': {'href'}}, link_rel=None) for page in pages] or ['']


def _zone(raffle) -> ZoneInfo:
    try:
        return ZoneInfo(raffle.timezone or 'UTC')
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo('UTC')


def format_local(raffle, moment: datetime | None) -> str:
    if moment is None:
        return ''
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(_zone(raffle)).strftime('%d.%m.%Y %H:%M')


def countdown_text(texts, draw_at: datetime, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    if draw_at.tzinfo is None:
        draw_at = draw_at.replace(tzinfo=UTC)
    seconds = int((draw_at - now).total_seconds())
    if seconds <= 0:
        return texts.t('RAFFLE_COUNTDOWN_PASSED')
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    if days:
        return texts.t('RAFFLE_COUNTDOWN_DAYS').format(days=days, hours=hours)
    return texts.t('RAFFLE_COUNTDOWN_HOURS').format(hours=hours, minutes=rest // 60)


def status_label(texts, status: str) -> str:
    return texts.t(f'RAFFLE_TICKET_STATUS_{status.upper()}')


def banner_file(raffle) -> Path | None:
    """Локальный файл баннера внутри MEDIA_UPLOAD_DIR или ``None``."""
    path = raffle.banner_media_path
    if not path or path.startswith(('http://', 'https://')):
        return None
    root = settings.get_media_upload_path().resolve()
    candidate = Path(path.lstrip('/'))
    if candidate.parts and candidate.parts[0] == 'uploads':
        candidate = Path(*candidate.parts[1:]) if len(candidate.parts) > 1 else candidate
    try:
        resolved = (root / candidate).resolve()
        resolved.relative_to(root)
    except (ValueError, OSError):
        return None
    return resolved if resolved.is_file() else None


async def _show(callback: types.CallbackQuery, text: str, keyboard: types.InlineKeyboardMarkup) -> None:
    """Правит сообщение; если это фото (баннер) или правка невозможна — шлёт новое."""
    message = callback.message
    if message is not None and getattr(message, 'photo', None) is None:
        try:
            await message.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)
            return
        except TelegramBadRequest as error:
            if 'message is not modified' in str(error).lower():
                return
    if message is not None:
        try:
            await message.delete()
        except TelegramBadRequest:
            pass
        await message.answer(text, reply_markup=keyboard, disable_web_page_preview=True)


# --- Экраны ------------------------------------------------------------------------


def build_card_text(texts, raffle, card: dict, lang: str) -> str:
    parts = [f'🎟 <b>{html.escape(card["title"] or f"#{raffle.id}")}</b>']
    parts.append(texts.t('RAFFLE_CARD_STATUS').format(status=texts.t(f'RAFFLE_STATUS_{raffle.status.upper()}')))
    description = telegram_html(card.get('description_html'))
    if description:
        parts.append(description)
    if card['prizes']:
        lines = [texts.t('RAFFLE_CARD_PRIZES_TITLE')]
        lines += [
            texts.t('RAFFLE_CARD_PRIZE_LINE').format(title=html.escape(prize['title']), quantity=prize['quantity'])
            for prize in card['prizes']
        ]
        parts.append('\n'.join(lines))
    when = [
        texts.t('RAFFLE_CARD_ACCRUAL').format(
            start=format_local(raffle, raffle.accrual_starts_at), end=format_local(raffle, raffle.accrual_ends_at)
        ),
        texts.t('RAFFLE_CARD_DRAW').format(
            date=format_local(raffle, raffle.draw_at), timezone=html.escape(raffle.timezone or 'UTC')
        ),
        countdown_text(texts, raffle.draw_at),
    ]
    if raffle.stream_url:
        when.append(texts.t('RAFFLE_CARD_STREAM').format(url=html.escape(raffle.stream_url)))
    parts.append('\n'.join(when))
    if card['thresholds']:
        lines = [texts.t('RAFFLE_CARD_THRESHOLDS_TITLE')]
        lines += [
            texts.t('RAFFLE_CARD_THRESHOLD_LINE').format(
                amount=settings.format_price(item['min_amount_kopeks']), tickets=item['tickets']
            )
            for item in card['thresholds']
        ]
        lines.append(texts.t('RAFFLE_CARD_THRESHOLD_NOTE'))
        parts.append('\n'.join(lines))
    summary = card['my_tickets_summary']
    mine = [
        texts.t('RAFFLE_CARD_MY_TICKETS').format(
            total=summary['total'], active=summary['active'], pending=summary['pending_profile']
        )
    ]
    profile = card['profile']
    if profile['mode'] == PROFILE_MODE_AT_HANDOVER:
        mine.append(texts.t('RAFFLE_CARD_PROFILE_AT_HANDOVER'))
    elif profile['mode'] != PROFILE_MODE_NONE:
        mine.append(
            texts.t('RAFFLE_CARD_PROFILE_COMPLETE')
            if profile['complete']
            else texts.t('RAFFLE_CARD_PROFILE_INCOMPLETE')
        )
    if card.get('snapshot_hash'):
        mine.append(
            texts.t('RAFFLE_CARD_FROZEN').format(
                count=card.get('frozen_entries_count') or 0, hash=card['snapshot_hash']
            )
        )
    parts.append('\n'.join(mine))
    return '\n\n'.join(parts)


async def _render_card(callback: types.CallbackQuery, db: AsyncSession, db_user, raffle, *, single: bool) -> None:
    lang = db_user.language
    texts = get_texts(lang)
    card = await views.raffle_card(db, raffle, db_user, lang)
    text = build_card_text(texts, raffle, card, lang)
    keyboard = kb.card_keyboard(
        lang,
        raffle.id,
        show_profile=raffle.profile_mode != PROFILE_MODE_NONE,
        show_topup=raffle.status == RAFFLE_ACTIVE,
        has_rules=bool(card.get('rules_html')),
        single=single,
    )
    banner = banner_file(raffle)
    if banner is None or callback.message is None:
        await _show(callback, text, keyboard)
        return
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass
    photo = FSInputFile(str(banner))
    if len(text) <= CAPTION_LIMIT:
        await callback.message.answer_photo(photo, caption=text, reply_markup=keyboard)
    else:
        await callback.message.answer_photo(photo)
        await callback.message.answer(text, reply_markup=keyboard, disable_web_page_preview=True)


@auth_required
@error_handler
async def show_raffles_menu(callback: types.CallbackQuery, db_user, db: AsyncSession, state: FSMContext):
    await state.clear()
    await menu_cache.refresh(db)
    texts = get_texts(db_user.language)
    raffles = await views.list_visible_raffles(db)
    if len(raffles) == 1:
        await _render_card(callback, db, db_user, raffles[0], single=True)
    elif not raffles:
        await _show(callback, texts.t('RAFFLE_LIST_EMPTY'), kb.list_keyboard(db_user.language, []))
    else:
        items = await views.raffle_list(db, db_user, db_user.language)
        await _show(callback, texts.t('RAFFLE_LIST_TITLE'), kb.list_keyboard(db_user.language, items))
    await callback.answer()


def _int_parts(data: str, count: int) -> list[int] | None:
    parts = data.split(':')[2:]
    if len(parts) != count:
        return None
    try:
        values = [int(part) for part in parts]
    except ValueError:
        return None
    return values if all(value >= 0 for value in values) else None


async def _visible_or_alert(callback: types.CallbackQuery, db: AsyncSession, db_user, raffle_id: int):
    raffle = await views.get_visible_raffle(db, raffle_id)
    if raffle is None:
        await callback.answer(get_texts(db_user.language).t('RAFFLE_NOT_FOUND'), show_alert=True)
    return raffle


@auth_required
@error_handler
async def show_raffle_card(callback: types.CallbackQuery, db_user, db: AsyncSession):
    parsed = _int_parts(callback.data, 1)
    if parsed is None:
        await callback.answer()
        return
    raffle = await _visible_or_alert(callback, db, db_user, parsed[0])
    if raffle is None:
        return
    await menu_cache.refresh(db)
    single = len(await views.list_visible_raffles(db)) == 1
    await _render_card(callback, db, db_user, raffle, single=single)
    await callback.answer()


@auth_required
@error_handler
async def show_raffle_rules(callback: types.CallbackQuery, db_user, db: AsyncSession):
    parsed = _int_parts(callback.data, 2)
    if parsed is None:
        await callback.answer()
        return
    raffle_id, page = parsed
    raffle = await _visible_or_alert(callback, db, db_user, raffle_id)
    if raffle is None:
        return
    texts = get_texts(db_user.language)
    rules = telegram_html(pick_text(raffle.rules_i18n, db_user.language))
    if not rules:
        await _show(
            callback,
            texts.t('RAFFLE_RULES_EMPTY'),
            kb.pager_keyboard(db_user.language, raffle_id, 0, 1, kb.cb_rules, first_page=0),
        )
        await callback.answer()
        return
    pages = paginate_html(rules)
    page = min(page, len(pages) - 1)
    header = texts.t('RAFFLE_RULES_TITLE').format(page=page + 1, pages=len(pages))
    await _show(
        callback,
        f'{header}\n\n{pages[page]}',
        kb.pager_keyboard(db_user.language, raffle_id, page, len(pages), kb.cb_rules, first_page=0),
    )
    await callback.answer()


def build_tickets_text(texts, raffle, data: dict, lang: str) -> str:
    title = html.escape(pick_text(raffle.title_i18n, lang) or f'#{raffle.id}')
    parts = [texts.t('RAFFLE_TICKETS_TITLE').format(title=title, total=data['total'])]
    if not data['total']:
        parts.append(texts.t('RAFFLE_TICKETS_EMPTY'))
        return '\n\n'.join(parts)
    by_status = [
        texts.t('RAFFLE_TICKETS_BY_STATUS_LINE').format(status=status_label(texts, status), count=count)
        for status in TICKET_STATUSES
        if (count := data['by_status'].get(status, 0))
    ]
    parts.append('\n'.join(by_status))
    lines = []
    for item in data['items']:
        ident = (
            f'#{item["live_number"]}'
            if item['live_number'] is not None
            else f'<code>{html.escape(item["public_code"])}</code> ({texts.t("RAFFLE_TICKETS_NUMBER_PENDING")})'
        )
        lines.append(f'{ident} · {format_local(raffle, item["issued_at"])} · {status_label(texts, item["status"])}')
    parts.append('\n'.join(lines))
    footer = [texts.t('RAFFLE_TICKETS_EXPIRES').format(date=format_local(raffle, raffle.draw_at))]
    if any(item['carry_over'] for item in data['items']):
        footer.append(texts.t('RAFFLE_TICKETS_CARRY'))
    if data.get('snapshot_hash'):
        footer.append(texts.t('RAFFLE_TICKETS_HASH').format(hash=data['snapshot_hash']))
    parts.append('\n'.join(footer))
    return '\n\n'.join(parts)


@auth_required
@error_handler
async def show_raffle_tickets(callback: types.CallbackQuery, db_user, db: AsyncSession):
    parsed = _int_parts(callback.data, 2)
    if parsed is None:
        await callback.answer()
        return
    raffle_id, page = parsed
    raffle = await _visible_or_alert(callback, db, db_user, raffle_id)
    if raffle is None:
        return
    texts = get_texts(db_user.language)
    data = await views.user_tickets(db, raffle, db_user.id, page=max(1, page), limit=TICKETS_PAGE_SIZE)
    pages = max(1, -(-data['total'] // TICKETS_PAGE_SIZE))
    if data['page'] > pages:
        data = await views.user_tickets(db, raffle, db_user.id, page=pages, limit=TICKETS_PAGE_SIZE)
    await _show(
        callback,
        build_tickets_text(texts, raffle, data, db_user.language),
        kb.pager_keyboard(db_user.language, raffle_id, data['page'], pages, kb.cb_tickets, first_page=1),
    )
    await callback.answer()


# --- Анкета ------------------------------------------------------------------------


def _display_value(texts, field: str, value: str | None) -> str:
    if not value:
        return texts.t('RAFFLE_PROFILE_EMPTY_VALUE')
    if field in ('phone', 'whatsapp'):
        return html.escape(profile_service.mask_phone(value) or '')
    if field in ('last_name', 'middle_name'):
        return html.escape(profile_service.mask_name(value) or '')
    if field == 'preferred_contact':
        return kb.contact_label(texts, value)
    return html.escape(value)


async def build_profile_screen(db: AsyncSession, db_user) -> tuple[str, types.InlineKeyboardMarkup]:
    lang = db_user.language
    texts = get_texts(lang)
    raffles = await profile_service.visible_profile_raffles(db)
    config = profile_service.merged_field_config(raffles)
    profile = await profile_service.get_profile(db, db_user.id)
    shown = pii.view(profile)
    parts = [texts.t('RAFFLE_PROFILE_TITLE')]
    if not raffles:
        parts.append(texts.t('RAFFLE_PROFILE_NO_RAFFLES'))
    if profile is None:
        parts.append(texts.t('RAFFLE_PROFILE_NOT_CREATED'))
    else:
        lines = []
        for field in PROFILE_FIELDS:
            flags = config.get(field, {})
            if not flags.get('enabled'):
                continue
            label = kb.field_label(texts, field) + (
                texts.t('RAFFLE_PROFILE_REQUIRED_MARK') if flags.get('required') else ''
            )
            lines.append(
                texts.t('RAFFLE_PROFILE_FIELD_LINE').format(
                    field=label, value=_display_value(texts, field, getattr(shown, field, None))
                )
            )
        parts.append('\n'.join(lines))
    pending_rules: list[tuple[int, str]] = []
    status_lines = []
    for raffle in raffles:
        title = pick_text(raffle.title_i18n, lang) or f'#{raffle.id}'
        participation = await profile_service.get_participation(db, raffle.id, db_user.id)
        status = profile_service.profile_status(raffle, profile, participation)
        if not status.rules_accepted and raffle.status in (RAFFLE_ACTIVE, RAFFLE_FROZEN):
            pending_rules.append((raffle.id, title))
        if status.complete:
            status_lines.append(texts.t('RAFFLE_PROFILE_FOR_RAFFLE_COMPLETE').format(title=html.escape(title)))
            continue
        if status.missing_fields:
            fields = ', '.join(kb.field_label(texts, field) for field in status.missing_fields)
            status_lines.append(
                texts.t('RAFFLE_PROFILE_FOR_RAFFLE_MISSING').format(title=html.escape(title), fields=fields)
            )
        if not status.pd_consent:
            status_lines.append(texts.t('RAFFLE_PROFILE_FOR_RAFFLE_PD').format(title=html.escape(title)))
        if not status.rules_accepted:
            status_lines.append(texts.t('RAFFLE_PROFILE_FOR_RAFFLE_RULES').format(title=html.escape(title)))
    if status_lines:
        parts.append('\n'.join(status_lines))
    keyboard = kb.profile_keyboard(
        lang, config=config, exists=profile is not None, pending_rules=pending_rules, back_raffle_id=None
    )
    return '\n\n'.join(parts), keyboard


@auth_required
@error_handler
async def show_raffle_profile(callback: types.CallbackQuery, db_user, db: AsyncSession, state: FSMContext):
    await state.clear()
    text, keyboard = await build_profile_screen(db, db_user)
    await _show(callback, text, keyboard)
    await callback.answer()


async def _consent_text(db: AsyncSession, db_user) -> str:
    """Текст согласия — юридическая страница «Согласие на ПДн (розыгрыши)», иначе текст из локали."""
    texts = get_texts(db_user.language)
    custom = await consent_page.consent_html(db, db_user.language)
    if custom:
        return telegram_html(custom)
    return html.escape(texts.t('RAFFLE_PD_CONSENT_DEFAULT'))


@auth_required
@error_handler
async def show_pd_consent(callback: types.CallbackQuery, db_user, db: AsyncSession):
    texts = get_texts(db_user.language)
    text = texts.t('RAFFLE_PD_CONSENT_PROMPT').format(text=await _consent_text(db, db_user))
    await _show(callback, text, kb.consent_keyboard(db_user.language))
    await callback.answer()


@auth_required
@error_handler
async def accept_pd_consent(callback: types.CallbackQuery, db_user, db: AsyncSession):
    texts = get_texts(db_user.language)
    try:
        await profile_service.save_profile(db, db_user, {}, pd_consent=True, source=_SOURCE)
    except pii.PiiKeyMissing:
        await callback.answer(texts.t('RAFFLE_ERROR_PII_UNAVAILABLE'), show_alert=True)
        return
    text, keyboard = await build_profile_screen(db, db_user)
    await _show(callback, f'{texts.t("RAFFLE_PD_CONSENT_DONE")}\n\n{text}', keyboard)
    await callback.answer()


def _hint(texts, field: str) -> str:
    if field in ('phone', 'whatsapp'):
        return texts.t('RAFFLE_FIELD_HINT_PHONE')
    if field == 'telegram_username':
        return texts.t('RAFFLE_FIELD_HINT_USERNAME')
    return texts.t('RAFFLE_FIELD_HINT_NAME')


@auth_required
@error_handler
async def start_field_edit(callback: types.CallbackQuery, db_user, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    code = callback.data.split(':')[-1]
    field = PROFILE_FIELD_CODES.get(code)
    if field is None:
        await callback.answer()
        return
    if await profile_service.get_profile(db, db_user.id) is None:
        await callback.answer(texts.t('RAFFLE_ERROR_CONSENT_REQUIRED'), show_alert=True)
        return
    config = profile_service.merged_field_config(await profile_service.visible_profile_raffles(db))
    if not config.get(field, {}).get('enabled'):
        await callback.answer(texts.t('RAFFLE_ERROR_DISABLED'), show_alert=True)
        return
    if field == 'preferred_contact':
        channels = profile_service.allowed_contact_channels(config)
        await _show(callback, texts.t('RAFFLE_CONTACT_PROMPT'), kb.contact_keyboard(db_user.language, channels))
        await callback.answer()
        return
    await state.set_state(RaffleProfileStates.waiting_for_value)
    await state.update_data(raffle_field=field)
    prompt = texts.t('RAFFLE_FIELD_PROMPT').format(field=kb.field_label(texts, field), hint=_hint(texts, field))
    await _show(callback, prompt, kb.cancel_keyboard(db_user.language))
    await callback.answer()


def _error_text(texts, error: profile_service.ProfileValidationError) -> str:
    if error.code == 'disabled':
        return texts.t('RAFFLE_ERROR_DISABLED')
    if error.code == 'channel_disabled':
        return texts.t('RAFFLE_ERROR_CHANNEL_DISABLED')
    if error.code == 'required':
        return texts.t('RAFFLE_ERROR_CONSENT_REQUIRED')
    label = kb.field_label(texts, error.field) if error.field in PROFILE_FIELDS else error.field
    hint = _hint(texts, error.field) if error.field in PROFILE_FIELDS else ''
    return texts.t('RAFFLE_ERROR_INVALID').format(field=label, hint=hint)


@auth_required
@error_handler
async def receive_field_value(message: types.Message, db_user, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    data = await state.get_data()
    field = data.get('raffle_field')
    if field not in PROFILE_FIELDS:
        await state.clear()
        return
    if not message.text:
        await message.answer(texts.t('RAFFLE_ERROR_TEXT_EXPECTED'), reply_markup=kb.cancel_keyboard(db_user.language))
        return
    value = None if message.text.strip() == _CLEAR_VALUE else message.text
    try:
        await profile_service.save_profile(db, db_user, {field: value}, pd_consent=False, source=_SOURCE)
    except profile_service.ProfileValidationError as error:
        await message.answer(_error_text(texts, error), reply_markup=kb.cancel_keyboard(db_user.language))
        return
    except pii.PiiKeyMissing:
        await state.clear()
        await message.answer(texts.t('RAFFLE_ERROR_PII_UNAVAILABLE'))
        return
    await state.clear()
    text, keyboard = await build_profile_screen(db, db_user)
    await message.answer(f'{texts.t("RAFFLE_FIELD_SAVED")}\n\n{text}', reply_markup=keyboard)


@auth_required
@error_handler
async def choose_contact(callback: types.CallbackQuery, db_user, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    channel = callback.data.split(':')[-1]
    if await profile_service.get_profile(db, db_user.id) is None:
        await callback.answer(texts.t('RAFFLE_ERROR_CONSENT_REQUIRED'), show_alert=True)
        return
    try:
        await profile_service.save_profile(
            db, db_user, {'preferred_contact': channel}, pd_consent=False, source=_SOURCE
        )
    except profile_service.ProfileValidationError as error:
        await callback.answer(_error_text(texts, error), show_alert=True)
        return
    except pii.PiiKeyMissing:
        await callback.answer(texts.t('RAFFLE_ERROR_PII_UNAVAILABLE'), show_alert=True)
        return
    await state.clear()
    text, keyboard = await build_profile_screen(db, db_user)
    await _show(callback, f'{texts.t("RAFFLE_FIELD_SAVED")}\n\n{text}', keyboard)
    await callback.answer()


@auth_required
@error_handler
async def accept_raffle_rules(callback: types.CallbackQuery, db_user, db: AsyncSession):
    parsed = _int_parts(callback.data, 1)
    if parsed is None:
        await callback.answer()
        return
    raffle = await _visible_or_alert(callback, db, db_user, parsed[0])
    if raffle is None:
        return
    texts = get_texts(db_user.language)
    await profile_service.accept_rules(db, db_user, raffle, source=_SOURCE)
    text, keyboard = await build_profile_screen(db, db_user)
    await _show(callback, f'{texts.t("RAFFLE_RULES_ACCEPTED")}\n\n{text}', keyboard)
    await callback.answer()


@auth_required
@error_handler
async def ask_delete_profile(callback: types.CallbackQuery, db_user, db: AsyncSession):
    texts = get_texts(db_user.language)
    await _show(callback, texts.t('RAFFLE_DELETE_CONFIRM'), kb.delete_confirm_keyboard(db_user.language))
    await callback.answer()


@auth_required
@error_handler
async def confirm_delete_profile(callback: types.CallbackQuery, db_user, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    await state.clear()
    await profile_service.delete_profile(db, db_user, source=_SOURCE)
    text, keyboard = await build_profile_screen(db, db_user)
    await _show(callback, f'{texts.t("RAFFLE_DELETED")}\n\n{text}', keyboard)
    await callback.answer()


@auth_required
@error_handler
async def cancel_input(callback: types.CallbackQuery, db_user, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    await state.clear()
    text, keyboard = await build_profile_screen(db, db_user)
    await _show(callback, f'{texts.t("RAFFLE_INPUT_CANCELLED")}\n\n{text}', keyboard)
    await callback.answer()


def register_handlers(dp: Dispatcher) -> None:
    dp.callback_query.register(show_raffles_menu, F.data == kb.CB_MENU)
    dp.callback_query.register(show_raffle_card, F.data.startswith('rf:v:'))
    dp.callback_query.register(show_raffle_rules, F.data.startswith('rf:r:'))
    dp.callback_query.register(show_raffle_tickets, F.data.startswith('rf:t:'))
    dp.callback_query.register(show_raffle_profile, F.data == kb.CB_PROFILE)
    dp.callback_query.register(show_pd_consent, F.data == kb.CB_PD_CONSENT)
    dp.callback_query.register(accept_pd_consent, F.data == kb.CB_PD_CONSENT_YES)
    dp.callback_query.register(start_field_edit, F.data.startswith('rf:pe:'))
    dp.callback_query.register(choose_contact, F.data.startswith('rf:pc:'))
    dp.callback_query.register(accept_raffle_rules, F.data.startswith('rf:pa:'))
    dp.callback_query.register(ask_delete_profile, F.data == kb.CB_DELETE)
    dp.callback_query.register(confirm_delete_profile, F.data == kb.CB_DELETE_YES)
    dp.callback_query.register(cancel_input, F.data == kb.CB_CANCEL)
    dp.message.register(receive_field_value, RaffleProfileStates.waiting_for_value)
