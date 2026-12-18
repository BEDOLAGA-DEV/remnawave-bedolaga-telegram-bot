import hashlib
import json
from html import escape as html_escape
from pathlib import Path

import qrcode
import structlog
from aiogram import Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import FSInputFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import User, WithdrawalRequest
from app.keyboards.inline import get_referral_keyboard
from app.keyboards.withdrawal import get_withdrawal_request_keyboard
from app.localization.texts import get_texts
from app.services.admin_notification_service import AdminNotificationService, NotificationCategory
from app.services.referral_reward_service import format_reward_total
from app.services.referral_service import calculate_referral_commission_percent
from app.services.referral_withdrawal_service import CANCEL_NOT_FOUND, referral_withdrawal_service
from app.states import ReferralWithdrawalStates
from app.utils.photo_message import edit_or_answer_photo
from app.utils.user_utils import (
    get_detailed_referral_list,
    get_referral_analytics,
    get_user_referral_summary,
)


logger = structlog.get_logger(__name__)


async def _reward_tariff_names(db) -> dict[int, str]:
    """Названия тарифов, на которые ссылаются уровни наград.

    Без них описание обещает «7 дн. подписки», умалчивая, в какой тариф они лягут,
    — а это ровно то, что настраивает админ.
    """
    from sqlalchemy import select

    from app.database.models import Tariff
    from app.services.referral_reward_service import ReferralRewardLevelService

    configs = await ReferralRewardLevelService.get_all(db)
    ids = {cfg.referrer_tariff_id for cfg in configs.values() if cfg.referrer_tariff_id}
    ids |= {cfg.referee_tariff_id for cfg in configs.values() if cfg.referee_tariff_id}
    if not ids:
        return {}

    result = await db.execute(select(Tariff.id, Tariff.name).where(Tariff.id.in_(ids)))
    return {row.id: row.name for row in result.all()}


