from django.db import models
from django.conf import settings
from django.core.exceptions import ValidationError

from common.fields import SmartForeignKey
from common.models import BaseTimeStampedModel
from common.choices import BaseTextChoices
from suppliers.choices import get_supplier_choices

from .normalizers import normalize_source_value


class BaseSupplierWarehouse(BaseTimeStampedModel):
    """Базовая модель склада поставщика со связью на виртуальный склад"""

    warehouse = SmartForeignKey(
        to='seller.Warehouse',
        verbose_name='Виртуальный склад',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )

    class Meta:
        abstract = True
        verbose_name = 'Склад поставщика'
        verbose_name_plural = 'Склады поставщика'


class BaseSupplierUnit(BaseTimeStampedModel):
    """Базовая модель типа единицы поставщика"""

    unit = SmartForeignKey(to='catalog.Unit', on_delete=models.PROTECT, null=True, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=8, unique=True)

    class Meta:
        abstract = True
        verbose_name = 'Тип единицы поставщика'
        verbose_name_plural = 'Типы единиц поставщика'

    def __str__(self):
        return self.name


class BaseSupplierBrand(BaseTimeStampedModel):
    """Базовая модель бренда поставщика со связью на бренд каталога"""

    brand = SmartForeignKey(
        to='catalog.Brand',
        verbose_name='Бренд каталога',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)

    class Meta:
        abstract = True
        verbose_name = 'Бренд поставщика'
        verbose_name_plural = 'Бренды поставщика'

    def __str__(self):
        return self.name


class BaseSupplierPartType(BaseTimeStampedModel):
    """Базовая модель типа запчасти поставщика со связью на тип каталога"""

    part_type = SmartForeignKey(
        to='catalog.PartType',
        verbose_name='Тип запчасти каталога',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        default=1,
    )

    name: str = models.CharField(verbose_name='Название', max_length=64)

    class Meta:
        abstract = True
        verbose_name = 'Тип запчасти поставщика'
        verbose_name_plural = 'Типы запчастей поставщика'

    def __str__(self):
        return self.name


class BaseSupplierCategory(BaseTimeStampedModel):
    """Базовая модель категории поставщика со связью на категорию каталога.

    У поставщика может быть своё древо: родитель хранится через
    `external_parent_id` (внешний идентификатор), маппинг на наш каталог -
    через `category`.
    """

    category = SmartForeignKey(
        to='catalog.Category',
        verbose_name='Категория каталога',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )

    name: str = models.CharField(verbose_name='Название', max_length=128)
    external_parent_id: str = models.CharField(
        verbose_name='Внешний ID родителя',
        max_length=64,
        blank=True,
        default='',
        help_text='Идентификатор родительской категории в системе поставщика',
    )

    class Meta:
        abstract = True
        verbose_name = 'Категория поставщика'
        verbose_name_plural = 'Категории поставщика'

    def __str__(self):
        return self.name


class BaseSupplierProduct(BaseTimeStampedModel):
    """Базовая модель товара поставщика со связью на товар каталога"""

    product = SmartForeignKey(
        to='catalog.Product',
        verbose_name='Товар каталога',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )

    name: str = models.CharField(verbose_name='Название', max_length=255)
    article: str = models.CharField(verbose_name='Артикул', max_length=64)

    class Meta:
        abstract = True
        verbose_name = 'Товар поставщика'
        verbose_name_plural = 'Товары поставщика'

    def __str__(self):
        return self.name


class BaseSupplierStock(BaseTimeStampedModel):
    """Базовая модель остатка поставщика.

    Конкретная модель должна добавить FK на товар и склад поставщика
    (имена моделей у каждого поставщика свои).
    """

    quantity: int | None = models.PositiveIntegerField(verbose_name='Количество', null=True, blank=True)
    wholesale_price: int | None = models.PositiveIntegerField(verbose_name='Оптовая цена', null=True, blank=True)
    delivery_period_days: int | None = models.PositiveSmallIntegerField(
        verbose_name='Срок поставки, дней',
        null=True,
        blank=True,
    )

    class Meta:
        abstract = True
        verbose_name = 'Остаток поставщика'
        verbose_name_plural = 'Остатки поставщика'


