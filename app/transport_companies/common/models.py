from django.db import models
from django.conf import settings
from django.contrib.gis.db import models as gis_models

from common.fields import SmartForeignKey
from common.models import BaseTimeStampedModel
from common.constraints import SmartUniqueConstraint
from transport_companies.choices import get_transport_company_choices


class CarrierPickupPoint(BaseTimeStampedModel):
    """Нормализованный пункт получения у внешнего перевозчика"""

    carrier_code = models.CharField('Перевозчик', max_length=32, choices=get_transport_company_choices)
    external_code = models.CharField('Код перевозчика', max_length=64)
    city = SmartForeignKey('geo.City', on_delete=models.PROTECT, null=True, blank=True)
    name = models.CharField('Название', max_length=255)
    address = models.CharField('Адрес', max_length=1024)
    location = gis_models.PointField('Координаты', srid=settings.SRID, null=True, blank=True)
    point_type = models.CharField('Тип', max_length=16, default='PVZ')
    work_time = models.CharField('Режим работы', max_length=255, blank=True)
    work_time_list = models.JSONField('График', default=list, blank=True)
    work_time_exceptions = models.JSONField('Исключения графика', default=list, blank=True)
    phones = models.JSONField('Телефоны', default=list, blank=True)
    is_handout = models.BooleanField('Выдаёт заказы', default=True)
    is_reception = models.BooleanField('Принимает отправления', default=False)
    weight_min = models.FloatField('Минимальный вес, кг', null=True, blank=True)
    weight_max = models.FloatField('Максимальный вес, кг', null=True, blank=True)
    last_seen_at = models.DateTimeField('Обновлено у перевозчика', null=True, blank=True)

    class Meta:
        verbose_name = 'ПВЗ перевозчика'
        verbose_name_plural = 'ПВЗ перевозчиков'
        constraints = [SmartUniqueConstraint(fields=('carrier_code', 'external_code'), name='uq_carrier_point_code')]
        indexes = [models.Index(fields=('carrier_code', 'city', 'is_active'))]
        ordering = ('carrier_code', 'id')

    def __str__(self):
        return f'{self.get_carrier_code_display()}: {self.external_code} - {self.address}'


class DeliveryRoute(BaseTimeStampedModel):
    """Настроенный диапазон последнего участка доставки между городами"""

    carrier_code = models.CharField('Перевозчик', max_length=32, choices=get_transport_company_choices)
    from_city = SmartForeignKey('geo.City', on_delete=models.PROTECT, related_name='+', verbose_name='Откуда')
    to_city = SmartForeignKey('geo.City', on_delete=models.PROTECT, related_name='+', verbose_name='Куда')
    period_min_days = models.PositiveSmallIntegerField('От, календарных дней')
    period_max_days = models.PositiveSmallIntegerField('До, календарных дней')
    handoff_minutes = models.PositiveIntegerField('Ожидание передачи перевозчику, минут')

    class Meta:
        verbose_name = 'Маршрут перевозчика'
        verbose_name_plural = 'Маршруты перевозчиков'
        constraints = [
            SmartUniqueConstraint(fields=('carrier_code', 'from_city', 'to_city'), name='uq_carrier_city_route'),
            models.CheckConstraint(
                condition=models.Q(period_max_days__gte=models.F('period_min_days')), name='ck_route_period'
            ),
        ]

    def __str__(self):
        return f'{self.get_carrier_code_display()}: {self.from_city} → {self.to_city}'
