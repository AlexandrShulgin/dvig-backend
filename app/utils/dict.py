from typing import Any


def _is_empty_value(value: Any) -> bool:
    """Проверяет, является ли значение «пустым»: None, '', [], {}, set()"""

    if value is None:
        return True
    if isinstance(value, str):
        return value == ''
    if isinstance(value, (list, dict, set)):
        return len(value) == 0

    return False


def _clean_dict(data: dict, keys_to_remove: list[str] | None, recursive: bool) -> dict:
    """Очищает словарь"""

    result: dict = {}
    for key, value in data.items():
        if keys_to_remove is not None and key in keys_to_remove:
            continue

        if recursive and isinstance(value, (dict, list)):
            cleaned_value = dict_cleaner(value, keys_to_remove, recursive)
        else:
            cleaned_value = value

        if not _is_empty_value(cleaned_value):
            result[key] = cleaned_value

    return result


def _clean_list(data: list, keys_to_remove: list[str] | None, recursive: bool) -> list:
    """Очищает список"""

    result: list = []
    for item in data:
        if recursive and isinstance(item, (dict, list)):
            cleaned_item = dict_cleaner(item, keys_to_remove, recursive)
        else:
            cleaned_item = item

        if not _is_empty_value(cleaned_item):
            result.append(cleaned_item)
    return result


def dict_cleaner(
    input_data: dict | list, keys_to_remove: list[str] | None = None, recursive: bool = False
) -> dict | list:
    """
    Очищает словарь или список:
    1. Удаляет пустые значения: None, '', [], {}, set().
    2. Удаляет ключи, указанные в keys_to_remove на любом уровне.
    3. Если recursive=True, рекурсивно очищает вложенные dict и list.
    """

    if isinstance(input_data, dict):
        return _clean_dict(input_data, keys_to_remove, recursive)
    if isinstance(input_data, list):
        return _clean_list(input_data, keys_to_remove, recursive)
    return input_data
