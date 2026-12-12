import inspect

from decimal import Decimal
from collections.abc import Callable


type Number = int | float | str | Decimal

_LENGTH_TO_MM = {
    'mm': Decimal(1),
    'millimeter': Decimal(1),
    'millimeters': Decimal(1),
    'cm': Decimal(10),
    'centimeter': Decimal(10),
    'centimeters': Decimal(10),
    'm': Decimal(1000),
    'meter': Decimal(1000),
    'meters': Decimal(1000),
}

_VOLUME_TO_CUBIC_MM = {
    'mm3': Decimal(1),
    'cubic_mm': Decimal(1),
    'cubic_millimeter': Decimal(1),
    'cubic_millimeters': Decimal(1),
    'cm3': Decimal(1000),
    'cubic_cm': Decimal(1000),
    'cubic_centimeter': Decimal(1000),
    'cubic_centimeters': Decimal(1000),
    'ml': Decimal(1000),
    'milliliter': Decimal(1000),
    'milliliters': Decimal(1000),
    'l': Decimal(1000000),
    'liter': Decimal(1000000),
    'liters': Decimal(1000000),
    'dm3': Decimal(1000000),
    'cubic_dm': Decimal(1000000),
    'm3': Decimal(1000000000),
    'cubic_m': Decimal(1000000000),
    'cubic_meter': Decimal(1000000000),
    'cubic_meters': Decimal(1000000000),
}

_POWER_TO_WATTS = {
    # Лошадиные силы (метрические)
    'hp': Decimal('735.49875'),
    'metric_hp': Decimal('735.49875'),
    'л.с.': Decimal('735.49875'),
    'лс': Decimal('735.49875'),
    # Киловатты
    'kw': Decimal(1000),
    'квт': Decimal(1000),
    'kilowatt': Decimal(1000),
    'kilowatts': Decimal(1000),
    # Ватты (опционально)
    'w': Decimal(1),
    'ватт': Decimal(1),
    'watt': Decimal(1),
    'watts': Decimal(1),
}


def _to_decimal(value: Number) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _get_unit_factor(unit_map: dict[str, Decimal], unit: str) -> Decimal:
    try:
        return unit_map[unit.lower()]
    except KeyError as exc:
        supported_units = ', '.join(sorted(unit_map))
        raise ValueError(f'Unsupported unit "{unit}". Supported units: {supported_units}') from exc


def convert_length(value: Number, from_unit: str, to_unit: str) -> Decimal:
    """Конвертирует длину из одной единицы в другую"""

    value_in_mm = _to_decimal(value) * _get_unit_factor(_LENGTH_TO_MM, from_unit)
    return value_in_mm / _get_unit_factor(_LENGTH_TO_MM, to_unit)


def convert_volume(value: Number, from_unit: str, to_unit: str) -> Decimal:
    """Конвертирует объём из одной единицы в другую"""

    value_in_cubic_mm = _to_decimal(value) * _get_unit_factor(_VOLUME_TO_CUBIC_MM, from_unit)
    return value_in_cubic_mm / _get_unit_factor(_VOLUME_TO_CUBIC_MM, to_unit)


def mm_to_cm(value: Number) -> Decimal:
    """Конвертирует миллиметры в сантиметры"""

    return convert_length(value, 'mm', 'cm')


def cm_to_mm(value: Number) -> Decimal:
    """Конвертирует сантиметры в миллиметры"""

    return convert_length(value, 'cm', 'mm')


def mm_to_m(value: Number) -> Decimal:
    """Конвертирует миллиметры в метры"""

    return convert_length(value, 'mm', 'm')


def m_to_mm(value: Number) -> Decimal:
    """Конвертирует метры в миллиметры"""

    return convert_length(value, 'm', 'mm')


def cm_to_m(value: Number) -> Decimal:
    """Конвертирует сантиметры в метры"""

    return convert_length(value, 'cm', 'm')


def m_to_cm(value: Number) -> Decimal:
    """Конвертирует метры в сантиметры"""

    return convert_length(value, 'm', 'cm')


def cubic_mm_to_cubic_cm(value: Number) -> Decimal:
    """Конвертирует кубические миллиметры в кубические сантиметры"""

    return convert_volume(value, 'mm3', 'cm3')


def cubic_cm_to_cubic_mm(value: Number) -> Decimal:
    """Конвертирует кубические сантиметры в кубические миллиметры"""

    return convert_volume(value, 'cm3', 'mm3')


def cubic_cm_to_liters(value: Number) -> Decimal:
    """Конвертирует кубические сантиметры в литры"""

    return convert_volume(value, 'cm3', 'l')


def liters_to_cubic_cm(value: Number) -> Decimal:
    """Конвертирует литры в кубические сантиметры"""

    return convert_volume(value, 'l', 'cm3')


def cubic_cm_to_cubic_meters(value: Number) -> Decimal:
    """Конвертирует кубические сантиметры в кубические метры"""

    return convert_volume(value, 'cm3', 'm3')


def cubic_meters_to_cubic_cm(value: Number) -> Decimal:
    """Конвертирует кубические метры в кубические сантиметры"""

    return convert_volume(value, 'm3', 'cm3')


def cubic_mm_to_liters(value: Number) -> Decimal:
    """Конвертирует кубические миллиметры в литры"""

    return convert_volume(value, 'mm3', 'l')


def milliliters_to_liters(value: Number) -> Decimal:
    """Конвертирует миллилитры в литры"""

    return convert_volume(value, 'ml', 'l')


def liters_to_milliliters(value: Number) -> Decimal:
    """Конвертирует литры в миллилитры"""

    return convert_volume(value, 'l', 'ml')


