from html import escape


CODE39_PATTERNS: dict[str, str] = {
    '0': 'nnnwwnwnn',
    '1': 'wnnwnnnnw',
    '2': 'nnwwnnnnw',
    '3': 'wnwwnnnnn',
    '4': 'nnnwwnnnw',
    '5': 'wnnwwnnnn',
    '6': 'nnwwwnnnn',
    '7': 'nnnwnnwnw',
    '8': 'wnnwnnwnn',
    '9': 'nnwwnnwnn',
    'A': 'wnnnnwnnw',
    'B': 'nnwnnwnnw',
    'C': 'wnwnnwnnn',
    'D': 'nnnnwwnnw',
    'E': 'wnnnwwnnn',
    'F': 'nnwnwwnnn',
    'G': 'nnnnnwwnw',
    'H': 'wnnnnwwnn',
    'I': 'nnwnnwwnn',
    'J': 'nnnnwwwnn',
    'K': 'wnnnnnnww',
    'L': 'nnwnnnnww',
    'M': 'wnwnnnnwn',
    'N': 'nnnnwnnww',
    'O': 'wnnnwnnwn',
    'P': 'nnwnwnnwn',
    'Q': 'nnnnnnwww',
    'R': 'wnnnnnwwn',
    'S': 'nnwnnnwwn',
    'T': 'nnnnwnwwn',
    'U': 'wwnnnnnnw',
    'V': 'nwwnnnnnw',
    'W': 'wwwnnnnnn',
    'X': 'nwnnwnnnw',
    'Y': 'wwnnwnnnn',
    'Z': 'nwwnwnnnn',
    '-': 'nwnnnnwnw',
    '.': 'wwnnnnwnn',
    ' ': 'nwwnnnwnn',
    '$': 'nwnwnwnnn',
    '/': 'nwnwnnnwn',
    '+': 'nwnnnwnwn',
    '%': 'nnnwnwnwn',
    '*': 'nwnnwnwnn',
}

CODE39_CHECK_CHARS = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-. $/+%'


ITF_PATTERNS: dict[str, str] = {
    '0': 'nnwwn',
    '1': 'wnnnw',
    '2': 'nwnnw',
    '3': 'wwnnn',
    '4': 'nnwnw',
    '5': 'wnwnn',
    '6': 'nwwnn',
    '7': 'nnnww',
    '8': 'wnnwn',
    '9': 'nwnwn',
}


EAN_L_PATTERNS: dict[str, str] = {
    '0': '0001101',
    '1': '0011001',
    '2': '0010011',
    '3': '0111101',
    '4': '0100011',
    '5': '0110001',
    '6': '0101111',
    '7': '0111011',
    '8': '0110111',
    '9': '0001011',
}

EAN_G_PATTERNS: dict[str, str] = {
    '0': '0100111',
    '1': '0110011',
    '2': '0011011',
    '3': '0100001',
    '4': '0011101',
    '5': '0111001',
    '6': '0000101',
    '7': '0010001',
    '8': '0001001',
    '9': '0010111',
}

EAN_R_PATTERNS: dict[str, str] = {
    '0': '1110010',
    '1': '1100110',
    '2': '1101100',
    '3': '1000010',
    '4': '1011100',
    '5': '1001110',
    '6': '1010000',
    '7': '1000100',
    '8': '1001000',
    '9': '1110100',
}

EAN13_PARITY: dict[str, str] = {
    '0': 'LLLLLL',
    '1': 'LLGLGG',
    '2': 'LLGGLG',
    '3': 'LLGGGL',
    '4': 'LGLLGG',
    '5': 'LGGLLG',
    '6': 'LGGGLL',
    '7': 'LGLGLG',
    '8': 'LGLGGL',
    '9': 'LGGLGL',
}