async def show_referral_info(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    # Проверяем, включена ли реферальная программа
    if not settings.is_referral_program_enabled():
        texts = get_texts(db_user.language)
        await callback.answer(texts.t('REFERRAL_PROGRAM_DISABLED', 'Реферальная программа отключена'), show_alert=True)
        return

    texts = get_texts(db_user.language)

    if not db_user.referral_code:
        await callback.answer(texts.t('REFERRAL_CODE_NOT_ASSIGNED', 'Реферальный код не назначен'), show_alert=True)
        return

    summary = await get_user_referral_summary(db, db_user.id)

    bot_username = (await callback.bot.get_me()).username
    bot_referral_link = settings.get_bot_referral_link(db_user.referral_code, bot_username)
    cabinet_referral_link = settings.get_cabinet_referral_link(db_user.referral_code)

    referral_text = (
        texts.t('REFERRAL_PROGRAM_TITLE', '👥 <b>Реферальная программа</b>')
        + '\n\n'
        + texts.t('REFERRAL_STATS_HEADER', '📊 <b>Ваша статистика:</b>')
        + '\n'
        + texts.t(
            'REFERRAL_STATS_INVITED',
            '• Приглашено пользователей: <b>{count}</b>',
        ).format(count=summary['invited_count'])
        + '\n'
        + texts.t(
            'REFERRAL_STATS_FIRST_TOPUPS',
            '• Сделали первое пополнение: <b>{count}</b>',
        ).format(count=summary['paid_referrals_count'])
        + '\n'
        + texts.t(
            'REFERRAL_STATS_ACTIVE',
            '• Активных рефералов: <b>{count}</b>',
        ).format(count=summary['active_referrals_count'])
        + '\n'
        + texts.t(
            'REFERRAL_STATS_CONVERSION',
            '• Конверсия: <b>{rate}%</b>',
        ).format(rate=summary['conversion_rate'])
        + '\n'
        + texts.t(
            'REFERRAL_STATS_TOTAL_EARNED',
            '• Заработано всего: <b>{amount}</b>',
        ).format(
            amount=format_reward_total(
                summary['total_earned_kopeks'], summary.get('total_earned_days', 0), db_user.language
            )
        )
        + '\n'
        + texts.t(
            'REFERRAL_STATS_MONTH_EARNED',
            '• За последний месяц: <b>{amount}</b>',
        ).format(
            amount=format_reward_total(
                summary['month_earned_kopeks'], summary.get('month_earned_days', 0), db_user.language
            )
        )
        + '\n\n'
        + texts.t('REFERRAL_REWARDS_HEADER', '🎁 <b>Как работают награды:</b>')
    )

    levels_scheme = settings.is_referral_levels_scheme()

    if levels_scheme:
        # Описание берётся из того же источника, что и расчёт: расхождение
        # обещанного и начисляемого — самый дорогой класс ошибок в реферальных
        # программах, и берётся он ровно из отдельно написанного текста.
        from app.services.referral_reward_service import (
            describe_active_levels,
            describe_referee_bonus,
            format_tier_progress,
            resolve_tier_progress,
        )

        tariff_names = await _reward_tariff_names(db)
        for line in await describe_active_levels(
            db, tariff_names=tariff_names, language=db_user.language, viewer=db_user
        ):
            referral_text += f'\n• {line}'
        # «Новый пользователь получает» на экране партнёра — это обещание тем,
        # кого пригласит ИМЕННО ЭТОТ партнёр, поэтому берётся его ранг.
        referee_bonus = await describe_referee_bonus(
            db, tariff_names=tariff_names, language=db_user.language, referrer=db_user
        )
        if referee_bonus:
            referral_text += '\n' + texts.t(
                'REFERRAL_REWARD_NEW_USER_LEVELS',
                '• Новый пользователь дополнительно получает: <b>{bonus}</b>',
            ).format(bonus=referee_bonus)

        # В режиме рангов лестница без отметки «вы здесь» не отвечает на главный
        # вопрос пользователя: какой ранг у НЕГО и сколько до следующего.
        progress_lines = format_tier_progress(await resolve_tier_progress(db, db_user), db_user.language)
        if progress_lines:
            referral_text += '\n\n' + '\n'.join(progress_lines)

        referral_text += '\n\n'

    if not levels_scheme and settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS > 0:
        referral_text += '\n' + texts.t(
            'REFERRAL_REWARD_NEW_USER',
            '• Новый пользователь дополнительно получает: <b>{bonus}</b> при первом пополнении от <b>{minimum}</b>',
        ).format(
            bonus=texts.format_price(settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS),
            minimum=texts.format_price(settings.REFERRAL_MINIMUM_TOPUP_KOPEKS),
        )

    if not levels_scheme:
        first_payment_commission_percent = await calculate_referral_commission_percent(
            db, db_user, is_first_payment=True
        )
        recurring_commission_percent = await calculate_referral_commission_percent(db, db_user, is_first_payment=False)

        # Нулевые части награды не выводятся: «0 ₽ + 25%» и «100 ₽ + 0%» обещают
        # то, чего нет. Комбинированная строка — под отдельным ключом: у установок
        # с копией локалей в LOCALES_PATH REFERRAL_REWARD_INVITER остаётся старым.
        inviter_bonus = settings.REFERRAL_INVITER_BONUS_KOPEKS
        if inviter_bonus > 0 and first_payment_commission_percent > 0:
            referral_text += '\n' + texts.t(
                'REFERRAL_REWARD_INVITER_WITH_COMMISSION',
                '• Вы получаете при первом пополнении реферала: <b>{bonus} + {percent}%</b> от суммы пополнения',
            ).format(bonus=texts.format_price(inviter_bonus), percent=first_payment_commission_percent)
        elif inviter_bonus > 0:
            referral_text += '\n' + texts.t(
                'REFERRAL_REWARD_INVITER',
                '• Вы получаете при первом пополнении реферала: <b>{bonus}</b>',
            ).format(bonus=texts.format_price(inviter_bonus))
        elif first_payment_commission_percent != recurring_commission_percent:
            # Без фиксированного бонуса отдельная строка нужна, только если ставка
            # первого платежа отличается от регулярной: иначе её покрывает строка ниже.
            referral_text += '\n' + texts.t(
                'REFERRAL_REWARD_FIRST_COMMISSION',
                '• Комиссия с первого пополнения реферала: <b>{percent}%</b>',
            ).format(percent=first_payment_commission_percent)

    if not levels_scheme:
        if settings.REFERRAL_MAX_COMMISSION_PAYMENTS > 0:
            commission_line = texts.t(
                'REFERRAL_REWARD_COMMISSION_LIMITED',
                '• Комиссия с первых {max_payments} пополнений реферала: <b>{percent}%</b>',
            ).format(
                percent=recurring_commission_percent,
                max_payments=settings.REFERRAL_MAX_COMMISSION_PAYMENTS,
            )
        else:
            commission_line = texts.t(
                'REFERRAL_REWARD_COMMISSION',
                '• Комиссия с каждого пополнения реферала: <b>{percent}%</b>',
            ).format(percent=recurring_commission_percent)

        referral_text += '\n' + commission_line + '\n\n'

    # Show bot link
    referral_text += (
        texts.t('REFERRAL_BOT_LINK_TITLE', '🤖 <b>Ссылка на бота:</b>') + f'\n{html_escape(bot_referral_link)}\n'
    )

    # Show cabinet link if configured
    if cabinet_referral_link:
        referral_text += (
            '\n'
            + texts.t('REFERRAL_CABINET_LINK_TITLE', '🌐 <b>Ссылка на кабинет:</b>')
            + f'\n{html_escape(cabinet_referral_link)}\n'
        )

    referral_text += (
        '\n'
        + texts.t('REFERRAL_CODE_TITLE', '🆔 <b>Ваш код:</b> <code>{code}</code>').format(
            code=html_escape(str(db_user.referral_code or ''))
        )
        + '\n\n'
    )

    if summary['recent_earnings']:
        # Награда днями имеет amount_kopeks == 0 by design: фильтр «только с
        # деньгами» выкидывал из истории каждое такое начисление, и пользователь,
        # только что получивший 7 дней, не видел ничего.
        meaningful_earnings = [
            earning
            for earning in summary['recent_earnings'][:5]
            if earning['amount_kopeks'] > 0 or earning.get('days_granted', 0) > 0
        ]

        if meaningful_earnings:
            referral_text += (
                texts.t(
                    'REFERRAL_RECENT_EARNINGS_HEADER',
                    '💰 <b>Последние начисления:</b>',
                )
                + '\n'
            )
            for earning in meaningful_earnings[:3]:
                reason_text = {
                    'referral_first_topup': texts.t(
                        'REFERRAL_EARNING_REASON_FIRST_TOPUP',
                        '🎉 Первое пополнение',
                    ),
                    'referral_commission_topup': texts.t(
                        'REFERRAL_EARNING_REASON_COMMISSION_TOPUP',
                        '💰 Комиссия с пополнения',
                    ),
                    'referral_commission': texts.t(
                        'REFERRAL_EARNING_REASON_COMMISSION_PURCHASE',
                        '💰 Комиссия с покупки',
                    ),
                    'referral_registration_reward': texts.t(
                        'REFERRAL_EARNING_REASON_REGISTRATION',
                        '👥 Награда за регистрацию',
                    ),
                    'referral_days_reward': texts.t(
                        'REFERRAL_EARNING_REASON_DAYS',
                        '📅 Дни подписки',
                    ),
                    'referral_days_bonus': texts.t(
                        'REFERRAL_EARNING_REASON_DAYS_BONUS',
                        '🎁 Бонусные дни',
                    ),
                }.get(earning['reason'], earning['reason'])

                # В режиме рангов level это ступень партнёра, а не глубина сети:
                # получатель всегда прямой пригласивший, и «ур. 3» рядом с именем
                # его собственного реферала утверждает несуществующую цепочку.
                level = earning.get('level', 1)
                if level > 1:
                    reason_text += (
                        texts.t('REFERRAL_EARNING_TIER_SUFFIX', ' (ранг {level})')
                        if settings.is_referral_tier_levels()
                        else texts.t('REFERRAL_EARNING_LEVEL_SUFFIX', ' (ур. {level})')
                    ).format(level=level)

                referral_text += (
                    texts.t(
                        'REFERRAL_RECENT_EARNINGS_ITEM',
                        '• {reason}: <b>{amount}</b> от {referral_name}',
                    ).format(
                        reason=reason_text,
                        amount=format_reward_total(
                            earning['amount_kopeks'], earning.get('days_granted', 0), db_user.language
                        ),
                        referral_name=html_escape(str(earning['referral_name'] or '')),
                    )
                    + '\n'
                )
            referral_text += '\n'

    if summary['earnings_by_type']:
        referral_text += (
            texts.t(
                'REFERRAL_EARNINGS_BY_TYPE_HEADER',
                '📈 <b>Доходы по типам:</b>',
            )
            + '\n'
        )

        if 'referral_first_topup' in summary['earnings_by_type']:
            data = summary['earnings_by_type']['referral_first_topup']
            if data['total_amount_kopeks'] > 0 or data.get('total_days', 0) > 0:
                referral_text += (
                    texts.t(
                        'REFERRAL_EARNINGS_FIRST_TOPUPS',
                        '• Бонусы за первые пополнения: <b>{count}</b> ({amount})',
                    ).format(
                        count=data['count'],
                        amount=format_reward_total(
                            data['total_amount_kopeks'], data.get('total_days', 0), db_user.language
                        ),
                    )
                    + '\n'
                )

        if 'referral_commission_topup' in summary['earnings_by_type']:
            data = summary['earnings_by_type']['referral_commission_topup']
            if data['total_amount_kopeks'] > 0 or data.get('total_days', 0) > 0:
                referral_text += (
                    texts.t(
                        'REFERRAL_EARNINGS_TOPUPS',
                        '• Комиссии с пополнений: <b>{count}</b> ({amount})',
                    ).format(
                        count=data['count'],
                        amount=format_reward_total(
                            data['total_amount_kopeks'], data.get('total_days', 0), db_user.language
                        ),
                    )
                    + '\n'
                )

        if 'referral_commission' in summary['earnings_by_type']:
            data = summary['earnings_by_type']['referral_commission']
            if data['total_amount_kopeks'] > 0 or data.get('total_days', 0) > 0:
                referral_text += (
                    texts.t(
                        'REFERRAL_EARNINGS_PURCHASES',
                        '• Комиссии с покупок: <b>{count}</b> ({amount})',
                    ).format(
                        count=data['count'],
                        amount=format_reward_total(
                            data['total_amount_kopeks'], data.get('total_days', 0), db_user.language
                        ),
                    )
                    + '\n'
                )

        referral_text += '\n'

    referral_text += texts.t(
        'REFERRAL_INVITE_FOOTER',
        '📢 Приглашайте друзей и зарабатывайте!',
    )

    await edit_or_answer_photo(
        callback,
        referral_text,
        get_referral_keyboard(db_user.language),
    )
    await callback.answer()


async def show_referral_qr(
    callback: types.CallbackQuery,
    db_user: User,
):
    texts = get_texts(db_user.language)

    if not db_user.referral_code:
        await callback.answer(texts.t('REFERRAL_CODE_NOT_ASSIGNED', 'Реферальный код не назначен'), show_alert=True)
        return

    await callback.answer()

    bot_username = (await callback.bot.get_me()).username
    bot_referral_link = settings.get_bot_referral_link(db_user.referral_code, bot_username)

    qr_dir = Path('data') / 'referral_qr'
    qr_dir.mkdir(parents=True, exist_ok=True)

    # Cache identity only: changing the link must generate a different QR image.
    link_hash = hashlib.sha256(bot_referral_link.encode()).hexdigest()
    file_path = qr_dir / f'{db_user.id}_{link_hash}.png'
    if not file_path.exists():
        img = qrcode.make(bot_referral_link)
        img.save(file_path)

    photo = FSInputFile(file_path)
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')]]
    )

    caption = texts.t(
        'REFERRAL_QR_BOT_LINK',
        '🤖 Ссылка на бота:\n{link}',
    ).format(link=bot_referral_link)

    cabinet_referral_link = settings.get_cabinet_referral_link(db_user.referral_code)
    if cabinet_referral_link:
        caption += '\n\n' + texts.t(
            'REFERRAL_QR_CABINET_LINK',
            '🌐 Ссылка на кабинет:\n{link}',
        ).format(link=cabinet_referral_link)

    try:
        await callback.message.edit_media(
            types.InputMediaPhoto(media=photo, caption=caption),
            reply_markup=keyboard,
        )
    except TelegramBadRequest:
        await callback.message.delete()
        await callback.message.answer_photo(
            photo,
            caption=caption,
            reply_markup=keyboard,
        )


