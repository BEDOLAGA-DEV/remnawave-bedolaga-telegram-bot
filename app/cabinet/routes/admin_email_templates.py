"""Admin routes for managing email notification templates."""

import asyncio
import re
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import User

from ..dependencies import get_cabinet_db, require_permission
from ..services.email_layout import (
    DEFAULT_EMAIL_LAYOUT,
    EMAIL_LAYOUT_TYPE,
    LAYOUT_CONTEXT_VARS,
    extract_content_fragment,
    layout_is_valid,
    refresh_email_layout_cache,
    render_email_layout,
)
from ..services.email_template_overrides import (
    COMMON_CONTEXT_VARS,
    LEGACY_PLACEHOLDER_ALIASES,
    apply_legacy_aliases,
    build_common_context,
    delete_template_override,
    get_all_overrides,
    get_overrides_for_type,
    save_template_override,
    substitute_context_vars,
)
from ..services.email_templates import EmailNotificationTemplates
from ..services.email_type_switch import can_disable_email_type, is_email_type_enabled, set_email_type_enabled


logger = structlog.get_logger(__name__)

router = APIRouter(prefix='/admin/email-templates', tags=['Admin Email Templates'])


# ============ Template type metadata ============

EDITOR_LANGUAGES = ('ru', 'en', 'zh', 'ua', 'fa')

# Общая обёртка писем — псевдо-тип в том же редакторе. Не NotificationType:
# это не письмо, а каркас, в который встают все письма (см. email_layout).
LAYOUT_TEMPLATE_META: dict[str, Any] = {
    'type': EMAIL_LAYOUT_TYPE,
    'label': {
        'ru': 'Общая обёртка писем',
        'en': 'Email Layout (all emails)',
        'zh': '邮件通用外框（所有邮件）',
        'ua': 'Загальна обгортка листів',
        'fa': 'قالب مشترک ایمیل\u200cها (همه ایمیل\u200cها)',
    },
    'description': {
        'ru': 'Каркас всех писем: шапка, стили, подвал. Тело письма встаёт в {content}. '
        'Если для языка нет своей обёртки, берётся русская; без сохранённой — встроенная.',
        'en': 'The frame of every email: header, styles, footer. The email body goes into {content}. '
        'Languages without their own layout use the Russian one; without any saved layout the built-in is used.',
        'zh': '所有邮件的外框：页眉、样式、页脚。邮件正文放入 {content}。'
        '没有自己外框的语言使用俄语外框；未保存任何外框时使用内置外框。',
        'ua': 'Каркас усіх листів: шапка, стилі, підвал. Тіло листа стає у {content}. '
        'Якщо для мови немає своєї обгортки, береться російська; без збереженої — вбудована.',
        'fa': 'ساختار همه ایمیل\u200cها: سربرگ، سبک\u200cها و پاورقی. محتوای ایمیل در {content} قرار می\u200cگیرد. زبان\u200cهای بدون قالب اختصاصی از قالب روسی استفاده می\u200cکنند؛ اگر هیچ قالبی ذخیره نشده باشد، قالب داخلی به کار می\u200cرود.',
    },
    'context_vars': LAYOUT_CONTEXT_VARS,
}

_WEBHOOK_DESCRIPTION = {
    'ru': 'Уведомление Remnawave: {subject}',
    'en': 'Remnawave notification: {subject}',
    'zh': 'Remnawave 通知：{subject}',
    'ua': 'Сповіщення Remnawave: {subject}',
    'fa': 'اعلان Remnawave: {subject}',
}
_WEBHOOK_SAMPLE_DEVICE = 'iPhone 15'


def _webhook_uses_device(kind: str) -> bool:
    copy = EmailNotificationTemplates.WEBHOOK_EMAIL_COPY[kind]
    return any('{device}' in copy[lang][1] for lang in EDITOR_LANGUAGES)


def _webhook_template_types() -> list[dict[str, Any]]:
    """Записи редактора для WEBHOOK_* писем.

    Собираются из тех же текстов, что и сами письма (WEBHOOK_EMAIL_KINDS +
    WEBHOOK_EMAIL_COPY): рукописный список рядом с реестром шаблонов отставал,
    и 14 уведомлений уходили со стандартным шаблоном без возможности его
    поменять. Новый вебхук-тип попадает в редактор сам.
    """
    copy = EmailNotificationTemplates.WEBHOOK_EMAIL_COPY
    return [
        {
            'type': type_value,
            'label': {lang: copy[kind][lang][0] for lang in EDITOR_LANGUAGES},
            'description': {
                lang: _WEBHOOK_DESCRIPTION[lang].format(subject=copy[kind][lang][0]) for lang in EDITOR_LANGUAGES
            },
            'context_vars': ['device'] if _webhook_uses_device(kind) else [],
        }
        for type_value, kind in EmailNotificationTemplates.WEBHOOK_EMAIL_KINDS.items()
    ]


def _webhook_sample_contexts() -> dict[str, dict[str, Any]]:
    return {
        type_value: ({'device': _WEBHOOK_SAMPLE_DEVICE} if _webhook_uses_device(kind) else {})
        for type_value, kind in EmailNotificationTemplates.WEBHOOK_EMAIL_KINDS.items()
    }


