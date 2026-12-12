from typing import Any, ClassVar

from logging import INFO, DEBUG, ERROR, Handler, WARNING, CRITICAL, Formatter, getLogger, LogRecord

from time import monotonic
from dataclasses import field, dataclass
from collections.abc import Sized, Callable

from django import forms
from django.utils import timezone

from celery import current_task
from pympler.asizeof import asizeof

from common.forms import get_unfold_widget

from .models import ETL, ETLStep, ETLStatus


FlowFunction = Callable[[Any, Any], Any]

ETL_DEFAULT_LOG_LEVEL = 'INFO'
ETL_LOG_FLUSH_INTERVAL_SECONDS = 1
ETL_LOG_BUFFER_SIZE = 100
ETL_LOG_LEVELS = {
    'DEBUG': DEBUG,
    'INFO': INFO,
    'WARNING': WARNING,
    'ERROR': ERROR,
    'CRITICAL': CRITICAL,
}
ETL_LOG_LEVEL_CHOICES = tuple((level, level) for level in ETL_LOG_LEVELS)


@dataclass(frozen=True)
class ETLParameter:
    """Описание входного параметра ETL для автоматической формы запуска."""

    name: str
    field_class: type[forms.Field] = forms.CharField
    label: str | None = None
    required: bool = True
    initial: Any = None
    help_text: str = ''
    choices: Any = None
    widget: type[forms.Widget] | forms.Widget | None = None
    field_kwargs: dict[str, Any] = field(default_factory=dict)

    def get_form_field(self) -> forms.Field:
        kwargs = {
            'label': self.label,
            'required': self.required,
            'initial': self.initial,
            'help_text': self.help_text,
            **self.field_kwargs,
        }

        if self.choices is not None:
            kwargs['choices'] = self.choices() if callable(self.choices) else self.choices

        if self.widget is not None:
            kwargs['widget'] = self.widget() if isinstance(self.widget, type) else self.widget
        elif 'widget' not in kwargs:
            kwargs['widget'] = get_unfold_widget(self.field_class)

        return self.field_class(**kwargs)


def flow(step: int):
    """Декоратор для обозначения этапов ETL и их порядка"""

    if step < 1:
        raise ValueError('Номер этапа ETL должен быть положительным числом')

    def decorator(func):
        func._flow_step = step
        return func

    return decorator


class ETLError(Exception):
    """Исключение для ошибок в процессе работы ETL"""

    def __init__(self, message: str, result: Any = None):
        self.message = message
        self.result = result
        super().__init__(message)


class ETLConfigError(Exception):
    """Исключение для ошибок в процессе настройки ETL"""

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class ETLCancelledError(Exception):
    """Исключение для остановленного ETL."""


class CustomLoggingHandler(Handler):
    """Кастомный обработчик логов для интеграции с ETL"""

    def __init__(self, callback: Callable[[str], None]):
        super().__init__()
        self.callback = callback

    def emit(self, record: LogRecord) -> None:
        """Отправляет сообщение в лог и callback"""

        self.callback(self.format(record))


