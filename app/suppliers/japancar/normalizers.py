from dataclasses import dataclass

from slugify import slugify


IMAGE_URLS_FIELD = 'image_urls'
SIDE_ATTRIBUTE_NAMES = (
    'Место установки (перед/зад)',
    'Место установки (слева/справа)',
    'Место установки (верх/низ)',
)

FRONT_REAR_ATTRIBUTE = 'Место установки (перед/зад)'
LEFT_RIGHT_ATTRIBUTE = 'Место установки (слева/справа)'
UP_DOWN_ATTRIBUTE = 'Место установки (верх/низ)'

INSTALLATION_ATTRIBUTE_MAP = {
    'F_R': {
        'F': (FRONT_REAR_ATTRIBUTE, 'Перед'),
        'R': (FRONT_REAR_ATTRIBUTE, 'Зад'),
    },
    'R_L': {
        'L': (LEFT_RIGHT_ATTRIBUTE, 'Слева'),
        'R': (LEFT_RIGHT_ATTRIBUTE, 'Справа'),
    },
    'U_D': {
        'U': (UP_DOWN_ATTRIBUTE, 'Верх'),
        'D': (UP_DOWN_ATTRIBUTE, 'Низ'),
    },
}

INSTALLATION_NAME_MAP = {
    'F_R': {
        'F': {'masc': 'передний', 'femn': 'передняя', 'neut': 'переднее', 'plur': 'передние'},
        'R': {'masc': 'задний', 'femn': 'задняя', 'neut': 'заднее', 'plur': 'задние'},
    },
    'R_L': {
        'L': {'masc': 'левый', 'femn': 'левая', 'neut': 'левое', 'plur': 'левые'},
        'R': {'masc': 'правый', 'femn': 'правая', 'neut': 'правое', 'plur': 'правые'},
    },
    'U_D': {
        'U': {'masc': 'верхний', 'femn': 'верхняя', 'neut': 'верхнее', 'plur': 'верхние'},
        'D': {'masc': 'нижний', 'femn': 'нижняя', 'neut': 'нижнее', 'plur': 'нижние'},
    },
}


@dataclass(frozen=True, slots=True)
class InstallationAttribute:
    attribute_name: str
    choice_value: str


def clean_str(value) -> str:
    if value is None:
        return ''

    return str(value).strip()


def first_present(*values) -> str:
    for value in values:
        text = clean_str(value)
        if text:
            return text
    return ''


def parse_int(value) -> int | None:
    text = clean_str(value)
    if not text:
        return None

    try:
        return int(float(text))
    except TypeError, ValueError:
        return None


def build_product_sku(*, jc_seller_id: int, product_id: int | str) -> str:
    return f'JC_{jc_seller_id}_{product_id}'[:32]


def build_slug(name: str, fallback: str) -> str:
    slug = slugify(name)[:128].strip('-')
    return slug or slugify(fallback)[:128].strip('-') or fallback.lower()[:128]


def get_japancar_id(data: dict) -> str:
    return clean_str(data.get('id'))


def get_image_urls(data: dict) -> list[str]:
    value = data.get(IMAGE_URLS_FIELD) or data.get('photos_urls') or []
    if not isinstance(value, list):
        return []

    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        url = clean_str(item)
        if not url or url in seen:
            continue
        seen.add(url)
        result.append(url)

    return result


def get_photos_count(data: dict) -> int | None:
    return parse_int(data.get('photos_count'))


def get_price(data: dict) -> int | None:
    return parse_int(data.get('price'))


def get_part_type_name(data: dict) -> str:
    return first_present(data.get('name_part'), data.get('name_parts'))


def get_mark_name(data: dict) -> str:
    return clean_str(data.get('mark')).upper()


def get_model_name(data: dict) -> str:
    return clean_str(data.get('model')).upper()


def humanize_part_type_name(part_type_name: str) -> str:
    """Делаем имя типа с заглавной буквой, не меняя остальную часть"""

    name = clean_str(part_type_name)
    if not name:
        return ''

    return name[0].upper() + name[1:]


def clean_marking(marking: str | None, max_length: int = 32) -> str:
    """Нормализуем маркировку, чтобы она не ломала читаемое название"""

    if marking is None:
        return ''

    text = ' '.join(str(marking).upper().replace(';', ' ').replace(',', ' ').split())
    if not text:
        return ''

    return text[:max_length]


def get_marking(data: dict) -> str:
    return clean_marking(first_present(data.get('modelN')))