TEMPLATE_TYPES = [
    {
        'type': 'raffle_notification',
        'label': {
            'ru': 'Уведомление розыгрыша',
            'en': 'Raffle notification',
            'zh': '抽奖通知',
            'ua': 'Сповіщення розіграшу',
            'fa': 'اعلان قرعه‌کشی',
        },
        'description': {
            'ru': 'Начисление билетов, напоминания об эфире, номера, аннулирование. Текст задаётся в правиле розыгрыша',
            'en': 'Tickets accrued, draw reminders, numbers, annulment. The text comes from the raffle rule',
            'zh': '抽奖券发放、直播提醒、号码、作废。文本来自抽奖规则',
            'ua': 'Нарахування квитків, нагадування про ефір, номери, анулювання. Текст задається в правилі розіграшу',
            'fa': 'صدور بلیت، یادآوری پخش، شماره‌ها، ابطال. متن از قانون قرعه‌کشی می‌آید',
        },
        'context_vars': ['raffle_title', 'message_text'],
    },
    {
        'type': 'promo_group_auto_assigned',
        'label': {
            'ru': 'Назначена промогруппа',
            'en': 'Promo group assigned',
            'zh': '已分配促销组',
            'ua': 'Призначено промогрупу',
            'fa': 'گروه تبلیغاتی تعیین شد',
        },
        'description': {
            'ru': 'Промогруппа назначена автоматически за сумму трат — какие скидки теперь действуют',
            'en': 'A promo group was assigned automatically for total spending — which discounts now apply',
            'zh': '根据消费总额自动分配了促销组——现在适用哪些折扣',
            'ua': 'Промогрупу призначено автоматично за суму витрат — які знижки тепер діють',
            'fa': 'گروه تبلیغاتی بر اساس مجموع هزینه\u200cها به\u200cطور خودکار تعیین شد؛ تخفیف\u200cهای فعلی را نشان می\u200cدهد',
        },
        'context_vars': [
            'group_name',
            'total_spent',
            'period_discounts',
            'server_discount',
            'traffic_discount',
            'device_discount',
        ],
    },
    {
        'type': 'grace_access_granted',
        'label': {
            'ru': 'Grace-доступ выдан',
            'en': 'Grace access granted',
            'zh': '已发放宽限访问',
            'ua': 'Grace-доступ надано',
            'fa': 'دسترسی مهلت اضافی داده شد',
        },
        'description': {
            'ru': 'Подписка закончилась, но на время оставлен доступ к тому, что назвал оператор ({allowed})',
            'en': 'The subscription ended, but access to what the operator named ({allowed}) is kept for a while',
            'zh': '订阅已到期，但暂时保留对运营者指定内容（{allowed}）的访问',
            'ua': 'Підписка закінчилась, але на час залишено доступ до того, що назвав оператор ({allowed})',
            'fa': 'اشتراک پایان یافته، اما دسترسی به موارد مشخص\u200cشده توسط مدیر ({allowed}) برای مدتی حفظ می\u200cشود',
        },
        'context_vars': ['allowed', 'hours', 'traffic_gb', 'until', 'reason', 'tariff_name'],
    },
    {
        'type': 'grace_access_ended',
        'label': {
            'ru': 'Grace-доступ закончился',
            'en': 'Grace access ended',
            'zh': '宽限访问已结束',
            'ua': 'Grace-доступ закінчився',
            'fa': 'دسترسی مهلت اضافی پایان یافت',
        },
        'description': {
            'ru': 'Временный доступ закрыт: подписку так и не продлили',
            'en': 'Temporary access is closed: the subscription was never renewed',
            'zh': '临时访问已关闭：订阅一直未续订',
            'ua': 'Тимчасовий доступ закрито: підписку так і не продовжили',
            'fa': 'دسترسی موقت بسته شد؛ اشتراک تمدید نشد',
        },
        'context_vars': ['allowed', 'hours', 'traffic_gb', 'until', 'reason', 'tariff_name'],
    },
    {
        'type': 'balance_topup',
        'label': {
            'ru': 'Пополнение баланса',
            'en': 'Balance Top-up',
            'zh': '余额充值',
            'ua': 'Поповнення балансу',
            'fa': 'افزایش موجودی',
        },
        'description': {
            'ru': 'Уведомление о пополнении баланса',
            'en': 'Balance top-up notification',
            'zh': '余额充值通知',
            'ua': 'Сповіщення про поповнення балансу',
            'fa': 'اعلان افزایش موجودی',
        },
        'context_vars': ['formatted_amount', 'formatted_balance', 'amount_rubles', 'new_balance_rubles'],
    },
    {
        'type': 'balance_change',
        'label': {
            'ru': 'Изменение баланса',
            'en': 'Balance Change',
            'zh': '余额变动',
            'ua': 'Зміна балансу',
            'fa': 'تغییر موجودی',
        },
        'description': {
            'ru': 'Уведомление об изменении баланса',
            'en': 'Balance change notification',
            'zh': '余额变动通知',
            'ua': 'Сповіщення про зміну балансу',
            'fa': 'اعلان تغییر موجودی',
        },
        'context_vars': ['formatted_amount', 'formatted_balance', 'amount_rubles', 'new_balance_rubles'],
    },
    {
        'type': 'subscription_expiring',
        'label': {
            'ru': 'Подписка истекает',
            'en': 'Subscription Expiring',
            'zh': '订阅即将到期',
            'ua': 'Підписка закінчується',
            'fa': 'اشتراک رو به انقضا',
        },
        'description': {
            'ru': 'Предупреждение об истечении подписки',
            'en': 'Subscription expiring warning',
            'zh': '订阅即将到期警告',
            'ua': 'Попередження про закінчення підписки',
            'fa': 'هشدار نزدیک بودن انقضای اشتراک',
        },
        'context_vars': ['days_left', 'expires_at'],
    },
    {
        'type': 'subscription_expired',
        'label': {
            'ru': 'Подписка истекла',
            'en': 'Subscription Expired',
            'zh': '订阅已到期',
            'ua': 'Підписка закінчилась',
            'fa': 'اشتراک منقضی\u200cشده',
        },
        'description': {
            'ru': 'Уведомление об истечении подписки',
            'en': 'Subscription expired notification',
            'zh': '订阅已到期通知',
            'ua': 'Сповіщення про закінчення підписки',
            'fa': 'اعلان انقضای اشتراک',
        },
        'context_vars': [],
    },
    {
        'type': 'subscription_renewed',
        'label': {
            'ru': 'Подписка продлена',
            'en': 'Subscription Renewed',
            'zh': '订阅已续期',
            'ua': 'Підписка продовжена',
            'fa': 'اشتراک تمدیدشده',
        },
        'description': {
            'ru': 'Уведомление о продлении подписки',
            'en': 'Subscription renewed notification',
            'zh': '订阅已续期通知',
            'ua': 'Сповіщення про продовження підписки',
            'fa': 'اعلان تمدید اشتراک',
        },
        'context_vars': ['new_expires_at', 'tariff_name', 'traffic_limit_gb', 'device_limit'],
    },
    {
        'type': 'subscription_activated',
        'label': {
            'ru': 'Подписка активирована',
            'en': 'Subscription Activated',
            'zh': '订阅已激活',
            'ua': 'Підписка активована',
            'fa': 'اشتراک فعال\u200cشده',
        },
        'description': {
            'ru': 'Уведомление об активации подписки',
            'en': 'Subscription activated notification',
            'zh': '订阅已激活通知',
            'ua': 'Сповіщення про активацію підписки',
            'fa': 'اعلان فعال\u200cسازی اشتراک',
        },
        'context_vars': ['expires_at', 'tariff_name', 'traffic_limit_gb', 'device_limit'],
    },
    {
        'type': 'winback_expired_1d',
        'label': {
            'ru': 'Подписка закончилась (возврат, 1 день)',
            'en': 'Subscription Ended (Win-back, Day 1)',
            'zh': '订阅已结束（挽回，第 1 天）',
            'ua': 'Підписка закінчилася (повернення, 1 день)',
            'fa': 'پایان اشتراک (بازگشت کاربر، روز اول)',
        },
        'description': {
            'ru': 'Письмо через день после окончания подписки',
            'en': 'Sent one day after the subscription ended',
            'zh': '订阅结束一天后发送',
            'ua': 'Лист через день після закінчення підписки',
            'fa': 'یک روز پس از پایان اشتراک ارسال می\u200cشود',
        },
        'context_vars': ['end_date'],
    },
    {
        'type': 'winback_discount',
        'label': {
            'ru': 'Скидка на продление (возврат)',
            'en': 'Renewal Discount (Win-back)',
            'zh': '续订折扣（挽回）',
            'ua': 'Знижка на продовження (повернення)',
            'fa': 'تخفیف تمدید (بازگشت کاربر)',
        },
        'description': {
            'ru': 'Персональная скидка на продление после окончания подписки',
            'en': 'Personal renewal discount after the subscription ended',
            'zh': '订阅结束后的个人续订折扣',
            'ua': 'Персональна знижка на продовження після закінчення підписки',
            'fa': 'تخفیف ویژه تمدید پس از پایان اشتراک',
        },
        'context_vars': ['percent', 'expires_at'],
    },
    {
        'type': 'winback_trial_ending',
        'label': {
            'ru': 'Пробная подписка скоро закончится',
            'en': 'Trial Ending Soon',
            'zh': '试用即将结束',
            'ua': 'Пробна підписка скоро закінчиться',
            'fa': 'دوره آزمایشی رو به پایان',
        },
        'description': {
            'ru': 'Напоминание за 2 часа до окончания тестовой подписки',
            'en': 'Reminder 2 hours before the trial ends',
            'zh': '试用结束前 2 小时提醒',
            'ua': 'Нагадування за 2 години до кінця тестової підписки',
            'fa': 'یادآوری دو ساعت پیش از پایان دوره آزمایشی',
        },
        'context_vars': [],
    },
    {
        'type': 'autopay_success',
        'label': {
            'ru': 'Автоплатёж успешен',
            'en': 'Autopay Success',
            'zh': '自动续费成功',
            'ua': 'Автоплатіж успішний',
            'fa': 'تمدید خودکار موفق',
        },
        'description': {
            'ru': 'Уведомление об успешном автоплатеже',
            'en': 'Autopay success notification',
            'zh': '自动续费成功通知',
            'ua': 'Сповіщення про успішний автоплатіж',
            'fa': 'اعلان موفقیت تمدید خودکار',
        },
        'context_vars': ['formatted_amount', 'amount_rubles', 'new_expires_at'],
    },
    {
        'type': 'autopay_failed',
        'label': {
            'ru': 'Автоплатёж не удался',
            'en': 'Autopay Failed',
            'zh': '自动续费失败',
            'ua': 'Автоплатіж не вдався',
            'fa': 'تمدید خودکار ناموفق',
        },
        'description': {
            'ru': 'Уведомление о неудачном автоплатеже',
            'en': 'Autopay failed notification',
            'zh': '自动续费失败通知',
            'ua': 'Сповіщення про невдалий автоплатіж',
            'fa': 'اعلان ناموفق بودن تمدید خودکار',
        },
        'context_vars': ['reason'],
    },
    {
        'type': 'autopay_insufficient_funds',
        'label': {
            'ru': 'Недостаточно средств (автоплатёж)',
            'en': 'Insufficient Funds (Autopay)',
            'zh': '余额不足（自动续费）',
            'ua': 'Недостатньо коштів (автоплатіж)',
            'fa': 'موجودی ناکافی (تمدید خودکار)',
        },
        'description': {
            'ru': 'Уведомление о нехватке средств для автоплатежа',
            'en': 'Insufficient funds for autopay notification',
            'zh': '自动续费余额不足通知',
            'ua': 'Сповіщення про нестачу коштів для автоплатежу',
            'fa': 'اعلان کافی نبودن موجودی برای تمدید خودکار',
        },
        'context_vars': ['required_amount', 'current_balance'],
    },
    {
        'type': 'daily_debit',
        'label': {
            'ru': 'Суточное списание',
            'en': 'Daily Debit',
            'zh': '每日扣费',
            'ua': 'Добове списання',
            'fa': 'برداشت روزانه',
        },
        'description': {
            'ru': 'Уведомление о суточном списании',
            'en': 'Daily debit notification',
            'zh': '每日扣费通知',
            'ua': 'Сповіщення про добове списання',
            'fa': 'اعلان برداشت روزانه',
        },
        'context_vars': ['formatted_amount', 'formatted_balance', 'amount_rubles', 'new_balance_rubles'],
    },
    {
        'type': 'daily_insufficient_funds',
        'label': {
            'ru': 'Недостаточно средств (суточное)',
            'en': 'Insufficient Funds (Daily)',
            'zh': '余额不足（每日）',
            'ua': 'Недостатньо коштів (добове)',
            'fa': 'موجودی ناکافی (روزانه)',
        },
        'description': {
            'ru': 'Уведомление о нехватке средств для суточного списания',
            'en': 'Insufficient funds for daily debit',
            'zh': '每日扣费余额不足通知',
            'ua': 'Сповіщення про нестачу коштів для добового списання',
            'fa': 'موجودی ناکافی برای برداشت روزانه',
        },
        'context_vars': ['required_amount', 'current_balance'],
    },
    {
        'type': 'ban_notification',
        'label': {
            'ru': 'Блокировка аккаунта',
            'en': 'Account Banned',
            'zh': '账户被封禁',
            'ua': 'Блокування акаунту',
            'fa': 'حساب مسدودشده',
        },
        'description': {
            'ru': 'Уведомление о блокировке аккаунта',
            'en': 'Account banned notification',
            'zh': '账户被封禁通知',
            'ua': 'Сповіщення про блокування акаунту',
            'fa': 'اعلان مسدود شدن حساب',
        },
        'context_vars': ['reason'],
    },
    {
        'type': 'unban_notification',
        'label': {
            'ru': 'Разблокировка аккаунта',
            'en': 'Account Unbanned',
            'zh': '账户已解封',
            'ua': 'Розблокування акаунту',
            'fa': 'رفع مسدودیت حساب',
        },
        'description': {
            'ru': 'Уведомление о разблокировке аккаунта',
            'en': 'Account unbanned notification',
            'zh': '账户已解封通知',
            'ua': 'Сповіщення про розблокування акаунту',
            'fa': 'اعلان رفع مسدودیت حساب',
        },
        'context_vars': [],
    },
    {
        'type': 'warning_notification',
        'label': {
            'ru': 'Предупреждение',
            'en': 'Warning',
            'zh': '警告',
            'ua': 'Попередження',
            'fa': 'هشدار',
        },
        'description': {
            'ru': 'Предупреждение пользователю',
            'en': 'Warning notification',
            'zh': '警告通知',
            'ua': 'Попередження користувачу',
            'fa': 'اعلان هشدار',
        },
        'context_vars': ['message'],
    },
    {
        'type': 'referral_bonus',
        'label': {
            'ru': 'Реферальный бонус',
            'en': 'Referral Bonus',
            'zh': '推荐奖励',
            'ua': 'Реферальний бонус',
            'fa': 'پاداش معرفی',
        },
        'description': {
            'ru': 'Уведомление о начислении реферального бонуса',
            'en': 'Referral bonus notification',
            'zh': '推荐奖励通知',
            'ua': 'Сповіщення про нарахування реферального бонусу',
            'fa': 'اعلان پاداش معرفی',
        },
        'context_vars': [
            'formatted_bonus',
            'bonus_rubles',
            'referral_name',
            # formatted_reward описывает награду целиком: деньги, дни или и то и другое.
            'formatted_reward',
            'bonus_days',
            'tariff_name',
            'level',
        ],
    },
    {
        'type': 'referral_registered',
        'label': {
            'ru': 'Новый реферал',
            'en': 'New Referral',
            'zh': '新推荐用户',
            'ua': 'Новий реферал',
            'fa': 'معرفی جدید',
        },
        'description': {
            'ru': 'Уведомление о регистрации реферала',
            'en': 'New referral registered notification',
            'zh': '新推荐用户注册通知',
            'ua': 'Сповіщення про реєстрацію реферала',
            'fa': 'اعلان ثبت\u200cنام کاربر معرفی\u200cشده جدید',
        },
        'context_vars': ['referral_name'],
    },
    {
        'type': 'referral_welcome',
        'label': {
            'ru': 'Приветствие приглашённого',
            'en': 'Referral Welcome',
            'zh': '推荐用户欢迎',
            'ua': 'Привітання запрошеного',
            'fa': 'خوش\u200cآمدگویی معرفی',
        },
        'description': {
            'ru': 'Письмо новому пользователю, зарегистрировавшемуся по реферальной ссылке',
            'en': 'Welcome email to a user who signed up via a referral link',
            'zh': '通过推荐链接注册的新用户的欢迎邮件',
            'ua': 'Лист новому користувачу, який зареєструвався за реферальним посиланням',
            'fa': 'ایمیل خوش\u200cآمدگویی به کاربری که با پیوند معرفی ثبت\u200cنام کرده است',
        },
        'context_vars': ['referrer_name', 'bonus_promise'],
    },
    {
        'type': 'traffic_reset',
        'label': {
            'ru': 'Сброс трафика',
            'en': 'Traffic Reset',
            'zh': '流量重置',
            'ua': 'Скидання трафіку',
            'fa': 'بازنشانی ترافیک',
        },
        'description': {
            'ru': 'Уведомление о сбросе трафика',
            'en': 'Traffic reset notification',
            'zh': '流量重置通知',
            'ua': 'Сповіщення про скидання трафіку',
            'fa': 'اعلان بازنشانی ترافیک',
        },
        'context_vars': ['reset_gb', 'current_limit_gb'],
    },
    {
        'type': 'payment_received',
        'label': {
            'ru': 'Платёж получен',
            'en': 'Payment Received',
            'zh': '收到付款',
            'ua': 'Платіж отримано',
            'fa': 'دریافت پرداخت',
        },
        'description': {
            'ru': 'Уведомление о получении платежа',
            'en': 'Payment received notification',
            'zh': '收到付款通知',
            'ua': 'Сповіщення про отримання платежу',
            'fa': 'اعلان دریافت پرداخت',
        },
        'context_vars': ['formatted_amount', 'payment_method'],
    },
    {
        'type': 'ticket_reply',
        'label': {
            'ru': 'Ответ поддержки',
            'en': 'Support Reply',
            'zh': '工单回复',
            'ua': 'Відповідь підтримки',
            'fa': 'پاسخ پشتیبانی',
        },
        'description': {
            'ru': 'Ответ поддержки в тикете — уходит юзерам без Telegram',
            'en': 'Support reply in a ticket — sent to users without Telegram',
            'zh': '工单中的支持回复 — 发送给没有 Telegram 的用户',
            'ua': 'Відповідь підтримки в тікеті — надходить юзерам без Telegram',
            'fa': 'پاسخ پشتیبانی در تیکت؛ برای کاربران بدون تلگرام ارسال می\u200cشود',
        },
        'context_vars': ['ticket_id', 'reply_preview'],
    },
    {
        'type': 'email_verification',
        'label': {
            'ru': 'Подтверждение email',
            'en': 'Email Verification',
            'zh': '邮箱验证',
            'ua': 'Підтвердження email',
            'fa': 'تأیید ایمیل',
        },
        'description': {
            'ru': 'Письмо для подтверждения email адреса при регистрации',
            'en': 'Email address verification letter sent during registration',
            'zh': '注册时发送的邮箱验证邮件',
            'ua': 'Лист для підтвердження email адреси при реєстрації',
            'fa': 'ایمیل تأیید آدرس که هنگام ثبت\u200cنام ارسال می\u200cشود',
        },
        'context_vars': ['username', 'verification_url', 'expire_hours'],
    },
    {
        'type': 'password_reset',
        'label': {
            'ru': 'Сброс пароля',
            'en': 'Password Reset',
            'zh': '重置密码',
            'ua': 'Скидання пароля',
            'fa': 'بازنشانی رمز عبور',
        },
        'description': {
            'ru': 'Письмо для сброса пароля',
            'en': 'Password reset email',
            'zh': '密码重置邮件',
            'ua': 'Лист для скидання пароля',
            'fa': 'ایمیل بازنشانی رمز عبور',
        },
        'context_vars': ['username', 'reset_url', 'expire_hours'],
    },
    {
        'type': 'email_change_code',
        'label': {
            'ru': 'Код смены email',
            'en': 'Email Change Code',
            'zh': '邮箱更换验证码',
            'ua': 'Код зміни email',
            'fa': 'کد تغییر ایمیل',
        },
        'description': {
            'ru': 'Письмо с кодом подтверждения для смены email адреса',
            'en': 'Email with a confirmation code for changing the email address',
            'zh': '包含更换邮箱确认码的邮件',
            'ua': 'Лист з кодом підтвердження для зміни email адреси',
            'fa': 'ایمیل حاوی کد تأیید برای تغییر آدرس ایمیل',
        },
        'context_vars': ['username', 'code', 'expire_minutes'],
    },
    {
        'type': 'partner_application_approved',
        'label': {
            'ru': 'Партнёрство одобрено',
            'en': 'Partner Application Approved',
            'zh': '合作伙伴申请已批准',
            'ua': 'Партнерство схвалено',
            'fa': 'تأیید درخواست همکاری',
        },
        'description': {
            'ru': 'Уведомление об одобрении заявки на партнёрство',
            'en': 'Partner application approved notification',
            'zh': '合作伙伴申请获批通知',
            'ua': 'Сповіщення про схвалення заявки на партнерство',
            'fa': 'اعلان تأیید درخواست همکاری',
        },
        'context_vars': ['commission_percent', 'comment'],
    },
    {
        'type': 'partner_application_rejected',
        'label': {
            'ru': 'Партнёрство отклонено',
            'en': 'Partner Application Rejected',
            'zh': '合作伙伴申请被拒绝',
            'ua': 'Партнерство відхилено',
            'fa': 'رد درخواست همکاری',
        },
        'description': {
            'ru': 'Уведомление об отклонении заявки на партнёрство',
            'en': 'Partner application rejected notification',
            'zh': '合作伙伴申请被拒通知',
            'ua': 'Сповіщення про відхилення заявки на партнерство',
            'fa': 'اعلان رد درخواست همکاری',
        },
        'context_vars': ['comment'],
    },
    {
        'type': 'withdrawal_approved',
        'label': {
            'ru': 'Вывод средств одобрен',
            'en': 'Withdrawal Approved',
            'zh': '提现已批准',
            'ua': 'Виведення коштів схвалено',
            'fa': 'تأیید برداشت',
        },
        'description': {
            'ru': 'Уведомление об одобрении запроса на вывод средств',
            'en': 'Withdrawal request approved notification',
            'zh': '提现请求获批通知',
            'ua': 'Сповіщення про схвалення запиту на виведення коштів',
            'fa': 'اعلان تأیید درخواست برداشت',
        },
        'context_vars': ['formatted_amount', 'amount_rubles', 'comment'],
    },
    {
        'type': 'withdrawal_rejected',
        'label': {
            'ru': 'Вывод средств отклонён',
            'en': 'Withdrawal Rejected',
            'zh': '提现被拒绝',
            'ua': 'Виведення коштів відхилено',
            'fa': 'رد برداشت',
        },
        'description': {
            'ru': 'Уведомление об отклонении запроса на вывод средств',
            'en': 'Withdrawal request rejected notification',
            'zh': '提现请求被拒通知',
            'ua': 'Сповіщення про відхилення запиту на виведення коштів',
            'fa': 'اعلان رد درخواست برداشت',
        },
        'context_vars': ['formatted_amount', 'amount_rubles', 'comment'],
    },
    {
        'type': 'guest_subscription_delivered',
        'label': {
            'ru': 'Быстрая покупка: подписка доставлена',
            'en': 'Quick Purchase: Subscription Delivered',
            'zh': '快捷购买：订阅已交付',
            'ua': 'Швидка покупка: підписка доставлена',
            'fa': 'خرید سریع: تحویل اشتراک',
        },
        'description': {
            'ru': 'Письмо покупателю после успешной оплаты через лендинг',
            'en': 'Email to buyer after successful landing page payment',
            'zh': '通过落地页成功付款后发送给买家的邮件',
            'ua': 'Лист покупцю після успішної оплати через лендінг',
            'fa': 'ایمیل خریدار پس از پرداخت موفق در صفحه فروش',
        },
        'context_vars': ['tariff_name', 'period_days', 'cabinet_url', 'cabinet_email', 'cabinet_password'],
    },
    {
        'type': 'guest_activation_required',
        'label': {
            'ru': 'Быстрая покупка: требуется активация',
            'en': 'Quick Purchase: Activation Required',
            'zh': '快捷购买：需要激活',
            'ua': 'Швидка покупка: потрібна активація',
            'fa': 'خرید سریع: نیاز به فعال\u200cسازی',
        },
        'description': {
            'ru': 'Письмо когда у покупателя уже есть активная подписка',
            'en': 'Email when buyer already has an active subscription',
            'zh': '买家已有活跃订阅时发送的邮件',
            'ua': 'Лист коли у покупця вже є активна підписка',
            'fa': 'ایمیل زمانی که خریدار از قبل اشتراک فعال دارد',
        },
        'context_vars': ['tariff_name', 'period_days', 'success_page_url', 'gift_message', 'is_gift'],
    },
    {
        'type': 'guest_gift_received',
        'label': {
            'ru': 'Быстрая покупка: подарок получен',
            'en': 'Quick Purchase: Gift Received',
            'zh': '快捷购买：收到礼物',
            'ua': 'Швидка покупка: подарунок отримано',
            'fa': 'خرید سریع: دریافت هدیه',
        },
        'description': {
            'ru': 'Письмо получателю подарочной подписки',
            'en': 'Email to gift subscription recipient',
            'zh': '发送给礼物订阅接收者的邮件',
            'ua': 'Лист отримувачу подарункової підписки',
            'fa': 'ایمیل گیرنده اشتراک هدیه',
        },
        'context_vars': [
            'tariff_name',
            'period_days',
            'cabinet_url',
            'gift_message',
            'cabinet_email',
            'cabinet_password',
        ],
    },
    {
        'type': 'guest_cabinet_credentials',
        'label': {
            'ru': 'Быстрая покупка: данные для входа',
            'en': 'Quick Purchase: Login Credentials',
            'zh': '快捷购买：登录凭据',
            'ua': 'Швидка покупка: дані для входу',
            'fa': 'خرید سریع: اطلاعات ورود',
        },
        'description': {
            'ru': 'Письмо с логином и паролем для личного кабинета',
            'en': 'Email with login credentials for the cabinet',
            'zh': '包含个人中心登录信息的邮件',
            'ua': 'Лист з логіном та паролем для особистого кабінету',
            'fa': 'ایمیل حاوی اطلاعات ورود به پنل کاربری',
        },
        'context_vars': ['tariff_name', 'period_days', 'cabinet_url', 'cabinet_email', 'cabinet_password'],
    },
    {
        'type': 'promo_offer',
        'label': {
            'ru': 'Персональное предложение',
            'en': 'Personal Offer',
            'zh': '专属优惠',
            'ua': 'Персональна пропозиція',
            'fa': 'پیشنهاد ویژه',
        },
        'description': {
            'ru': 'Промо-предложение, отправленное пользователю из админки',
            'en': 'Promo offer sent to the user from the admin panel',
            'zh': '从管理面板发送给用户的促销优惠',
            'ua': 'Промопропозиція, надіслана користувачу з адмінки',
            'fa': 'پیشنهاد تبلیغاتی ارسال\u200cشده به کاربر از پنل مدیریت',
        },
        'context_vars': ['message_html', 'valid_hours', 'discount_percent'],
    },
    {
        'type': 'nalogo_receipt',
        'label': {
            'ru': 'Чек NaloGO по платежу',
            'en': 'NaloGO Payment Receipt',
            'zh': 'NaloGO 付款收据',
            'ua': 'Чек NaloGO за платежем',
            'fa': 'رسید پرداخت NaloGO',
        },
        'description': {
            'ru': 'Чек из сервиса «Мой налог» после оплаты: файл во вложении, ссылка в тексте',
            'en': 'Receipt from the “Moy Nalog” service after a payment: file attached, link in the text',
            'zh': '付款后来自“Мой налог”服务的收据：附件文件，正文含链接',
            'ua': 'Чек із сервісу «Мой налог» після оплати: файл у вкладенні, посилання в тексті',
            'fa': 'رسید سامانه «Мой налог» پس از پرداخت: فایل پیوست و پیوند در متن',
        },
        'context_vars': ['amount', 'receipt_url'],
    },
    {
        'type': 'guest_gift_link_buyer',
        'label': {
            'ru': 'Ссылка на подарок покупателю',
            'en': 'Gift Link for the Buyer',
            'zh': '发给购买者的礼物链接',
            'ua': 'Посилання на подарунок покупцю',
            'fa': 'پیوند هدیه برای خریدار',
        },
        'description': {
            'ru': 'Письмо покупателю подарка со ссылкой на активацию, чтобы переслать получателю',
            'en': 'Sent to the gift buyer with the claim link to forward to the recipient',
            'zh': '发送给礼物购买者，附带可转发给接收者的领取链接',
            'ua': 'Лист покупцю подарунка з посиланням на активацію, щоб переслати отримувачу',
            'fa': 'برای خریدار هدیه ارسال می\u200cشود تا پیوند دریافت هدیه را به گیرنده بدهد',
        },
        'context_vars': ['claim_url', 'tariff_name', 'period_days'],
    },
    *_webhook_template_types(),
]

