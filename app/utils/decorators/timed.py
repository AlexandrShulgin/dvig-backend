import logging

from time import perf_counter_ns
from functools import wraps


logger = logging.getLogger(__name__)


def timed(
    *,
    logger: logging.Logger = logger,
    level: int = logging.INFO,
    precision: int = 9,
    extra_msg: str | None = None,
):
    """
    Декоратор для измерения времени выполнения функции

    :param logger: Используемый logger
    :param level: Уровень логирования
    :param precision: Точность измерения времени (знаков после запятой)
    :param extra_msg: Дополнительное сообщение для логирования
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            start_time: int = perf_counter_ns()
            try:
                result = func(*args, **kwargs)
            finally:
                end_time: int = perf_counter_ns()
                elapsed: float | int = (end_time - start_time) / 1e9  # наносекунды в секунды

                base_msg: str = f'Функция {func.__name__} выполнена за {elapsed:.{precision}f} сек'
                logger.log(level, f'{base_msg} [{extra_msg}]' if extra_msg else base_msg)

            return result

        return wrapper

    return decorator
