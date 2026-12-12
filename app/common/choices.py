from django.db import models


class BaseTextChoices(models.TextChoices):
    """Доработанная реализация TextChoices"""

    @classmethod
    def get_max_length(cls) -> int:
        values = [value for value, _ in getattr(cls, 'choices', [])]
        if not values:
            raise RuntimeError(f'{cls.__name__} has no choices defined!')
        max_len = max(len(v) for v in values if v)
        return 1 << (max_len - 1).bit_length()


class WeekdayChoices(models.IntegerChoices):
    MONDAY = 1, 'Понедельник'
    TUESDAY = 2, 'Вторник'
    WEDNESDAY = 3, 'Среда'
    THURSDAY = 4, 'Четверг'
    FRIDAY = 5, 'Пятница'
    SATURDAY = 6, 'Суббота'
    SUNDAY = 7, 'Воскресенье'