# Плейсхолдеры, без которых письмо бесполезно: шаблон без них редактор не
# сохраняет (раньше бот молча подменял такой override стандартным письмом).
REQUIRED_PLACEHOLDERS: dict[str, list[str]] = {
    'email_verification': ['verification_url'],
    'password_reset': ['reset_url'],
    'email_change_code': ['code'],
    'guest_cabinet_credentials': ['cabinet_email', 'cabinet_password'],
}


_PLACEHOLDER_RE = re.compile(r'\{([a-z_]+)\}')


def _unknown_placeholders(notification_type: str, subject: str, body_html: str) -> list[str]:
    """Плейсхолдеры, которых бот не подставит: опечатка ушла бы в письмо литералом."""
    type_meta = _get_type_meta(notification_type) or {}
    known = set(type_meta.get('context_vars', [])) | set(COMMON_CONTEXT_VARS) | set(LEGACY_PLACEHOLDER_ALIASES)
    if notification_type == EMAIL_LAYOUT_TYPE:
        known |= set(LAYOUT_CONTEXT_VARS)
    used = set(_PLACEHOLDER_RE.findall(subject)) | set(_PLACEHOLDER_RE.findall(body_html))
    return sorted(used - known)


def _missing_required_placeholders(notification_type: str, subject: str, body_html: str) -> list[str]:
    return [
        var
        for var in REQUIRED_PLACEHOLDERS.get(notification_type, [])
        if f'{{{var}}}' not in body_html and f'{{{var}}}' not in subject
    ]


