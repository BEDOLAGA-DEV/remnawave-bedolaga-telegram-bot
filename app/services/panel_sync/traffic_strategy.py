"""Стратегия сброса трафика, с которой подписка уезжает в панель.

Это правило поля запроса, поэтому живёт в пакете синхронизации, а не в
сервисе подписок: ``payload`` собирает его в каждый запрос, суточная политика
(``traffic_reset_policy``) спрашивает, обнуляет ли панель счётчик сама.
"""

from __future__ import annotations

import structlog

from app.config import settings
from app.external.remnawave_api import TrafficLimitStrategy


logger = structlog.get_logger(__name__)

_STRATEGY_BY_MODE = {
    'NO_RESET': 'NO_RESET',
    'DAY': 'DAY',
    'WEEK': 'WEEK',
    'MONTH': 'MONTH',
    'MONTH_ROLLING': 'MONTH_ROLLING',
    # Панель не умеет цикл от начала оплаченного периода: счётчик держит NO_RESET,
    # сбросы по границам периода делает бот (traffic_paid_period).
    'MONTH_PAID_PERIOD': 'NO_RESET',
}

#: Режим, который есть только у бота.
PAID_PERIOD_MODE = 'MONTH_PAID_PERIOD'


def _configured_mode(tariff=None) -> str:
    tariff_mode = getattr(tariff, 'traffic_reset_mode', None) if tariff is not None else None
    return (tariff_mode or settings.DEFAULT_TRAFFIC_RESET_STRATEGY or 'NO_RESET').upper()


def get_business_reset_strategy(tariff=None) -> str:
    """Календарь, по которому бот обновляет базовую квоту.

    Совпадает со стратегией панели, кроме ``MONTH_PAID_PERIOD``: её панель
    не знает, поэтому в запрос уходит ``NO_RESET``, а календарь ведёт бот.
    """
    if _configured_mode(tariff) == PAID_PERIOD_MODE:
        return PAID_PERIOD_MODE
    return get_traffic_reset_strategy(tariff).value


def default_reset_strategies() -> tuple[str, str]:
    """(календарь бота, стратегия панели) по общей настройке — без лога.

    Для фоновых сверок, которые спрашивают каждую минуту: ``get_traffic_reset_strategy``
    пишет info на каждый вызов.
    """
    mode = (settings.DEFAULT_TRAFFIC_RESET_STRATEGY or 'NO_RESET').upper()
    panel = _STRATEGY_BY_MODE.get(mode, 'NO_RESET')
    return (PAID_PERIOD_MODE if mode == PAID_PERIOD_MODE else panel), panel


def counter_resets_periodically(tariff=None) -> bool:
    """Обнулится ли счётчик used сам по календарю — панелью или ботом.

    ``MONTH_PAID_PERIOD`` уходит в панель как ``NO_RESET``, но счётчик на границах
    оплаченного периода обнуляет бот, поэтому для решений «подождать сброса» это
    календарный режим, а не «без сброса».
    """
    return get_business_reset_strategy(tariff) != 'NO_RESET'


def get_traffic_reset_strategy(tariff=None) -> TrafficLimitStrategy:
    """Стратегия сброса трафика: настройка тарифа, иначе общая из конфига.

    Args:
        tariff: Объект тарифа. Если у тарифа задан ``traffic_reset_mode``,
            используется он, иначе глобальная ``DEFAULT_TRAFFIC_RESET_STRATEGY``.
    """
    if tariff is not None:
        tariff_mode = getattr(tariff, 'traffic_reset_mode', None)
        if tariff_mode is not None:
            mapped_strategy = _STRATEGY_BY_MODE.get(tariff_mode.upper(), 'NO_RESET')
            logger.info(
                '🔄 Стратегия сброса трафика из тарифа',
                value=getattr(tariff, 'name', 'N/A'),
                tariff_mode=tariff_mode,
                mapped_strategy=mapped_strategy,
            )
            return getattr(TrafficLimitStrategy, mapped_strategy)

    strategy = settings.DEFAULT_TRAFFIC_RESET_STRATEGY.upper()
    mapped_strategy = _STRATEGY_BY_MODE.get(strategy, 'NO_RESET')
    logger.info('🔄 Стратегия сброса трафика из конфига', strategy=strategy, mapped_strategy=mapped_strategy)
    return getattr(TrafficLimitStrategy, mapped_strategy)
