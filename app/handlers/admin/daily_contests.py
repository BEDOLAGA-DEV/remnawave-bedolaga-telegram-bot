import html
import json
from datetime import UTC, datetime, timedelta

import structlog
from aiogram import Dispatcher, F, types
from aiogram.fsm.context import FSMContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.contest import (
    clear_attempts,
    create_round,
    get_template_by_id,
    list_templates,
    update_template_fields,
)
from app.database.models import ContestTemplate
from app.keyboards.admin import (
    get_daily_contest_manage_keyboard,
)
from app.localization.texts import get_texts
from app.services.contest_rotation_service import contest_rotation_service
from app.services.contests.attempt_service import (
    MAX_CUSTOM_PRIZE_LENGTH,
    MAX_PRIZE_DAYS,
    MAX_PRIZE_KOPEKS,
    is_valid_prize_type,
    parse_prize_value,
)
from app.services.contests.enums import PrizeType
from app.states import AdminStates
from app.utils.decorators import admin_required, error_handler


logger = structlog.get_logger(__name__)

# Balance prizes are stored in kopeks; the example shows the admin what a number means.
_BALANCE_EXAMPLE_KOPEKS = 50000

EDITABLE_FIELDS: dict[str, dict] = {
    'prize_type': {'type': str, 'label': 'тип приза (days/balance/custom)'},
    'prize_value': {'type': str, 'label': 'значение приза'},
    'max_winners': {'type': int, 'min': 1, 'label': 'макс. победителей'},
    'attempts_per_user': {'type': int, 'min': 1, 'label': 'попыток на пользователя'},
    'times_per_day': {'type': int, 'min': 1, 'label': 'раундов в день'},
    'schedule_times': {'type': str, 'label': 'расписание HH:MM через запятую'},
    'cooldown_hours': {'type': int, 'min': 1, 'label': 'длительность раунда (часы)'},
}


async def _get_template(db: AsyncSession, template_id: int) -> ContestTemplate | None:
    return await get_template_by_id(db, template_id)


@admin_required
@error_handler
async def show_daily_contests(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    templates = await list_templates(db, enabled_only=False)

    lines = [texts.t('ADMIN_DAILY_CONTESTS_TITLE', '📆 Ежедневные конкурсы')]
    if not templates:
        lines.append(texts.t('ADMIN_CONTESTS_EMPTY', 'Пока нет созданных конкурсов.'))
    else:
        for tpl in templates:
            status = '🟢' if tpl.is_enabled else '⚪️'
            prize_value = _prize_value_display(tpl.prize_type, tpl.prize_value)
            prize_info = f'{prize_value} ({tpl.prize_type})' if tpl.prize_type else prize_value
            lines.append(
                texts.t(
                    'ADMIN_DAILY_CONTEST_UI_017',
                    '{value1} <b>{value2}</b> (slug: {value3}) — приз {value4}, макс {value5}',
                ).format(value1=status, value2=tpl.name, value3=tpl.slug, value4=prize_info, value5=tpl.max_winners)
            )

    keyboard_rows = []
    if templates:
        keyboard_rows.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_DAILY_CONTEST_UI_021', '❌ Закрыть все активные раунды'),
                    callback_data='admin_daily_close_all',
                )
            ]
        )
        keyboard_rows.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_DAILY_CONTEST_UI_022', '🧹 Сбросить попытки во всех активных раундах'),
                    callback_data='admin_daily_reset_all_attempts',
                )
            ]
        )
        keyboard_rows.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('ADMIN_DAILY_CONTEST_UI_023', '▶️ Запустить все активные конкурсы'),
                    callback_data='admin_daily_start_all',
                )
            ]
        )
    for tpl in templates:
        keyboard_rows.append(
            [
                types.InlineKeyboardButton(
                    text=f'⚙️ {tpl.name}',
                    callback_data=f'admin_daily_contest_{tpl.id}',
                )
            ]
        )
    keyboard_rows.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='admin_contests')])

    await callback.message.edit_text(
        '\n'.join(lines),
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
    )
    await callback.answer()