# Список редактора: обёртка первой, дальше типы писем.
EDITOR_TEMPLATE_TYPES: list[dict[str, Any]] = [LAYOUT_TEMPLATE_META, *TEMPLATE_TYPES]

# Пример письма для превью обёртки — без плейсхолдеров, чтобы превью показывало
# ровно этот фрагмент внутри каркаса.
SAMPLE_LAYOUT_CONTENT = (
    '<h2>Пример письма</h2>'
    '<div class="highlight"><p>Здесь будет текст уведомления — тема и содержимое зависят от типа письма.</p></div>'
    '<p style="text-align: center;"><a href="#" class="button">Открыть личный кабинет</a></p>'
)

SAMPLE_CONTEXTS: dict[str, dict[str, Any]] = {
    'raffle_notification': {
        'raffle_title': 'Новогодний розыгрыш',
        'message_text': 'Вам начислено 3 билета. Эфир 31.12 в 20:00.',
    },
    'promo_group_auto_assigned': {
        'group_name': 'Продвинутый',
        'total_spent': '5 000 ₽',
        'period_discounts': '90 дней — 10%, 180 дней — 15%',
        'server_discount': 10,
        'traffic_discount': 5,
        'device_discount': 0,
    },
    'grace_access_granted': {
        'allowed': 'Telegram и личный кабинет',
        'hours': 72,
        'traffic_gb': '1',
        'until': '17.09.2026 12:00',
        'reason': 'expired',
        'tariff_name': 'Стартовый',
    },
    'grace_access_ended': {
        'allowed': 'Telegram и личный кабинет',
        'hours': 72,
        'traffic_gb': '1',
        'until': '17.09.2026 12:00',
        'reason': 'expired',
        'tariff_name': 'Стартовый',
    },
    EMAIL_LAYOUT_TYPE: {'content': SAMPLE_LAYOUT_CONTENT},
    'balance_topup': {
        'formatted_amount': '500.00 ₽',
        'formatted_balance': '1500.00 ₽',
        'amount_rubles': 500,
        'new_balance_rubles': 1500,
    },
    'balance_change': {
        'formatted_amount': '-200.00 ₽',
        'formatted_balance': '1300.00 ₽',
        'amount_rubles': -200,
        'new_balance_rubles': 1300,
    },
    # Sample dates rendered via format_email_datetime — preview shows
    # what the user actually receives, not raw ISO. If admin changes
    # EMAIL_DATE_FORMAT, these samples auto-adjust on next render.
    'subscription_expiring': {'days_left': 3, 'expires_at': '30.01.2026, 23:59'},
    'subscription_expired': {},
    'subscription_renewed': {
        'new_expires_at': '28.02.2026, 23:59',
        'tariff_name': 'Premium',
        'traffic_limit_gb': 100,
        'device_limit': 3,
    },
    'subscription_activated': {
        'expires_at': '28.02.2026, 23:59',
        'tariff_name': 'Premium',
        'traffic_limit_gb': 100,
        'device_limit': 3,
    },
    'autopay_success': {'formatted_amount': '300.00 ₽', 'amount_rubles': 300, 'new_expires_at': '28.02.2026, 23:59'},
    'autopay_failed': {'reason': 'Card declined'},
    'autopay_insufficient_funds': {'required_amount': '300.00 ₽', 'current_balance': '50.00 ₽'},
    'daily_debit': {
        'formatted_amount': '10.00 ₽',
        'formatted_balance': '490.00 ₽',
        'amount_rubles': 10,
        'new_balance_rubles': 490,
    },
    'daily_insufficient_funds': {'required_amount': '10.00 ₽', 'current_balance': '5.00 ₽'},
    'ban_notification': {'reason': 'Violation of terms of service'},
    'unban_notification': {},
    'warning_notification': {'message': 'Please review our terms of service'},
    'referral_bonus': {
        'formatted_bonus': '100.00 ₽',
        'bonus_rubles': 100,
        'referral_name': 'John',
        # Награда может прийти днями подписки: без этих переменных превью
        # шаблона с днями рендерится пустым, и админ отправит в прод сломанный текст.
        'formatted_reward': '100.00 ₽',
        'bonus_days': 7,
        'tariff_name': 'Pro',
        'level': 2,
    },
    'referral_registered': {'referral_name': 'John'},
    'referral_welcome': {'referrer_name': 'John', 'bonus_promise': '100.00 ₽ при первом пополнении от 500.00 ₽'},
    'traffic_reset': {'reset_gb': 50, 'current_limit_gb': 100},
    'payment_received': {'formatted_amount': '500.00 ₽', 'amount_rubles': 500, 'payment_method': 'YooKassa'},
    'ticket_reply': {
        'ticket_id': 42,
        'reply_preview': 'Проверьте настройки подключения',
        'has_photo': False,
        'has_attachment': False,
    },
    'email_verification': {
        'username': 'John',
        'verification_url': 'https://example.com/verify?token=abc123',
        'expire_hours': 24,
    },
    'password_reset': {'username': 'John', 'reset_url': 'https://example.com/reset?token=abc123', 'expire_hours': 1},
    'email_change_code': {'username': 'John', 'code': '123456', 'expire_minutes': 10},
    'partner_application_approved': {'commission_percent': 20, 'comment': 'Welcome aboard!'},
    'partner_application_rejected': {'comment': 'Not enough details provided'},
    'withdrawal_approved': {'formatted_amount': '1000.00 ₽', 'amount_rubles': 1000, 'comment': 'Processed'},
    'withdrawal_rejected': {'formatted_amount': '1000.00 ₽', 'amount_rubles': 1000, 'comment': 'Invalid requisites'},
    'guest_subscription_delivered': {
        'tariff_name': 'Premium',
        'period_days': 30,
        'cabinet_url': 'https://example.com/cabinet',
        'cabinet_email': 'user@example.com',
        'cabinet_password': 'SecurePass123',
    },
    'guest_activation_required': {
        'tariff_name': 'Premium',
        'period_days': 30,
        'success_page_url': 'https://example.com/cabinet/buy/success/abc123',
        'is_gift': True,
        'gift_message': 'Happy birthday!',
    },
    'guest_gift_received': {
        'tariff_name': 'Premium',
        'period_days': 30,
        'cabinet_url': 'https://example.com/cabinet',
        'gift_message': 'Happy birthday!',
        'cabinet_email': 'recipient@example.com',
        'cabinet_password': 'SecurePass123',
    },
    'guest_cabinet_credentials': {
        'tariff_name': 'Premium',
        'period_days': 30,
        'cabinet_url': 'https://example.com/cabinet',
        'cabinet_email': 'user@example.com',
        'cabinet_password': 'SecurePass123',
    },
    'winback_expired_1d': {'end_date': '30.01.2026, 23:59'},
    'winback_discount': {'percent': 20, 'expires_at': '05.02.2026, 23:59'},
    'winback_trial_ending': {},
    'promo_offer': {
        'message_html': 'Вернитесь и получите <b>скидку 20%</b> на любой тариф.',
        'valid_hours': 24,
        'discount_percent': 20,
    },
    'nalogo_receipt': {
        'amount': '500.00 ₽',
        'receipt_url': 'https://lknpd.nalog.ru/api/v1/receipt/123456789012/20260904abc/print',
        'has_attachment': True,
    },
    'guest_gift_link_buyer': {
        'claim_url': 'https://example.com/buy/gift/abc123',
        'tariff_name': 'Premium',
        'period_days': 30,
    },
    **_webhook_sample_contexts(),
}