async def show_detailed_referral_list(callback: types.CallbackQuery, db_user: User, db: AsyncSession, page: int = 1):
    texts = get_texts(db_user.language)

    referrals_data = await get_detailed_referral_list(db, db_user.id, limit=10, offset=(page - 1) * 10)

    if not referrals_data['referrals']:
        await edit_or_answer_photo(
            callback,
            texts.t(
                'REFERRAL_LIST_EMPTY',
                '📋 У вас пока нет рефералов.\n\nПоделитесь своей реферальной ссылкой, чтобы начать зарабатывать!',
            ),
            types.InlineKeyboardMarkup(
                inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')]]
            ),
            parse_mode=None,
        )
        await callback.answer()
        return

    text = (
        texts.t(
            'REFERRAL_LIST_HEADER',
            '👥 <b>Ваши рефералы</b> (стр. {current}/{total})',
        ).format(
            current=referrals_data['current_page'],
            total=referrals_data['total_pages'],
        )
        + '\n\n'
    )

    for i, referral in enumerate(referrals_data['referrals'], 1):
        status_emoji = '🟢' if referral['status'] == 'active' else '🔴'

        topup_emoji = '💰' if referral['has_made_first_topup'] else '⏳'

        text += (
            texts.t(
                'REFERRAL_LIST_ITEM_HEADER',
                '{index}. {status} <b>{name}</b>',
            ).format(index=i, status=status_emoji, name=html_escape(str(referral['full_name'] or '')))
            + '\n'
        )
        text += (
            texts.t(
                'REFERRAL_LIST_ITEM_TOPUPS',
                '   {emoji} Пополнений: {count}',
            ).format(emoji=topup_emoji, count=referral['topups_count'])
            + '\n'
        )
        text += (
            texts.t(
                'REFERRAL_LIST_ITEM_EARNED',
                '   💎 Заработано с него: {amount}',
            ).format(
                amount=format_reward_total(
                    referral['total_earned_kopeks'], referral.get('days_earned', 0), db_user.language
                )
            )
            + '\n'
        )
        text += (
            texts.t(
                'REFERRAL_LIST_ITEM_REGISTERED',
                '   📅 Регистрация: {days} дн. назад',
            ).format(days=referral['days_since_registration'])
            + '\n'
        )

        if referral['days_since_activity'] is not None:
            text += (
                texts.t(
                    'REFERRAL_LIST_ITEM_ACTIVITY',
                    '   🕐 Активность: {days} дн. назад',
                ).format(days=referral['days_since_activity'])
                + '\n'
            )
        else:
            text += (
                texts.t(
                    'REFERRAL_LIST_ITEM_ACTIVITY_LONG_AGO',
                    '   🕐 Активность: давно',
                )
                + '\n'
            )

        text += '\n'

    keyboard = []
    nav_buttons = []

    if referrals_data['has_prev']:
        nav_buttons.append(
            types.InlineKeyboardButton(
                text=texts.t('REFERRAL_LIST_PREV_PAGE', '⬅️ Назад'), callback_data=f'referral_list_page_{page - 1}'
            )
        )

    if referrals_data['has_next']:
        nav_buttons.append(
            types.InlineKeyboardButton(
                text=texts.t('REFERRAL_LIST_NEXT_PAGE', 'Вперед ➡️'), callback_data=f'referral_list_page_{page + 1}'
            )
        )

    if nav_buttons:
        keyboard.append(nav_buttons)

    keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')])

    await edit_or_answer_photo(
        callback,
        text,
        types.InlineKeyboardMarkup(inline_keyboard=keyboard),
    )
    await callback.answer()


