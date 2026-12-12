from time import monotonic
from uuid import uuid4

from django.db import models
from django.conf import settings
from django.utils import timezone
from django.db.models import F, Value
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db.models.functions import Now, Concat

from common.fields import SmartForeignKey
from common.models import BaseTimeStampedModel, OnlyTimeStampedModel
from common.choices import BaseTextChoices
from common.constraints import SmartUniqueConstraint


class ETLStatus(BaseTextChoices):
    NEW = 'new', 'Новый'
    WAITING = 'waiting', 'Ожидает'
    IN_PROGRESS = 'in_progress', 'В процессе'
    SUCCESS = 'success', 'Успешно'
    PARTIAL = 'partial', 'Выполнено частично'
    ERROR = 'error', 'Ошибка'
    CANCELLED = 'cancelled', 'Отменено'


TERMINAL_STATUSES = {ETLStatus.SUCCESS, ETLStatus.PARTIAL, ETLStatus.ERROR, ETLStatus.CANCELLED}
PROGRESS_UPDATE_INTERVAL_SECONDS = 1
PROGRESS_UPDATE_MIN_DELTA = 0.1


class ETL(BaseTimeStampedModel):
    """ETL Процесс"""

    uuid: str = models.UUIDField(verbose_name='UUID', unique=True, default=uuid4)
    name: str = models.CharField(verbose_name='Название ETL', max_length=128)
    description: str = models.CharField(verbose_name='Описание', max_length=255, null=True, blank=True)

    steps_count: int = models.PositiveSmallIntegerField(verbose_name='Кол-во шагов')

    status: str = models.CharField(
        verbose_name='Статус', choices=ETLStatus, default=ETLStatus.NEW, max_length=ETLStatus.get_max_length()
    )

    celery_task_id: str = models.CharField(
        verbose_name='Celery task ID', max_length=255, null=True, blank=True, db_index=True
    )
    queued_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Поставил в очередь',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='etl_runs',
    )
    queued_at = models.DateTimeField(verbose_name='Поставлен в очередь', null=True, blank=True, db_index=True)
    run_parameters: dict = models.JSONField(verbose_name='Параметры запуска', default=dict, blank=True)

    started_at = models.DateTimeField(verbose_name='Запущен', null=True, blank=True, db_index=True)
    finished_at = models.DateTimeField(verbose_name='Завершён', null=True, blank=True, db_index=True)

    class Meta:
        verbose_name = 'Экземпляр ETL'
        verbose_name_plural = 'Экземпляры ETL'
        ordering = ('-created_at',)
        indexes = [
            models.Index(fields=('status', 'created_at')),
        ]

    def __str__(self):
        return f'{self.name} - {self.uuid}'

    def update_status(self, status: ETLStatus):
        now = timezone.now()

        self.status = status
        update_fields = ['status', 'updated_at']

        if status == ETLStatus.IN_PROGRESS and not self.started_at:
            self.started_at = now
            update_fields.append('started_at')

        if status in TERMINAL_STATUSES:
            self.finished_at = now
            update_fields.append('finished_at')

        self.save(update_fields=update_fields)


