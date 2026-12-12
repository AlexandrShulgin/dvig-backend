from re import split
from zoneinfo import ZoneInfo

from django.db import models, transaction, IntegrityError
from django.conf import settings
from django.utils import timezone
from django.contrib.gis.db import models as gis_models
from django.core.validators import MaxValueValidator, MinValueValidator
from django.contrib.gis.geos import Point
from django.contrib.postgres.indexes import GinIndex, GistIndex

from slugify import slugify
from timezone_field import TimeZoneField

from utils.dict import dict_cleaner
from utils.morph import morph_analyzer
from common.fields import SmartForeignKey
from common.models import BaseTimeStampedModel
from utils.telegram import send_to_error
from geo.services.dadata import (
    get_locality_name,
    is_city_from_dadata,
    get_locality_fias_id,
    get_locality_kladr_id,
    normalize_locality_dadata,
)


class Country(BaseTimeStampedModel):
    """Страны"""

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)
    iso_code: str = models.CharField(verbose_name='ISO', max_length=4, unique=True)

    class Meta:
        verbose_name = 'Страна'
        verbose_name_plural = 'Страны'

    def __str__(self):
        return self.name


class District(BaseTimeStampedModel):
    """Округа"""

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)

    class Meta:
        verbose_name = 'Федеральный округ'
        verbose_name_plural = 'Федеральные округа'
        default_related_name = 'districts'

    def __str__(self):
        return self.name


class Region(BaseTimeStampedModel):
    """Регионы"""

    country: Country = SmartForeignKey(Country, on_delete=models.PROTECT)
    district: District = SmartForeignKey(District, on_delete=models.PROTECT)

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)
    iso_code: str = models.CharField(verbose_name='ISO', max_length=8, unique=True)

    # Спасибо реформе 2014 года, в 90% случаев в 1 регионе - 1 часовой пояс
    timezone: ZoneInfo | None = TimeZoneField(
        verbose_name='Часовой пояс', use_pytz=False, choices_display='WITH_GMT_OFFSET', null=True, blank=True
    )

    class Meta:
        verbose_name = 'Регион'
        verbose_name_plural = 'Регионы'
        default_related_name = 'regions'

    def __str__(self):
        return self.name

    def get_timezone(self) -> ZoneInfo | None:
        """Возвращает объект ZoneInfo для региона"""

        return self.timezone

    def get_capital(self):
        """Возвращаем город, столицу региона, если она есть"""

        return City.objects.filter(region=self, is_capital=True).first()

    def get_capital_time(self):
        """Возвращает текущее время в столице региона"""

        capital = self.get_capital()

        return timezone.now().astimezone(capital.get_timezone()) if capital else None

    @staticmethod
    def normalize_dadata_region_name(name: str) -> str:
        """Нормализует типовые сокращения DaData в названии региона"""

        name = name.strip()
        normalized_name = name.lower()

        if normalized_name.startswith('респ '):
            return f'Республика {name[5:].strip()}'

        if normalized_name.endswith(' обл') and 'область' not in normalized_name:
            return f'{name[:-4].rstrip()} область'

        return name

    @staticmethod
    def get_or_create_from_dadata(data: dict) -> tuple:
        """Создаёт регион из данных DaData"""

        country = Country.objects.get(name=data['country'])
        district, _ = District.objects.get_or_create(name=data['federal_district'])

        name = Region.normalize_dadata_region_name(data['region_with_type'])

        defaults = {
            'country': country,
            'district': district,
            'name': name,
        }

        try:
            # iso_code уникален, поэтому используем его как ключ,
            # а остальные поля просто синхронизируем через defaults
            with transaction.atomic():
                region, created = Region.objects.get_or_create(
                    iso_code=data['region_iso_code'],
                    defaults=defaults,
                )
        except IntegrityError:
            # На случай гонки при одновременных запросах refetch существующей записи
            region: Region = Region.objects.get(iso_code=data['region_iso_code'])
            region.update_if_changed(data=defaults, force_update_fields=['updated_at'])
            created = False

        return region, created