async def show_referral_analytics(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)

    analytics = await get_referral_analytics(db, db_user.id)

    text = texts.t('REFERRAL_ANALYTICS_TITLE', '📊 <b>Аналитика рефералов</b>') + '\n\n'

    text += (
        texts.t(
            'REFERRAL_ANALYTICS_EARNINGS_HEADER',
            '💰 <b>Доходы по периодам:</b>',
        )
        + '\n'
    )
    text += (
        texts.t(
            'REFERRAL_ANALYTICS_EARNINGS_TODAY',
            '• Сегодня: {amount}',
        ).format(
            amount=format_reward_total(
                analytics['earnings_by_period']['today'],
                (analytics.get('days_by_period') or {}).get('today', 0),
                db_user.language,
            )
        )
        + '\n'
    )
    text += (
        texts.t(
            'REFERRAL_ANALYTICS_EARNINGS_WEEK',
            '• За неделю: {amount}',
        ).format(
            amount=format_reward_total(
                analytics['earnings_by_period']['week'],
                (analytics.get('days_by_period') or {}).get('week', 0),
                db_user.language,
            )
        )
        + '\n'
    )
    text += (
        texts.t(
            'REFERRAL_ANALYTICS_EARNINGS_MONTH',
            '• За месяц: {amount}',
        ).format(
            amount=format_reward_total(
                analytics['earnings_by_period']['month'],
                (analytics.get('days_by_period') or {}).get('month', 0),
                db_user.language,
            )
        )
        + '\n'
    )
    text += (
        texts.t(
            'REFERRAL_ANALYTICS_EARNINGS_QUARTER',
            '• За квартал: {amount}',
        ).format(
            amount=format_reward_total(
                analytics['earnings_by_period']['quarter'],
                (analytics.get('days_by_period') or {}).get('quarter', 0),
                db_user.language,
            )
        )
        + '\n\n'
    )

    if analytics['top_referrals']:
        text += (
            texts.t(
                'REFERRAL_ANALYTICS_TOP_TITLE',
                '🏆 <b>Топ-{count} рефералов:</b>',
            ).format(count=len(analytics['top_referrals']))
            + '\n'
        )
        for i, ref in enumerate(analytics['top_referrals'], 1):
            text += (
                texts.t(
                    'REFERRAL_ANALYTICS_TOP_ITEM',
                    '{index}. {name}: {amount} ({count} начислений)',
                ).format(
                    index=i,
                    name=html_escape(str(ref['referral_name'] or '')),
                    amount=format_reward_total(
                        ref['total_earned_kopeks'], ref.get('total_earned_days', 0), db_user.language
                    ),
                    count=ref['earnings_count'],
                )
                + '\n'
            )
        text += '\n'

    text += texts.t(
        'REFERRAL_ANALYTICS_FOOTER',
        '📈 Продолжайте развивать свою реферальную сеть!',
    )

    await edit_or_answer_photo(
        callback,
        text,
        types.InlineKeyboardMarkup(
            inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')]]
        ),
    )
    await callback.answer()


