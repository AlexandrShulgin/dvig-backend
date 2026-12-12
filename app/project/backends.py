from re import (
    sub,
    compile as re_compile,
)

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.contrib.auth.backends import ModelBackend

import phonenumbers

from core.models import filter_by_email


User = get_user_model()

LOGIN_KWARG_CANDIDATES: tuple = (User.USERNAME_FIELD, 'login', 'email', 'phone', 'user')


class CustomUserBackend(ModelBackend):
    """Кастомный backend для аутентификации по username, email или phone"""

    def authenticate(self, request, username=None, password=None, **kwargs) -> User | None:
        """Аутентифицирует пользователя по username/email/phone"""

        if username is None:
            username = self._get_login_from_kwargs(kwargs)
        if username is None or password is None:
            return None

        username = str(username).strip()
        if not username:
            return None

        # Пытаемся найти пользователя
        user: User | None = self._get_user_by_credentials(username=username)
        if user and self.user_can_authenticate(user=user) and user.check_password(raw_password=password):
            return user

        return None

    @staticmethod
    def _get_user_queryset():
        return User._default_manager.select_related('city').defer('city__extra_data')

    def _get_user(self, **lookup) -> User | None:
        try:
            return self._get_user_queryset().get(**lookup)
        except User.DoesNotExist, User.MultipleObjectsReturned:
            return None

    @staticmethod
    def _get_login_from_kwargs(kwargs: dict) -> str | None:
        for key in LOGIN_KWARG_CANDIDATES:
            value = kwargs.get(key)
            if value:
                return value

        return None

    @staticmethod
    def _looks_like_phone(username: str) -> bool:
        """
        Расширенная проверка: строка выглядит как номер телефона, если содержит только
        разрешённые символы (цифры, +, -, пробелы, скобки, точки, слэши) и
        не содержит email-символов (@). Опционально: минимум 7 цифр.
        Поддерживает форматы: +7(999)123-45-67, 8-999.123/45.67, 79991234567 и т.д.
        """

        # Базовый regex: цифры + распространённые разделители
        phone_pattern = re_compile(pattern=r'^[\d\s\-\+\(\)\[\]\.\/]+$')

        stripped = username.strip()
        if not phone_pattern.match(stripped):
            return False

        # Исключаем, если есть @ (fallback на email-проверку)
        if '@' in stripped:
            return False

        # Опционально: проверка на минимальное количество цифр (минимум 7, чтобы отсечь мусор)
        digit_count = len(sub(pattern=r'[^\d]', repl='', string=stripped))  # Удаляем не-цифры и считаем

        return digit_count >= 7  # Для мобильных номеров; для US - 10, но гибко

    def _get_user_by_credentials(self, username: str) -> User | None:
        """Определяет тип credentials и ищет пользователя"""

        # Сначала проверяем, является ли это email
        if '@' in username:
            try:
                return filter_by_email(self._get_user_queryset(), username).get()
            except User.DoesNotExist, User.MultipleObjectsReturned:
                return None

        # Проверяем, является ли это номером телефона (простая эвристика: начинается с + или цифры)
        if self._looks_like_phone(username):
            try:
                # Парсим и нормализуем номер (E.164 формат)
                parsed_number = phonenumbers.parse(username, region='RU')  # region=None для автоопределения региона
                if phonenumbers.is_valid_number(parsed_number):
                    normalized_phone = phonenumbers.format_number(parsed_number, phonenumbers.PhoneNumberFormat.E164)
                    return self._get_user(phone=normalized_phone)
                # Некорректный номер - не ищем
                return None
            except (
                User.DoesNotExist,
                User.MultipleObjectsReturned,
                phonenumbers.NumberParseException,
                ValidationError,
            ):
                # Ошибка парсинга - не ищем
                return None

        # Иначе — стандартный username
        try:
            return self._get_user(username__iexact=username)
        except User.DoesNotExist, User.MultipleObjectsReturned:
            return None

    def get_user(self, user_id: int) -> User | None:
        """Стандартный метод для получения пользователя по ID"""

        return self._get_user(pk=user_id)
