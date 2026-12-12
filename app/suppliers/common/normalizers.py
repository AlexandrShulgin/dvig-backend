from re import compile as re_compile


_WHITESPACE_RE = re_compile(r'\s+')
_PARENS_RE = re_compile(r'\(([^)]+)\)')
_PIPES_RE = re_compile(r'\s*\|\s*([^|]+?)\s*\|\s*')
_POSITION_MAP = {
    'спереди': 'передний',
    'перед': 'передний',
    'передний': 'передний',
    'передняя': 'передний',
    'переднее': 'передний',
    'передние': 'передний',
    'сзади': 'задний',
    'зад': 'задний',
    'задний': 'задний',
    'задняя': 'задний',
    'заднее': 'задний',
    'задние': 'задний',
    'справа': 'правый',
    'прав': 'правый',
    'правый': 'правый',
    'правая': 'правый',
    'правое': 'правый',
    'правые': 'правый',
    'слева': 'левый',
    'лев': 'левый',
    'левый': 'левый',
    'левая': 'левый',
    'левое': 'левый',
    'левые': 'левый',
    'сверху': 'верхний',
    'верх': 'верхний',
    'верхний': 'верхний',
    'верхняя': 'верхний',
    'верхнее': 'верхний',
    'верхние': 'верхний',
    'снизу': 'нижний',
    'низ': 'нижний',
    'нижний': 'нижний',
    'нижняя': 'нижний',
    'нижнее': 'нижний',
    'нижние': 'нижний',
}
_POSITION_FORMS = {
    'передний': {
        'masculine': 'передний',
        'feminine': 'передняя',
        'neuter': 'переднее',
        'plural': 'передние',
        'adverb': 'спереди',
    },
    'задний': {
        'masculine': 'задний',
        'feminine': 'задняя',
        'neuter': 'заднее',
        'plural': 'задние',
        'adverb': 'сзади',
    },
    'правый': {
        'masculine': 'правый',
        'feminine': 'правая',
        'neuter': 'правое',
        'plural': 'правые',
        'adverb': 'справа',
    },
    'левый': {
        'masculine': 'левый',
        'feminine': 'левая',
        'neuter': 'левое',
        'plural': 'левые',
        'adverb': 'слева',
    },
    'верхний': {
        'masculine': 'верхний',
        'feminine': 'верхняя',
        'neuter': 'верхнее',
        'plural': 'верхние',
        'adverb': 'сверху',
    },
    'нижний': {
        'masculine': 'нижний',
        'feminine': 'нижняя',
        'neuter': 'нижнее',
        'plural': 'нижние',
        'adverb': 'снизу',
    },
}
_DROP_POSITIONS = frozenset({'справа=слева', 'правый=левый', 'прав=лев'})


def normalize_source_value(value: str | None) -> str:
    """Нормализует исходное значение поставщика для поиска маппинга.

    Схлопывает пробелы и приводит к casefold - одинаковая нормализация
    у всех поставщиков, чтобы маппинги работали единообразно.
    """

    return _WHITESPACE_RE.sub(' ', str(value or '').strip()).casefold()


def _normalize_position_text(value: str, grammatical_form: str | None) -> str:
    normalized: list[str] = []
    for part in (part.strip() for part in value.replace('/', ',').split(',')):
        if not part or part.casefold().replace(' ', '') in _DROP_POSITIONS:
            continue
        tokens = part.split()
        mapped = [_POSITION_MAP.get(token.casefold()) for token in tokens]
        normalized.extend(mapped if all(mapped) else [part])

    if {'правый', 'левый'}.issubset(normalized):
        normalized = [item for item in normalized if item not in {'правый', 'левый'}]

    normalized_forms = [
        _POSITION_FORMS[item].get(grammatical_form or '', _POSITION_FORMS[item]['adverb'])
        if item in _POSITION_FORMS
        else item
        for item in normalized
    ]
    return ' / '.join(dict.fromkeys(normalized_forms))


def normalize_product_name(raw_name: str, grammatical_form: str | None = None) -> str | None:
    """Удаляет ведущие слеши и нормализует место установки в названии товара"""

    if not raw_name:
        return None

    product_name = raw_name.strip().lstrip('/').lstrip()
    if not product_name:
        return None

    match = _PIPES_RE.search(product_name) or _PARENS_RE.search(product_name)
    if not match:
        return product_name

    position = _normalize_position_text(match.group(1), grammatical_form)
    replacement = f' ({position})' if position else ''
    return _WHITESPACE_RE.sub(
        ' ',
        product_name[: match.start()] + replacement + product_name[match.end() :],
    ).strip()
