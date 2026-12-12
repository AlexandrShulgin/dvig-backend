from django.db import models
from django.core.exceptions import ValidationError

from common.fields import SmartForeignKey
from common.models import BaseTimeStampedModel
from common.constraints import SmartUniqueConstraint
from suppliers.common.models import (
    BaseSupplierBrand,
    BaseSupplierProduct,
    BaseSupplierWarehouse,
)


class SMWarehouse(BaseSupplierWarehouse):
    """Склады Шате-М"""

    name: str = models.CharField(verbose_name='Название', max_length=128)
    code: str = models.CharField(verbose_name='Код', max_length=64, unique=True)
    city: str = models.CharField(verbose_name='Город', max_length=64, null=True, blank=True)

    class Meta(BaseSupplierWarehouse.Meta):
        pass

    def __str__(self):
        return f'{self.name} ({self.code})'

    def clean(self):
        super().clean()
        if self.warehouse_id and (
            self.warehouse.supplier_code != 'shatem' or self.warehouse.warehouse_type != 'virtual'
        ):
            raise ValidationError({'warehouse': 'Выберите виртуальный склад поставщика Шате-М'})


class SMBrand(BaseSupplierBrand):
    """Бренды Шате-М"""

    description: str = models.TextField(verbose_name='Описание', max_length=4096, null=True, blank=True)
    country: str = models.CharField(verbose_name='Страна', max_length=64, null=True, blank=True)
    url: str = models.URLField(verbose_name='Сайт', null=True, blank=True)
    catalog_url: str = models.URLField(verbose_name='Ссылка на каталог', null=True, blank=True)
    extended_warranty: bool = models.BooleanField(verbose_name='Расширенная гарантия', default=False)

    class Meta(BaseSupplierBrand.Meta):
        pass


class SMProduct(BaseSupplierProduct):
    """Товары Шате-М"""

    brand: SMBrand = SmartForeignKey(SMBrand, on_delete=models.PROTECT)

    shatem_id: int | None = models.PositiveIntegerField(verbose_name='ID в Шате-М', unique=True, null=True, blank=True)
    code: str = models.CharField(verbose_name='Каталожный номер', max_length=64)
    description: str = models.TextField(verbose_name='Описание', null=True, blank=True)
    unit_of_measure: str = models.CharField(verbose_name='Ед. измерения', max_length=16, null=True, blank=True)
    barcode: str = models.CharField(verbose_name='Штрихкод', max_length=64, blank=True, default='')
    customs_code: str = models.CharField(verbose_name='ТН ВЭД', max_length=32, blank=True, default='')
    certificate_required: bool = models.BooleanField(verbose_name='Требуется сертификат', default=False)
    certificate_url: str = models.URLField(verbose_name='Ссылка на сертификат', max_length=2048, blank=True, default='')
    minimum_order_quantity: int = models.PositiveIntegerField(verbose_name='Кратность отгрузки', default=1)

    # Расширенная информация
    extended_description: str = models.TextField(
        verbose_name='Расширенное описание',
        null=True,
        blank=True,
    )
    characteristics: list[dict] = models.JSONField(verbose_name='Характеристики', default=list, blank=True)
    originals: list[dict] = models.JSONField(verbose_name='Оригинальные номера', default=list, blank=True)

    # Медиа
    content_ids: list[str] = models.JSONField(verbose_name='ID контента', default=list, blank=True)
    image_urls: list[str] = models.JSONField(verbose_name='Фото', default=list, blank=True)

    # Применимость
    applicability: list[dict] = models.JSONField(verbose_name='Применимость', default=list, blank=True)
    has_applicability: bool = models.BooleanField(verbose_name='Есть применимость', default=False)

    # Сырые данные
    raw_article: dict = models.JSONField(verbose_name='Сырой ответ article', default=dict, blank=True)

    class Meta(BaseSupplierProduct.Meta):
        default_related_name = 'sm_products'
        indexes = [
            models.Index(fields=['article']),
            models.Index(fields=['brand', 'article']),
        ]
        constraints = [SmartUniqueConstraint(fields=['brand', 'article'], name='uq_shatem_product_brand_article')]

    def __str__(self):
        return f'{self.brand.name} {self.article}'


class SMPrice(BaseTimeStampedModel):
    """Ценовые предложения (проценка) Шате-М"""

    product: SMProduct = SmartForeignKey(SMProduct, on_delete=models.PROTECT)
    warehouse: SMWarehouse = SmartForeignKey(SMWarehouse, on_delete=models.PROTECT)

    price_id: str | None = models.CharField(verbose_name='ID цены', max_length=255, unique=True, null=True, blank=True)
    agreement_code: str = models.CharField(verbose_name='Код договора', max_length=64, null=True, blank=True)
    price_type: str = models.CharField(verbose_name='Тип предложения', max_length=32, null=True, blank=True)

    # Цена
    price_value = models.PositiveIntegerField(verbose_name='Оптовая цена')
    price_with_margin = models.DecimalField(
        verbose_name='Цена с наценкой',
        max_digits=12,
        decimal_places=4,
        null=True,
        blank=True,
    )
    price_recommended = models.DecimalField(
        verbose_name='Рекомендованная цена',
        max_digits=12,
        decimal_places=4,
        null=True,
        blank=True,
    )
    currency_code: str = models.CharField(verbose_name='Код валюты', max_length=8, null=True, blank=True)

    # Количество
    quantity_available = models.PositiveSmallIntegerField(
        verbose_name='Доступное количество',
        default=0,
    )
    quantity_type: str = models.CharField(verbose_name='Тип количества', max_length=32, null=True, blank=True)
    multiplicity: int = models.PositiveIntegerField(verbose_name='Кратность', default=1)
    minimum: int = models.PositiveIntegerField(verbose_name='Минимальное количество', default=1)
    maximum: int | None = models.PositiveIntegerField(verbose_name='Максимальное количество', null=True, blank=True)

    # Доп. информация
    city: str = models.CharField(verbose_name='Город склада', max_length=64, null=True, blank=True)
    is_sale: bool = models.BooleanField(verbose_name='Распродажа', default=False)
    is_return_allowed: bool = models.BooleanField(verbose_name='Возврат разрешён', default=True)
    warning_text: str = models.TextField(verbose_name='Предупреждение', null=True, blank=True)
    comment: str = models.TextField(verbose_name='Комментарий', null=True, blank=True)

    # Логистика
    priority: int = models.PositiveSmallIntegerField(verbose_name='Приоритет', null=True, blank=True)
    hash_id: int | None = models.BigIntegerField(verbose_name='Hash ценового предложения', null=True, blank=True)
    delivery_date_times: list[dict] = models.JSONField(verbose_name='Даты доставки', default=list, blank=True)
    shipping_date_time: str = models.CharField(
        verbose_name='Дата отгрузки',
        max_length=32,
        null=True,
        blank=True,
    )
    is_import: bool = models.BooleanField(verbose_name='Импортный', default=False)
    is_free: bool = models.BooleanField(verbose_name='Регулируемый', default=False)

    # Сырые данные
    raw_price: dict = models.JSONField(verbose_name='Сырой ответ price', default=dict, blank=True)

    class Meta:
        verbose_name = 'Ценовое предложение'
        verbose_name_plural = 'Ценовые предложения'
        default_related_name = 'prices'
        constraints = [SmartUniqueConstraint(fields=['product', 'warehouse'])]

    def __str__(self):
        return f'{self.product} — {self.price_value} {self.currency_code or ""}'