AVAILABLE_LANGUAGES = ['ru', 'en', 'zh', 'ua', 'fa']

# Recipient-level common vars are empty until the sending code fills them —
# in preview/test we substitute samples so the admin sees realistic values.
COMMON_SAMPLE_CONTEXT = {'username': 'John', 'email': 'user@example.com'}


def _build_sample_context(notification_type: str) -> dict[str, Any]:
    """Common (real instance values) + recipient samples + per-type samples.

    Старые имена плейсхолдеров подставляются так же, как при отправке, — иначе
    тестовое письмо показывало «{amount}» литералом там, где боевое работало.
    """
    return apply_legacy_aliases(
        {
            **build_common_context(),
            **COMMON_SAMPLE_CONTEXT,
            **SAMPLE_CONTEXTS.get(notification_type, {}),
        }
    )


def _get_type_meta(notification_type: str) -> dict[str, Any] | None:
    return next((t for t in EDITOR_TEMPLATE_TYPES if t['type'] == notification_type), None)


def _validate_template_type(notification_type: str) -> dict[str, Any]:
    type_meta = _get_type_meta(notification_type)
    if type_meta is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'Unknown template type: {notification_type}',
        )
    return type_meta


# Numeric twins of formatted_* vars: templates eagerly evaluate fallbacks like
# f'{context.get("amount_rubles", 0):.2f}', which raises on a string placeholder.
# Omitted from the placeholder context — defaults render via formatted_* anyway,
# and at send time the real numeric values substitute {amount_rubles} fine.
_NUMERIC_FALLBACK_VARS = {'amount_rubles', 'new_balance_rubles', 'bonus_rubles', 'valid_hours', 'discount_percent'}


