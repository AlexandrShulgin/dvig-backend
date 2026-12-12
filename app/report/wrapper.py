from typing import Any, ClassVar

from io import BytesIO
from uuid import uuid4
from datetime import date, datetime, timedelta
from dataclasses import field, dataclass

from django import forms
from django.utils import timezone
from django.core.files.base import ContentFile
from django.core.files.storage import storages

from openpyxl import Workbook

from common.forms import get_unfold_widget

from .models import Report, ReportStatus


def default_report_start_date() -> date:
    return timezone.localdate() - timedelta(days=30)


def default_report_end_date() -> date:
    return timezone.localdate()


@dataclass(frozen=True)
class ReportParameter:
    """Описание входного фильтра отчета для автоматической формы запуска."""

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


class ReportConfigError(Exception):
    """Исключение для ошибок в настройке отчета"""

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class ReportCancelledError(Exception):
    """Исключение для остановленного формирования отчета."""


class ReportWrapper:
    """Базовый класс для Excel-отчетов"""

    permission_required: ClassVar[str | tuple[str, ...] | None] = None
    input_parameters: ClassVar[tuple[ReportParameter, ...]] = ()

    default_input_parameters: ClassVar[tuple[ReportParameter, ...]] = (
        ReportParameter(
            name='start_date',
            field_class=forms.DateField,
            label='Дата начала',
            initial=default_report_start_date,
        ),
        ReportParameter(
            name='end_date',
            field_class=forms.DateField,
            label='Дата окончания',
            initial=default_report_end_date,
        ),
    )

    def __init__(self, *, requested_by=None, raise_errors: bool = True):
        if not self.__class__.__doc__:
            raise ReportConfigError(f'Нет __doc__ для {self.__class__.__name__}')

        self.name = self.__class__.__name__.strip()
        self.description = self.__class__.__doc__.strip()
        self.requested_by = requested_by
        self.raise_errors = raise_errors
        self.report: Report | None = None
        self._bound_report: Report | None = None

    def scope_sellers(self, queryset, seller: str = 'all', *, field: str = 'seller_id'):
        """Ограничивает queryset доступными пользователю продавцами"""
        from seller.permissions import get_user_sellers

        if self.requested_by and self.requested_by.is_superuser:
            allowed_ids = None
        else:
            allowed_ids = tuple(get_user_sellers(self.requested_by).values_list('pk', flat=True))

        if seller != 'all':
            seller_id = int(seller)
            if allowed_ids is not None and seller_id not in allowed_ids:
                raise PermissionError('Нет доступа к данным выбранного продавца')
            return queryset.filter(**{field: seller_id})

        if allowed_ids is None:
            return queryset
        return queryset.filter(**{f'{field}__in': allowed_ids})

    def scope_pickup_points(self, queryset, pickup_point: str = 'all', *, field: str = 'pickup_point_id'):
        """Ограничивает queryset ПВЗ, принадлежащими запросившему владельцу"""
        from pickup.models import PickupPoint

        if self.requested_by and self.requested_by.is_superuser:
            allowed_ids = None
        else:
            allowed_ids = tuple(PickupPoint.objects.filter(owner=self.requested_by).values_list('pk', flat=True))

        if pickup_point != 'all':
            point_id = int(pickup_point)
            if allowed_ids is not None and point_id not in allowed_ids:
                raise PermissionError('Нет доступа к данным выбранного ПВЗ')
            return queryset.filter(**{field: point_id})

        if allowed_ids is None:
            return queryset
        return queryset.filter(**{f'{field}__in': allowed_ids})

    @staticmethod
    def validate_period(parameters: dict[str, Any]) -> None:
        """Проверяет общие границы периода отчёта"""
        start_date = parameters.get('start_date')
        end_date = parameters.get('end_date')
        if not start_date or not end_date:
            return
        if end_date < start_date:
            raise ValueError('Дата окончания не может быть раньше даты начала')
        if (end_date - start_date).days >= 366:
            raise ValueError('Период отчёта не может быть больше 366 дней')

    @classmethod
    def get_permission_required(cls) -> tuple[str, ...]:
        """Возвращает права, необходимые для формирования отчета."""

        if cls.permission_required is None:
            return ()

        if isinstance(cls.permission_required, str):
            return (cls.permission_required,)

        return tuple(cls.permission_required)

    @classmethod
    def has_run_permission(cls, user) -> bool:
        """Проверяет право пользователя на формирование конкретного отчета."""

        if not user or not user.is_authenticated:
            return False

        if user.is_superuser:
            return True

        permissions = cls.get_permission_required()
        if not permissions:
            return False

        return user.has_perms(permissions)

    @classmethod
    def get_parameters(cls) -> tuple[ReportParameter, ...]:
        """Возвращает дефолтные даты и пользовательские фильтры отчета."""

        parameters = (*cls.default_input_parameters, *cls.input_parameters)
        names = [parameter.name for parameter in parameters]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ReportConfigError(f'Дублирующиеся имена параметров отчета: {duplicates}')

        return parameters

    @classmethod
    def get_parameter_fields(cls) -> dict[str, forms.Field]:
        """Возвращает поля формы запуска для входных фильтров отчета."""

        return {parameter.name: parameter.get_form_field() for parameter in cls.get_parameters()}

    @staticmethod
    def _serialize_value(value: Any) -> Any:
        if isinstance(value, datetime | date):
            return value.isoformat()

        return value

    @classmethod
    def serialize_run_parameters(cls, parameters: dict[str, Any]) -> dict[str, Any]:
        """Готовит параметры формы к передаче в Celery."""

        return {key: cls._serialize_value(value) for key, value in parameters.items()}

    @classmethod
    def deserialize_run_parameters(cls, parameters: dict[str, Any]) -> dict[str, Any]:
        """Восстанавливает параметры запуска внутри Celery worker."""

        restored = dict(parameters)
        for field_name in ('start_date', 'end_date'):
            value = restored.get(field_name)
            if isinstance(value, str):
                restored[field_name] = date.fromisoformat(value)

        return restored

    @classmethod
    def cleanup_serialized_run_parameters(cls, parameters: dict[str, Any]):
        """Очищает временные ресурсы, созданные при сериализации параметров."""

    def create_report_run(
        self,
        status: ReportStatus = ReportStatus.NEW,
        *,
        requested_by=None,
        run_parameters: dict[str, Any] | None = None,
    ) -> Report:
        """Создаёт запись формирования отчета."""

        report_requested_by = requested_by if requested_by is not None else self.requested_by
        started_at = timezone.now() if status == ReportStatus.IN_PROGRESS else None
        queued_at = timezone.now() if status == ReportStatus.NEW else None
        return Report.objects.create(
            name=self.name,
            description=self.description,
            status=status,
            requested_by=report_requested_by,
            queued_at=queued_at,
            run_parameters=run_parameters or {},
            started_at=started_at,
        )

    def bind_report_run(self, report: Report):
        """Привязывает заранее созданную запись отчета к следующему запуску."""

        self._bound_report = report
        if self.requested_by is None:
            self.requested_by = report.requested_by

    def _is_cancelled(self) -> bool:
        if not self.report:
            return False

        return Report.objects.filter(pk=self.report.pk, status=ReportStatus.CANCELLED).exists()

    def _raise_if_cancelled(self):
        if self._is_cancelled():
            raise ReportCancelledError('Report generation was cancelled')

    def _get_report_run(self, parameters: dict[str, Any]) -> Report:
        if self._bound_report:
            report = self._bound_report
            self._bound_report = None
            report.refresh_from_db(fields=['status'])
            if report.status != ReportStatus.CANCELLED:
                report.update_status(ReportStatus.IN_PROGRESS)
            return report

        run_parameters = {'parameters': self.serialize_run_parameters(parameters)}
        return self.create_report_run(
            status=ReportStatus.IN_PROGRESS,
            requested_by=self.requested_by,
            run_parameters=run_parameters,
        )

    @staticmethod
    def _get_excel_content(result: Workbook | bytes | bytearray) -> ContentFile:
        if isinstance(result, Workbook):
            buffer = BytesIO()
            result.save(buffer)
            return ContentFile(buffer.getvalue())

        if isinstance(result, bytes | bytearray):
            return ContentFile(bytes(result))

        raise ReportConfigError('build_workbook должен вернуть openpyxl.Workbook или bytes Excel-файла')

    def get_storage_name(self) -> str:
        return f'reports/{self.name}/{uuid4().hex}.xlsx'

    def save_result_file(self, result: Workbook | bytes | bytearray) -> str:
        """Сохраняет Excel-файл результата в private storage и привязывает его к отчету."""

        if not self.report:
            raise ReportConfigError('Report run was not initialized')

        storage_name = storages['private'].save(name=self.get_storage_name(), content=self._get_excel_content(result))
        self.report.result_file = storage_name
        self.report.save(update_fields=['result_file', 'updated_at'])
        return storage_name

    def build_workbook(self, *, requested_by, **parameters) -> Workbook | bytes | bytearray:
        """Формирует Excel-файл отчета."""

        raise NotImplementedError('Метод build_workbook должен быть реализован в дочернем классе')

    def _run(self, **parameters) -> str | None:
        self.validate_period(parameters)
        self.report = self._get_report_run(parameters)
        if self.report.status == ReportStatus.CANCELLED:
            return None

        self._raise_if_cancelled()
        # Убираем служебные поля из параметров, передаваемых в отчет
        parameters.pop('requested_by', None)
        result = self.build_workbook(requested_by=self.requested_by, **parameters)
        self._raise_if_cancelled()
        storage_name = self.save_result_file(result)
        self.report.update_status(ReportStatus.SUCCESS)

        return storage_name

    def _handle_run_cancelled(self):
        if self.report and self.report.status != ReportStatus.CANCELLED:
            self.report.update_status(ReportStatus.CANCELLED)

    def _handle_run_error(self):
        if self.report and self.report.status not in {ReportStatus.ERROR, ReportStatus.CANCELLED}:
            self.report.update_status(ReportStatus.ERROR)

    def run(self, *, raise_errors: bool | None = None, **parameters) -> str | None:
        """Запускает формирование отчета и обновляет lifecycle-статусы."""

        should_raise = self.raise_errors if raise_errors is None else raise_errors

        try:
            return self._run(**parameters)
        except ReportCancelledError:
            self._handle_run_cancelled()
            if should_raise:
                raise
        except Exception:
            self._handle_run_error()
            if should_raise:
                raise

        return None

    def start_with_parameters(self, **parameters):
        """Запускает формирование отчета из формы админки."""

        return self.run(**parameters)
