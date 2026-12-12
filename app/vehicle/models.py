from decimal import Decimal, ROUND_HALF_UP

from django.db import models
from django.db.models import F, Q
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator

from common.fields import SmartForeignKey, SmartImageField
from common.models import SlugModelMixin, SortOrderMixin, BaseTimeStampedModel
from common.choices import BaseTextChoices
from common.constraints import SmartUniqueConstraint


# Лимиты для готов выпуска, возможно стоит уменьшить
YEAR_VALIDATORS = [
    MinValueValidator(1885),
    MaxValueValidator(2100),
]


class FuelTypeChoices(BaseTextChoices):
    UNKNOWN = 'unknown', 'Неизвестно'
    GASOLINE = 'gasoline', 'Бензин'
    DIESEL = 'diesel', 'Дизель'
    HYBRID = 'hybrid', 'Гибрид'
    ELECTRIC = 'electric', 'Электро'
    LPG = 'lpg', 'Газ'

    @property
    def is_public(self) -> bool:
        return True


class TransmissionTypeChoices(BaseTextChoices):
    UNKNOWN = 'unknown', 'Неизвестно'
    MANUAL = 'manual', 'МКПП'
    AUTOMATIC = 'automatic', 'АКПП'
    ROBOT = 'robot', 'РКПП'
    VARIATOR = 'variator', 'Вариатор'
    REDUCTION = 'reduction', 'Редуктор'

    @property
    def is_public(self) -> bool:
        return True


class DriveTypeChoices(BaseTextChoices):
    UNKNOWN = 'unknown', 'Неизвестно'
    FRONT = 'front', 'Передний'
    REAR = 'rear', 'Задний'
    AWD = 'awd', 'Полный'

    @property
    def is_public(self) -> bool:
        return True


class Region(BaseTimeStampedModel):
    """Регион"""

    code: str = models.CharField(verbose_name='Код', max_length=32, unique=True)
    name: str = models.CharField(verbose_name='Название', max_length=32, unique=True)

    class Meta:
        verbose_name = 'Регион'
        verbose_name_plural = 'Регионы'

    def __str__(self):
        return self.name


class BodyType(BaseTimeStampedModel):
    """Тип кузова"""

    name: str = models.CharField(verbose_name='Название', max_length=32)
    doors: int = models.PositiveSmallIntegerField(verbose_name='Кол-во дверей', null=True, blank=True)

    image = SmartImageField(verbose_name='Изображение', null=True, blank=True)

    is_commercial: bool = models.BooleanField(verbose_name='Коммерческий?', default=False)

    class Meta:
        verbose_name = 'Тип кузова'
        verbose_name_plural = 'Типы кузовов'
        ordering = ('is_commercial', '-name', 'doors')
        constraints = [SmartUniqueConstraint(fields=['name', 'doors'])]

    @property
    def full_name(self) -> str:
        return f'{self.name}, {self.doors} дв.' if self.doors else self.name

    def __str__(self):
        return self.full_name


class Mark(SlugModelMixin, SortOrderMixin, BaseTimeStampedModel):
    """Марка автомобиля, отдельная от производителя запчасти catalog.Brand"""

    drom_id: int = models.PositiveIntegerField(verbose_name='Drom ID', null=True, blank=True, unique=True)
    source_url: str = models.CharField(verbose_name='URL источника', max_length=255, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)
    slug: str = models.SlugField(verbose_name='Slug', max_length=64, unique=True, db_index=True)
    is_domestic: bool = models.BooleanField(verbose_name='Отечественная марка?', default=False, db_index=True)

    image = SmartImageField(verbose_name='Изображение', null=True, blank=True)

    class Meta:
        verbose_name = 'Марка'
        verbose_name_plural = 'Марки'
        ordering = ('sort_order', 'id')

    def __str__(self):
        return self.name


