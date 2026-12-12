from django.db import models
from django.core.exceptions import ValidationError

from common.fields import MoneyField, SmartForeignKey, SmartImageField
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
    BaseSupplierPartType,
    BaseSupplierWarehouse,
    BaseAttributeValueMapping,
)


ROSSKO_PAIR_SNAPSHOT_FILTER = (
    models.Q(raw_crosses__pair__0__isnull=False)
    | models.Q(raw_crosses__crosses__contains=[{'crossType': 'PairDetail'}])
    | models.Q(raw_crosses__crosses__contains=[{'isPair': True}])
)


class RSDeliveryTypes(BaseTextChoices):
    PICKUP = '000000001', 'Самовывоз'
    COURIER_DELIVERY = '000000002', 'Курьерская доставка'
    DELIVERY_THROUGH_TC = '000000003', 'Доставка через ТК за счёт клиента'
    COURIER_DELIVERY_EXPRESS = '000000004', 'Экспресс доставка'


class RSWarehouse(BaseSupplierWarehouse):
    """Склады Rossko"""

    name: str = models.CharField(verbose_name='Название', max_length=128)
    code: str = models.CharField(verbose_name='Код', max_length=64, unique=True)

    class Meta(BaseSupplierWarehouse.Meta):
        pass

    def __str__(self):
        return f'{self.name} ({self.code})'


class RSUnit(BaseSupplierUnit):
    """Единицы измерения"""

    class Meta(BaseSupplierUnit.Meta):
        pass


class RSBrand(BaseSupplierBrand):
    """Бренды Rossko"""

    description: str = models.TextField(verbose_name='Описание', max_length=1024, null=True, default=None, blank=True)

    image = SmartImageField(verbose_name='Логотип', null=True, blank=True)

    class Meta(BaseSupplierBrand.Meta):
        pass


class RSMarketGroup(BaseSupplierPartType):
    """Тип запчасти Rossko"""

    external_id: str = models.CharField(verbose_name='Внешний ID', max_length=64, unique=True)

    class Meta(BaseSupplierPartType.Meta):
        pass


class RSProduct(BaseSupplierProduct):
    """Товары Rossko"""

    unit: RSUnit = SmartForeignKey(RSUnit, on_delete=models.PROTECT, null=True, blank=True)
    brand: RSBrand = SmartForeignKey(RSBrand, on_delete=models.PROTECT)
    market_group: RSMarketGroup = SmartForeignKey(RSMarketGroup, on_delete=models.PROTECT, null=True, blank=True)

    guid: str = models.CharField(verbose_name='Номенклатура / GUID', max_length=32, unique=True)
    oem_number: str = models.CharField(verbose_name='OEM номер', max_length=64, null=True, blank=True)
    vendor_code: str = models.CharField(verbose_name='Вендор-код', max_length=64, null=True, blank=True)
    catalog_number: str = models.CharField(verbose_name='Каталожный номер', max_length=64, null=True, blank=True)
    applicability: str = models.TextField(verbose_name='Применимость', null=True, blank=True)
    eac_certificate_number: str = models.CharField(
        verbose_name='Номер сертификата ЕАС', max_length=64, null=True, blank=True
    )
    fgis_link: str = models.CharField(verbose_name='Ссылка ФГИС', max_length=255, null=True, blank=True)

    description: str = models.TextField(verbose_name='Описание', null=True, blank=True)

    weight_volume: str = models.CharField(verbose_name='Вес/объем', max_length=64, null=True, blank=True)
    shipment_multiplicity: int = models.PositiveIntegerField(verbose_name='Кратность отгрузки', default=1)

    synthetic_groups: list[int] = models.JSONField(verbose_name='Синтетические группы', default=list, blank=True)

    has_images: bool = models.BooleanField(verbose_name='Есть фото?', default=False)
    has_cars_applicability: bool = models.BooleanField(verbose_name='Есть применимость авто?', default=False)
    is_original: bool = models.BooleanField(verbose_name='Оригинал?', default=False)
    price_calculated: bool = models.BooleanField(verbose_name='Цена рассчитана?', default=False)

    image_urls: list[str] = models.JSONField(verbose_name='Фото', default=list, blank=True)
    characteristics: list[dict] = models.JSONField(verbose_name='Характеристики', default=list, blank=True)
    facts: list[dict] = models.JSONField(verbose_name='Факты', default=list, blank=True)
    raw_crosses: dict = models.JSONField(verbose_name='Сырой ответ Crosses', default=dict, blank=True)
    brand_catalog_link: str = models.URLField(verbose_name='Ссылка на каталог бренда', null=True, blank=True)
    yandex_link: str = models.URLField(verbose_name='Ссылка Яндекс.Картинки', null=True, blank=True)

    tnved: str = models.CharField(verbose_name='ТН ВЭД', max_length=32, null=True, blank=True)
    okpd2: str = models.CharField(verbose_name='ОКПД 2', max_length=32, null=True, blank=True)
    is_honest_mark: bool | None = models.BooleanField(verbose_name='Подключен к ЧЗ', null=True, blank=True)

    # raw_card: dict = models.JSONField(verbose_name='Сырой ответ Card', default=dict, blank=True)
    # raw_excel: dict = models.JSONField(verbose_name='Сырая строка Excel', default=dict, blank=True)

    class Meta(BaseSupplierProduct.Meta):
        default_related_name = 'products'
        indexes = [
            models.Index(fields=['article']),
            models.Index(fields=['brand', 'article']),
            models.Index(fields=['id'], condition=ROSSKO_PAIR_SNAPSHOT_FILTER, name='rossko_pair_snapshot_idx'),
        ]

    def __str__(self):
        return f'{self.brand.name} {self.article}'