async def create_invite_message(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)

    if not db_user.referral_code:
        await callback.answer(texts.t('REFERRAL_CODE_NOT_ASSIGNED', 'Реферальный код не назначен'), show_alert=True)
        return

    bot_username = (await callback.bot.get_me()).username
    bot_referral_link = settings.get_bot_referral_link(db_user.referral_code, bot_username)
    cabinet_referral_link = settings.get_cabinet_referral_link(db_user.referral_code)

    # Обещание в приглашении обязано совпадать с тем, что реально начислят.
    # В многоуровневой схеме бонус приглашённому задаётся уровнем, а легаси-ключ
    # ничем не управляет — пообещать по нему значит отправить другу неправду.
    bonus_block = ''
    if settings.is_referral_levels_scheme():
        from app.services.referral_reward_service import describe_referee_bonus

        # Текст пересылают другу, и обещание в нём — про бонус ЭТОГО приглашающего:
        # в режиме рангов сумма зависит от его ранга, а не от стартового.
        referee_bonus = await describe_referee_bonus(
            db, tariff_names=await _reward_tariff_names(db), language=db_user.language, referrer=db_user
        )
        if referee_bonus:
            bonus_block = '\n\n' + texts.t(
                'REFERRAL_INVITE_BONUS_LEVELS',
                '💎 Твой бонус за регистрацию по ссылке: {bonus}',
            ).format(bonus=referee_bonus)
    elif settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS > 0:
        bonus_block = '\n\n' + texts.t(
            'REFERRAL_INVITE_BONUS',
            '💎 При первом пополнении от {minimum} ты получишь {bonus} бонусом на баланс!',
        ).format(
            minimum=texts.format_price(settings.REFERRAL_MINIMUM_TOPUP_KOPEKS),
            bonus=texts.format_price(settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS),
        )

    # Ссылки оборачиваем в <code>: при тапе по <blockquote> для копирования
    # Telegram сохраняет содержимое <code> в буфере, но ВЫБРАСЫВАЕТ авто-линкнутые
    # сырые URL — поэтому из скопированного приглашения выпадали обе ссылки
    # (#634720). Экранируем прозу сами и подставляем ссылки уже в <code>, а не
    # html_escape-им всю собранную строку (иначе экранировались бы и теги <code>).
    cabinet_block = ''
    if cabinet_referral_link:
        cabinet_block = f'\n\n🌐 <code>{html_escape(cabinet_referral_link)}</code>'

    invite_template = texts.t(
        'REFERRAL_INVITE_TEXT',
        '🎉 Присоединяйся к VPN сервису!{bonus_block}\n\n'
        '🚀 Быстрое подключение\n'
        '🌍 Серверы по всему миру\n'
        '🔒 Надежная защита\n\n'
        '👇 Переходи по ссылке:\n'
        '{link}{cabinet_block}',
    )
    invite_html = html_escape(invite_template).format(
        bonus_block=html_escape(bonus_block),
        link=f'<code>{html_escape(bot_referral_link)}</code>',
        cabinet_block=cabinet_block,
    )

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')],
        ]
    )

    await edit_or_answer_photo(
        callback,
        (
            texts.t('REFERRAL_INVITE_CREATED_TITLE', '📝 <b>Приглашение создано!</b>')
            + '\n\n'
            + texts.t(
                'REFERRAL_INVITE_CREATED_INSTRUCTION',
                'Нажмите на текст ниже, чтобы скопировать:',
            )
            + '\n\n'
            f'<blockquote>{invite_html}</blockquote>'
        ),
        keyboard,
    )
    await callback.answer()


# Отмена своей заявки в ожидании: сначала подтверждение, затем отмена.
REVOKE_ASK_CALLBACK_PREFIX = 'referral_withdrawal_revoke_'
REVOKE_CONFIRM_CALLBACK_PREFIX = 'referral_withdrawal_revoke_ok_'
_REVOKE_ASK_PATTERN = r'^referral_withdrawal_revoke_\d+$'
_REVOKE_CONFIRM_PATTERN = r'^referral_withdrawal_revoke_ok_\d+$'