class ETLWrapper:
    """Базовый класс для ETL-процессов"""

    permission_required: ClassVar[str | tuple[str, ...] | None] = None
    input_parameters: ClassVar[tuple[ETLParameter, ...]] = ()
    concurrency_key: ClassVar[str | None] = None
    concurrency_timeout: ClassVar[int] = 60 * 60 * 6

    def __init__(
        self,
        logging_extra: bool = False,
        log_level: str | int | None = ETL_DEFAULT_LOG_LEVEL,
        raise_errors: bool = True,
    ):
        """Инициализация"""

        if not self.__class__.__doc__:
            raise ETLConfigError(f'Нет __doc__ для {self.__class__.__name__}')

        self.name = self.__class__.__name__.strip()
        self.description = self.__class__.__doc__.strip()

        self.logger = getLogger(self.name)
        self.handler: CustomLoggingHandler | None = None
        self._previous_logger_level: int | None = None

        self.flows = self._get_flow_functions()
        self.step_count = len(self.flows)
        self.etl: ETL | None = None
        self.current_step: ETLStep | None = None
        self._bound_etl: ETL | None = None
        self._log_buffer: list[str] = []
        self._log_buffer_step: ETLStep | None = None
        self._last_log_flush_at: float | None = None

        self.logging_extra = logging_extra
        self.log_level = self._normalize_log_level(log_level)
        self.raise_errors = raise_errors
        self._partial_run = False
        self._partial_step = False

        self._check_flows()

    @staticmethod
    def _normalize_log_level(log_level: str | int | None) -> int:
        if log_level is None:
            return ETL_LOG_LEVELS[ETL_DEFAULT_LOG_LEVEL]

        if isinstance(log_level, int) and log_level in ETL_LOG_LEVELS.values():
            return log_level

        if isinstance(log_level, str):
            normalized_log_level = log_level.upper()
            if normalized_log_level in ETL_LOG_LEVELS:
                return ETL_LOG_LEVELS[normalized_log_level]

        raise ETLConfigError(f'log_level должен быть одним из: {", ".join(ETL_LOG_LEVELS)}')

    @staticmethod
    def _get_processed_count(step_input: Any, result: Any) -> int | None:
        ignored_types = (str, bytes, bytearray)

        if step_input is not None and isinstance(step_input, Sized) and not isinstance(step_input, ignored_types):
            return len(step_input)

        if isinstance(result, Sized) and not isinstance(result, ignored_types):
            return len(result)

        return None

    def _check_flows(self):
        """Проверяем правильность настроек перед запуском"""

        if not self.flows:
            raise ETLConfigError(f'Не найдены этапы ETL для {self.__class__.__name__}')

        step_numbers = []
        for func in self.flows:
            step_number = func._flow_step
            step_numbers.append(step_number)
            if not func.__doc__:
                raise ETLConfigError(f'Нет __doc__ для #{step_number} {func.__name__}')

        duplicates = sorted({step for step in step_numbers if step_numbers.count(step) > 1})
        if duplicates:
            raise ETLConfigError(f'Дублирующиеся номера этапов ETL: {duplicates}')

        expected_steps = list(range(1, len(step_numbers) + 1))
        if sorted(step_numbers) != expected_steps:
            raise ETLConfigError(f'Номера этапов ETL должны идти подряд: {expected_steps}')

    def _attach_log_handler(self):
        """Подключает обработчик логов на время одного запуска."""

        self.handler = CustomLoggingHandler(self._process_log_message)
        self.handler.setFormatter(Formatter('%(levelname)s | %(message)s'))
        self.handler.setLevel(self.log_level)

        if self.log_level < self.logger.getEffectiveLevel():
            self._previous_logger_level = self.logger.level
            self.logger.setLevel(self.log_level)

        self.logger.addHandler(self.handler)

    def _detach_log_handler(self):
        """Снимает обработчик логов, чтобы следующие запуски не дублировали сообщения."""

        try:
            self._flush_log_buffer()
        finally:
            if self.handler:
                self.logger.removeHandler(self.handler)
                self.handler = None

            if self._previous_logger_level is not None:
                self.logger.setLevel(self._previous_logger_level)
                self._previous_logger_level = None

    def _process_log_message(self, message: str):
        """Обрабатывает сообщение лога и сохраняет его в текущем шаге"""

        if not self.current_step or not message:
            return

        if self._log_buffer_step and self._log_buffer_step.pk != self.current_step.pk:
            self._flush_log_buffer()

        now = monotonic()
        if self._last_log_flush_at is None:
            self._last_log_flush_at = now

        current_time = timezone.now().strftime('%d.%m.%Y %H:%M:%S')
        self._log_buffer.append(f'[{current_time}] {message}')
        self._log_buffer_step = self.current_step

        buffer_is_full = len(self._log_buffer) >= ETL_LOG_BUFFER_SIZE
        flush_is_due = now - self._last_log_flush_at >= ETL_LOG_FLUSH_INTERVAL_SECONDS
        if buffer_is_full or flush_is_due:
            self._flush_log_buffer()

    def _flush_log_buffer(self):
        """Сохраняет накопленные сообщения одним запросом"""

        if self._log_buffer_step and self._log_buffer:
            self._log_buffer_step.add_log('\n'.join(self._log_buffer))

        self._log_buffer.clear()
        self._log_buffer_step = None
        self._last_log_flush_at = monotonic()

    def _is_cancelled(self) -> bool:
        """Проверяет, был ли запуск ETL отменён извне."""

        if not self.etl:
            return False

        return ETL.objects.filter(pk=self.etl.pk, status=ETLStatus.CANCELLED).exists()

    def _raise_if_cancelled(self):
        if self._is_cancelled():
            raise ETLCancelledError('ETL was cancelled')

    @classmethod
    def _get_flow_functions(cls) -> list[FlowFunction]:
        """Возвращает функции этапов ETL, отсортированные по порядку"""

        functions = [
            getattr(cls, attr_name) for attr_name in dir(cls) if hasattr(getattr(cls, attr_name), '_flow_step')
        ]

        return sorted(functions, key=lambda func: func._flow_step)

    def create_etl_run(
        self,
        status: ETLStatus = ETLStatus.NEW,
        *,
        queued_by=None,
        run_parameters: dict[str, Any] | None = None,
    ) -> ETL:
        """Создаёт запись запуска ETL."""

        started_at = timezone.now() if status == ETLStatus.IN_PROGRESS else None
        queued_at = timezone.now() if status == ETLStatus.NEW else None
        return ETL.objects.create(
            name=self.name,
            description=self.description,
            steps_count=self.step_count,
            status=status,
            queued_by=queued_by,
            queued_at=queued_at,
            run_parameters=run_parameters or {},
            started_at=started_at,
            celery_task_id=current_task.request.id if current_task and status == ETLStatus.IN_PROGRESS else None,
        )

    def bind_etl_run(self, etl: ETL):
        """Привязывает заранее созданную запись ETL к следующему запуску."""

        self._bound_etl = etl

    def mark_partial(self, message: str):
        """Отмечает неполное выполнение текущего шага и запуска, сохраняя причину в логе"""

        self._partial_run = True
        self._partial_step = True
        self.logger.warning('Частичное выполнение: %s', message)

    def _run_step(self, func: FlowFunction, step_index: int, result: Any) -> Any:
        """Выполняет один шаг ETL"""

        if not self.etl:
            raise ETLError(message='ETL run was not initialized', result=result)

        step_input = result
        self._partial_step = False
        self._flush_log_buffer()

        self.current_step = ETLStep.objects.create(
            etl=self.etl,
            step=step_index,
            name=func.__doc__.strip(),
            func=func.__name__,
            status=ETLStatus.IN_PROGRESS,
            started_at=timezone.now(),
        )
        self.logger.info(f'Starting stage {step_index} of {self.step_count}: {func.__doc__.strip()}')

        try:
            result = func(self, result)
            self._raise_if_cancelled()
        except ETLCancelledError:
            self._handle_step_cancelled()
            raise
        except Exception as e:
            self._handle_step_error(e, result)
            raise ETLError(message=f'Error running stage {step_index} of {self.step_count}: {e}', result=result) from e
        else:
            self._handle_step_success(func, step_index, step_input, result)

        return result

    def _handle_step_error(self, error: Exception, result: Any):
        """Обрабатывает ошибку на этапе ETL"""

        if self.current_step:
            self.current_step.update_status(ETLStatus.ERROR)

        self.logger.error(error, extra={'json': result} if self.logging_extra else None)

    def _handle_step_cancelled(self):
        """Обрабатывает отмену этапа ETL."""

        if self.current_step and self.current_step.status == ETLStatus.IN_PROGRESS:
            self.current_step.update_status(ETLStatus.CANCELLED)

    def _handle_step_success(self, func: FlowFunction, step_index: int, step_input: Any, result: Any):
        """Обрабатывает успешное завершение этапа ETL."""

        if not self.current_step:
            raise ETLError(message=f'ETL step {step_index} was not initialized', result=result)

        data_size = asizeof(result)
        self.current_step.finish_success(
            data_size=data_size,
            processed_count=(
                self.current_step.processed_count
                if self.current_step.processed_count is not None
                else self._get_processed_count(step_input, result)
            ),
            status=ETLStatus.PARTIAL if self._partial_step else ETLStatus.SUCCESS,
        )

        result_len: int | None = len(result) if isinstance(result, Sized) else None
        if result_len is not None:
            self.logger.info(
                msg=f'Завершили шаг {step_index} из {self.step_count}: {result_len} элементов '
                f'({round(data_size / 1048576, 3)} MB)',
                extra={'json': result} if self.logging_extra else None,
            )
        else:
            self.logger.info(
                msg=f'Завершили шаг {step_index} из {self.step_count}: {round(data_size / 1048576, 3)} MB',
                extra={'json': result} if self.logging_extra else None,
            )

    def _run(self, items: list[Any] | None = None) -> Any:
        """Запускает ETL-процесс"""

        self._partial_run = False
        if self._bound_etl:
            self.etl = self._bound_etl
            self._bound_etl = None
            self.etl.refresh_from_db(fields=['status'])
            if self.etl.status == ETLStatus.CANCELLED:
                return None
            if current_task and current_task.request.id:
                self.etl.celery_task_id = current_task.request.id
                self.etl.save(update_fields=['celery_task_id'])
            self.etl.update_status(ETLStatus.IN_PROGRESS)
        else:
            self.etl = self.create_etl_run(status=ETLStatus.IN_PROGRESS)

        self.current_step = None
        result = items

        for func in self.flows:
            self._raise_if_cancelled()
            step_index = func._flow_step
            result = self._run_step(func, step_index, result)

        self._raise_if_cancelled()
        self.etl.update_status(ETLStatus.PARTIAL if self._partial_run else ETLStatus.SUCCESS)

        return result

    def _handle_run_cancelled(self):
        """Фиксирует отмену ETL без перевода в ошибку."""

        if self.etl and self.etl.status != ETLStatus.CANCELLED:
            self.etl.update_status(ETLStatus.CANCELLED)

        if self.current_step and self.current_step.status == ETLStatus.IN_PROGRESS:
            self.current_step.update_status(ETLStatus.CANCELLED)

        self.logger.warning('ETL была отменена.')

    def _handle_run_error(self, error: Exception):
        """Обрабатывает ошибку при выполнении ETL"""

        if self.etl and self.etl.status not in {ETLStatus.ERROR, ETLStatus.CANCELLED}:
            self.etl.update_status(ETLStatus.ERROR)

        if self.current_step and self.current_step.status not in {ETLStatus.ERROR, ETLStatus.CANCELLED}:
            self.current_step.update_status(ETLStatus.ERROR)

        if isinstance(error, ETLError):
            self.logger.error(error)
        else:
            self.logger.error(error)

    def _handle_keyboard_interrupt(self):
        """Обрабатывает прерывание пользователем"""

        self._handle_run_cancelled()

    def run(self, items: list[Any] | None = None, *, raise_errors: bool | None = None) -> Any:
        """Запускает ETL и обрабатывает исключения"""

        should_raise = self.raise_errors if raise_errors is None else raise_errors
        self._attach_log_handler()

        try:
            return self._run(items)
        except ETLCancelledError:
            self._handle_run_cancelled()
            if should_raise:
                raise
        except KeyboardInterrupt:
            self._handle_keyboard_interrupt()
            if should_raise:
                raise
        except Exception as e:
            self._handle_run_error(e)
            if should_raise:
                raise
        finally:
            self._detach_log_handler()

    def start(self, *args, **kwargs):
        """Запускает ETL-процесс. Должен быть реализован в дочерних классах"""

        raise NotImplementedError('Метод start должен быть реализован в дочернем классе')

    @classmethod
    def get_permission_required(cls) -> tuple[str, ...]:
        """Возвращает права, необходимые для запуска ETL."""

        if cls.permission_required is None:
            return ()

        if isinstance(cls.permission_required, str):
            return (cls.permission_required,)

        return tuple(cls.permission_required)

    @classmethod
    def has_run_permission(cls, user) -> bool:
        """Проверяет право пользователя на запуск конкретного ETL."""

        if not user or not user.is_authenticated:
            return False

        if user.is_superuser:
            return True

        permissions = cls.get_permission_required()
        if not permissions:
            return False

        return user.has_perms(permissions)

    @classmethod
    def get_parameter_fields(cls) -> dict[str, forms.Field]:
        """Возвращает поля формы запуска для входных параметров ETL."""

        return {parameter.name: parameter.get_form_field() for parameter in cls.input_parameters}

    @classmethod
    def serialize_run_parameters(cls, parameters: dict[str, Any]) -> dict[str, Any]:
        """Готовит параметры формы к передаче в Celery."""

        return parameters

    @classmethod
    def deserialize_run_parameters(cls, parameters: dict[str, Any]) -> dict[str, Any]:
        """Восстанавливает параметры запуска внутри Celery worker."""

        return parameters

    @classmethod
    def cleanup_serialized_run_parameters(cls, parameters: dict[str, Any]):
        """Очищает временные ресурсы, созданные при сериализации параметров."""

    def start_with_parameters(self, **parameters):
        """Запускает ETL из формы админки."""

        return self.start(**parameters)
