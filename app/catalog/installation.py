from enum import StrEnum
from collections.abc import Iterable

from .models import ProductAttributeValue


class InstallationPosition(StrEnum):
    LEFT = 'left'
    RIGHT = 'right'
    TOP = 'top'
    BOTTOM = 'bottom'
    FRONT = 'front'
    REAR = 'rear'


INSTALLATION_POSITION_CHOICES = {
    'Место установки (слева/справа)': {
        'слева': InstallationPosition.LEFT,
        'справа': InstallationPosition.RIGHT,
    },
    'Место установки (верх/низ)': {
        'верх': InstallationPosition.TOP,
        'низ': InstallationPosition.BOTTOM,
    },
    'Место установки (перед/зад)': {
        'перед': InstallationPosition.FRONT,
        'зад': InstallationPosition.REAR,
    },
}
INSTALLATION_POSITION_ORDER = {position: index for index, position in enumerate(InstallationPosition)}


def get_installation_positions(attribute_values: Iterable[ProductAttributeValue]) -> list[InstallationPosition]:
    positions: set[InstallationPosition] = set()
    for attribute_value in attribute_values:
        choices = INSTALLATION_POSITION_CHOICES.get(attribute_value.attribute.name)
        if choices is None:
            continue
        value = attribute_value.get_value()
        if not isinstance(value, str):
            continue
        value = value.strip().casefold()
        if value == 'любая':
            positions.update(choices.values())
        elif value in choices:
            positions.add(choices[value])
    return [position for position in InstallationPosition if position in positions]