@admin_required
@error_handler
async def show_daily_contest(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    try:
        template_id = int(callback.data.split('_')[-1])
    except Exception:
        await callback.answer(texts.t('ADMIN_DAILY_CONTEST_UI_020', 'Некорректный id'), show_alert=True)
        return

    tpl = await _get_template(db, template_id)
    if not tpl:
        await callback.answer(texts.t('ADMIN_CONTEST_NOT_FOUND', 'Конкурс не найден.'), show_alert=True)
        return

    lines = [
        f'🏷 <b>{tpl.name}</b> (slug: {tpl.slug})',
        f'{texts.t("ADMIN_CONTEST_STATUS_ACTIVE", "🟢 Активен") if tpl.is_enabled else texts.t("ADMIN_CONTEST_STATUS_INACTIVE", "⚪️ Выключен")}',
        _prize_line(texts, tpl),
        texts.t('ADMIN_DAILY_CONTEST_UI_009', 'Макс победителей: {value1}').format(value1=tpl.max_winners),
        texts.t('ADMIN_DAILY_CONTEST_UI_010', 'Попыток/польз: {value1}').format(value1=tpl.attempts_per_user),
        texts.t('ADMIN_DAILY_CONTEST_UI_011', 'Раундов в день: {value1}').format(value1=tpl.times_per_day),
        texts.t('ADMIN_DAILY_CONTEST_UI_012', 'Расписание: {value1}').format(value1=tpl.schedule_times or '-'),
        texts.t('ADMIN_DAILY_CONTEST_UI_013', 'Длительность раунда: {value1} ч.').format(value1=tpl.cooldown_hours),
    ]
    await callback.message.edit_text(
        '\n'.join(lines),
        reply_markup=get_daily_contest_manage_keyboard(tpl.id, tpl.is_enabled, db_user.language),
    )
    await callback.answer()


@admin_required
@error_handler
async def toggle_daily_contest(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    template_id = int(callback.data.split('_')[-1])
    tpl = await _get_template(db, template_id)
    if not tpl:
        await callback.answer(texts.t('ADMIN_CONTEST_NOT_FOUND', 'Конкурс не найден.'), show_alert=True)
        return
    tpl.is_enabled = not tpl.is_enabled
    await db.commit()
    await callback.answer(texts.t('ADMIN_UPDATED', 'Обновлено'))
    await show_daily_contest(callback, db_user, db)


@admin_required
@error_handler
async def start_round_now(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    template_id = int(callback.data.split('_')[-1])
    tpl = await _get_template(db, template_id)
    if not tpl:
        await callback.answer(texts.t('ADMIN_CONTEST_NOT_FOUND', 'Конкурс не найден.'), show_alert=True)
        return

    if not tpl.is_enabled:
        tpl.is_enabled = True
        await db.commit()
        await db.refresh(tpl)

    payload = contest_rotation_service._build_payload_for_template(tpl)  # type: ignore[attr-defined]
    now = datetime.now(UTC)
    ends = now + timedelta(hours=tpl.cooldown_hours)
    await create_round(
        db,
        template=tpl,
        starts_at=now,
        ends_at=ends,
        payload=payload,
    )
    await contest_rotation_service._announce_round_start(  # type: ignore[attr-defined]
        tpl,
        now,
        ends,
    )
    await callback.answer(texts.t('ADMIN_ROUND_STARTED', 'Раунд запущен'), show_alert=True)
    await show_daily_contest(callback, db_user, db)


@admin_required
@error_handler
async def manual_start_round(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    template_id = int(callback.data.split('_')[-1])
    tpl = await _get_template(db, template_id)
    if not tpl:
        await callback.answer(texts.t('ADMIN_CONTEST_NOT_FOUND', 'Конкурс не найден.'), show_alert=True)
        return

    # Проверяем, есть ли уже активный раунд для этого шаблона
    from app.database.crud.contest import get_active_round_by_template

    exists = await get_active_round_by_template(db, tpl.id)
    if exists:
        await callback.answer(texts.t('ADMIN_ROUND_ALREADY_ACTIVE', 'Раунд уже активен.'), show_alert=True)
        await show_daily_contest(callback, db_user, db)
        return

    # Для ручного старта не включаем конкурс, если он выключен
    payload = contest_rotation_service._build_payload_for_template(tpl)  # type: ignore[attr-defined]
    now = datetime.now(UTC)
    ends = now + timedelta(hours=tpl.cooldown_hours)
    await create_round(
        db,
        template=tpl,
        starts_at=now,
        ends_at=ends,
        payload=payload,
    )

    # Анонсируем всем пользователям (как тест)
    await contest_rotation_service._announce_round_start(  # type: ignore[attr-defined]
        tpl,
        now,
        ends,
    )
    await callback.answer(texts.t('ADMIN_ROUND_STARTED', 'Тестовый раунд запущен'), show_alert=True)
    await show_daily_contest(callback, db_user, db)


@admin_required
@error_handler
async def prompt_edit_field(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    parts = callback.data.split('_')
    template_id = int(parts[3])
    field = '_'.join(parts[4:])  # поле может содержать подчеркивания

    tpl = await _get_template(db, template_id)
    if not tpl or field not in EDITABLE_FIELDS:
        await callback.answer(texts.t('ADMIN_CONTEST_NOT_FOUND', 'Конкурс не найден.'), show_alert=True)
        return

    await state.set_state(AdminStates.editing_daily_contest_field)
    await state.update_data(template_id=template_id, field=field, pending_prize_type=None)
    kb = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.BACK,
                    callback_data=f'admin_daily_contest_{template_id}',
                )
            ]
        ]
    )
    prompt = texts.t(
        'ADMIN_CONTEST_FIELD_PROMPT',
        'Введите новое значение для {label}:',
    ).format(label=_field_labels(texts).get(field, field))
    if field == 'prize_value':
        prompt = f'{prompt}\n{_prize_value_hint(texts, tpl.prize_type or PrizeType.DAYS.value)}'
    await callback.message.edit_text(prompt, reply_markup=kb)
    await callback.answer()


@admin_required
@error_handler
async def process_edit_field(
    message: types.Message,
    state: FSMContext,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    data = await state.get_data()
    template_id = data.get('template_id')
    field = data.get('field')
    if not template_id or not field or field not in EDITABLE_FIELDS:
        await message.answer(texts.ERROR)
        await state.clear()
        return

    tpl = await _get_template(db, template_id)
    if not tpl:
        await message.answer(texts.t('ADMIN_CONTEST_NOT_FOUND', 'Конкурс не найден.'))
        await state.clear()
        return

    meta = EDITABLE_FIELDS[field]
    raw = message.text or ''
    try:
        if meta['type'] is int:
            value = int(raw)
            if meta.get('min') is not None and value < meta['min']:
                raise ValueError('min')
        else:
            value = raw.strip()
    except Exception:
        await message.answer(texts.t('ADMIN_INVALID_NUMBER', 'Некорректное число'))
        await state.clear()
        return

    updates = {field: value}
    if field in ('prize_type', 'prize_value'):
        # The pair that would be saved must be one the contest can pay out.
        pending_type = data.get('pending_prize_type') if field == 'prize_value' else None
        prize_type = value if field == 'prize_type' else (pending_type or tpl.prize_type or PrizeType.DAYS.value)
        prize_value = value if field == 'prize_value' else tpl.prize_value
        problem = None
        if not is_valid_prize_type(prize_type):
            problem = texts.t('ADMIN_CONTEST_INVALID_PRIZE_TYPE', 'Тип приза: days, balance или custom.')
        elif field == 'prize_type' and prize_type != (tpl.prize_type or PrizeType.DAYS.value):
            # A new type changes the units of the stored value (days vs kopeks), and
            # many numbers are valid in both. Nothing is saved until the value for
            # the new type arrives; then both are saved together.
            await state.update_data(field='prize_value', pending_prize_type=prize_type)
            await message.answer(
                texts.t(
                    'ADMIN_CONTEST_PRIZE_TYPE_NEEDS_VALUE',
                    'Тип приза станет {prize_type}. Введите значение приза для этого типа. {hint}',
                ).format(prize_type=prize_type, hint=_prize_value_hint(texts, prize_type)),
                reply_markup=_back_to_template_kb(texts, template_id),
            )
            return
        elif parse_prize_value(prize_type, prize_value) is None:
            problem = texts.t('ADMIN_CONTEST_INVALID_PRIZE_VALUE', 'Недопустимое значение приза. {hint}').format(
                hint=_prize_value_hint(texts, prize_type)
            )
        if problem:
            await message.answer(problem)
            await state.clear()
            return
        if pending_type:
            updates = {'prize_type': pending_type, 'prize_value': value}

    await update_template_fields(db, tpl, **updates)
    back_kb = _back_to_template_kb(texts, template_id)
    confirmation = texts.t('ADMIN_UPDATED', 'Обновлено')
    if field in ('prize_type', 'prize_value'):
        confirmation = f'{confirmation}\n{_prize_line(texts, tpl)}'
    await message.answer(confirmation, reply_markup=back_kb)
    await state.clear()


@admin_required
@error_handler
async def edit_payload(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    template_id = int(callback.data.split('_')[-1])
    tpl = await _get_template(db, template_id)
    if not tpl:
        await callback.answer(texts.t('ADMIN_CONTEST_NOT_FOUND', 'Конкурс не найден.'), show_alert=True)
        return

    await state.set_state(AdminStates.editing_daily_contest_value)
    await state.update_data(template_id=template_id, field='payload')
    payload_json = json.dumps(tpl.payload or {}, ensure_ascii=False, indent=2)
    kb = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.BACK,
                    callback_data=f'admin_daily_contest_{template_id}',
                )
            ]
        ]
    )
    await callback.message.edit_text(
        texts.t('ADMIN_CONTEST_PAYLOAD_PROMPT', 'Отправьте JSON payload для игры (словарь настроек):\n')
        + f'<code>{payload_json}</code>',
        reply_markup=kb,
    )
    await callback.answer()