CODE128_PATTERNS: list[str] = [
    '212222',
    '222122',
    '222221',
    '121223',
    '121322',
    '131222',
    '122213',
    '122312',
    '132212',
    '221213',
    '221312',
    '231212',
    '112232',
    '122132',
    '122231',
    '113222',
    '123122',
    '123221',
    '223211',
    '221132',
    '221231',
    '213212',
    '223112',
    '312131',
    '311222',
    '321122',
    '321221',
    '312212',
    '322112',
    '322211',
    '212123',
    '212321',
    '232121',
    '111323',
    '131123',
    '131321',
    '112313',
    '132113',
    '132311',
    '211313',
    '231113',
    '231311',
    '112133',
    '112331',
    '132131',
    '113123',
    '113321',
    '133121',
    '313121',
    '211331',
    '231131',
    '213113',
    '213311',
    '213131',
    '311123',
    '311321',
    '331121',
    '312113',
    '312311',
    '332111',
    '314111',
    '221411',
    '431111',
    '111224',
    '111422',
    '121124',
    '121421',
    '141122',
    '141221',
    '112214',
    '112412',
    '122114',
    '122411',
    '142112',
    '142211',
    '241211',
    '221114',
    '413111',
    '241112',
    '134111',
    '111242',
    '121142',
    '121241',
    '114212',
    '124112',
    '124211',
    '411212',
    '421112',
    '421211',
    '212141',
    '214121',
    '412121',
    '111143',
    '111341',
    '131141',
    '114113',
    '114311',
    '411113',
    '411311',
    '113141',
    '114131',
    '311141',
    '411131',
    '211412',
    '211214',
    '211232',
    '2331112',
]

CODE128_START_B: int = 104
CODE128_START_C: int = 105
CODE128_STOP: int = 106


def _render_widths_svg(
    widths: list[int],
    *,
    text: str,
    include_number: bool = True,
    module: int = 2,
    quiet: int = 16,
    bar_height: int = 64,
    text_size: int = 14,
    fill: str = '#111318',
) -> str:
    """Рендерит одномерный штрихкод в SVG по списку ширин, начиная с черной полосы"""

    text_top = bar_height + 18
    width = quiet * 2 + sum(widths) * module

    x = quiet
    rects: list[str] = []

    for index, width_modules in enumerate(widths):
        part_width = width_modules * module

        if index % 2 == 0:
            rects.append(f'<rect x="{x}" y="0" width="{part_width}" height="{bar_height}"/>')

        x += part_width

    safe_text = escape(text)
    height = text_top + 8 if include_number else bar_height
    caption = (
        f'<text x="{width / 2}" y="{text_top}" text-anchor="middle" '
        f'font-family="Arial, sans-serif" font-size="{text_size}">{safe_text}</text>'
        if include_number
        else ''
    )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="Штрихкод {safe_text}">'
        '<rect width="100%" height="100%" fill="#fff"/>'
        f'<g fill="{fill}">'
        f'{"".join(rects)}'
        f'{caption}'
        '</g></svg>'
    )


def code39_svg(value: int | str, *, checksum: bool = False) -> str:
    """Генерирует SVG штрихкода Code 39"""

    raw_value = str(value).upper()

    if '*' in raw_value:
        raise ValueError('Code 39 не допускает символ "*" внутри значения.')

    allowed = set(CODE39_CHECK_CHARS)
    invalid_chars = sorted(set(raw_value) - allowed)

    if invalid_chars:
        raise ValueError(f'Code 39 не поддерживает символы: {", ".join(invalid_chars)}')

    encoded_value = raw_value

    if checksum:
        checksum_index = sum(CODE39_CHECK_CHARS.index(char) for char in raw_value) % 43
        encoded_value += CODE39_CHECK_CHARS[checksum_index]

    barcode_value = f'*{encoded_value}*'

    narrow = 1
    wide = 3
    gap = narrow

    widths: list[int] = []

    for char_index, char in enumerate(barcode_value):
        widths.extend(wide if part == 'w' else narrow for part in CODE39_PATTERNS[char])

        if char_index != len(barcode_value) - 1:
            widths.append(gap)

    return _render_widths_svg(widths, text=raw_value)


def itf_svg(value: int | str, *, pad_left_zero: bool = True) -> str:
    """Генерирует SVG штрихкода Interleaved 2 of 5"""

    raw_value = str(value)

    if not raw_value.isdigit():
        raise ValueError('ITF / Interleaved 2 of 5 поддерживает только цифры.')

    encoded_value = raw_value

    if len(encoded_value) % 2:
        if not pad_left_zero:
            raise ValueError('Для ITF нужна четная длина. Передайте pad_left_zero=True или добавьте 0 вручную.')

        encoded_value = f'0{encoded_value}'

    narrow = 1
    wide = 3

    widths: list[int] = [narrow, narrow, narrow, narrow]

    for first, second in zip(encoded_value[0::2], encoded_value[1::2], strict=True):
        bars = ITF_PATTERNS[first]
        spaces = ITF_PATTERNS[second]

        for bar_part, space_part in zip(bars, spaces, strict=True):
            widths.append(wide if bar_part == 'w' else narrow)
            widths.append(wide if space_part == 'w' else narrow)

    widths.extend([wide, narrow, narrow])

    return _render_widths_svg(widths, text=raw_value)


