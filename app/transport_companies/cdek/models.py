"""Модели CDEK-интеграции.

CDEKCountry, CDEKRegion, CDEKCity — справочник географии CDEK и связи с нашей географией.
CDEKPickupPoint — пункт выдачи CDEK (ПВЗ / постамат) для отображения на карте.
CDEKCompany — провайдер транспортной компании: расчёт доставки, создание накладной, трекинг.
"""

import logging

from django.db import models
from django.conf import settings
from django.db.models import Q
from django.contrib.gis.db import models as gis_models

from common.fields import SmartForeignKey
from common.models import BaseTimeStampedModel
from common.constraints import SmartUniqueConstraint
from transport_companies.base import BaseTransportCompany


logger = logging.getLogger(__name__)


class CDEKCountry(BaseTimeStampedModel):
    """Страна из справочника CDEK с необязательной связью на geo.Country"""

    country = models.OneToOneField(
        'geo.Country',
        verbose_name='Страна',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='cdek_country',
    )
    code = models.CharField(verbose_name='Код страны CDEK', max_length=2, unique=True)
    name = models.CharField(verbose_name='Название в CDEK', max_length=128)
    last_seen_at = models.DateTimeField(
        verbose_name='Последний раз получена из CDEK', null=True, blank=True, db_index=True
    )
    raw_data = models.JSONField(verbose_name='Данные CDEK', default=dict, blank=True)

    class Meta:
        verbose_name = 'Страна CDEK'
        verbose_name_plural = 'Страны CDEK'
        ordering = ('name',)

    def __str__(self) -> str:
        return f'{self.name} ({self.code})'


class CDEKRegion(BaseTimeStampedModel):
    """Регион из справочника CDEK с необязательной связью на geo.Region"""

    country = SmartForeignKey(
        CDEKCountry,
        verbose_name='Страна CDEK',
        on_delete=models.PROTECT,
        related_name='regions',
    )
    region = models.OneToOneField(
        'geo.Region',
        verbose_name='Регион',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='cdek_region',
    )
    cdek_code = models.IntegerField(verbose_name='Код региона CDEK', null=True, blank=True, db_index=True)
    name = models.CharField(verbose_name='Название в CDEK', max_length=128)
    kladr_region_code = models.CharField(verbose_name='КЛАДР региона', max_length=16, blank=True, default='')
    last_seen_at = models.DateTimeField(
        verbose_name='Последний раз получен из CDEK', null=True, blank=True, db_index=True
    )
    raw_data = models.JSONField(verbose_name='Данные CDEK', default=dict, blank=True)

    class Meta:
        verbose_name = 'Регион CDEK'
        verbose_name_plural = 'Регионы CDEK'
        ordering = ('country', 'name')
        constraints = (
            SmartUniqueConstraint(fields=('country', 'name')),
            SmartUniqueConstraint(
                fields=('country', 'cdek_code'),
                condition=Q(cdek_code__isnull=False),
            ),
        )

    def __str__(self) -> str:
        return f'{self.country.code}, {self.name}'


class CDEKCity(BaseTimeStampedModel):
    """Связь города из нашей базы (geo.City) с городом в системе CDEK.

    Используется при расчёте доставки и создании накладных: CDEK API
    принимает числовой city_code, а не название города.
    """

    city = models.OneToOneField(
        'geo.City',
        verbose_name='Город',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='cdek_city',
    )
    cdek_code = models.IntegerField(verbose_name='Код города CDEK', unique=True)
    cdek_name = models.CharField(verbose_name='Название в CDEK', max_length=128)
    cdek_uuid = models.UUIDField(verbose_name='UUID города CDEK', unique=True, null=True, blank=True)
    region = SmartForeignKey(
        CDEKRegion,
        verbose_name='Регион CDEK',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='cities',
    )
    cdek_sub_region = models.CharField(verbose_name='Район в CDEK', max_length=128, blank=True, default='')
    fias_guid = models.UUIDField(verbose_name='ФИАС CDEK', null=True, blank=True, db_index=True)
    location = gis_models.PointField(verbose_name='Координаты', srid=settings.SRID, null=True, blank=True)
    time_zone = models.CharField(verbose_name='Часовой пояс CDEK', max_length=64, blank=True, default='')
    payment_limit = models.DecimalField(
        verbose_name='Лимит наложенного платежа', max_digits=14, decimal_places=2, null=True, blank=True
    )
    last_seen_at = models.DateTimeField(
        verbose_name='Последний раз получен из CDEK', null=True, blank=True, db_index=True
    )
    raw_data = models.JSONField(verbose_name='Данные CDEK', default=dict, blank=True)

    class Meta:
        verbose_name = 'Город CDEK'
        verbose_name_plural = 'Города CDEK'
        ordering = ('cdek_name',)

    def __str__(self) -> str:
        linked = f' → {self.city}' if self.city_id else ''
        return f'{self.cdek_name} (код {self.cdek_code}){linked}'


