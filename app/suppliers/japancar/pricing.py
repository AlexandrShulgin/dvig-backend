from decimal import Decimal, ROUND_HALF_UP


def calc_price(wholesale_price: float | str | Decimal | None, step: Decimal = Decimal(50)) -> int | None:
    """Считает розничную цену для товаров с JapanCar"""

    if wholesale_price is None:
        return None

    try:
        base_price = Decimal(str(wholesale_price))
    except Exception:
        return None

    if base_price <= 0:
        return 0

    if base_price <= 299:
        price = base_price + Decimal(300)

    elif base_price <= 999:
        price = base_price + Decimal(400)

    elif base_price <= 14999:
        price = base_price * Decimal('1.40')

    elif base_price <= 19999:
        price = base_price * Decimal('1.30')

    elif base_price <= 24999:
        price = base_price * Decimal('1.25')

    else:
        price = base_price * Decimal('1.20')

    rounded = (price / step).to_integral_value(rounding=ROUND_HALF_UP) * step

    return int(rounded)