class Model(SlugModelMixin, BaseTimeStampedModel):
    """Модель автомобиля"""

    mark: Mark = SmartForeignKey(Mark, on_delete=models.PROTECT, related_name='models')

    source_url: str = models.CharField(verbose_name='URL источника', max_length=255, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=128)
    slug: str = models.SlugField(verbose_name='Slug', max_length=128, db_index=True)

    class Meta:
        verbose_name = 'Модель'
        verbose_name_plural = 'Модели'
        ordering = ('mark__name', 'name')
        constraints = [
            SmartUniqueConstraint(fields=['mark', 'name']),
            SmartUniqueConstraint(fields=['mark', 'slug']),
        ]

    def __str__(self):
        return f'{self.mark.name} {self.name}'


class Generation(SlugModelMixin, BaseTimeStampedModel):
    """
    Публичное поколение.

    Именно эта сущность будет "склеивать" дорест/рестайлинг
    в один объект API.
    """

    model: Model = SmartForeignKey(Model, on_delete=models.PROTECT, related_name='generations')

    name: str = models.CharField(
        verbose_name='Название поколения',
        max_length=64,
        help_text='Например: 1, 2, XV50, E90, III',
    )
    slug: str = models.SlugField(verbose_name='Slug', max_length=64, db_index=True)

    number: int = models.PositiveSmallIntegerField(
        verbose_name='Порядковый номер', null=True, blank=True, help_text='Для сортировки: 1, 2, 3...'
    )

    class Meta:
        verbose_name = 'Поколение'
        verbose_name_plural = 'Поколения'
        ordering = ('model__mark__name', 'model__name', 'number')
        constraints = [
            SmartUniqueConstraint(fields=['model', 'name']),
            SmartUniqueConstraint(fields=['model', 'slug']),
        ]

    def __str__(self):
        return f'{self.model} {self.name}'

    @property
    def years_of_production(self) -> str:
        stages = list(self.stages.all())

        if not stages:
            return ''

        start = min(stage.from_year for stage in stages)
        has_open_end = any(stage.to_year is None for stage in stages)

        if has_open_end:
            return f'{start} - н.в.'

        end = max(stage.to_year for stage in stages)
        return f'{start} - {end}'


class GenerationStage(SlugModelMixin, BaseTimeStampedModel):
    """
    Внутренний выпуск внутри поколения.

    Примеры:
    - дорестайлинг 1996-1997
    - рестайлинг 1998-1999
    - второй рестайлинг 2001-2003

    В API эти записи не отдаются отдельно, а схлопываются в Generation.
    """

    generation: Generation = SmartForeignKey(Generation, on_delete=models.PROTECT, related_name='stages')

    region: Region = SmartForeignKey(to=Region, on_delete=models.PROTECT, related_name='generation_stages')

    drom_id: int = models.PositiveIntegerField(verbose_name='Drom ID', null=True, blank=True, unique=True)
    source_url: str = models.CharField(verbose_name='URL источника', max_length=255, blank=True)
    source_title: str = models.CharField(verbose_name='Заголовок источника', max_length=255, blank=True)

    name: str = models.CharField(
        verbose_name='Название периода',
        max_length=64,
        blank=True,
        help_text='Например: Дорестайлинг, Рестайлинг, Facelift',
    )

    is_restyling: bool = models.BooleanField(verbose_name='Рестайлинг?', default=False)

    restyling_number: int = models.PositiveSmallIntegerField(
        verbose_name='Номер рестайлинга',
        default=0,
        help_text='0 — дорест, 1 — первый рест, 2 — второй рест',
    )

    from_year: int = models.PositiveSmallIntegerField(verbose_name='Начало выпуска', validators=YEAR_VALIDATORS)

    to_year: int = models.PositiveSmallIntegerField(
        verbose_name='Конец выпуска', validators=YEAR_VALIDATORS, null=True, blank=True
    )

    class Meta:
        verbose_name = 'Период поколения'
        verbose_name_plural = 'Периоды поколений'
        ordering = ('generation', 'region', 'from_year', 'restyling_number')
        constraints = [
            models.CheckConstraint(
                name='generation_stage_valid_years',
                condition=Q(to_year__isnull=True) | Q(to_year__gte=F('from_year')),
            ),
        ]

    def __str__(self):
        years = f'{self.from_year} - {self.to_year or "н.в."}'
        return f'{self.generation}, {self.region}, {self.name}, {years}'


