"""PRICE_WHOLE_RUBLES_ENABLED: цены без копеек.

Отдельный модуль без зависимостей от расчёта цен: его импортируют и движок, и pricing_utils.
"""

from app.config import settings


def drop_kopeks(price_kopeks: int) -> int:
    """Цена без копеек при PRICE_WHOLE_RUBLES_ENABLED: вниз до целого рубля.

    Суммы меньше рубля не трогаем, чтобы цена не стала нулевой.
    """
    if not settings.PRICE_WHOLE_RUBLES_ENABLED or price_kopeks < 100:
        return price_kopeks
    return price_kopeks - price_kopeks % 100
