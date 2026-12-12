from secrets import choice


PASSWORD_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%&*?'


def generate_password(length: int = 12) -> str:
    """Генерирует пароль без визуально похожих символов"""

    if length < 8:
        raise ValueError('Password length must be at least 8')

    return ''.join(choice(PASSWORD_ALPHABET) for _ in range(length))