class BaseVehicleMark(BaseTimeStampedModel):
    """Базовая модель марки поставщика со связью на марку vehicle"""

    vehicle_mark = SmartForeignKey(to='vehicle.Mark', on_delete=models.PROTECT, null=True, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=64)

    class Meta:
        abstract = True
        verbose_name = 'Марка'
        verbose_name_plural = 'Марки'

    def __str__(self):
        return self.name


class BaseVehicleModel(BaseTimeStampedModel):
    """Базовая модель модели поставщика со связью на модель vehicle"""

    vehicle_model = SmartForeignKey(to='vehicle.Model', on_delete=models.PROTECT, null=True, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=64)

    class Meta:
        abstract = True
        verbose_name = 'Модель'
        verbose_name_plural = 'Модели'

    def __str__(self):
        return self.name


class BaseVehicleBodyType(BaseTimeStampedModel):
    """Базовая модель типа кузова поставщика со связью на тип кузова vehicle"""

    body_type = SmartForeignKey(to='vehicle.BodyType', on_delete=models.PROTECT, null=True, blank=True)

    name: str = models.CharField(verbose_name='Название', max_length=64)

    class Meta:
        abstract = True
        verbose_name = 'Тип кузова авто'
        verbose_name_plural = 'Типы кузова авто'

    def __str__(self):
        return self.name


class BaseAttributeValueMapping(BaseTimeStampedModel):
    """Абстрактный маппинг значения поставщика на вариант enum-атрибута каталога.

    Дочерняя модель добавляет связь с сущностью поставщика (тип свойства,
    ключ характеристики и т.п.) и реализует `get_target_attribute`, чтобы
    базовый clean проверял принадлежность варианта целевому атрибуту.
    """

    attribute_choice = SmartForeignKey(
        to='catalog.AttributeChoice',
        verbose_name='Вариант значения каталога',
        on_delete=models.PROTECT,
    )

    source_value: str = models.CharField(verbose_name='Исходное значение', max_length=64)
    source_value_normalized: str = models.CharField(
        verbose_name='Нормализованное значение',
        max_length=128,
        editable=False,
        db_index=True,
    )

    class Meta:
        abstract = True
        verbose_name = 'Маппинг значения поставщика'
        verbose_name_plural = 'Маппинги значений поставщика'

    def __str__(self):
        return f'{self.source_value} -> {self.attribute_choice}'

    def get_target_attribute(self):
        """Атрибут каталога, которому должен принадлежать вариант значения (None - не проверять)"""

        return

    def clean(self):
        super().clean()

        self.source_value_normalized = normalize_source_value(self.source_value)

        target_attribute = self.get_target_attribute()
        if (
            target_attribute is not None
            and self.attribute_choice_id
            and self.attribute_choice.attribute_id != target_attribute.pk
        ):
            raise ValidationError({'attribute_choice': 'Вариант значения должен относиться к целевому атрибуту'})

    def save(self, *args, **kwargs):
        self.source_value_normalized = normalize_source_value(self.source_value)
        super().save(*args, **kwargs)


class SupplierOrderStatusChoices(BaseTextChoices):
    """Статусы заказа у поставщика"""

    DRAFT = 'draft', 'Черновик'
    MANUAL_QUEUE = 'manual_queue', 'Ручное оформление'
    PROCESSING = 'processing', 'Оформляется'
    SENT = 'sent', 'Отправлен поставщику'
    CONFIRMED = 'confirmed', 'Подтверждён поставщиком'
    SHIPPED = 'shipped', 'Отгружен поставщиком'
    RECEIVED = 'received', 'Получен'
    CANCELED = 'canceled', 'Отменён'
    ERROR = 'error', 'Ошибка оформления'