def _placeholder_context(notification_type: str) -> dict[str, Any]:
    """Context that renders default templates with literal {var} placeholders.

    The editor must show editable templates with placeholders intact — if the
    admin saved a template rendered with sample values, production emails would
    contain those samples (e.g. an example.com verification link) instead of
    the real ones.
    """
    type_meta = _get_type_meta(notification_type)
    if not type_meta:
        return {}
    return {var: f'{{{var}}}' for var in type_meta['context_vars'] if var not in _NUMERIC_FALLBACK_VARS}


def _get_default_template(notification_type: str, language: str, context: dict[str, Any]) -> dict[str, str] | None:
    """Render the built-in default template, or None if unavailable."""
    from app.services.notification_delivery_service import NotificationType

    if notification_type == EMAIL_LAYOUT_TYPE:
        # Обёртка без маркеров тела: редактор показывает её как есть, с {content}.
        return {
            'subject': '',
            'body_html': render_email_layout(DEFAULT_EMAIL_LAYOUT, language, context, mark_content=False),
        }

    try:
        ntype_enum = NotificationType(notification_type)
    except ValueError:
        return None

    try:
        return EmailNotificationTemplates().get_template(ntype_enum, language, context)
    except Exception as e:
        logger.warning(
            'Не удалось отрендерить дефолтный email шаблон',
            notification_type=notification_type,
            language=language,
            e=e,
        )
        return None