class CDEKPickupPoint(BaseTimeStampedModel):
    """Пункт выдачи CDEK (ПВЗ или постамат).

    Синхронизируется из API CDEK через management command / Celery-задачу.
    Используется для отображения на карте выбора точки получения заказа.
    """

    class PointType(models.TextChoices):
        PVZ = 'PVZ', 'ПВЗ'
        POSTAMAT = 'POSTAMAT', 'Постамат'

    code = models.CharField(verbose_name='Код ПВЗ', max_length=32, unique=True)
    name = models.CharField(verbose_name='Название', max_length=255)
    address = models.CharField(verbose_name='Адрес', max_length=512)
    address_full = models.CharField(verbose_name='Полный адрес', max_length=1024, blank=True, default='')
    address_comment = models.TextField(verbose_name='Описание местоположения', blank=True, default='')
    cdek_city = SmartForeignKey(
        CDEKCity,
        verbose_name='Город CDEK',
        on_delete=models.PROTECT,
        related_name='pickup_points',
    )
    pvz_type = models.CharField(
        verbose_name='Тип',
        max_length=10,
        choices=PointType,
        default=PointType.PVZ,
    )
    work_time = models.CharField(verbose_name='Режим работы', max_length=255, blank=True, default='')
    work_time_list = models.JSONField(verbose_name='График работы', default=list, blank=True)
    work_time_exception_list = models.JSONField(verbose_name='Исключения из графика', default=list, blank=True)
    phone = models.CharField(verbose_name='Телефон', max_length=32, blank=True, default='')
    phones = models.JSONField(verbose_name='Телефоны', default=list, blank=True)
    location = gis_models.PointField(verbose_name='Координаты', srid=settings.SRID, null=True, blank=True)
    postal_code = models.CharField(verbose_name='Почтовый индекс', max_length=16, blank=True, default='')
    cdek_uuid = models.UUIDField(verbose_name='UUID ПВЗ CDEK', unique=True, null=True, blank=True)
    is_handout = models.BooleanField(verbose_name='Выдаёт?', default=True)
    is_reception = models.BooleanField(verbose_name='Принимает?', default=False)
    have_cash = models.BooleanField(verbose_name='Принимает наличные?', default=False)
    have_cashless = models.BooleanField(verbose_name='Принимает карты?', default=True)
    weight_min = models.FloatField(verbose_name='Мин. вес (кг)', null=True, blank=True)
    weight_max = models.FloatField(verbose_name='Макс. вес (кг)', null=True, blank=True)
    last_seen_at = models.DateTimeField(
        verbose_name='Последний раз получен из CDEK', null=True, blank=True, db_index=True
    )
    raw_data = models.JSONField(verbose_name='Данные CDEK', default=dict, blank=True)

    class Meta:
        verbose_name = 'ПВЗ CDEK'
        verbose_name_plural = 'ПВЗ CDEK'
        ordering = ('cdek_city', 'address')
        indexes = [models.Index(fields=('cdek_city', 'is_active'), name='cdek_pvz_city_active_idx')]

    def __str__(self) -> str:
        return f'{self.code}: {self.address}'


class CDEKCompany(BaseTransportCompany):
    """Провайдер транспортной компании CDEK.

    Реализует:
    - `get_tracking_url` — URL отслеживания на сайте CDEK;
    - `calculate_delivery` — расчёт стоимости и сроков (для checkout);
    - `create_order` — создание накладной в API CDEK;
    - `get_order_info` — получение статуса по трек-номеру.

    Все методы выбрасывают CDEKError при сбоях. Вызовы API не должны
    выполняться внутри транзакций БД (см. payment/services.py для паттерна).
    """

    def get_tracking_url(self, tracking_number: str) -> str | None:
        return f'https://www.cdek.ru/ru/tracking?order_id={tracking_number}'

    def calculate_delivery(
        self,
        from_cdek_code: int,
        to_cdek_code: int,
        weight_grams: int = 1000,
    ) -> list[dict]:
        """Расчёт стоимости и сроков доставки по всем доступным тарифам.

        Args:
            from_cdek_code: Код города отправления в системе CDEK.
            to_cdek_code: Код города получения в системе CDEK.
            weight_grams: Общий вес посылки в граммах (по умолчанию 1 кг).

        Returns:
            Список тарифов, каждый — dict с ключами tariff_code, tariff_name,
            delivery_sum, period_min, period_max.

        Raises:
            CDEKError: при сетевых ошибках или ошибках CDEK API.
        """
        from transport_companies.cdek.services import calculate_cdek_delivery

        return calculate_cdek_delivery(
            from_cdek_code=from_cdek_code,
            to_cdek_code=to_cdek_code,
            weight_grams=weight_grams,
        )

    def create_order(self, order) -> str:
        """Создать накладную в системе CDEK для заказа.

        Args:
            order: экземпляр order.models.Order.

        Returns:
            Трек-номер накладной (cdek_number или im_number).

        Raises:
            CDEKError: при сбоях API или отсутствии необходимых данных.
        """
        from transport_companies.cdek.services import create_cdek_order

        return create_cdek_order(order)

    def get_order_info(self, tracking_number: str) -> dict:
        """Получить информацию о заказе по трек-номеру.

        Returns:
            dict с ключами: status, status_name, status_datetime, planned_delivery_date, city.

        Raises:
            CDEKError: при сбоях API.
        """
        from transport_companies.cdek.services import get_cdek_order_info

        return get_cdek_order_info(tracking_number)