@admin_required
@error_handler
async def process_payload(
    message: types.Message,
    state: FSMContext,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    data = await state.get_data()
    template_id = data.get('template_id')
    if not template_id:
        await message.answer(texts.ERROR)
        await state.clear()
        return

    try:
        payload = json.loads(message.text or '{}')
        if not isinstance(payload, dict):
            raise ValueError
    except Exception:
        await message.answer(texts.t('ADMIN_INVALID_JSON', 'Некорректный JSON'))
        await state.clear()
        return

    tpl = await _get_template(db, template_id)
    if not tpl:
        await message.answer(texts.t('ADMIN_CONTEST_NOT_FOUND', 'Конкурс не найден.'))
        await state.clear()
        return

    await update_template_fields(db, tpl, payload=payload)
    back_kb = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.BACK,
                    callback_data=f'admin_daily_contest_{template_id}',
                )
            ]
        ]
    )
    await message.answer(texts.t('ADMIN_UPDATED', 'Обновлено'), reply_markup=back_kb)
    await state.clear()


@admin_required
@error_handler
async def start_all_contests(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    templates = await list_templates(db, enabled_only=True)
    if not templates:
        await callback.answer(texts.t('ADMIN_CONTESTS_EMPTY', 'Нет активных конкурсов.'), show_alert=True)
        return

    started_count = 0
    for tpl in templates:
        from app.database.crud.contest import get_active_round_by_template

        exists = await get_active_round_by_template(db, tpl.id)
        if exists:
            continue  # уже запущен

        payload = contest_rotation_service._build_payload_for_template(tpl)  # type: ignore[attr-defined]
        now = datetime.now(UTC)
        ends = now + timedelta(hours=tpl.cooldown_hours)
        await create_round(
            db,
            template=tpl,
            starts_at=now,
            ends_at=ends,
            payload=payload,
        )
        await contest_rotation_service._announce_round_start(  # type: ignore[attr-defined]
            tpl,
            now,
            ends,
        )
        started_count += 1

    message = texts.t('ADMIN_DAILY_CONTEST_UI_000', 'Запущено конкурсов: {value1}').format(value1=started_count)
    await callback.answer(message, show_alert=True)
    await show_daily_contests(callback, db_user, db)


@admin_required
@error_handler
async def close_all_rounds(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    from app.database.crud.contest import get_active_rounds

    active_rounds = await get_active_rounds(db)
    if not active_rounds:
        await callback.answer(texts.t('ADMIN_DAILY_CONTEST_UI_018', 'Нет активных раундов'), show_alert=True)
        return

    for rnd in active_rounds:
        rnd.status = 'finished'
    await db.commit()

    await callback.answer(
        texts.t('ADMIN_DAILY_CONTEST_UI_014', 'Закрыто раундов: {value1}').format(value1=len(active_rounds)),
        show_alert=True,
    )
    await show_daily_contests(callback, db_user, db)


@admin_required
@error_handler
async def reset_all_attempts(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    from app.database.crud.contest import get_active_rounds

    active_rounds = await get_active_rounds(db)
    if not active_rounds:
        await callback.answer(texts.t('ADMIN_DAILY_CONTEST_UI_018', 'Нет активных раундов'), show_alert=True)
        return

    total_deleted = 0
    for rnd in active_rounds:
        deleted = await clear_attempts(db, rnd.id)
        total_deleted += deleted

    await callback.answer(
        texts.t('ADMIN_DAILY_CONTEST_UI_015', 'Попытки сброшены: {value1}').format(value1=total_deleted),
        show_alert=True,
    )
    await show_daily_contests(callback, db_user, db)


@admin_required
@error_handler
async def reset_attempts(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    template_id = int(callback.data.split('_')[-1])
    tpl = await _get_template(db, template_id)
    if not tpl:
        await callback.answer(texts.t('ADMIN_CONTEST_NOT_FOUND', 'Конкурс не найден.'), show_alert=True)
        return

    from app.database.crud.contest import clear_attempts, get_active_round_by_template

    round_obj = await get_active_round_by_template(db, tpl.id)
    if not round_obj:
        await callback.answer(texts.t('ADMIN_DAILY_CONTEST_UI_019', 'Нет активного раунда'), show_alert=True)
        return

    deleted_count = await clear_attempts(db, round_obj.id)
    await callback.answer(
        texts.t('ADMIN_DAILY_CONTEST_UI_015', 'Попытки сброшены: {value1}').format(value1=deleted_count),
        show_alert=True,
    )
    await show_daily_contest(callback, db_user, db)


@admin_required
@error_handler
async def close_round(
    callback: types.CallbackQuery,
    db_user,
    db: AsyncSession,
):
    texts = get_texts(db_user.language)
    template_id = int(callback.data.split('_')[-1])
    tpl = await _get_template(db, template_id)
    if not tpl:
        await callback.answer(texts.t('ADMIN_CONTEST_NOT_FOUND', 'Конкурс не найден.'), show_alert=True)
        return

    from app.database.crud.contest import get_active_round_by_template

    round_obj = await get_active_round_by_template(db, tpl.id)
    if not round_obj:
        await callback.answer(texts.t('ADMIN_DAILY_CONTEST_UI_019', 'Нет активного раунда'), show_alert=True)
        return

    round_obj.status = 'finished'
    await db.commit()
    await db.refresh(round_obj)

    await callback.answer(texts.t('ADMIN_DAILY_CONTEST_UI_016', 'Раунд закрыт'), show_alert=True)
    await show_daily_contest(callback, db_user, db)


def register_handlers(dp: Dispatcher):
    dp.callback_query.register(show_daily_contests, F.data == 'admin_contests_daily')
    dp.callback_query.register(show_daily_contest, F.data.startswith('admin_daily_contest_'))
    dp.callback_query.register(toggle_daily_contest, F.data.startswith('admin_daily_toggle_'))
    dp.callback_query.register(start_all_contests, F.data == 'admin_daily_start_all')
    dp.callback_query.register(start_round_now, F.data.startswith('admin_daily_start_'))
    dp.callback_query.register(manual_start_round, F.data.startswith('admin_daily_manual_'))
    dp.callback_query.register(close_all_rounds, F.data == 'admin_daily_close_all')
    dp.callback_query.register(reset_all_attempts, F.data == 'admin_daily_reset_all_attempts')
    dp.callback_query.register(reset_attempts, F.data.startswith('admin_daily_reset_attempts_'))
    dp.callback_query.register(close_round, F.data.startswith('admin_daily_close_'))
    dp.callback_query.register(prompt_edit_field, F.data.startswith('admin_daily_edit_'))
    dp.callback_query.register(edit_payload, F.data.startswith('admin_daily_payload_'))

    dp.message.register(process_edit_field, AdminStates.editing_daily_contest_field)
    dp.message.register(process_payload, AdminStates.editing_daily_contest_value)


def _back_to_template_kb(texts, template_id: int) -> types.InlineKeyboardMarkup:
    return types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text=texts.BACK, callback_data=f'admin_daily_contest_{template_id}')]
        ]
    )