# ============ Schemas ============


class EmailTemplateUpdate(BaseModel):
    """Request to update an email template."""

    subject: str = Field(..., min_length=1, max_length=500)
    body_html: str = Field(..., min_length=1)


class EmailTemplateEnabledRequest(BaseModel):
    """Включить/выключить отправку писем этого типа."""

    enabled: bool


class EmailTemplatePreviewRequest(BaseModel):
    """Request to preview an email template."""

    language: str = Field(default='ru')
    subject: str = Field(default='')
    body_html: str = Field(default='')


class EmailTemplateSendTestRequest(BaseModel):
    """Request to send a test email.

    When subject/body_html are provided, the current (possibly unsaved) editor
    content is sent; otherwise the saved override or the default template.
    """

    language: str = Field(default='ru')
    email: str = Field(default='')
    subject: str = Field(default='')
    body_html: str = Field(default='')


# ============ Endpoints ============


@router.get('', summary='List all email template types')
async def list_template_types(
    _admin: User = Depends(require_permission('email_templates:read')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    """List all available email template types with override status."""
    overrides = await get_all_overrides(db)

    # Build a map of overrides by type
    override_map: dict[str, dict[str, bool]] = {}
    for o in overrides:
        ntype = o['notification_type']
        if ntype not in override_map:
            override_map[ntype] = {}
        override_map[ntype][o['language']] = o['is_active']

    result = []
    for tpl_type in EDITOR_TEMPLATE_TYPES:
        type_key = tpl_type['type']
        languages = {}
        for lang in AVAILABLE_LANGUAGES:
            languages[lang] = {
                'has_custom': lang in override_map.get(type_key, {}),
            }
        result.append(
            {
                **tpl_type,
                'languages': languages,
                'enabled': is_email_type_enabled(type_key),
                'can_disable': can_disable_email_type(type_key),
            }
        )

    return {
        'items': result,
        'available_languages': AVAILABLE_LANGUAGES,
        'common_context_vars': COMMON_CONTEXT_VARS,
    }


@router.get('/{notification_type}', summary='Get templates for a notification type')
async def get_templates_for_type(
    notification_type: str,
    _admin: User = Depends(require_permission('email_templates:read')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    """Get all language templates for a specific notification type.

    Default templates are rendered with literal {var} placeholders (not sample
    values) so the admin can save them as overrides without baking in fake
    URLs, codes, or amounts.
    """
    type_meta = _validate_template_type(notification_type)

    # Get overrides from DB
    overrides = await get_overrides_for_type(notification_type, db)
    override_map = {o['language']: o for o in overrides}

    editor_context = _placeholder_context(notification_type)

    # Build combined result per language
    languages = {}
    for lang in AVAILABLE_LANGUAGES:
        default_template = _get_default_template(notification_type, lang, editor_context)

        default_subject = ''
        default_body_html = ''
        if default_template:
            default_subject = default_template.get('subject', '')
            default_body_html = default_template.get('body_html', '')
            # Редактор правит тело письма, а не обёртку: отдаём фрагмент по
            # маркерам, чтобы вырезание не зависело от разметки обёртки.
            if notification_type != EMAIL_LAYOUT_TYPE:
                default_body_html = extract_content_fragment(default_body_html) or default_body_html

        # Check for override
        override = override_map.get(lang)
        if override:
            languages[lang] = {
                'subject': override['subject'],
                'body_html': override['body_html'],
                'is_default': False,
                'default_subject': default_subject,
                'default_body_html': default_body_html,
            }
        else:
            languages[lang] = {
                'subject': default_subject,
                'body_html': default_body_html,
                'is_default': True,
                'default_subject': default_subject,
                'default_body_html': default_body_html,
            }

    return {
        'notification_type': notification_type,
        'label': type_meta['label'],
        'description': type_meta['description'],
        'context_vars': type_meta['context_vars'],
        'required_vars': REQUIRED_PLACEHOLDERS.get(notification_type, []),
        'common_context_vars': COMMON_CONTEXT_VARS,
        'enabled': is_email_type_enabled(notification_type),
        'can_disable': can_disable_email_type(notification_type),
        'languages': languages,
    }


@router.put('/{notification_type}/{language}', summary='Save custom template')
async def update_template(
    notification_type: str,
    language: str,
    data: EmailTemplateUpdate,
    admin: User = Depends(require_permission('email_templates:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    """Save a custom email template override."""
    _validate_template_type(notification_type)

    if language not in AVAILABLE_LANGUAGES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Invalid language: {language}. Available: {AVAILABLE_LANGUAGES}',
        )

    unknown = _unknown_placeholders(notification_type, data.subject, data.body_html)
    if unknown:
        listed = ', '.join(f'{{{var}}}' for var in unknown)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Неизвестные плейсхолдеры: {listed} — бот их не подставит, и они уйдут в письмо как есть',
        )
    missing = _missing_required_placeholders(notification_type, data.subject, data.body_html)
    if missing:
        listed = ', '.join(f'{{{var}}}' for var in missing)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'В шаблоне нет обязательных плейсхолдеров: {listed} — без них письмо бесполезно',
        )
    is_layout = notification_type == EMAIL_LAYOUT_TYPE
    if is_layout and not layout_is_valid(data.body_html):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='В обёртке нет плейсхолдера {content} — без него письма остались бы без текста',
        )
    result = await save_template_override(
        notification_type=notification_type,
        language=language,
        # У обёртки нет темы — колонка обязательная, кладём имя типа.
        subject=EMAIL_LAYOUT_TYPE if is_layout else data.subject,
        body_html=data.body_html,
        db=db,
    )
    if is_layout:
        await refresh_email_layout_cache(db, force=True)

    logger.info(
        'Админ обновил email шаблон /', admin_id=admin.id, notification_type=notification_type, language=language
    )

    return {'status': 'ok', 'template': result}


@router.patch('/{notification_type}/enabled', summary='Enable or disable sending emails of a type')
async def set_template_enabled(
    notification_type: str,
    data: EmailTemplateEnabledRequest,
    admin: User = Depends(require_permission('email_templates:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    """Выключатель писем по типу: отключённое письмо не отправляется никому."""
    _validate_template_type(notification_type)
    if not data.enabled and not can_disable_email_type(notification_type):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Это письмо нельзя отключить: без него пользователь не сможет войти или получить купленное',
        )
    disabled = await set_email_type_enabled(db, notification_type, data.enabled)
    logger.info(
        'Админ переключил отправку email-типа',
        admin_id=admin.id,
        notification_type=notification_type,
        enabled=data.enabled,
    )
    return {'status': 'ok', 'enabled': notification_type not in disabled, 'disabled_types': sorted(disabled)}


@router.delete('/{notification_type}/{language}', summary='Reset template to default')
async def reset_template(
    notification_type: str,
    language: str,
    admin: User = Depends(require_permission('email_templates:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    """Delete custom template override, reverting to default."""
    _validate_template_type(notification_type)

    deleted = await delete_template_override(notification_type, language, db)
    if notification_type == EMAIL_LAYOUT_TYPE:
        await refresh_email_layout_cache(db, force=True)

    if deleted:
        logger.info(
            'Админ сбросил email шаблон / к дефолту',
            admin_id=admin.id,
            notification_type=notification_type,
            language=language,
        )

    return {'status': 'ok', 'was_custom': deleted}


@router.post('/{notification_type}/preview', summary='Preview rendered template')
async def preview_template(
    notification_type: str,
    data: EmailTemplatePreviewRequest,
    _admin: User = Depends(require_permission('email_templates:read')),
) -> dict[str, Any]:
    """Preview a rendered email template with sample data.

    Custom content arrives with {var} placeholders — they are substituted with
    sample values so the preview matches what the user actually receives.
    """
    _validate_template_type(notification_type)

    language = data.language if data.language in AVAILABLE_LANGUAGES else 'ru'
    sample_context = _build_sample_context(notification_type)
    # Превью письма идёт в сохранённой обёртке — подтянуть её, если кэш устарел.
    await refresh_email_layout_cache()

    if notification_type == EMAIL_LAYOUT_TYPE and data.body_html:
        # Превью самой обёртки: пример письма встаёт в {content} как HTML.
        rendered_html = render_email_layout(data.body_html, language, sample_context)
        subject = ''
    elif data.body_html:
        # Preview custom content — substitute sample values, then wrap
        # (auto-detects styled vs simple HTML)
        body_html = substitute_context_vars(data.body_html, sample_context)
        rendered_html = EmailNotificationTemplates()._wrap_override_template(
            body_html, language, context=sample_context
        )
        subject = substitute_context_vars(data.subject, sample_context, escape=False) or notification_type
    else:
        # Preview default template
        default_template = _get_default_template(notification_type, language, sample_context)
        if default_template:
            rendered_html = default_template['body_html']
            subject = default_template['subject']
        else:
            rendered_html = '<p>Template not found</p>'
            subject = 'N/A'

    return {
        'subject': subject,
        'body_html': rendered_html,
    }


@router.post('/{notification_type}/test', summary='Send test email')
async def send_test_email(
    notification_type: str,
    data: EmailTemplateSendTestRequest,
    admin: User = Depends(require_permission('email_templates:edit')),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict[str, Any]:
    """Send a test email to the admin's email address."""
    from app.cabinet.services.email_service import email_service

    if not email_service.is_configured():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='SMTP is not configured',
        )

    to_email = data.email or admin.email
    if not to_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='No email address provided and admin has no email',
        )

    _validate_template_type(notification_type)

    language = data.language if data.language in AVAILABLE_LANGUAGES else 'ru'
    sample_context = _build_sample_context(notification_type)
    await refresh_email_layout_cache(db)

    if notification_type == EMAIL_LAYOUT_TYPE and data.body_html:
        # Тест самой обёртки (возможно, несохранённой): пример письма внутри.
        body_html = render_email_layout(data.body_html, language, sample_context)
        subject = notification_type
    elif data.body_html:
        # Test the current editor content (possibly unsaved)
        body_html = substitute_context_vars(data.body_html, sample_context)
        body_html = EmailNotificationTemplates()._wrap_override_template(body_html, language, context=sample_context)
        subject = substitute_context_vars(data.subject, sample_context, escape=False) or notification_type
    else:
        # Check for DB override (get_rendered_override substitutes sample context vars)
        from ..services.email_template_overrides import get_rendered_override

        rendered = await get_rendered_override(notification_type, language, sample_context, db)

        if rendered:
            subject, body_html = rendered
        else:
            default_template = _get_default_template(notification_type, language, sample_context)
            if default_template:
                subject = default_template['subject']
                body_html = default_template['body_html']
            else:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail='Template not found',
                )

    subject = f'[TEST] {subject}'

    try:
        success = await asyncio.to_thread(
            email_service.send_email,
            to_email=to_email,
            subject=subject,
            body_html=body_html,
        )
    except Exception as e:
        logger.error('Ошибка отправки тестового email', e=e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f'Failed to send test email: {e!s}',
        )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to send test email',
        )

    logger.info(
        'Админ отправил тестовый email / на',
        admin_id=admin.id,
        notification_type=notification_type,
        language=language,
        to_email=to_email,
    )

    return {'status': 'ok', 'sent_to': to_email}