class SupplierOrder(BaseTimeStampedModel):
    """Заказ у поставщика (закупка под клиентский заказ или на склад)"""

    supplier_code: str = models.CharField(
        verbose_name='Поставщик',
        max_length=32,
        choices=get_supplier_choices,
        db_index=True,
    )
    order = SmartForeignKey(
        to='order.Order',
        verbose_name='Клиентский заказ',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='supplier_orders',
        help_text='Пусто для закупки на склад без клиентского заказа',
    )
    status: str = models.CharField(
        verbose_name='Статус',
        max_length=SupplierOrderStatusChoices.get_max_length(),
        choices=SupplierOrderStatusChoices,
        default=SupplierOrderStatusChoices.DRAFT,
    )

    external_id: str = models.CharField(
        verbose_name='Внешний номер',
        max_length=128,
        blank=True,
        default='',
        db_index=True,
        help_text='Номер заказа в системе поставщика',
    )
    contract_id: str = models.CharField(
        verbose_name='ID договора',
        max_length=64,
        blank=True,
        default='',
        help_text='Договор поставщика, если у поставщика их несколько',
    )

    response_data = models.JSONField(verbose_name='Ответ поставщика', null=True, blank=True, editable=False)
    error_message: str = models.TextField(verbose_name='Ошибка оформления', blank=True, default='')
    comment: str = models.TextField(verbose_name='Комментарий', blank=True, default='')

    sent_at = models.DateTimeField(verbose_name='Отправлен', null=True, blank=True)
    confirmed_at = models.DateTimeField(verbose_name='Подтверждён', null=True, blank=True)
    received_at = models.DateTimeField(verbose_name='Получен', null=True, blank=True)

    created_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Создал',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )

    class Meta:
        verbose_name = 'Заказ поставщику'
        verbose_name_plural = 'Заказы поставщикам'
        ordering = ('-created_at',)
        indexes = [
            models.Index(fields=['supplier_code', 'status']),
            models.Index(fields=['order', 'status']),
        ]

    def __str__(self):
        title = f'{self.get_supplier_code_display()} #{self.pk}'
        if self.external_id:
            title += f' ({self.external_id})'
        return title


class SupplierOrderItem(BaseTimeStampedModel):
    """Позиция заказа у поставщика"""

    supplier_order: SupplierOrder = SmartForeignKey(
        SupplierOrder,
        verbose_name='Заказ поставщику',
        on_delete=models.PROTECT,
        related_name='items',
    )
    order_item = SmartForeignKey(
        to='order.OrderItem',
        verbose_name='Позиция клиентского заказа',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='supplier_order_items',
    )

    article: str = models.CharField(verbose_name='Артикул', max_length=64)
    brand_name: str = models.CharField(verbose_name='Бренд', max_length=64, blank=True, default='')
    name: str = models.CharField(verbose_name='Название', max_length=255, blank=True, default='')

    quantity: int = models.PositiveIntegerField(verbose_name='Количество', default=1)
    received_quantity: int = models.PositiveIntegerField(verbose_name='Получено', default=0)

    purchase_price: int = models.PositiveIntegerField(
        verbose_name='Закупочная цена',
        null=True,
        blank=True,
        help_text='Цена поставщика на момент оформления',
    )
    external_warehouse_id: str = models.CharField(
        verbose_name='ID склада поставщика',
        max_length=32,
        blank=True,
        default='',
        help_text='Внешний идентификатор склада в системе поставщика',
    )

    class Meta:
        verbose_name = 'Позиция заказа поставщику'
        verbose_name_plural = 'Позиции заказов поставщикам'
        ordering = ('supplier_order', 'id')

    def __str__(self):
        return f'{self.article} x {self.quantity}'

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}
        if self.quantity < 1:
            errors['quantity'] = 'Количество должно быть больше нуля'
        if self.received_quantity > self.quantity:
            errors['received_quantity'] = 'Получено не может быть больше заказанного'
        if (
            self.order_item_id
            and self.supplier_order_id
            and self.supplier_order.order_id
            and self.order_item.order_id != self.supplier_order.order_id
        ):
            errors['order_item'] = 'Позиция должна принадлежать клиентскому заказу этого заказа поставщику'

        if errors:
            raise ValidationError(errors)