class RSStock(BaseTimeStampedModel):
    """Наличие и цены Rossko"""

    product: RSProduct = SmartForeignKey(RSProduct, on_delete=models.PROTECT)
    warehouse: RSWarehouse = SmartForeignKey(RSWarehouse, on_delete=models.PROTECT)

    base_price = models.DecimalField(verbose_name='Цена', max_digits=10, decimal_places=2)
    original_price = MoneyField(verbose_name='Базовая цена', null=True, blank=True)
    parterra_price = MoneyField(verbose_name='Цена Parterra', null=True, blank=True)

    inventory: int = models.PositiveSmallIntegerField(verbose_name='Наличие')
    delivery_interval: int = models.PositiveSmallIntegerField(verbose_name='Срок поставки, дней', default=0)
    shipment_multiplicity: int = models.PositiveIntegerField(verbose_name='Кратность отгрузки', default=1)

    is_broken: bool = models.BooleanField(verbose_name='Битый?', default=False)
    is_approximate_delivery_interval: bool = models.BooleanField(verbose_name='Примерный срок?', default=False)
    is_avia: bool = models.BooleanField(verbose_name='Авиа?', default=False)
    is_local_delivery: bool = models.BooleanField(verbose_name='Локальная доставка?', default=False)
    is_main: bool = models.BooleanField(verbose_name='Основной склад?', default=False)
    show_like_rossko: bool = models.BooleanField(verbose_name='Показывать как Rossko?', default=False)

    tariff_delivery_start = models.DateTimeField(verbose_name='Начало доставки', null=True, blank=True)
    tariff_delivery_end = models.DateTimeField(verbose_name='Окончание доставки', null=True, blank=True)

    # cart_item: dict = models.JSONField(verbose_name='Cart item', default=dict, blank=True)
    # delivery_settings: dict = models.JSONField(verbose_name='Настройки доставки', default=dict, blank=True)
    # raw_data: dict = models.JSONField(verbose_name='Сырой остаток', default=dict, blank=True)

    class Meta:
        verbose_name = 'Наличие'
        verbose_name_plural = 'Наличие'
        constraints = [SmartUniqueConstraint(fields=['product', 'warehouse'])]

    def __str__(self):
        return f'{self.product} - {self.inventory}шт по {self.base_price}руб'


class RSCross(BaseTimeStampedModel):
    """Кросс, замена или парная деталь Rossko"""

    source_product: RSProduct = SmartForeignKey(RSProduct, on_delete=models.PROTECT, related_name='source_crosses')
    product: RSProduct = SmartForeignKey(RSProduct, on_delete=models.PROTECT, related_name='cross_links')

    section: str = models.CharField(verbose_name='Секция ответа', max_length=32)
    cross_type: str = models.CharField(verbose_name='Тип кросса', max_length=32, blank=True, default='')
    pair_guid: str = models.CharField(verbose_name='GUID пары', max_length=32, null=True, blank=True)

    is_pair: bool = models.BooleanField(verbose_name='Парная деталь?', default=False)
    is_tuning: bool = models.BooleanField(verbose_name='Тюнинг?', default=False)
    is_original: bool = models.BooleanField(verbose_name='Оригинал?', default=False)

    with_remark: bool = models.BooleanField(verbose_name='Есть примечание?', default=False)

    raw_data: dict = models.JSONField(verbose_name='Сырой кросс', default=dict, blank=True)

    class Meta:
        verbose_name = 'Кросс'
        verbose_name_plural = 'Кроссы'
        constraints = [SmartUniqueConstraint(fields=['source_product', 'product', 'section', 'cross_type'])]

    def __str__(self):
        return f'{self.source_product} -> {self.product}'


