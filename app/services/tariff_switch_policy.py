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

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select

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


def is_running_daily(subscription) -> bool:
    """Суточная подписка, которая ждёт следующего списания или стоит на паузе.

    Её ``end_date`` уже прошла, но она не истекла: срок ведёт суточный сервис. Остановленная
    из-за нехватки денег подписка отключена (``disabled``) и сюда не попадает.
    """
    if subscription.is_trial or subscription.status not in (
        SubscriptionStatus.ACTIVE.value,
        SubscriptionStatus.LIMITED.value,
    ):
        return False
    tariff = subscription.tariff
    return tariff is not None and bool(tariff.is_daily)


def switch_remaining_days(subscription, now: datetime | None = None) -> int:
    """Остаток дней для смены тарифа; 0 — подписка истекла и смены нет."""
    days = remaining_days_for_switch(subscription.end_date, now)
    if days or subscription.tariff_id is None:
        return days
    return 1 if is_running_daily(subscription) else 0


@dataclass(frozen=True, slots=True)
class TariffSwitchLimits:
    """Лимиты подписки после смены тарифа: их показывают до оплаты и их же применяют."""

    # Трафик тарифа вместе с неизрасходованным остатком пакетов.
    traffic_limit_gb: int
    # Неизрасходованный докупленный трафик: остаётся до своего срока (на безлимите ждёт возврата на лимитный тариф).
    kept_traffic_gb: int
    device_limit: int
    # Устройства сверх включённых в новый тариф.
    extra_devices: int
    # Полный объём активных пакетов: меняется только с покупкой или истечением, а не с расходом.
    packages_gb: int = 0

    def terms(self, price_kopeks: int) -> str:
        """Отпечаток показанных условий: по нему подтверждение узнаёт, что они изменились."""
        base = self.traffic_limit_gb - self.kept_traffic_gb if self.traffic_limit_gb else 0
        source = f'{price_kopeks}:{base}:{self.packages_gb}:{self.device_limit}'
        return hashlib.sha256(source.encode()).hexdigest()[:10]


async def _unspent_packages_gb(db, subscription) -> tuple[int, int]:
    """(неизрасходованный остаток, полный объём) активных пакетов, целые ГБ.

    В режиме учёта остаток ведёт сам учёт. До него это оценка по тем же правилам, по
    которым учёт примет подписку перед сменой: сначала расходуется то, что истекает раньше.
    """
    from app.database.models import TrafficAllowance, TrafficPurchase

    now = datetime.now(UTC)
    packages = list(
        await db.scalars(
            select(TrafficPurchase).where(
                TrafficPurchase.subscription_id == subscription.id, TrafficPurchase.expires_at > now
            )
        )
    )
    if not packages:
        return 0, 0
    total = sum(package.traffic_gb for package in packages)
    if getattr(subscription, 'traffic_accounting_mode', None) == 'managed':
        remaining = await db.scalar(
            select(func.coalesce(func.sum(TrafficAllowance.remaining_bytes), 0)).where(
                TrafficAllowance.subscription_id == subscription.id,
                TrafficAllowance.operation_key.in_([f'purchase:{package.id}' for package in packages]),
            )
        )
        return int(remaining or 0) // 1024**3, total
    if not subscription.traffic_limit_gb:
        return total, total
    return _estimate_unspent_gb(subscription, packages, now), total


def _estimate_unspent_gb(subscription, packages, now: datetime) -> int:
    from zoneinfo import ZoneInfo

    from app.services.panel_sync.traffic_strategy import get_business_reset_strategy
    from app.services.traffic_accounting import Allowance, migrate_preserving_available
    from app.services.traffic_accounting_schedule import PAID_PERIOD_STRATEGY, next_base_refresh
    from app.services.traffic_paid_period import paid_period_anchors

    strategy = get_business_reset_strategy(subscription.tariff if subscription.tariff_id is not None else None)
    anchor, next_anchor = subscription.start_date, None
    if strategy == PAID_PERIOD_STRATEGY:
        anchor, next_anchor = paid_period_anchors(subscription)
    refresh = next_base_refresh(
        strategy,
        now=now,
        anchor=anchor,
        next_anchor=next_anchor,
        timezone=ZoneInfo(settings.REMNAWAVE_TRAFFIC_RESET_TIMEZONE),
    )
    expiry = refresh or datetime.max.replace(tzinfo=UTC)
    gib = 1024**3
    limit = subscription.traffic_limit_gb * gib
    used = int((subscription.traffic_used_gb or 0) * gib)
    base = max(0, subscription.traffic_limit_gb - (subscription.purchased_traffic_gb or 0)) * gib
    account = migrate_preserving_available(
        panel_identity='estimate',
        lifetime_bytes=used,
        used_bytes=used,
        panel_limit_bytes=limit,
        allowances=(
            Allowance('base:estimate', base, expiry),
            *(Allowance(f'purchase:{p.id}', p.traffic_gb * gib, p.expires_at) for p in packages),
        ),
        now=now,
        carry_expires_at=expiry,
    )
    return sum(a.remaining_bytes for a in account.allowances if a.key.startswith('purchase:')) // gib


async def tariff_switch_limits(
    db, subscription, tariff, *, device_limit: int | None = None, base_traffic_gb: int | None = None
) -> TariffSwitchLimits:
    """Что получит подписка на тарифе ``tariff``; ``subscription`` может быть None (новая покупка)."""
    from app.utils.subscription_utils import resolve_tariff_purchase_device_limit

    if device_limit is None:
        device_limit = resolve_tariff_purchase_device_limit(tariff, subscription)
    kept, packages = await _unspent_packages_gb(db, subscription) if subscription is not None else (0, 0)
    base = (tariff.traffic_limit_gb if base_traffic_gb is None else base_traffic_gb) or 0
    included = tariff.device_limit
    return TariffSwitchLimits(
        traffic_limit_gb=base + kept if base else 0,
        kept_traffic_gb=kept,
        device_limit=device_limit,
        extra_devices=max(0, device_limit - included) if included else 0,
        packages_gb=packages,
    )


async def apply_tariff_traffic_limit(db, subscription, tariff) -> None:
    """Поставить базовый лимит тарифа и оставить неистёкшие докупки до их срока."""
    from app.database.crud.subscription import _apply_base_limit_preserving_active_purchases

    await _apply_base_limit_preserving_active_purchases(
        db, subscription, tariff.traffic_limit_gb or 0, now=datetime.now(UTC)
    )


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
