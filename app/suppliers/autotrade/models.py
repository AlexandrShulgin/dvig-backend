from django.db import models
from django.core.exceptions import ValidationError

from common.fields import SmartForeignKey, SmartImageField
from common.models import BaseTimeStampedModel
from catalog.models import DataTypeChoices
from common.choices import BaseTextChoices
from utils.conversions import get_conversion_function_choices
from common.constraints import SmartUniqueConstraint
from suppliers.common.models import (
    BaseVehicleMark,
    BaseSupplierUnit,
    BaseVehicleModel,
    BaseSupplierBrand,
    BaseSupplierProduct,
    BaseVehicleBodyType,
    BaseSupplierPartType,
    BaseSupplierWarehouse,
    BaseAttributeValueMapping,
)


class ATWarehouse(BaseSupplierWarehouse):
    """Склады AutoTrade"""

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)
    legend: str = models.CharField(verbose_name='Легенда', max_length=16)

    for_stocks: bool = models.BooleanField(verbose_name='Самовывоз со склада?', default=False)
    for_realization: bool = models.BooleanField(verbose_name='Самовывоз из магазина?', default=False)
    for_delivery: bool = models.BooleanField(verbose_name='Доставка?', default=False)

    class Meta(BaseSupplierWarehouse.Meta):
        pass

    def __str__(self):
        return f'{self.name} ({self.legend})'


class ATBrand(BaseSupplierBrand):
    """Бренды AutoTrade"""

    description: str = models.TextField(verbose_name='Описание', max_length=1024, null=True, default=None, blank=True)

    image = SmartImageField(verbose_name='Логотип', null=True, blank=True)

    class Meta(BaseSupplierBrand.Meta):
        pass


class ATPartType(BaseSupplierPartType):
    """Типы деталей AutoTrade"""

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)

    class Meta(BaseSupplierPartType.Meta):
        pass


class ATUnit(BaseSupplierUnit):
    """Единицы измерения"""

    class Meta(BaseSupplierUnit.Meta):
        pass


class ATCountry(BaseTimeStampedModel):
    """Страна происхождения"""

    attribute_choice = SmartForeignKey(to='catalog.AttributeChoice', on_delete=models.PROTECT, null=True, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)

    class Meta:
        verbose_name = 'Страна происхождения'
        verbose_name_plural = 'Страны происхождения'

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()

        if self.attribute_choice_id and self.attribute_choice.attribute.data_type != DataTypeChoices.ENUM:
            raise ValidationError({'attribute_choice': 'Страну можно связать только с вариантом enum-атрибута'})


class ATMark(BaseVehicleMark):
    """Марка авто"""

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)

    class Meta(BaseVehicleMark.Meta):
        pass


class ATModel(BaseVehicleModel):
    """Модель авто"""

    mark: ATMark = SmartForeignKey(ATMark, on_delete=models.PROTECT)

    class Meta(BaseVehicleModel.Meta):
        constraints = [SmartUniqueConstraint(fields=['mark', 'name'])]


class ATBodyType(BaseVehicleBodyType):
    """Тип кузова"""

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)

    class Meta(BaseVehicleBodyType.Meta):
        pass


class ATCar(BaseTimeStampedModel):
    """Автомобили"""

    vehicle_generation = SmartForeignKey(to='vehicle.Generation', on_delete=models.PROTECT, null=True, blank=True)
    vehicle_body = SmartForeignKey(to='vehicle.Body', on_delete=models.PROTECT, null=True, blank=True)

    extra_name: str = models.CharField(verbose_name='Название', max_length=64)

    mark: ATMark = SmartForeignKey(ATMark, on_delete=models.PROTECT)
    model: ATModel = SmartForeignKey(ATModel, on_delete=models.PROTECT)
    body_type: ATBodyType = SmartForeignKey(ATBodyType, on_delete=models.PROTECT)

    restyling: str = models.CharField(verbose_name='Рестайлинг', max_length=16, null=True, blank=True)
    generation: str = models.CharField(verbose_name='Поколение', max_length=16, null=True, blank=True)

    year_from: int = models.PositiveSmallIntegerField(verbose_name='Год (от)')
    year_to: int = models.PositiveSmallIntegerField(verbose_name='Год (до)', null=True, blank=True)

    photos: list[str] = models.JSONField(verbose_name='Фотографии', default=list, blank=True)

    class Meta:
        verbose_name = 'Автомобиль'
        verbose_name_plural = 'Автомобили'
        default_related_name = 'cars'

    def __str__(self):
        return self.extra_name


