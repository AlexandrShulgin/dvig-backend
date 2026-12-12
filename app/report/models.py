from uuid import uuid4
from pathlib import PurePosixPath

from django.db import models
from django.conf import settings
from django.utils import timezone
from django.core.validators import FileExtensionValidator

from common.fields import SmartForeignKey
from common.models import OnlyTimeStampedModel
from common.choices import BaseTextChoices
from project.storages import private_media_storage


class ReportStatus(BaseTextChoices):
    NEW = 'new', 'Новый'
    IN_PROGRESS = 'in_progress', 'В процессе'
    SUCCESS = 'success', 'Успешно'
    ERROR = 'error', 'Ошибка'
    CANCELLED = 'cancelled', 'Отменено'


TERMINAL_STATUSES = {ReportStatus.SUCCESS, ReportStatus.ERROR, ReportStatus.CANCELLED}


def report_upload_to(instance, filename: str) -> str:
    suffix = PurePosixPath(filename).suffix or '.xlsx'
    return f'reports/{instance.name}/{uuid4().hex}{suffix}'


class Report(OnlyTimeStampedModel):
    """Сформированный отчет"""

    uuid: str = models.UUIDField(verbose_name='UUID', unique=True, default=uuid4)
    name: str = models.CharField(verbose_name='Название отчета', max_length=128)
    description: str = models.CharField(verbose_name='Описание', max_length=255, null=True, blank=True)

    status: str = models.CharField(
        verbose_name='Статус', choices=ReportStatus, default=ReportStatus.NEW, max_length=ReportStatus.get_max_length()
    )

    celery_task_id: str = models.CharField(
        verbose_name='Celery task ID', max_length=255, null=True, blank=True, db_index=True
    )
    requested_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Запросил',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='report_runs',
    )
    queued_at = models.DateTimeField(verbose_name='Поставлен в очередь', null=True, blank=True, db_index=True)
    run_parameters: dict = models.JSONField(verbose_name='Параметры запуска', default=dict, blank=True)

    result_file = models.FileField(
        verbose_name='Файл отчета',
        storage=private_media_storage,
        upload_to=report_upload_to,
        max_length=512,
        null=True,
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=['xlsx'])],
    )

    started_at = models.DateTimeField(verbose_name='Запущен', null=True, blank=True, db_index=True)
    finished_at = models.DateTimeField(verbose_name='Завершён', null=True, blank=True, db_index=True)

    error_log = models.TextField(verbose_name='Лог ошибок', blank=True, default='')

    class Meta:
        verbose_name = 'Отчет'
        verbose_name_plural = 'Отчеты'
        ordering = ('-created_at',)
        indexes = [
            models.Index(fields=('status', 'created_at')),
            models.Index(fields=('requested_by', 'created_at')),
        ]

    def __str__(self):
        return f'{self.name} - {self.uuid}'

    @property
    def result_file_name(self) -> str:
        return PurePosixPath(self.result_file.name).name if self.result_file else ''

    def update_status(self, status: ReportStatus):
        now = timezone.now()

        self.status = status
        update_fields = ['status', 'updated_at']

        if status == ReportStatus.IN_PROGRESS and not self.started_at:
            self.started_at = now
            update_fields.append('started_at')

        if status in TERMINAL_STATUSES:
            self.finished_at = now
            update_fields.append('finished_at')

        self.save(update_fields=update_fields)