class GenerationFamilyCode(SlugModelMixin, BaseTimeStampedModel):
    """
    Семейство / индекс поколения.

    В API это поле family: ["YA1"], ["YA4"], ["XV50"].
    """

    generation: Generation = SmartForeignKey(Generation, on_delete=models.CASCADE, related_name='family_codes')

    code: str = models.CharField(verbose_name='Код семейства', max_length=64)
    slug: str = models.SlugField(verbose_name='Slug', max_length=64, db_index=True)

    class Meta:
        verbose_name = 'Код семейства поколения'
        verbose_name_plural = 'Коды семейств поколений'
        ordering = ('generation', 'code')
        constraints = [
            SmartUniqueConstraint(fields=['generation', 'code']),
            SmartUniqueConstraint(fields=['generation', 'slug']),
        ]

    def __str__(self):
        return self.code


class Body(SlugModelMixin, BaseTimeStampedModel):
    """
    Кузовной код внутри публичного поколения.

    Например:
    - YA1, Купе
    - YA4, Купе
    - E90, Седан
    - E91, Универсал
    """

    generation: Generation = SmartForeignKey(Generation, on_delete=models.PROTECT, related_name='bodies')

    family_code: GenerationFamilyCode = SmartForeignKey(
        GenerationFamilyCode, on_delete=models.PROTECT, null=True, blank=True, related_name='bodies'
    )

    body_type: BodyType = SmartForeignKey(BodyType, on_delete=models.PROTECT, related_name='bodies')

    code: str = models.CharField(verbose_name='Код кузова', max_length=64)
    slug: str = models.SlugField(verbose_name='Slug', max_length=64, db_index=True)
    is_code_synthetic: bool = models.BooleanField(
        verbose_name='Код кузова сгенерирован?',
        default=False,
        help_text='True, если Drom не передал поле "Марка кузова", а код нужен только как внутренний ключ.',
    )

    description: str = models.TextField(verbose_name='Описание', max_length=255, blank=True)

    class Meta:
        verbose_name = 'Кузов'
        verbose_name_plural = 'Кузова'
        ordering = ('generation', 'code')
        constraints = [
            SmartUniqueConstraint(fields=['generation', 'code']),
            SmartUniqueConstraint(fields=['generation', 'slug']),
        ]

    @property
    def public_code(self) -> str:
        return '' if self.is_code_synthetic else self.code

    def clean(self):
        if self.family_code_id and self.family_code.generation_id != self.generation_id:
            raise ValidationError({'family_code': 'Код семейства должен относиться к тому же поколению'})

    def __str__(self):
        return f'{self.generation} {self.public_code or self.body_type.full_name}'


class BodyCodeAlias(BaseTimeStampedModel):
    """Исходный Drom-код кузова, который склеен с каноническим Body"""

    body: Body = SmartForeignKey(Body, on_delete=models.CASCADE, related_name='code_aliases')

    raw_code: str = models.CharField(verbose_name='Исходный код кузова', max_length=64)
    normalized_code: str = models.CharField(verbose_name='Нормализованный код кузова', max_length=64)
    is_primary: bool = models.BooleanField(verbose_name='Основной код?', default=False)

    class Meta:
        verbose_name = 'Алиас кода кузова'
        verbose_name_plural = 'Алиасы кодов кузова'
        ordering = ('body', 'raw_code')
        constraints = [SmartUniqueConstraint(fields=['body', 'raw_code'])]

    def __str__(self):
        return f'{self.raw_code} -> {self.normalized_code}'


class Engine(SlugModelMixin, BaseTimeStampedModel):
    """Двигатель"""

    code: str = models.CharField(verbose_name='Код двигателя', max_length=64, unique=True)
    slug: str = models.SlugField(verbose_name='Slug', max_length=64, unique=True, db_index=True)

    volume_l = models.DecimalField(verbose_name='Объём, л', max_digits=4, decimal_places=2, null=True, blank=True)

    fuel_raw: str = models.CharField(verbose_name='Топливо из источника', max_length=64, blank=True)
    fuel: FuelTypeChoices = models.CharField(
        verbose_name='Тип топлива',
        max_length=FuelTypeChoices.get_max_length(),
        choices=FuelTypeChoices,
        default=FuelTypeChoices.UNKNOWN,
    )

    class Meta:
        verbose_name = 'Двигатель'
        verbose_name_plural = 'Двигатели'
        ordering = ('code',)

    @property
    def api_volume(self) -> str | None:
        if self.volume_l is None:
            return None

        value = self.volume_l.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP).normalize()
        if value == value.to_integral():
            return f'{int(value)}.0'
        return format(value, 'f').rstrip('0').rstrip('.')

    def __str__(self):
        return self.code