class ATPart(BaseSupplierProduct):
    """Запчасти AutoTrade"""  # TODO: переименовать в товары

    # Артикул AutoTrade исторически хранится в vendor_code (ключ API),
    # поэтому базовое поле article не используется
    article = None

    unit: ATUnit = SmartForeignKey(ATUnit, on_delete=models.PROTECT)
    brand: ATBrand = SmartForeignKey(ATBrand, on_delete=models.PROTECT)
    part_type: ATPartType = SmartForeignKey(ATPartType, on_delete=models.PROTECT)
    country_of_origin: ATCountry = SmartForeignKey(ATCountry, on_delete=models.PROTECT)

    vendor_id: str = models.CharField(verbose_name='VID', max_length=16, unique=True)
    vendor_code: str = models.CharField(verbose_name='Парт. номер', max_length=64)
    description: str = models.TextField(verbose_name='Описание', null=True, blank=True)

    image_urls: list[str] = models.JSONField(verbose_name='Фото', default=list, blank=True)

    discounted: bool = models.BooleanField(verbose_name='Уценка', default=False)

    applicability: list[ATCar] = models.ManyToManyField(ATCar, verbose_name='Применимость', blank=True)
    applicability_exists: bool = models.BooleanField(verbose_name='Есть применимость', default=False)

    class Meta(BaseSupplierProduct.Meta):
        default_related_name = 'parts'


class ATPartRelationTypeChoices(BaseTextChoices):
    CROSS = 'cross', 'Кросс'
    REPLACE = 'replace', 'Замена'
    RELATED = 'related', 'Связанный товар'


class ATPartRelation(BaseTimeStampedModel):
    """Связь товаров AutoTrade из getReplacesAndCrosses"""

    from_part = SmartForeignKey(ATPart, on_delete=models.CASCADE, related_name='outgoing_relations')
    to_part = SmartForeignKey(ATPart, on_delete=models.CASCADE, related_name='incoming_relations')
    relation_type: str = models.CharField(
        verbose_name='Тип связи',
        max_length=ATPartRelationTypeChoices.get_max_length(),
        choices=ATPartRelationTypeChoices,
    )

    class Meta:
        verbose_name = 'Связь товара AutoTrade'
        verbose_name_plural = 'Связи товаров AutoTrade'
        constraints = [
            SmartUniqueConstraint(fields=['from_part', 'to_part', 'relation_type']),
        ]
        indexes = [
            models.Index(fields=['from_part', 'relation_type']),
            models.Index(fields=['to_part', 'relation_type']),
        ]

    def __str__(self):
        return f'{self.from_part} -> {self.to_part} ({self.get_relation_type_display()})'

    def clean(self):
        super().clean()

        if self.from_part_id and self.from_part_id == self.to_part_id:
            raise ValidationError({'to_part': 'Нельзя связать товар сам с собой'})


