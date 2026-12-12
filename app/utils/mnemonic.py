import secrets


DIGITS: str = '0123456789'

PATTERNS: list[str] = [
    'AAA-BBB',
    'AAA-AAA',
    'AAB-AAB',
    'ABB-ABB',
    'ABC-ABC',
    'ABA-ABA',
    'AAB-BAA',
    'ABB-BBA',
    'ABC-CBA',
    'ABA-BAB',
    'AAB-ABA',
    'ABB-ABA',
    'ABA-ABB',
    'ABC-ACB',
    'ABC-BAC',
    'ABC-BCA',
    'ABC-CAB',
]


def generate_easy_numeric_code() -> str:
    """Генерирует легко запоминающийся мнемонический код"""

    pattern: str = secrets.choice(PATTERNS)
    a, b, c = secrets.SystemRandom().sample(DIGITS, k=3)

    return pattern.replace('A', a).replace('B', b).replace('C', c)


def generate_random_numeric_code(length: int = 4) -> str:
    """Генерирует криптографически стойкий одноразовый числовой код"""

    return f'{secrets.randbelow(10**length):0{length}d}'


def format_numeric_code(code: str) -> str:
    """Форматирует шестизначный код для удобства чтения"""

    return f'{code[:3]}-{code[3:]}'