def _prize_value_display(prize_type: str | None, prize_value: str | None) -> str:
    """The raw prize value, with the amount in currency for a balance prize."""
    raw = (prize_value or '').strip()
    if prize_type == PrizeType.BALANCE.value:
        kopeks = parse_prize_value(prize_type, raw)
        if isinstance(kopeks, int):
            return f'{html.escape(raw)} = {settings.format_price(kopeks, round_kopeks=False)}'
    if not raw:
        return '1' if (prize_type or PrizeType.DAYS.value) == PrizeType.DAYS.value else '—'
    return html.escape(raw)


def _prize_line(texts, tpl: ContestTemplate) -> str:
    return texts.t('ADMIN_DAILY_CONTEST_UI_008', 'Тип приза: {value1} | Значение: {value2}').format(
        value1=html.escape(tpl.prize_type or PrizeType.DAYS.value),
        value2=_prize_value_display(tpl.prize_type or PrizeType.DAYS.value, tpl.prize_value),
    )


def _prize_value_hint(texts, prize_type: str) -> str:
    """What a prize value of this type means and which values are accepted."""
    if prize_type == PrizeType.BALANCE.value:
        return texts.t(
            'ADMIN_CONTEST_PRIZE_HINT_BALANCE',
            'balance — сумма в копейках, целое от 1 до {max_kopeks}. Например, 50000 = {example}.',
        ).format(
            max_kopeks=MAX_PRIZE_KOPEKS, example=settings.format_price(_BALANCE_EXAMPLE_KOPEKS, round_kopeks=False)
        )
    if prize_type == PrizeType.CUSTOM.value:
        return texts.t(
            'ADMIN_CONTEST_PRIZE_HINT_CUSTOM',
            'custom — текст приза до {max_length} символов.',
        ).format(max_length=MAX_CUSTOM_PRIZE_LENGTH)
    return texts.t(
        'ADMIN_CONTEST_PRIZE_HINT_DAYS',
        'days — число дней, целое от 1 до {max_days}.',
    ).format(max_days=MAX_PRIZE_DAYS)


def _field_labels(texts):
    return {
        'prize_type': texts.t('ADMIN_DAILY_CONTEST_UI_001', 'тип приза (days/balance/custom)'),
        'prize_value': texts.t(
            'ADMIN_DAILY_CONTEST_UI_002', 'значение приза (days — дни, balance — копейки, custom — текст)'
        ),
        'max_winners': texts.t('ADMIN_DAILY_CONTEST_UI_003', 'макс. победителей'),
        'attempts_per_user': texts.t('ADMIN_DAILY_CONTEST_UI_004', 'попыток на пользователя'),
        'times_per_day': texts.t('ADMIN_DAILY_CONTEST_UI_005', 'раундов в день'),
        'schedule_times': texts.t('ADMIN_DAILY_CONTEST_UI_006', 'расписание HH:MM через запятую'),
        'cooldown_hours': texts.t('ADMIN_DAILY_CONTEST_UI_007', 'длительность раунда (часы)'),
    }