async def show_withdrawal_info(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    """Показывает информацию о выводе реферального баланса."""
    texts = get_texts(db_user.language)

    if not settings.is_referral_withdrawal_enabled():
        await callback.answer(texts.t('REFERRAL_WITHDRAWAL_DISABLED', 'Функция вывода отключена'), show_alert=True)
        return

    await _render_withdrawal_info(callback, db_user, db)
    await callback.answer()


async def _render_withdrawal_info(callback: types.CallbackQuery, db_user: User, db: AsyncSession) -> None:
    texts = get_texts(db_user.language)

    # Получаем детальную статистику баланса
    stats = await referral_withdrawal_service.get_referral_balance_stats(db, db_user.id)
    min_amount = settings.REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS
    cooldown_days = settings.REFERRAL_WITHDRAWAL_COOLDOWN_DAYS

    # Проверяем возможность вывода (по уже посчитанной статистике)
    can_request, reason, _stats = await referral_withdrawal_service.can_request_withdrawal(db, db_user.id, stats=stats)
    pending = await referral_withdrawal_service.get_pending_request(db, db_user.id)

    text = texts.t('REFERRAL_WITHDRAWAL_TITLE', '💸 <b>Вывод реферального баланса</b>') + '\n\n'

    # Показываем детальную статистику
    text += referral_withdrawal_service.format_balance_stats_for_user(stats, texts)
    text += '\n'

    text += (
        texts.t('REFERRAL_WITHDRAWAL_MIN_AMOUNT', '📊 Минимальная сумма: <b>{amount}</b>').format(
            amount=texts.format_price(min_amount)
        )
        + '\n'
    )
    text += (
        texts.t('REFERRAL_WITHDRAWAL_COOLDOWN', '⏱ Частота вывода: раз в <b>{days}</b> дней').format(days=cooldown_days)
        + '\n\n'
    )

    keyboard = []

    if can_request:
        text += texts.t('REFERRAL_WITHDRAWAL_READY', '✅ Вы можете запросить вывод средств') + '\n'
        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('REFERRAL_WITHDRAWAL_REQUEST_BUTTON', '📝 Оформить заявку'),
                    callback_data='referral_withdrawal_start',
                )
            ]
        )
    else:
        text += f'❌ {html_escape(str(reason))}\n'

    if pending is not None:
        text += (
            texts.t('REFERRAL_WITHDRAWAL_PENDING_LINE', '⏳ Заявка #{id} на <b>{amount}</b> ждёт решения').format(
                id=pending.id, amount=texts.format_price(pending.amount_kopeks)
            )
            + '\n'
        )
        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('REFERRAL_WITHDRAWAL_REVOKE_BUTTON', '🚫 Отменить заявку'),
                    callback_data=f'{REVOKE_ASK_CALLBACK_PREFIX}{pending.id}',
                )
            ]
        )

    keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')])

    await edit_or_answer_photo(callback, text, types.InlineKeyboardMarkup(inline_keyboard=keyboard))


async def ask_revoke_withdrawal_request(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """Подтверждение отмены своей заявки в ожидании."""
    texts = get_texts(db_user.language)
    request_id = int(callback.data.removeprefix(REVOKE_ASK_CALLBACK_PREFIX))
    pending = await referral_withdrawal_service.get_pending_request(db, db_user.id)
    if pending is None or pending.id != request_id:
        await callback.answer(
            texts.t('REFERRAL_WITHDRAWAL_REVOKE_NOT_PENDING', 'Отменить можно только заявку в ожидании'),
            show_alert=True,
        )
        return

    text = texts.t(
        'REFERRAL_WITHDRAWAL_REVOKE_CONFIRM', '🚫 <b>Отменить заявку #{id}?</b>\n\nСумма: <b>{amount}</b>'
    ).format(id=pending.id, amount=texts.format_price(pending.amount_kopeks))
    if pending.is_amount_held:
        text += '\n' + texts.t('REFERRAL_WITHDRAWAL_REVOKE_HOLD_NOTE', '↩️ Удержанная сумма вернётся на баланс.')
    cooldown_days = settings.REFERRAL_WITHDRAWAL_COOLDOWN_DAYS
    if not settings.REFERRAL_WITHDRAWAL_TEST_MODE and cooldown_days > 0:
        text += '\n' + texts.t(
            'REFERRAL_WITHDRAWAL_REVOKE_COOLDOWN_NOTE',
            '⏱ Новую заявку можно будет подать через {days} дн. после даты этой заявки.',
        ).format(days=cooldown_days)
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('REFERRAL_WITHDRAWAL_REVOKE_YES', '✅ Да, отменить'),
                    callback_data=f'{REVOKE_CONFIRM_CALLBACK_PREFIX}{pending.id}',
                )
            ],
            [types.InlineKeyboardButton(text=texts.BACK, callback_data='referral_withdrawal')],
        ]
    )
    await edit_or_answer_photo(callback, text, keyboard)
    await callback.answer()


async def revoke_withdrawal_request(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    """Отменяет свою заявку в ожидании: удержанная сумма возвращается на баланс."""
    texts = get_texts(db_user.language)
    request_id = int(callback.data.removeprefix(REVOKE_CONFIRM_CALLBACK_PREFIX))
    # Владелец и статус проверяются в сервисе под блокировкой: чужую заявку не отменить.
    success, error = await referral_withdrawal_service.cancel_request(db, request_id, db_user.id)
    if not success:
        if error == CANCEL_NOT_FOUND:
            message = texts.t('REFERRAL_WITHDRAWAL_REVOKE_NOT_FOUND', 'Заявка не найдена')
        else:
            message = texts.t('REFERRAL_WITHDRAWAL_REVOKE_NOT_PENDING', 'Отменить можно только заявку в ожидании')
        await callback.answer(message, show_alert=True)
        return

    await state.clear()
    request = await db.get(WithdrawalRequest, request_id)
    message = texts.t('REFERRAL_WITHDRAWAL_REVOKED', '✅ Заявка #{id} отменена.').format(id=request_id)
    if request is not None and request.is_hold_released:
        message += '\n' + texts.t(
            'REFERRAL_WITHDRAWAL_HOLD_RELEASED', '↩️ Удержанная сумма {amount} возвращена на баланс.'
        ).format(amount=texts.format_price(request.held_amount_kopeks))
    await _render_withdrawal_info(callback, db_user, db)
    await callback.answer(message, show_alert=True)


async def start_withdrawal_request(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    """Начинает процесс оформления заявки на вывод."""
    texts = get_texts(db_user.language)

    # Повторная проверка
    can_request, reason, wd_stats = await referral_withdrawal_service.can_request_withdrawal(db, db_user.id)
    if not can_request:
        await callback.answer(reason, show_alert=True)
        return

    available = wd_stats.get('available_total', 0) if wd_stats else 0

    # Сохраняем доступный баланс в состоянии
    await state.update_data(available_balance=available)
    await state.set_state(ReferralWithdrawalStates.waiting_for_amount)

    text = texts.t(
        'REFERRAL_WITHDRAWAL_ENTER_AMOUNT', '💸 Введите сумму для вывода в рублях\n\nДоступно: <b>{amount}</b>'
    ).format(amount=texts.format_price(available))

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('REFERRAL_WITHDRAWAL_ALL').format(amount=f'{available / 100:.0f}'),
                    callback_data=f'referral_withdrawal_amount_{available}',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('CANCEL', '❌ Отмена'), callback_data='referral_withdrawal_cancel'
                )
            ],
        ]
    )

    await edit_or_answer_photo(callback, text, keyboard)
    await callback.answer()


