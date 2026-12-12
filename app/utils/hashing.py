import json
import base64
import hashlib


def _normalize_for_hash(value):
    """
    Приводит данные к детерминированной структуре для хэширования
    Dict сортируется рекурсивно
    List/tuple сохраняют порядок
    """

    if isinstance(value, dict):
        items = [(_normalize_for_hash(key), _normalize_for_hash(val)) for key, val in value.items()]

        # Сортируем уже нормализованные ключи, чтобы порядок ключей в dict не влиял на hash
        items.sort(
            key=lambda item: json.dumps(
                item[0], ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
            )
        )

        return {
            '__type__': 'dict',
            'items': items,
        }

    if isinstance(value, list):
        return {
            '__type__': 'list',
            'items': [_normalize_for_hash(item) for item in value],
        }

    if isinstance(value, tuple):
        return {
            '__type__': 'tuple',
            'items': [_normalize_for_hash(item) for item in value],
        }

    if isinstance(value, bytes):
        return {
            '__type__': 'bytes',
            'value': base64.b64encode(value).decode('ascii'),
        }

    if isinstance(value, (str, int, float, bool)) or value is None:
        return value

    raise TypeError(f'Unsupported data type inside structure: {type(value)}')


def get_hash(data: str | bytes | dict | list | tuple, algorithm: str = 'sha256', *, length: int | None = None) -> str:
    """
    Универсальная функция для получения хэша данных

    Args:
        data: Строка, байты, dict, list или tuple для хэширования
        algorithm: Название алгоритма: 'md5', 'sha1', 'sha256', 'blake2b'
        length: Обрезать результат до указанной длины

    Returns:
        Хэш в виде шестнадцатеричной строки
    """

    allowed_algorithms = ('md5', 'sha1', 'sha256', 'blake2b')

    if algorithm not in allowed_algorithms:
        raise ValueError(f'Unsupported hash algorithm: {algorithm}')

    if isinstance(data, (bytes, str)):
        prepared_data = data
    elif isinstance(data, (dict, list, tuple)):
        prepared_data = json.dumps(
            _normalize_for_hash(data), ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
        )
    else:
        raise TypeError(f'Unsupported data type: {type(data)}')

    prepared_data: bytes = f'{prepared_data}'.encode()

    hash_func = getattr(hashlib, algorithm)
    result: str = hash_func(prepared_data).hexdigest()

    if length is not None:
        result = result[:length]

    return result