class City(BaseTimeStampedModel):
    """Города"""

    region: Region = SmartForeignKey(Region, on_delete=models.PROTECT)

    fias_id = models.UUIDField(verbose_name='ФИАС', unique=True, null=True, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=64)
    name_loct: str = models.CharField(verbose_name='Название (в пр.п.)', max_length=64, null=True, blank=True)
    name_gent: str = models.CharField(verbose_name='Название (в род.п.)', max_length=64, null=True, blank=True)

    slug: str = models.SlugField(verbose_name='Slug', max_length=32, null=True, blank=True)

    timezone: ZoneInfo | None = TimeZoneField(
        verbose_name='Часовой пояс', use_pytz=False, choices_display='WITH_GMT_OFFSET', null=True, blank=True
    )

    location: Point = gis_models.PointField(verbose_name='Координаты', srid=settings.SRID)

    is_capital: bool = models.BooleanField(verbose_name='Столица?', default=False, db_index=True)
    is_city: bool = models.BooleanField(verbose_name='Город?', default=True, db_index=True)

    ordering: int | None = models.PositiveSmallIntegerField(verbose_name='Порядковый номер', null=True, blank=True)

    map_zoom: int = models.PositiveSmallIntegerField(
        verbose_name='Обзорный масштаб карты',
        default=10,
        validators=[MinValueValidator(1), MaxValueValidator(18)],
        help_text='Максимальный масштаб карты (от 1 до 18)',
    )

    extra_data: dict = models.JSONField(verbose_name='Данные', default=dict)

    class Meta:
        verbose_name = 'Город'
        verbose_name_plural = 'Города'
        default_related_name = 'cities'
        ordering = ('ordering',)
        indexes = [
            GistIndex(fields=['location'], name='city_location_gix'),
            # Триграммный индекс для поиска по похожести названия (pg_trgm)
            GinIndex(fields=['name'], name='geo_city_name_trgm_idx', opclasses=['gin_trgm_ops']),
        ]

    def save(self, *args, **kwargs):
        """Автоматически генерирует slug и падежные формы названия"""

        if not self.slug:
            self.slug = slugify(self.name)
        if not self.name_loct:
            self.name_loct = self.generate_name_loct(self.name)
        if not self.name_gent:
            self.name_gent = self.generate_name_gent(self.name)

        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.region.name}, {self.name}'

    def get_timezone(self) -> ZoneInfo | None:
        """Возвращает объект ZoneInfo для города"""

        return self.timezone or self.region.get_timezone() or None

    @staticmethod
    def _generate_inflected_name(name: str, grammeme: str, preposition: str, case_name: str) -> str:
        """Склоняет название в указанный падеж с предлогом"""

        def inflect_word(word: str) -> str:
            """Склоняем части"""

            parsed = morph_analyzer.parse(word)[0]
            inflected = parsed.inflect({grammeme})
            if not inflected:
                return word

            new_word = inflected.word

            if word.isupper():
                return new_word.upper()
            if word.istitle():
                return new_word.capitalize()
            return new_word

        def inflect_token(token: str) -> str:
            """Склоняем части через дефис отдельно"""

            return '-'.join(inflect_word(part) for part in token.split('-'))

        try:
            tokens = split(pattern=r'(\s+)', string=name)  # сохраняем пробелы
            inflected_name = ''.join(inflect_token(token) if not token.isspace() else token for token in tokens)
        except Exception as error:
            send_to_error(f'Не удалось конвертировать {name} в {case_name} падеж: {error}')
            inflected_name = name

        return f'{preposition} {inflected_name}'

    @classmethod
    def generate_name_loct(cls, name: str) -> str:
        """Конвертирует название в предложный падеж"""

        return cls._generate_inflected_name(name, 'loct', 'в', 'предложный')

    @classmethod
    def generate_name_gent(cls, name: str) -> str:
        """Конвертирует название в родительный падеж"""

        return cls._generate_inflected_name(name, 'gent', 'из', 'родительный')

    @staticmethod
    def get_or_create_from_dadata(data: dict) -> tuple:
        """Создаёт город/посёлок из данных DaData"""

        data = normalize_locality_dadata(data)

        name = get_locality_name(data)

        # Определяем, столица или нет
        is_capital = data.get('capital_marker') == '2'

        fias_id = get_locality_fias_id(data)
        kladr_id = get_locality_kladr_id(data)

        # Создаём или получаем регион
        region, _ = Region.get_or_create_from_dadata(data=data)

        try:
            longitude: float | None = float(data.get('geo_lon'))
            latitude: float | None = float(data.get('geo_lat'))
        except TypeError, ValueError:
            longitude, latitude = None, None

        if not (name and fias_id and kladr_id and longitude and latitude):
            raise ValueError('Недостаточно данных для создания города/посёлка')

        defaults: dict = {
            'region': region,
            'name': name,
            'timezone': region.timezone,
            'location': Point(x=longitude, y=latitude, srid=settings.SRID),
            'is_capital': is_capital,
            'is_city': is_city_from_dadata(data),
            'extra_data': dict_cleaner(data),
        }

        city = City.objects.filter(fias_id=fias_id).first()
        if city is None:
            city = City.objects.filter(region=region, name=name, fias_id__isnull=True).first()

        if city is None:
            city, created = City.objects.get_or_create(fias_id=fias_id, defaults=defaults)
            return city, created

        defaults['fias_id'] = fias_id
        city.update_if_changed(data=defaults, force_update_fields=['updated_at'])

        return city, False