async def process_withdrawal_amount(message: types.Message, db_user: User, db: AsyncSession, state: FSMContext):
    """Обрабатывает ввод суммы для вывода."""
    texts = get_texts(db_user.language)
    data = await state.get_data()
    available = data.get('available_balance', 0)

    try:
        # Парсим сумму (в рублях)
        amount_text = message.text.strip().replace(',', '.').replace('₽', '').replace(' ', '')
        amount_rubles = float(amount_text)
        amount_kopeks = int(amount_rubles * 100)

        if amount_kopeks <= 0:
            await message.answer(texts.t('REFERRAL_WITHDRAWAL_INVALID_AMOUNT', '❌ Введите положительную сумму'))
            return

        min_amount = settings.REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS
        if amount_kopeks < min_amount:
            await message.answer(
                texts.t('REFERRAL_WITHDRAWAL_MIN_ERROR', '❌ Минимальная сумма: {amount}').format(
                    amount=texts.format_price(min_amount)
                )
            )
            return

        if amount_kopeks > available:
            await message.answer(
                texts.t('REFERRAL_WITHDRAWAL_INSUFFICIENT', '❌ Недостаточно средств. Доступно: {amount}').format(
                    amount=texts.format_price(available)
                )
            )
            return

        # Сохраняем сумму и переходим к вводу реквизитов
        await state.update_data(withdrawal_amount=amount_kopeks)
        await state.set_state(ReferralWithdrawalStates.waiting_for_payment_details)

        text = texts.t(
            'REFERRAL_WITHDRAWAL_ENTER_DETAILS',
            '💳 Введите реквизиты для перевода:\n\nНапример:\n• СБП: +7 999 123-45-67 (Сбербанк)',
        )

        keyboard = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=texts.t('CANCEL', '❌ Отмена'), callback_data='referral_withdrawal_cancel'
                    )
                ]
            ]
        )

        await message.answer(text, reply_markup=keyboard)

    except ValueError:
        await message.answer(texts.t('REFERRAL_WITHDRAWAL_INVALID_AMOUNT', '❌ Введите корректную сумму'))


async def process_withdrawal_amount_callback(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext
):
    """Обрабатывает выбор суммы для вывода через кнопку."""
    texts = get_texts(db_user.language)

    # Получаем сумму из callback_data
    amount_kopeks = int(callback.data.split('_')[-1])

    # Сохраняем сумму и переходим к вводу реквизитов
    await state.update_data(withdrawal_amount=amount_kopeks)
    await state.set_state(ReferralWithdrawalStates.waiting_for_payment_details)

    text = texts.t(
        'REFERRAL_WITHDRAWAL_ENTER_DETAILS',
        '💳 Введите реквизиты для перевода:\n\nНапример:\n• СБП: +7 999 123-45-67 (Сбербанк)',
    )

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('CANCEL', '❌ Отмена'), callback_data='referral_withdrawal_cancel'
                )
            ]
        ]
    )

    await edit_or_answer_photo(callback, text, keyboard)
    await callback.answer()


async def process_payment_details(message: types.Message, db_user: User, db: AsyncSession, state: FSMContext):
    """Обрабатывает ввод реквизитов и показывает подтверждение."""
    texts = get_texts(db_user.language)
    data = await state.get_data()
    amount_kopeks = data.get('withdrawal_amount', 0)
    payment_details = message.text.strip()

    if len(payment_details) < 10:
        await message.answer(texts.t('REFERRAL_WITHDRAWAL_DETAILS_TOO_SHORT', '❌ Реквизиты слишком короткие'))
        return

    # Сохраняем реквизиты
    await state.update_data(payment_details=payment_details)
    await state.set_state(ReferralWithdrawalStates.confirming)

    text = texts.t('REFERRAL_WITHDRAWAL_CONFIRM_TITLE', '📋 <b>Подтверждение заявки</b>') + '\n\n'
    text += (
        texts.t('REFERRAL_WITHDRAWAL_CONFIRM_AMOUNT', '💰 Сумма: <b>{amount}</b>').format(
            amount=texts.format_price(amount_kopeks)
        )
        + '\n\n'
    )
    text += (
        texts.t('REFERRAL_WITHDRAWAL_CONFIRM_DETAILS', '💳 Реквизиты:\n<code>{details}</code>').format(
            details=html_escape(payment_details)
        )
        + '\n\n'
    )
    text += texts.t('REFERRAL_WITHDRAWAL_CONFIRM_WARNING', '⚠️ После отправки заявка будет рассмотрена администрацией')
    text += '\n\n' + texts.t(
        'REFERRAL_WITHDRAWAL_CONFIRM_HOLD_NOTE',
        '🔒 Сумма будет удержана с баланса до решения. При отказе или отмене она вернётся на баланс.',
    )

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('REFERRAL_WITHDRAWAL_CONFIRM_BUTTON', '✅ Подтвердить'),
                    callback_data='referral_withdrawal_confirm',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('CANCEL', '❌ Отмена'), callback_data='referral_withdrawal_cancel'
                )
            ],
        ]
    )

    await message.answer(text, reply_markup=keyboard)


