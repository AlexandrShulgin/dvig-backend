from re import sub, fullmatch

from django.core.exceptions import ValidationError
from django.utils.deconstruct import deconstructible


def normalize_digits(value: str | int | None) -> str | None:
    """
    Нормализует цифровой идентификатор:
    - приводит к строке;
    - удаляет пробелы и дефисы.

    None возвращаем как None, чтобы функция корректно работала
    с необязательными Django-полями: null=True / blank=True.
    """

    if value is None:
        return value

    return sub(pattern=r'[\s-]+', repl='', string=str(value))


def normalize_kpp(value: str | None) -> str | None:
    """
    Нормализует КПП:
    - удаляет пробелы и дефисы;
    - приводит латинские буквы к верхнему регистру.
    """

    if value is None:
        return value

    return sub(pattern=r'[\s-]+', repl='', string=str(value)).upper()


def calculate_control_digit(value: str, coefficients: list[int]) -> int:
    """
    Общий алгоритм расчёта контрольной цифры для ИНН.

    1. Каждая цифра умножается на свой коэффициент.
    2. Результаты суммируются.
    3. Берётся остаток от деления на 11.
    4. От полученного числа берётся остаток от деления на 10.

    Формула:
        control_digit = sum(digit * coefficient) % 11 % 10
    """

    return sum(int(value[index]) * coefficient for index, coefficient in enumerate(coefficients)) % 11 % 10


def inn10_checksum(value: str) -> bool:
    """
    Проверка ИНН юридического лица.

    ИНН юрлица состоит из 10 цифр.
    Последняя, 10-я цифра — контрольная.

    Для расчёта используются первые 9 цифр и коэффициенты:
        2, 4, 10, 3, 5, 9, 4, 6, 8

    Полученная контрольная цифра должна совпасть с 10-й цифрой ИНН.
    """

    return calculate_control_digit(value, coefficients=[2, 4, 10, 3, 5, 9, 4, 6, 8]) == int(value[9])


def inn12_checksum(value: str) -> bool:
    """
    Проверка ИНН физического лица или ИП.

    ИНН физлица состоит из 12 цифр.
    Последние две цифры — контрольные: 11-я и 12-я.

    Первая контрольная цифра:
    - рассчитывается по первым 10 цифрам;
    - сравнивается с 11-й цифрой ИНН.

    Вторая контрольная цифра:
    - рассчитывается по первым 11 цифрам;
    - сравнивается с 12-й цифрой ИНН.
    """

    return all(
        [
            calculate_control_digit(value, coefficients=[7, 2, 4, 10, 3, 5, 9, 4, 6, 8]) == int(value[10]),
            calculate_control_digit(value, coefficients=[3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8]) == int(value[11]),
        ]
    )


def ogrn_checksum(value: str) -> bool:
    """
    Проверка ОГРН.

    ОГРН состоит из 13 цифр.
    Последняя, 13-я цифра — контрольная.

    Алгоритм:
    1. Берём первые 12 цифр.
    2. Делим число на 11 и берём остаток.
    3. От остатка берём последнюю цифру, то есть % 10.
    4. Сравниваем результат с 13-й цифрой ОГРН.
    """

    return int(value[:12]) % 11 % 10 == int(value[12])


def ogrnip_checksum(value: str) -> bool:
    """
    Проверка ОГРНИП.

    ОГРНИП состоит из 15 цифр.
    Последняя, 15-я цифра — контрольная.

    Алгоритм:
    1. Берём первые 14 цифр.
    2. Делим число на 13 и берём остаток.
    3. От остатка берём последнюю цифру, то есть % 10.
    4. Сравниваем результат с 15-й цифрой ОГРНИП.
    """

    return int(value[:14]) % 13 % 10 == int(value[14])


