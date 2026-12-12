from re import search


# Таблица транслитерации русских букв в латиницу (упрощенная)
RU_TO_EN: dict = {
    'а': 'a',
    'б': 'b',
    'в': 'v',
    'г': 'g',
    'д': 'd',
    'е': 'e',
    'ё': 'e',
    'ж': 'zh',
    'з': 'z',
    'и': 'i',
    'й': 'y',
    'к': 'k',
    'л': 'l',
    'м': 'm',
    'н': 'n',
    'о': 'o',
    'п': 'p',
    'р': 'r',
    'с': 's',
    'т': 't',
    'у': 'u',
    'ф': 'f',
    'х': 'kh',
    'ц': 'ts',
    'ч': 'ch',
    'ш': 'sh',
    'щ': 'shch',
    'ъ': '',
    'ы': 'y',
    'ь': '',
    'э': 'e',
    'ю': 'yu',
    'я': 'ya',
}

# Таблица транслитерации латинских букв в русские (упрощенная)
EN_TO_RU: dict = {
    'a': 'а',
    'b': 'б',
    'c': 'к',
    'd': 'д',
    'e': 'е',
    'f': 'ф',
    'g': 'г',
    'h': 'х',
    'i': 'и',
    'j': 'й',
    'k': 'к',
    'l': 'л',
    'm': 'м',
    'n': 'н',
    'o': 'о',
    'p': 'п',
    'q': 'к',
    'r': 'р',
    's': 'с',
    't': 'т',
    'u': 'у',
    'v': 'в',
    'w': 'в',
    'x': 'кс',
    'y': 'ы',
    'z': 'з',
    # Двухбуквенные сочетания (обрабатываются до посекторного перебора)
    'sh': 'ш',
    'ch': 'ч',
    'ya': 'я',
    'yu': 'ю',
    'zh': 'ж',
    'kh': 'х',
    'ts': 'ц',
}

# Таблица переключения раскладки (английская буква -> русская)
EN_TO_RU_LAYOUT: dict = {
    'q': 'й',
    'w': 'ц',
    'e': 'у',
    'r': 'к',
    't': 'е',
    'y': 'н',
    'u': 'г',
    'i': 'ш',
    'o': 'щ',
    'p': 'з',
    '[': 'х',
    ']': 'ъ',
    'a': 'ф',
    's': 'ы',
    'd': 'в',
    'f': 'а',
    'g': 'п',
    'h': 'р',
    'j': 'о',
    'k': 'л',
    'l': 'д',
    ';': 'ж',
    "'": 'э',
    'z': 'я',
    'x': 'ч',
    'c': 'с',
    'v': 'м',
    'b': 'и',
    'n': 'т',
    'm': 'ь',
    ',': 'б',
    '.': 'ю',
    '/': '.',
}

# Обратная таблица (русская буква -> английская)
RU_TO_EN_LAYOUT: dict = {v: k for k, v in EN_TO_RU_LAYOUT.items()}


def translit_ru_to_en(text: str, delimiter: str = '') -> str:
    """Транслитерация русского текста в латиницу"""

    result = [RU_TO_EN.get(ch, ch) for ch in text.lower()]

    return delimiter.join(result)


def translit_en_to_ru(text: str, delimiter: str = ''):
    """Транслитерация английских символов в русские"""

    text_lower: str = text.lower()

    # Замена двухбуквенных сочетаний (например, 'sh' -> 'ш')
    for en_seq, ru_char in EN_TO_RU.items():
        if len(en_seq) == 2 and en_seq in text_lower:
            text_lower = text_lower.replace(en_seq, ru_char)

    # Оставшиеся символы транслитерируются по одному
    result = [EN_TO_RU.get(ch, ch) for ch in text_lower]

    return delimiter.join(result).lower()


def switch_layout(text: str, delimiter: str = '') -> str:
    """Переключение раскладки клавиатуры (en->ru или ru->en)"""

    # Определяем, есть ли кириллица, и если есть русские буквы - "переключаемся" на английскую раскладку
    table = RU_TO_EN_LAYOUT if search(pattern='[а-яё]', string=text.lower()) else EN_TO_RU_LAYOUT

    result = [table.get(ch, ch) for ch in text.lower()]

    return delimiter.join(result).lower()


def generate_searchable_from_name(name: str, delimiter: str = '', delete_space: bool = True) -> str:
    """Генерирует строку searchable из имени бренда (fallback)"""

    if not name:
        return ''

    name_lower: str = name.lower().strip()

    variants: set = {name_lower}

    has_cyrillic: bool = bool(search(pattern='[а-яё]', string=name_lower))

    if has_cyrillic:
        # Для русского имени: добавляем транслитерацию ru→en
        variants.add(translit_ru_to_en(name_lower))
        # Добавляем переключение раскладки ru→en (то, что получится при наборе русских букв в английской раскладке)
        variants.add(switch_layout(name_lower))
        # При желании можно добавить переключение раскладки для транслитерированного варианта,
        # но оно может совпасть с исходным, поэтому пропустим.
    else:
        # Для английского имени: добавляем транслитерацию en→ru (написание русскими буквами)
        ru_translit = translit_en_to_ru(name_lower)
        variants.add(ru_translit)
        # Добавляем переключение раскладки en→ru (ошибочный набор английского слова в русской раскладке)
        variants.add(switch_layout(name_lower))
        # Добавляем переключение раскладки для русского транслита (ru→en) — это даст вариант типа "jylf" из "хонда"
        variants.add(switch_layout(ru_translit))

    result: str = delimiter.join({v for v in variants if v})

    if delete_space:
        result = result.replace(' ', '')

    return result