async def confirm_withdrawal_request(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    """Подтверждает и создаёт заявку на вывод."""
    texts = get_texts(db_user.language)
    data = await state.get_data()
    amount_kopeks = data.get('withdrawal_amount', 0)
    payment_details = data.get('payment_details', '')

    await state.clear()

    # Создаём заявку
    request, error = await referral_withdrawal_service.create_withdrawal_request(
        db, db_user.id, amount_kopeks, payment_details
    )

    if error:
        await callback.answer(f'❌ {error}', show_alert=True)
        return

    # Отправляем уведомление админам
    analysis = json.loads(request.risk_analysis) if request.risk_analysis else {}

    user_id_display = html_escape(str(db_user.telegram_id or db_user.email or f'#{db_user.id}'))
    safe_name = html_escape(db_user.full_name or 'Без имени')
    safe_details = html_escape(payment_details)
    admin_text = f"""
🔔 <b>Новая заявка на вывод #{request.id}</b>

👤 Пользователь: {safe_name}
🆔 ID: <code>{user_id_display}</code>
💰 Сумма: <b>{amount_kopeks / 100:.0f}₽</b>

💳 Реквизиты:
<code>{safe_details}</code>

{referral_withdrawal_service.format_analysis_for_admin(analysis)}
"""
    admin_text += get_texts(settings.DEFAULT_LANGUAGE).t(
        'ADMIN_WITHDRAWAL_HOLD_NOTICE',
        '🔒 Сумма удержана с баланса пользователя. Выплачивайте только после одобрения заявки.',
    )

    # Кнопки — по роли получателя: в группе только действия, в личке админа ещё
    # профиль (по id из базы: у callback admin_user_<telegram_id> обработчика нет).
    notification_service = AdminNotificationService(callback.bot)
    admin_keyboard = get_withdrawal_request_keyboard(
        request.id, request.status, user_db_id=db_user.id, role=notification_service.resolve_recipient_role()
    )

    try:
        await notification_service.send_admin_notification(
            admin_text, reply_markup=admin_keyboard, category=NotificationCategory.PARTNERS
        )
    except Exception as e:
        logger.error('Ошибка отправки уведомления админам о заявке на вывод', error=e)

    # Уведомление в топик, если настроено
    topic_id = settings.REFERRAL_WITHDRAWAL_NOTIFICATIONS_TOPIC_ID
    if (
        topic_id
        and settings.ADMIN_NOTIFICATIONS_CHAT_ID
        and settings.ADMIN_NOTIFICATIONS_ENABLED
        and settings.ADMIN_NOTIFICATIONS_PARTNERS_ENABLED
    ):
        try:
            await callback.bot.send_message(
                chat_id=settings.ADMIN_NOTIFICATIONS_CHAT_ID,
                message_thread_id=topic_id,
                text=admin_text,
                reply_markup=admin_keyboard,
                parse_mode='HTML',
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления в топик о заявке на вывод', error=e)

    # Отвечаем пользователю
    text = texts.t(
        'REFERRAL_WITHDRAWAL_SUCCESS',
        '✅ <b>Заявка #{id} создана!</b>\n\n'
        'Сумма: <b>{amount}</b>\n\n'
        'Ваша заявка будет рассмотрена администрацией. '
        'Мы уведомим вас о результате.',
    ).format(id=request.id, amount=texts.format_price(amount_kopeks))
    text += '\n\n' + texts.t(
        'REFERRAL_WITHDRAWAL_SUCCESS_HELD',
        '🔒 Сумма удержана с баланса до решения. При отказе она вернётся на баланс.',
    )

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')]]
    )

    await edit_or_answer_photo(callback, text, keyboard)
    await callback.answer()


async def cancel_withdrawal_request(callback: types.CallbackQuery, db_user: User, state: FSMContext):
    """Отменяет процесс создания заявки на вывод."""
    await state.clear()
    texts = get_texts(db_user.language)
    await callback.answer(texts.t('CANCELLED', 'Отменено'))

    # Возвращаем в меню партнёрки
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')]]
    )
    await edit_or_answer_photo(callback, texts.t('REFERRAL_WITHDRAWAL_CANCELLED', '❌ Заявка отменена'), keyboard)


def register_handlers(dp: Dispatcher):
    dp.callback_query.register(show_referral_info, F.data == 'menu_referrals')

    dp.callback_query.register(create_invite_message, F.data == 'referral_create_invite')

    dp.callback_query.register(show_referral_qr, F.data == 'referral_show_qr')

    dp.callback_query.register(show_detailed_referral_list, F.data == 'referral_list')

    dp.callback_query.register(show_referral_analytics, F.data == 'referral_analytics')

    async def handle_referral_list_page(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
        page = int(callback.data.split('_')[-1])
        await show_detailed_referral_list(callback, db_user, db, page)

    dp.callback_query.register(handle_referral_list_page, F.data.startswith('referral_list_page_'))

    # Хендлеры вывода реферального баланса
    dp.callback_query.register(show_withdrawal_info, F.data == 'referral_withdrawal')

    dp.callback_query.register(start_withdrawal_request, F.data == 'referral_withdrawal_start')

    dp.callback_query.register(process_withdrawal_amount_callback, F.data.startswith('referral_withdrawal_amount_'))

    dp.callback_query.register(confirm_withdrawal_request, F.data == 'referral_withdrawal_confirm')

    dp.callback_query.register(cancel_withdrawal_request, F.data == 'referral_withdrawal_cancel')

    dp.callback_query.register(ask_revoke_withdrawal_request, F.data.regexp(_REVOKE_ASK_PATTERN))

    dp.callback_query.register(revoke_withdrawal_request, F.data.regexp(_REVOKE_CONFIRM_PATTERN))

    # Обработка текстового ввода суммы
    dp.message.register(process_withdrawal_amount, ReferralWithdrawalStates.waiting_for_amount)

    # Обработка текстового ввода реквизитов
    dp.message.register(process_payment_details, ReferralWithdrawalStates.waiting_for_payment_details)