class ETLStep(OnlyTimeStampedModel):
    """Этап ETL"""

    etl: ETL = SmartForeignKey(ETL, on_delete=models.CASCADE)

    name: str = models.CharField(verbose_name='Название', max_length=128)
    func: str = models.CharField(verbose_name='Функция', max_length=64)
    step: int = models.PositiveSmallIntegerField(verbose_name='Шаг')

    log: str = models.TextField(verbose_name='Лог', default='', blank=True)

    data_size: int = models.PositiveBigIntegerField(verbose_name='Размер данных', null=True, blank=True)
    processed_count: int = models.PositiveBigIntegerField(verbose_name='Обработано строк', null=True, blank=True)

    progress: float = models.FloatField(
        verbose_name='Прогресс', null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(100)]
    )

    status: str = models.CharField(
        verbose_name='Статус', choices=ETLStatus, default=ETLStatus.NEW, max_length=ETLStatus.get_max_length()
    )

    started_at = models.DateTimeField(verbose_name='Запущен', null=True, blank=True, db_index=True)
    finished_at = models.DateTimeField(verbose_name='Завершён', null=True, blank=True, db_index=True)

    class Meta:
        verbose_name = 'Этап ETL'
        verbose_name_plural = 'Этапы ETL'
        default_related_name = 'steps'
        ordering = ('etl', 'step')
        constraints = [
            SmartUniqueConstraint(fields=('etl', 'step')),
        ]
        indexes = [
            models.Index(fields=('etl', 'step')),
            models.Index(fields=('status', 'created_at')),
        ]

    def __str__(self):
        return f'{self.etl} - #{self.step} {self.name}'

    @property
    def data_size_humanize(self) -> str | None:
        """Вывод data_size в читаемом формате"""

        return f'{round(self.data_size / 1048576, 3)} MB' if self.data_size else None  # 1048576 = 1024 * 1024

    @property
    def average_time_per_item(self) -> float | None:
        if not self.processed_count:
            return None

        started_at = self.started_at or self.created_at
        finished_at = self.finished_at
        if not finished_at and self.status == ETLStatus.IN_PROGRESS:
            finished_at = timezone.now()

        finished_at = finished_at or self.updated_at or timezone.now()
        elapsed_seconds = max((finished_at - started_at).total_seconds(), 0)
        return elapsed_seconds / self.processed_count

    def add_log(self, text: str):
        self.__class__.objects.filter(id=self.pk).update(log=Concat(F('log'), Value(text + '\n')), updated_at=Now())

    def update_progress(self, progress: float):
        """Обновление прогресса выполнения"""

        progress = round(min(max(float(progress), 0), 100), 2)
        saved_progress = getattr(self, '_saved_progress', self.progress)
        saved_at = getattr(self, '_progress_saved_at', None)
        now = monotonic()

        self.progress = progress
        if progress == saved_progress:
            return
        if progress < 100 and saved_at is not None:
            update_too_soon = now - saved_at < PROGRESS_UPDATE_INTERVAL_SECONDS
            change_too_small = abs(progress - saved_progress) < PROGRESS_UPDATE_MIN_DELTA
            if update_too_soon or change_too_small:
                return

        self.save(update_fields=['progress', 'updated_at'])
        self._saved_progress = progress
        self._progress_saved_at = now

    def update_status(self, status: ETLStatus):
        """Обновление статуса ETLStep, и ETL в случае ошибки"""

        now = timezone.now()
        self.status = status

        update_fields = ['status', 'updated_at']

        if status == ETLStatus.IN_PROGRESS and not self.started_at:
            self.started_at = now
            update_fields.append('started_at')

        if status in TERMINAL_STATUSES:
            self.finished_at = now
            update_fields.append('finished_at')

        if status == ETLStatus.ERROR:
            self.etl.update_status(ETLStatus.ERROR)

        if status == ETLStatus.CANCELLED:
            self.etl.update_status(ETLStatus.CANCELLED)

        if status == ETLStatus.SUCCESS:
            self.progress = 100
            update_fields.append('progress')

        self.save(update_fields=update_fields)

    def update_data_size(self, data_size: int):
        """Обновление объёма переданных данных"""

        self.data_size = data_size
        self.save(update_fields=['data_size', 'updated_at'])

    def update_processed_count(self, processed_count: int | None):
        """Обновление количества обработанных строк."""

        if processed_count is None:
            return

        self.processed_count = max(int(processed_count), 0)
        self.save(update_fields=['processed_count', 'updated_at'])

    def finish_success(self, *, data_size: int, processed_count: int | None, status=ETLStatus.SUCCESS):
        """Фиксирует успешное завершение шага одним обновлением."""

        now = timezone.now()
        self.status = status
        self.progress = 100
        self.data_size = data_size

        update_fields = ['status', 'progress', 'data_size', 'updated_at']

        if processed_count is not None:
            self.processed_count = max(int(processed_count), 0)
            update_fields.append('processed_count')

        if not self.finished_at:
            self.finished_at = now
            update_fields.append('finished_at')

        self.save(update_fields=update_fields)
