"""Нормализация населённых пунктов из DaData"""

from utils.dadata import dadata


MOSCOW_CITY_FIAS_ID = '0c5b2444-70a0-4932-980c-b4dc0d3f02b5'
SAINT_PETERSBURG_CITY_FIAS_ID = 'c2deb16a-0330-4f05-821f-1d09c93331e6'

CITY_REGION_OVERRIDES_BY_FIAS_ID: dict[str, dict[str, str]] = {
    MOSCOW_CITY_FIAS_ID: {
        'region': 'Московская',
        'region_type': 'обл',
        'region_type_full': 'область',
        'region_with_type': 'Московская область',
        'region_iso_code': 'RU-MOS',
    },
    SAINT_PETERSBURG_CITY_FIAS_ID: {
        'region': 'Ленинградская',
        'region_type': 'обл',
        'region_type_full': 'область',
        'region_with_type': 'Ленинградская область',
        'region_iso_code': 'RU-LEN',
    },
}


class DadataLocalityError(ValueError):
    """Некорректные данные населённого пункта DaData"""


def get_locality_fias_id(data: dict) -> str | None:
    """Возвращает FIAS населённого пункта из DaData"""

    return data.get('settlement_fias_id') or data.get('city_fias_id')


def get_locality_kladr_id(data: dict) -> str | None:
    """Возвращает KLADR населённого пункта из DaData"""

    return data.get('settlement_kladr_id') or data.get('city_kladr_id')


def get_locality_name(data: dict) -> str | None:
    """Возвращает имя города или села/деревни из DaData"""

    return data.get('settlement') or data.get('city')


def is_city_from_dadata(data: dict) -> bool:
    """Определяет, является ли запись DaData городом, а не селом/деревней"""

    return bool(data.get('city_fias_id')) and not bool(data.get('settlement_fias_id'))


def normalize_locality_dadata(data: dict) -> dict:
    """Применяет проектные правила нормализации к данным населённого пункта DaData"""

    normalized = dict(data)
    override = CITY_REGION_OVERRIDES_BY_FIAS_ID.get(data.get('city_fias_id'))
    if not override:
        return normalized

    normalized.setdefault('source_region', normalized.get('region'))
    normalized.setdefault('source_region_type', normalized.get('region_type'))
    normalized.setdefault('source_region_type_full', normalized.get('region_type_full'))
    normalized.setdefault('source_region_with_type', normalized.get('region_with_type'))
    normalized.setdefault('source_region_iso_code', normalized.get('region_iso_code'))
    normalized.update(override)
    return normalized


def fetch_dadata_locality(fias_id: str) -> dict:
    """Загружает и нормализует населённый пункт из DaData по FIAS"""

    if not fias_id:
        raise DadataLocalityError('FIAS населённого пункта обязателен')

    result = dadata.find_by_id(name='address', query=fias_id)
    if not result:
        raise DadataLocalityError('Населённый пункт с таким FIAS не найден')

    data = (result[0] or {}).get('data') or {}
    normalized = normalize_locality_dadata(data)

    if get_locality_fias_id(normalized) != fias_id:
        raise DadataLocalityError('FIAS не совпадает с данными DaData')

    return normalized
