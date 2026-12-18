"""Правила смены тарифа, общие для кабинета, Mini App и бота.

Три флоу смены тарифа написаны независимо и одинаково ошибались:

* остаток считался как ``(end_date - now).days`` — целая часть. У подписки,
  которой осталось меньше суток, остаток выходил нулевым, доплата за
  переключение обнулялась, и в последний день можно было бесплатно прыгать
  между тарифами. Заодно ломался запрет повышения тарифа: при нулевой
  доплате переключение всегда выглядело понижением.
* использованный трафик обнулялся при ЛЮБОМ переключении. В паре с
  бесплатным прыжком это давало неограниченный трафик: A → B → A, и счётчик
  каждый раз с нуля.

* после переключения подписка оставалась в статусе ``limited``, даже если
  новый тариф давал трафик с запасом. При открытом грейсе (Telegram-only)
  обычное обновление панели такой статус бережёт, и человек, оплативший
  тариф больше, оставался в грейсе до его конца.

* переход с платного тарифа на бесплатный переносил оплаченные дни на
  бесплатный тариф, а при возврате на платный они сгорали
  (``TARIFF_SWITCH_RESET_FREE_DAYS``) — см. ``paid_to_free_switch_blocked``.

Здесь эти правила в одном месте, чтобы четвёртый флоу не завёл их заново.
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.config import settings
from app.database.models import SubscriptionStatus


def remaining_days_for_switch(end_date: datetime | None, now: datetime | None = None) -> int:
    """Сколько дней остатка оплачивать при переключении тарифа.

    Живая подписка стоит минимум один день: остаток в несколько часов — это не
    ноль, иначе переключение достаётся бесплатно. Полные сутки округляются вниз,
    как и раньше, — существующие цены не меняются.

    Истёкшая подписка (или без даты окончания) даёт 0: её путь — покупка нового
    тарифа, а не переключение, и сами флоу это проверяют отдельно.
    """
    if end_date is None:
        return 0

    moment = now or datetime.now(UTC)
    if end_date.tzinfo is None:
        end_date = end_date.replace(tzinfo=UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)

    delta = end_date - moment
    if delta.total_seconds() <= 0:
        return 0
    return max(1, delta.days)


def should_reset_used_traffic(upgrade_cost_kopeks: int) -> bool:
    """Обнулять ли счётчик трафика при переключении тарифа.

    Только если переключение оплачено. Бесплатное переключение (понижение
    тарифа, суточный → суточный) новую квоту не покупает, а обнуление счётчика
    при нём превращалось в бесконечный трафик: понизил тариф — счётчик с нуля,
    вернулся обратно — ещё раз.

    Общий выключатель ``RESET_TRAFFIC_ON_TARIFF_SWITCH`` по-прежнему главнее:
    выключен — не обнуляем никогда.
    """
    if not settings.RESET_TRAFFIC_ON_TARIFF_SWITCH:
        return False
    return upgrade_cost_kopeks > 0


def lift_traffic_limit_after_switch(subscription, now: datetime | None = None) -> bool:
    """Снять статус «трафик кончился», если новый тариф даёт трафик.

    Вызывать после того, как переключение выставило новый лимит, счётчик
    и дату окончания. Трогает только ``limited``: ``disabled`` ставит
    администратор или другая политика, ``expired`` лечится покупкой, а не
    переключением. Подписки в режиме учёта трафика ``managed``/``migrating``
    статус квоты получают от учёта трафика, их не трогаем.

    Возвращает True, если статус изменён.
    """
    if subscription.status != SubscriptionStatus.LIMITED.value:
        return False
    if getattr(subscription, 'traffic_accounting_mode', None) in ('managed', 'migrating'):
        return False

    moment = now or datetime.now(UTC)
    end_date = subscription.end_date
    if end_date is None:
        return False
    if end_date.tzinfo is None:
        end_date = end_date.replace(tzinfo=UTC)
    if end_date <= moment:
        return False

    limit_gb = subscription.traffic_limit_gb or 0
    used_gb = subscription.traffic_used_gb or 0.0
    if limit_gb > 0 and used_gb >= limit_gb:
        return False

    subscription.status = SubscriptionStatus.ACTIVE.value
    return True


PAID_TO_FREE_SWITCH_BLOCKED_CODE = 'paid_to_free_switch_blocked'


def paid_to_free_switch_blocked(subscription, source_tariff, target_tariff, now: datetime | None = None) -> bool:
    """Переход с платного тарифа на бесплатный, пока платная подписка действует.

    При ``TARIFF_SWITCH_RESET_FREE_DAYS`` остаток бесплатного (0₽) тарифа на платный
    не переносится. Оплаченные дни, перенесённые на бесплатный тариф, становятся его
    остатком и сгорают при возврате на платный тариф: одним нажатием пользователь
    теряет оплаченное время. Поэтому переход запрещён во всех трёх операциях —
    мгновенной смене, смене с выбором периода и покупке бесплатного тарифа поверх
    действующей платной подписки.

    Не запрещается: без ``TARIFF_SWITCH_RESET_FREE_DAYS`` (остаток переносится и
    обратно), с истёкшей подписки (оплаченных дней нет), с пробной (её дни не
    оплачены), с бесплатного тарифа, с суточного (оплачены только текущие сутки)
    и продление того же тарифа. ``source_tariff`` —
    тариф подписки; ``None`` у подписки без тарифа (куплена до режима тарифов)
    считается платным.
    """
    if not settings.TARIFF_SWITCH_RESET_FREE_DAYS:
        return False
    if subscription is None or target_tariff is None or not target_tariff.is_free:
        return False
    if getattr(subscription, 'is_trial', False):
        return False
    if subscription.tariff_id == target_tariff.id:
        return False
    # Суточный тариф оплачен максимум на текущие сутки — переносить нечего.
    if source_tariff is not None and (source_tariff.is_free or source_tariff.is_daily):
        return False

    end_date = subscription.end_date
    if end_date is None:
        return False
    if end_date.tzinfo is None:
        end_date = end_date.replace(tzinfo=UTC)
    return end_date > (now or datetime.now(UTC))


async def paid_to_free_switch_blocked_for(db, subscription, target_tariff) -> bool:
    """То же, что ``paid_to_free_switch_blocked``, когда тариф подписки ещё не загружен."""
    if subscription is None or target_tariff is None or not target_tariff.is_free:
        return False
    source_tariff = None
    if subscription.tariff_id:
        from app.database.crud.tariff import get_tariff_by_id

        source_tariff = await get_tariff_by_id(db, subscription.tariff_id)
    return paid_to_free_switch_blocked(subscription, source_tariff, target_tariff)


def paid_to_free_switch_message(language: str | None) -> str:
    """Короткое объяснение запрета для пользователя — на его языке."""
    from app.localization.texts import get_texts

    return get_texts(language or settings.DEFAULT_LANGUAGE).t('TARIFF_SWITCH_PAID_TO_FREE_BLOCKED')


def paid_to_free_switch_error(language: str | None) -> dict[str, str]:
    """``detail`` ответа API: код для клиента и объяснение для пользователя."""
    return {'code': PAID_TO_FREE_SWITCH_BLOCKED_CODE, 'message': paid_to_free_switch_message(language)}