def ean13_checksum(first_12_digits: str) -> int:
    """Считает контрольную цифру EAN-13 по первым 12 цифрам"""

    if len(first_12_digits) != 12 or not first_12_digits.isdigit():
        raise ValueError('Для расчета checksum EAN-13 нужно передать ровно 12 цифр.')

    total = 0

    for index, digit in enumerate(first_12_digits):
        multiplier = 1 if index % 2 == 0 else 3
        total += int(digit) * multiplier

    return (10 - total % 10) % 10


def ean13_svg(value: int | str) -> str:
    """Генерирует SVG штрихкода EAN-13. Можно передать 12 или 13 цифр"""

    raw_value = str(value)

    if not raw_value.isdigit():
        raise ValueError('EAN-13 поддерживает только цифры.')

    if len(raw_value) == 12:
        raw_value = f'{raw_value}{ean13_checksum(raw_value)}'
    elif len(raw_value) == 13:
        expected_checksum = ean13_checksum(raw_value[:12])
        actual_checksum = int(raw_value[-1])

        if actual_checksum != expected_checksum:
            raise ValueError(
                f'Некорректная checksum EAN-13: ожидалось {expected_checksum}, получено {actual_checksum}.'
            )
    else:
        raise ValueError('EAN-13 принимает 12 цифр без checksum или 13 цифр с checksum.')

    first_digit = raw_value[0]
    left_digits = raw_value[1:7]
    right_digits = raw_value[7:]
    parity = EAN13_PARITY[first_digit]

    bits = ['101']

    for digit, side in zip(left_digits, parity, strict=True):
        if side == 'L':
            bits.append(EAN_L_PATTERNS[digit])
        else:
            bits.append(EAN_G_PATTERNS[digit])

    bits.append('01010')
    bits.extend(EAN_R_PATTERNS[digit] for digit in right_digits)
    bits.append('101')

    bit_string = ''.join(bits)

    widths: list[int] = []
    current_bit = '1'
    current_width = 0

    for bit in bit_string:
        if bit == current_bit:
            current_width += 1
        else:
            widths.append(current_width)
            current_bit = bit
            current_width = 1

    widths.append(current_width)

    return _render_widths_svg(widths, text=raw_value)


def _code128_b_values(value: str) -> list[int]:
    """Кодирует строку в Code 128 Set B"""

    values: list[int] = [CODE128_START_B]

    for char in value:
        char_code = ord(char)

        if not 32 <= char_code <= 126:
            raise ValueError('Эта реализация Code 128B поддерживает только печатный ASCII: символы с кодами 32..126.')

        values.append(char_code - 32)

    return values


def _code128_c_values(value: str) -> list[int]:
    """Кодирует строку в Code 128 Set C"""

    if not value.isdigit() or len(value) % 2:
        raise ValueError('Code 128C поддерживает только цифры четной длины.')

    values = [CODE128_START_C]

    values.extend(int(value[index : index + 2]) for index in range(0, len(value), 2))

    return values


def code128_svg(value: int | str, *, mode: str = 'auto', include_number: bool = True) -> str:
    """Генерирует SVG штрихкода Code 128.

    mode='auto' использует Code 128C для чисел четной длины, иначе Code 128B.
    mode='b' принудительно использует Code 128B.
    mode='c' принудительно использует Code 128C.
    include_number=False скрывает подпись под штрихкодом.
    """

    raw_value = str(value)

    if not raw_value:
        raise ValueError('Code 128 не может быть пустым!')

    if mode == 'auto':
        if raw_value.isdigit() and len(raw_value) % 2 == 0:
            values = _code128_c_values(raw_value)
        else:
            values = _code128_b_values(raw_value)
    elif mode == 'b':
        values = _code128_b_values(raw_value)
    elif mode == 'c':
        values = _code128_c_values(raw_value)
    else:
        raise ValueError('mode должен быть "auto", "b" или "c"')

    checksum = values[0]

    for position, code_value in enumerate(values[1:], start=1):
        checksum += position * code_value

    values.append(checksum % 103)
    values.append(CODE128_STOP)

    widths: list[int] = []

    for code_value in values:
        pattern = CODE128_PATTERNS[code_value]
        widths.extend(int(part) for part in pattern)

    return _render_widths_svg(widths, text=raw_value, include_number=include_number)