class Modification(BaseTimeStampedModel):
    """
    Модификация / техническая связка.

    Это не комплектация в смысле Luxe/Sport/Comfort.
    Это связка:
    - конкретный период поколения;
    - кузов;
    - двигатель.

    Именно отсюда API собирает body.engines.
    """

    stage: GenerationStage = SmartForeignKey(GenerationStage, on_delete=models.PROTECT, related_name='modifications')

    body: Body = SmartForeignKey(
        Body,
        on_delete=models.PROTECT,
        related_name='modifications',
    )
    engine: Engine = SmartForeignKey(Engine, on_delete=models.PROTECT, related_name='modifications')

    transmission_raw: str = models.CharField(verbose_name='КПП из источника', max_length=64, blank=True)
    transmission: TransmissionTypeChoices = models.CharField(
        verbose_name='Тип КПП',
        max_length=TransmissionTypeChoices.get_max_length(),
        choices=TransmissionTypeChoices,
        default=TransmissionTypeChoices.UNKNOWN,
    )
    transmission_steps: int = models.PositiveSmallIntegerField(verbose_name='Ступеней КПП', null=True, blank=True)

    drive_raw: str = models.CharField(verbose_name='Привод из источника', max_length=64, blank=True)
    drive: DriveTypeChoices = models.CharField(
        verbose_name='Тип привода',
        max_length=DriveTypeChoices.get_max_length(),
        choices=DriveTypeChoices,
        default=DriveTypeChoices.UNKNOWN,
    )

    name: str = models.CharField(
        verbose_name='Название модификации', max_length=128, blank=True, help_text='Например: 3.0 AT, 2.3 MT, Type-S'
    )

    power_hp: int = models.PositiveSmallIntegerField(verbose_name='Мощность, л.с.', null=True, blank=True)

    class Meta:
        verbose_name = 'Модификация'
        verbose_name_plural = 'Модификации'
        ordering = ('stage', 'body', 'engine__code', 'transmission', 'drive')
        constraints = [
            SmartUniqueConstraint(
                fields=['stage', 'body', 'engine', 'transmission', 'drive'],
                name='uq_vehicle_modification_selector',
            ),
        ]

    def clean(self):
        if self.body.generation.id != self.stage.generation.id:
            raise ValidationError({'body': 'Кузов должен относиться к тому же поколению, что и период'})

    def save(self, *args, **kwargs):
        if not self.name:
            parts = []

            if self.engine.volume_l:
                parts.append(f'{self.engine.api_volume} л')

            parts.append(self.engine.code)
            if self.transmission != TransmissionTypeChoices.UNKNOWN:
                parts.append(self.get_transmission_display())
            self.name = ' '.join(parts)

        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.stage} / {self.body.code} / {self.engine.code}'


class Complectation(BaseTimeStampedModel):
    """
    Комплектация.

    Комплектация должна ссылаться не на Generation напрямую, а на Modification
    """

    modification: Modification = SmartForeignKey(Modification, on_delete=models.PROTECT, related_name='complectations')

    drom_id: int = models.PositiveIntegerField(verbose_name='Drom ID', null=True, blank=True, unique=True)
    source_url: str = models.CharField(verbose_name='URL источника', max_length=255, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=255, blank=True)
    specifications: dict = models.JSONField(verbose_name='Характеристики', default=dict, blank=True)

    class Meta:
        verbose_name = 'Комплектация'
        verbose_name_plural = 'Комплектации'
        ordering = ('modification', 'name')

    def __str__(self):
        return self.name or f'Комплектация #{self.pk}'