@deconstructible
class INNValidator:
    message = 'Некорректный ИНН'
    code = 'invalid_inn'

    def __hash__(self):
        return hash((self.message, self.code))

    def __init__(self, allowed_lengths: tuple[int, ...] = (10, 12)):
        self.allowed_lengths = allowed_lengths

    def __call__(self, value):
        value = normalize_digits(value)

        if not value:
            return

        if not value.isdigit():
            raise ValidationError(self.message, code=self.code)

        if len(value) not in self.allowed_lengths:
            raise ValidationError(
                message=f'ИНН должен содержать {self._length_message()} цифр', code='invalid_inn_length'
            )

        if set(value) == {'0'}:
            raise ValidationError(self.message, code=self.code)

        if len(value) == 10 and not inn10_checksum(value):
            raise ValidationError(self.message, code=self.code)

        if len(value) == 12 and not inn12_checksum(value):
            raise ValidationError(self.message, code=self.code)

    def _length_message(self) -> str:
        return ' или '.join(str(length) for length in self.allowed_lengths)

    def __eq__(self, other):
        return isinstance(other, INNValidator) and self.allowed_lengths == other.allowed_lengths


@deconstructible
class KPPValidator:
    message = 'Некорректный КПП'
    code = 'invalid_kpp'

    def __hash__(self):
        return hash((self.message, self.code))

    def __call__(self, value):
        value = normalize_kpp(value)

        if not value:
            return

        # КПП: 4 цифры налогового органа,
        # 2 символа причины постановки на учёт,
        # 3 цифры порядкового номера.
        #
        # В 5-6 позициях могут встречаться цифры и латинские буквы.
        if not fullmatch(pattern=r'\d{4}[\dA-Z]{2}\d{3}', string=value):
            raise ValidationError(self.message, code=self.code)

    def __eq__(self, other):
        return isinstance(other, KPPValidator)


@deconstructible
class OGRNValidator:
    message = 'Некорректный ОГРН'
    code = 'invalid_ogrn'

    def __hash__(self):
        return hash((self.message, self.code))

    def __call__(self, value):
        value = normalize_digits(value)

        if not value:
            return

        if not value.isdigit():
            raise ValidationError(self.message, code=self.code)

        if len(value) != 13:
            raise ValidationError(message='ОГРН должен содержать 13 цифр', code='invalid_ogrn_length')

        if set(value) == {'0'}:
            raise ValidationError(self.message, code=self.code)

        if not ogrn_checksum(value):
            raise ValidationError(self.message, code=self.code)

    def __eq__(self, other):
        return isinstance(other, OGRNValidator)


@deconstructible
class OGRNIPValidator:
    message = 'Некорректный ОГРНИП.'
    code = 'invalid_ogrnip'

    def __hash__(self):
        return hash((self.message, self.code))

    def __call__(self, value):
        value = normalize_digits(value)

        if not value:
            return

        if not value.isdigit():
            raise ValidationError(self.message, code=self.code)

        if len(value) != 15:
            raise ValidationError(message='ОГРНИП должен содержать 15 цифр', code='invalid_ogrnip_length')

        if set(value) == {'0'}:
            raise ValidationError(self.message, code=self.code)

        if not ogrnip_checksum(value):
            raise ValidationError(self.message, code=self.code)

    def __eq__(self, other):
        return isinstance(other, OGRNIPValidator)


@deconstructible
class OGRNOrOGRNIPValidator:
    message = 'Некорректный ОГРН/ОГРНИП'
    code = 'invalid_ogrn_or_ogrnip'

    def __hash__(self):
        return hash((self.message, self.code))

    def __call__(self, value):
        value = normalize_digits(value)

        if not value:
            return None

        if not value.isdigit():
            raise ValidationError(self.message, code=self.code)

        if len(value) == 13:
            return OGRNValidator()(value)

        if len(value) == 15:
            return OGRNIPValidator()(value)

        raise ValidationError(
            message='ОГРН должен содержать 13 цифр, ОГРНИП — 15 цифр', code='invalid_ogrn_or_ogrnip_length'
        )

    def __eq__(self, other):
        return isinstance(other, OGRNOrOGRNIPValidator)