def liters_to_cubic_mm(value: Number) -> Decimal:
    """Конвертирует литры в кубические миллиметры"""

    return convert_volume(value, 'l', 'mm3')


def cubic_mm_to_cubic_meters(value: Number) -> Decimal:
    """Конвертирует кубические миллиметры в кубические метры"""

    return convert_volume(value, 'mm3', 'm3')


def cubic_meters_to_cubic_mm(value: Number) -> Decimal:
    """Конвертирует кубические метры в кубические миллиметры"""

    return convert_volume(value, 'm3', 'mm3')


def liters_to_cubic_meters(value: Number) -> Decimal:
    """Конвертирует литры в кубические метры"""

    return convert_volume(value, 'l', 'm3')


def cubic_meters_to_liters(value: Number) -> Decimal:
    """Конвертирует кубические метры в литры"""

    return convert_volume(value, 'm3', 'l')


def grams_to_kg(value: Number) -> Decimal:
    """Конвертирует граммы в килограммы"""

    return _to_decimal(value) / Decimal(1000)


def kg_to_grams(value: Number) -> Decimal:
    """Конвертирует килограммы в граммы"""

    return _to_decimal(value) * Decimal(1000)


def bar_to_kpa(value: Number) -> Decimal:
    """Конвертирует бары в килопаскали"""

    return _to_decimal(value) * Decimal(100)


def kpa_to_bar(value: Number) -> Decimal:
    """Конвертирует килопаскали в бары"""

    return _to_decimal(value) / Decimal(100)


def fahrenheit_to_celsius(value: Number) -> Decimal:
    """Конвертирует градусы Фаренгейта в градусы Цельсия"""

    return (_to_decimal(value) - Decimal(32)) * Decimal(5) / Decimal(9)


def celsius_to_fahrenheit(value: Number) -> Decimal:
    """Конвертирует градусы Цельсия в градусы Фаренгейта"""

    return _to_decimal(value) * Decimal(9) / Decimal(5) + Decimal(32)


def calculate_volume_from_dimensions(
    length: Number,
    width: Number,
    height: Number,
    *,
    length_unit: str = 'mm',
    volume_unit: str = 'l',
) -> Decimal:
    """Вычисляет объём по трём измерениям"""

    length_mm = convert_length(length, length_unit, 'mm')
    width_mm = convert_length(width, length_unit, 'mm')
    height_mm = convert_length(height, length_unit, 'mm')
    return convert_volume(length_mm * width_mm * height_mm, 'mm3', volume_unit)


def convert_power(value: Number, from_unit: str, to_unit: str) -> Decimal:
    """
    Конвертирует мощность из одной единицы в другую
    Поддерживаемые единицы:
        hp, metric_hp, л.с., лс - метрическая лошадиная сила
        kw, квт, kilowatt, kilowatts - киловатты
        w, ватт, watt, watts - ватты
    """
    value_in_watts: Decimal = _to_decimal(value) * _get_unit_factor(_POWER_TO_WATTS, from_unit)
    return value_in_watts / _get_unit_factor(_POWER_TO_WATTS, to_unit)


def hp_to_kw(value: Number) -> Decimal:
    """Конвертирует лошадиные силы в киловатты"""
    return convert_power(value, 'hp', 'kw')


def kw_to_hp(value: Number) -> Decimal:
    """Конвертирует киловатты в лошадиные силы"""
    return convert_power(value, 'kw', 'hp')


def hp_to_watts(value: Number) -> Decimal:
    """Конвертирует лошадиные силы в ватты"""
    return convert_power(value, 'hp', 'w')


def watts_to_hp(value: Number) -> Decimal:
    """Конвертирует ватты в лошадиные силы"""
    return convert_power(value, 'w', 'hp')


def kw_to_watts(value: Number) -> Decimal:
    """Конвертирует киловатты в ватты"""
    return convert_power(value, 'kw', 'w')


def watts_to_kw(value: Number) -> Decimal:
    """Конвертирует ватты в киловатты"""
    return convert_power(value, 'w', 'kw')


def _iter_conversion_functions() -> list[tuple[str, Callable[[Number], Decimal]]]:
    """Возвращает публичные конвертеры с одним обязательным аргументом"""

    excluded_names = {
        'apply_conversion_function',
        'get_conversion_function_choices',
        'get_conversion_function_map',
    }
    conversion_functions = []
    for name, func in globals().items():
        if name.startswith('_') or name in excluded_names or not inspect.isfunction(func):
            continue

        signature = inspect.signature(func)
        required_parameters = [
            parameter
            for parameter in signature.parameters.values()
            if parameter.default is inspect.Parameter.empty
            and parameter.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if len(required_parameters) != 1:
            continue

        conversion_functions.append((name, func))

    return sorted(conversion_functions)


def get_conversion_function_map() -> dict[str, Callable[[Number], Decimal]]:
    """Возвращает доступные функции конвертации по их техническим именам"""

    return dict(_iter_conversion_functions())


def get_conversion_function_choices() -> tuple[tuple[str, str], ...]:
    """Возвращает choices для выбора функции конвертации в админке"""

    choices = []
    for name, func in _iter_conversion_functions():
        docstring = inspect.getdoc(func) or name.replace('_', ' ')
        choices.append((name, docstring.splitlines()[0].strip()))

    return tuple(choices)


def apply_conversion_function(name: str, value: Number) -> Decimal:
    """Применяет выбранную функцию конвертации к числовому значению"""

    conversion_functions = get_conversion_function_map()
    try:
        conversion_function = conversion_functions[name]
    except KeyError as exc:
        raise ValueError(f'Unsupported conversion function "{name}"') from exc

    return conversion_function(value)