class ATPropertyKey(BaseTimeStampedModel):
    """Тип свойства товара"""

    attribute = SmartForeignKey(to='catalog.Attribute', on_delete=models.PROTECT, null=True, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True, db_index=True)
    conversion_function: str = models.CharField(
        verbose_name='Функция конвертации',
        max_length=64,
        choices=get_conversion_function_choices,
        blank=True,
        default='',
        help_text='Применяется только к числовым атрибутам перед сохранением значения в каталог.',
    )

    class Meta:
        verbose_name = 'Тип свойства товара'
        verbose_name_plural = 'Типы свойств товаров'
        constraints = [
            SmartUniqueConstraint(
                fields=['attribute'],
                condition=models.Q(attribute__isnull=False),
            )
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()

        if (
            self.conversion_function
            and self.attribute_id
            and self.attribute.data_type
            not in (
                DataTypeChoices.INTEGER,
                DataTypeChoices.FLOAT,
            )
        ):
            raise ValidationError({'conversion_function': 'Конвертацию можно выбрать только для числового атрибута'})


class ATPropertyValueMapping(BaseAttributeValueMapping):
    """Маппинг значения свойства AutoTrade на вариант атрибута каталога"""

    property_key = SmartForeignKey(ATPropertyKey, on_delete=models.CASCADE, related_name='value_mappings')

    class Meta(BaseAttributeValueMapping.Meta):
        constraints = [SmartUniqueConstraint(fields=['property_key', 'source_value_normalized'])]

    def __str__(self):
        return f'{self.property_key}: {self.source_value} -> {self.attribute_choice}'

    def get_target_attribute(self):
        if self.property_key_id and self.property_key.attribute_id:
            return self.property_key.attribute
        return None

    def clean(self):
        errors = {}

        if not self.property_key_id:
            errors['property_key'] = 'Нужно выбрать тип свойства AutoTrade'
        elif not self.property_key.attribute_id:
            errors['property_key'] = 'У типа свойства AutoTrade должен быть выбран атрибут каталога'
        elif self.property_key.attribute.data_type != DataTypeChoices.ENUM:
            errors['property_key'] = 'Маппинг значений нужен только для enum-атрибутов'

        if errors:
            raise ValidationError(errors)

        # Базовый clean нормализует source_value и проверяет принадлежность
        # варианта значения целевому атрибуту (get_target_attribute)
        super().clean()


class ATProperty(BaseTimeStampedModel):
    """Свойство товара"""

    part: ATPart = SmartForeignKey(ATPart, on_delete=models.PROTECT)

    key: ATPropertyKey = SmartForeignKey(ATPropertyKey, on_delete=models.PROTECT)
    value: str = models.CharField(verbose_name='Значение', max_length=64)

    class Meta:
        verbose_name = 'Свойство товара'
        verbose_name_plural = 'Свойства товаров'
        default_related_name = 'properties'
        constraints = [SmartUniqueConstraint(fields=['part', 'key'])]

    def __str__(self):
        return f'{self.part}: {self.key} - {self.value}'


class ATStock(BaseTimeStampedModel):
    """Наличие AutoTrade"""

    part: ATPart = SmartForeignKey(ATPart, on_delete=models.PROTECT)
    warehouse: ATWarehouse = SmartForeignKey(ATWarehouse, on_delete=models.PROTECT)

    whole_price: int = models.PositiveIntegerField(verbose_name='Оптовая цена')

    quantity_packed: int = models.PositiveIntegerField(verbose_name='Запакованных')
    quantity_unpacked: int = models.PositiveIntegerField(verbose_name='Распакованных')
    delivery_period: int | None = models.PositiveSmallIntegerField(
        verbose_name='Срок перемещения, дней',
        null=True,
        blank=True,
    )
    in_way: bool = models.BooleanField(verbose_name='Есть поступления в пути?', default=False)

    # quantity: int = models.GeneratedField(
    #     verbose_name='Общее количество',
    #     expression=models.F('quantity_unpacked') + models.F('quantity_packed'),
    #     output_field=models.PositiveSmallIntegerField(), db_persist=True
    # )

    class Meta:
        verbose_name = 'Наличие на складе'
        verbose_name_plural = 'Наличие на складах'
        constraints = [SmartUniqueConstraint(fields=['part', 'warehouse'])]

    @property
    def quantity(self) -> int:
        return self.quantity_packed + self.quantity_unpacked

    def __str__(self):
        return f'{self.warehouse} - {self.part.name} {self.quantity}шт по {self.whole_price}руб'


'''
class ATImage(BaseTimeStampedModel, SortOrderMixin):
    """Изображения"""

    part: ATPart = SmartForeignKey(ATPart, verbose_name='Запчасть', on_delete=models.CASCADE)

    ordering: int = models.PositiveSmallIntegerField(verbose_name='Порядок')

    class Meta:
        verbose_name = 'Изображение'
        verbose_name_plural = 'Изображения'
'''