class RSCharacteristicKey(BaseTimeStampedModel):
    """Тип характеристики Rossko (маппится на атрибут каталога)"""

    attribute = SmartForeignKey(to='catalog.Attribute', on_delete=models.PROTECT, null=True, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=128, unique=True, db_index=True)
    conversion_function: str = models.CharField(
        verbose_name='Функция конвертации',
        max_length=64,
        choices=get_conversion_function_choices,
        blank=True,
        default='',
        help_text='Применяется только к числовым атрибутам перед сохранением значения в каталог.',
    )

    class Meta:
        verbose_name = 'Тип характеристики Rossko'
        verbose_name_plural = 'Типы характеристик Rossko'
        constraints = [
            SmartUniqueConstraint(fields=['attribute'], condition=models.Q(attribute__isnull=False)),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()

        if (
            self.conversion_function
            and self.attribute_id
            and self.attribute.data_type not in (DataTypeChoices.INTEGER, DataTypeChoices.FLOAT)
        ):
            raise ValidationError({'conversion_function': 'Конвертацию можно выбрать только для числового атрибута'})


class RSCharacteristic(BaseTimeStampedModel):
    """Характеристика товара Rossko"""

    product: RSProduct = SmartForeignKey(RSProduct, on_delete=models.PROTECT)
    key: RSCharacteristicKey = SmartForeignKey(RSCharacteristicKey, on_delete=models.PROTECT)

    value: str = models.TextField(verbose_name='Значение')

    class Meta:
        verbose_name = 'Характеристика товара'
        verbose_name_plural = 'Характеристики товаров'
        default_related_name = 'characteristic_rows'
        constraints = [SmartUniqueConstraint(fields=['product', 'key'])]

    def __str__(self):
        return f'{self.product}: {self.key} - {self.value}'


class RSCharacteristicValueMapping(BaseAttributeValueMapping):
    """Маппинг значения характеристики Rossko на вариант enum-атрибута каталога"""

    key = SmartForeignKey(RSCharacteristicKey, on_delete=models.CASCADE, related_name='value_mappings')

    class Meta(BaseAttributeValueMapping.Meta):
        constraints = [SmartUniqueConstraint(fields=['key', 'source_value_normalized'])]

    def __str__(self):
        return f'{self.key}: {self.source_value} -> {self.attribute_choice}'

    def get_target_attribute(self):
        if self.key_id and self.key.attribute_id:
            return self.key.attribute
        return None

    def clean(self):
        errors = {}

        if not self.key_id:
            errors['key'] = 'Нужно выбрать тип характеристики Rossko'
        elif not self.key.attribute_id:
            errors['key'] = 'У типа характеристики должен быть выбран атрибут каталога'
        elif self.key.attribute.data_type != DataTypeChoices.ENUM:
            errors['key'] = 'Маппинг значений нужен только для enum-атрибутов'

        if errors:
            raise ValidationError(errors)

        # Базовый clean нормализует source_value и проверяет принадлежность варианта целевому атрибуту
        super().clean()


class RSMark(BaseVehicleMark):
    """Марка авто Rossko (из Product/CarTypes)"""

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)

    class Meta(BaseVehicleMark.Meta):
        pass


class RSModel(BaseVehicleModel):
    """Модель авто Rossko"""

    mark: RSMark = SmartForeignKey(RSMark, on_delete=models.PROTECT)

    class Meta(BaseVehicleModel.Meta):
        constraints = [SmartUniqueConstraint(fields=['mark', 'name'])]


class RSCarType(BaseTimeStampedModel):
    """Применимость товара Rossko к модели авто (из Product/CarTypes)"""

    product: RSProduct = SmartForeignKey(RSProduct, on_delete=models.PROTECT)
    model: RSModel = SmartForeignKey(RSModel, on_delete=models.PROTECT)

    begin_date = models.DateField(verbose_name='Начало выпуска', null=True, blank=True)
    engines: list[str] = models.JSONField(verbose_name='Двигатели', default=list, blank=True)

    class Meta:
        verbose_name = 'Применимость к авто'
        verbose_name_plural = 'Применимость к авто'
        default_related_name = 'car_types'
        constraints = [SmartUniqueConstraint(fields=['product', 'model', 'begin_date'], nulls_distinct=False)]

    def __str__(self):
        return f'{self.product} → {self.model}'