def get_description(data: dict) -> str:
    return first_present(data.get('note'))


def split_codes(value) -> list[str]:
    text = clean_str(value).upper().replace(';', ',')
    if not text:
        return []

    codes: list[str] = []
    seen: set[str] = set()
    for raw_code in text.split(','):
        code = raw_code.strip()
        if not code or code in seen:
            continue
        seen.add(code)
        codes.append(code)

    return codes


def format_codes(codes: list[str]) -> str:
    cleaned: list[str] = []
    for code in codes:
        value = clean_str(code).upper()
        if not value or value in cleaned:
            continue
        cleaned.append(value)

    return ', '.join(cleaned)


def iter_installation_attributes(data: dict):
    for raw_field, choices in INSTALLATION_ATTRIBUTE_MAP.items():
        raw_value = clean_str(data.get(raw_field)).upper()
        if not raw_value:
            continue

        resolved = choices.get(raw_value)
        if not resolved:
            continue

        attribute_name, choice_value = resolved
        yield InstallationAttribute(attribute_name=attribute_name, choice_value=choice_value)


def normalize_gender_code(value: str | None) -> str | None:
    if not value:
        return None

    code = str(value).strip().lower()
    if code in ('masc', 'm', 'male', 'м', 'муж', 'мужской'):
        return 'masc'
    if code in ('femn', 'fem', 'f', 'female', 'ж', 'жен', 'женский'):
        return 'femn'
    if code in ('neut', 'n', 'neutral', 'с', 'ср', 'средний'):
        return 'neut'
    if code in ('plur', 'p', 'plural', 'мн', 'множественное'):
        return 'plur'

    return None


def normalize_number_code(value: str | None) -> str | None:
    if not value:
        return None

    code = str(value).strip().lower()
    if code in ('plur', 'p', 'plural', 'мн', 'множественное'):
        return 'plur'
    if code in ('sing', 's', 'sg', 'singular', 'ед', 'единственное'):
        return 'sing'

    return None


def guess_gender_from_word(word: str | None) -> str:
    text = clean_str(word).lower()
    if not text:
        return 'masc'

    first_word = text.split()[0]
    if first_word.endswith(('о', 'е', 'ё', 'мя', 'ие', 'ье')):
        return 'neut'
    if first_word.endswith(('а', 'я', 'ия', 'ья')):
        return 'femn'

    return 'masc'


def guess_number_from_word(word: str | None) -> str:
    text = clean_str(word).lower()
    if not text:
        return 'sing'

    first_word = text.split()[0]
    if first_word.endswith(('и', 'ы', 'ие', 'ые')):
        return 'plur'

    return 'sing'


def format_installation_for_name(data: dict, *, part_type_name: str = '') -> str:
    parts: list[str] = []
    gender = guess_gender_from_word(part_type_name)
    number = guess_number_from_word(part_type_name)
    inflection_key = 'plur' if normalize_number_code(number) == 'plur' else gender

    for raw_field, choices in INSTALLATION_NAME_MAP.items():
        raw_value = clean_str(data.get(raw_field)).upper()
        labels = choices.get(raw_value)
        if not labels:
            continue

        parts.append(labels.get(inflection_key) or labels['masc'])

    return ' '.join(parts)


def build_product_name(
    *,
    part_type_name: str,
    data: dict,
    mark_name: str | None = None,
    model_name: str | None = None,
) -> str:
    """Собирает понятное название по шаблону старого парсера"""

    readable_part_type_name = humanize_part_type_name(part_type_name)
    body_codes = format_codes(split_codes(data.get('bodyN')))
    engine_codes = format_codes(split_codes(data.get('engineN')))
    marking = get_marking(data)
    readable_mark_name = first_present(mark_name, get_mark_name(data))
    readable_model_name = first_present(model_name, get_model_name(data))

    if not readable_part_type_name or not readable_mark_name:
        return ''

    is_engine_part = readable_part_type_name.strip().lower() == 'двигатель'
    if is_engine_part:
        name_parts = [
            readable_part_type_name,
            engine_codes,
            readable_mark_name,
            readable_model_name,
            body_codes,
            marking,
        ]
    else:
        name_parts = [
            readable_part_type_name,
            format_installation_for_name(data, part_type_name=readable_part_type_name),
            readable_mark_name,
            readable_model_name,
            body_codes,
            engine_codes,
            marking,
        ]

    name = ' '.join(part for part in name_parts if part)
    return name[:128]
