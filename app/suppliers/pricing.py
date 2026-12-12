from typing import NamedTuple

from decimal import Decimal, ROUND_CEILING


class PriceCalculation(NamedTuple):
    """Результат расчёта розничной цены для товаров поставщика"""

    price: int  # Цена со скидкой 7%
    price_before_discount: int  # Цена до скидки (без 7% скидки)


def calc_price(wholesale_price: float | str | Decimal | None) -> PriceCalculation | None:
    """Расчёт розничной цены по умолчанию для поставщиков.

    Базовая формула. Поставщики со своей логикой переопределяют её
    в собственном пакете (см. suppliers/japancar/pricing.py).

    Цена до скидки: ceil(цена_поставщика × 1.23 / 0.93)
    Цена со скидкой: ceil(цена_до_скидки × 0.93)
    """

    if wholesale_price is None:
        return None

    try:
        base = Decimal(str(wholesale_price))
    except Exception:
        return None

    if base <= 0:
        return PriceCalculation(price=0, price_before_discount=0)

    price_before_discount = (base * Decimal('1.23') / Decimal('0.93')).to_integral_value(rounding=ROUND_CEILING)
    price = (price_before_discount * Decimal('0.93')).to_integral_value(rounding=ROUND_CEILING)

    return PriceCalculation(price=int(price), price_before_discount=int(price_before_discount))


def round_price(price: float) -> int:
    """Округление цены"""

    if price < 1_000:
        return round(price / 10) * 10
    if price < 10_000:
        return round(price / 50) * 50

    return round(price / 100) * 100


def retail_price_v2(cost: int) -> int:
    """Расчёт рыночной цены"""

    if cost <= 500:
        price = max(cost * 2.5, cost + 400)
    elif cost <= 1_500:
        price = max(cost * 1.8, cost + 600)
    elif cost <= 3_000:
        price = max(cost * 1.5, cost + 900)
    elif cost <= 7_000:
        price = max(cost * 1.35, cost + 1_300)
    elif cost <= 15_000:
        price = max(cost * 1.25, cost + 2_000)
    elif cost <= 40_000:
        price = max(cost * 1.18, cost + 3_500)
    else:
        price = max(cost * 1.12, cost + 5_000)

    return round_price(price)
