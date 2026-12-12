from secrets import randbelow

from django.db import models
from django.db.models import Q
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator

from common.fields import AddressField, SmartFileField, SmartForeignKey
from common.models import BaseTimeStampedModel
from common.choices import BaseTextChoices
from project.storages import private_media_storage
from common.constraints import SmartUniqueConstraint


User = get_user_model()

ORDER_ID_MIN, ORDER_ID_MAX = 100_000_000, 999_999_999


class OrderSource(BaseTimeStampedModel):
    """Источник трафика заказа (сайт, Дром, Авито, знакомые, ...)

    Список расширяется в административной панели без изменения кода.
    """

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)
    code: str = models.SlugField(
        verbose_name='Код',
        max_length=32,
        unique=True,
        help_text='Короткий технический идентификатор (латиница, дефис, цифры). Например: drom, avito, direct.',
    )

    class Meta:
        verbose_name = 'Источник заказа'
        verbose_name_plural = 'Источники заказов'
        ordering = ('name',)

    def __str__(self) -> str:
        return self.name


def generate_order_number() -> int:
    """Случайный девятизначный номер заказа (уникальность гарантирует constraint)"""

    return ORDER_ID_MIN + randbelow(ORDER_ID_MAX - ORDER_ID_MIN + 1)


class DeliveryTypeChoices(BaseTextChoices):
    PICKUP_POINT = 'pickup_point', 'Самовывоз'
    NETWORK_PICKUP_POINT = 'network_pickup_point', 'Сетевой ПВЗ'
    TRANSPORT_COMPANY = 'transport_company', 'Транспортная компания'
    CITY_COURIER = 'city_courier', 'Курьером по городу'


CARRIER_DELIVERY_METHODS = (DeliveryTypeChoices.TRANSPORT_COMPANY, DeliveryTypeChoices.CITY_COURIER)
DESTINATION_FIELDS = (
    'city_id',
    'delivery_method',
    'store_id',
    'network_pickup_point_id',
    'transport_company_code',
    'delivery_address',
    'carrier_pickup_point_id',
)


class TransportCompanyChoices(BaseTextChoices):
    @classmethod
    def build_choices(cls):
        """Собирает коды и verbose_name из зарегистрированных transport_companies.* приложений"""

        from transport_companies.choices import get_transport_company_choices

        return get_transport_company_choices()


class OrderStatusChoices(BaseTextChoices):
    NEW = 'new', 'Новый'
    CONFIRMED = 'confirmed', 'Подтвержден'
    ASSEMBLING = 'assembling', 'Собирается'
    AWAITING_ASSEMBLY = 'awaiting_assembly', 'Комплектуется'
    READY_FOR_PICKUP = 'ready_for_pickup', 'Готов к выдаче'
    READY_TO_SHIP = 'ready_to_ship', 'Ожидает отправки'
    TRANSFERRED_TO_DELIVERY = 'transferred_to_delivery', 'Передан в доставку'
    COMPLETED = 'completed', 'Завершен'
    CANCELED = 'canceled', 'Отменен'


class OrderItemStatusChoices(BaseTextChoices):
    PENDING = 'pending', 'Ожидает'
    CONFIRMED = 'confirmed', 'Подтверждена'
    REJECTED = 'rejected', 'Отклонена'
    CANCELED = 'canceled', 'Отменен'


class OrderDocumentTypeChoices(BaseTextChoices):
    LABEL = 'label', 'Наклейка'
    DEFECT_ACT = 'defect_act', 'Акт о браке'
    OTHER = 'other', 'Другое'


class Order(BaseTimeStampedModel):
    """Заказ"""

    number: int = models.BigIntegerField(verbose_name='Номер заказа', unique=True, default=generate_order_number)
    recipient_name = models.CharField('Получатель', max_length=255, blank=True)
    recipient_phone = models.CharField('Телефон получателя', max_length=32, blank=True)
    carrier_pickup_point = SmartForeignKey(
        'transport_common.CarrierPickupPoint',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name='ПВЗ перевозчика получателя',
    )
    delivery_destination_snapshot = models.JSONField('Место получения при оформлении', default=dict, blank=True)
    tariff_code = models.PositiveIntegerField('Тариф перевозчика', null=True, blank=True)
    delivery_quote_confirmed = models.BooleanField('Стоимость получения подтверждена', default=True)
    requires_online_payment = models.BooleanField('Требуется онлайн-оплата', default=False)
    reservation_expires_at = models.DateTimeField('Резерв до', null=True, blank=True, db_index=True)
    delivery_estimate_snapshot = models.JSONField('Ожидаемый срок при оформлении', default=dict, blank=True)
    carrier_order_uuid = models.CharField('UUID отправления перевозчика', max_length=64, blank=True)
    carrier_request_started_at = models.DateTimeField('Начало создания отправления', null=True, blank=True)

    city = SmartForeignKey(to='geo.City', on_delete=models.PROTECT)
    customer: User = SmartForeignKey(to='core.User', on_delete=models.PROTECT)
    seller = SmartForeignKey(to='seller.Seller', on_delete=models.PROTECT, related_name='orders')
    source = SmartForeignKey(
        to='order.OrderSource', on_delete=models.SET_NULL, null=True, blank=True, related_name='orders'
    )

    status: str = models.CharField(
        verbose_name='Статус',
        max_length=OrderStatusChoices.get_max_length(),
        choices=OrderStatusChoices,
        default=OrderStatusChoices.NEW,
    )

    delivery_method: str = models.CharField(
        verbose_name='Способ доставки', max_length=DeliveryTypeChoices.get_max_length(), choices=DeliveryTypeChoices
    )
    store = SmartForeignKey(to='seller.Store', on_delete=models.PROTECT, null=True, blank=True, verbose_name='Магазин')
    network_pickup_point = SmartForeignKey(
        to='pickup.PickupPoint',
        verbose_name='Сетевой ПВЗ',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )
    transport_company_code: str = models.CharField(
        verbose_name='Транспортная компания',
        max_length=32,
        choices=TransportCompanyChoices.build_choices,
        null=True,
        blank=True,
        help_text='Код модуля транспортной компании',
    )
    tracking_number: str = models.CharField(verbose_name='Трек-номер', max_length=128, null=True, blank=True)
    delivery_address: str = AddressField(
        verbose_name='Адрес доставки',
        max_length=255,
        null=True,
        blank=True,
        help_text='Для доставки транспортной компанией',
    )

    subtotal_snapshot: int = models.PositiveIntegerField(verbose_name='Сумма товаров', default=0, editable=False)
    delivery_price_snapshot: int = models.PositiveIntegerField(verbose_name='Стоимость доставки', default=0)
    assembly_price_snapshot: int = models.PositiveIntegerField(verbose_name='Сборка заказа', default=0)
    pickup_price_snapshot = models.PositiveIntegerField('Получение в пункте', default=0)
    total_snapshot: int = models.PositiveIntegerField(verbose_name='Итого', default=0, editable=False)

    confirmed_at = models.DateTimeField(verbose_name='Подтвержден', null=True, blank=True)
    ready_at = models.DateTimeField(verbose_name='Готов к выдаче или отправке', null=True, blank=True)
    transferred_to_delivery_at = models.DateTimeField(verbose_name='Передан в доставку', null=True, blank=True)
    completed_at = models.DateTimeField(verbose_name='Завершен', null=True, blank=True)
    canceled_at = models.DateTimeField(verbose_name='Отменен', null=True, blank=True)

    comment: str = models.TextField(verbose_name='Комментарий', null=True, blank=True)

    class Meta:
        verbose_name = 'Заказ'
        verbose_name_plural = 'Заказы'
        default_related_name = 'orders'
        ordering = ('-created_at',)
        indexes = [
            models.Index(fields=['seller', 'status']),
        ]
        constraints = [
            SmartUniqueConstraint(
                fields=['transport_company_code', 'tracking_number'],
                condition=(
                    Q(delivery_method__in=CARRIER_DELIVERY_METHODS)
                    & Q(tracking_number__isnull=False)
                    & ~Q(tracking_number='')
                ),
                name='uq_order_transport_company_tracking_number',
            ),
        ]

    def __str__(self):
        """Показывает номер, город получения, инициалы покупателя и способ получения заказа"""
        parts = [f'Заказ №{self.number}' if self.number else 'Новый заказ']
        if self.city_id:
            parts.append(self.city.name_loct or f'г. {self.city.name}')
        if self.customer_id:
            customer = self.customer
            name = customer.initials.strip() if customer.first_name else customer.last_name or customer.username
            parts.append(f'для {name or f"покупателя #{self.customer_id}"}')
        if self.delivery_method == DeliveryTypeChoices.TRANSPORT_COMPANY and self.transport_company_code:
            parts.append(f'через {self.get_transport_company_code_display()}')
        elif self.delivery_method:
            delivery = self.get_delivery_method_display()
            if self.delivery_method == DeliveryTypeChoices.CITY_COURIER and self.transport_company_code:
                delivery += f' ({self.get_transport_company_code_display()})'
            parts.append(f'- {delivery}')
        return ' '.join(parts)

    @property
    def service_fee_items(self) -> list[dict]:
        items = []
        if self.pickup_price_snapshot > 0:
            items.append({'name': 'Получение в пункте', 'amount': self.pickup_price_snapshot})
        if (self.assembly_price_snapshot or 0) > 0:
            name = (
                'Упаковка силами продавца'
                if self.delivery_method == DeliveryTypeChoices.TRANSPORT_COMPANY
                else 'Сборка'
            )
            items.append({'name': name, 'amount': self.assembly_price_snapshot})
        if (self.delivery_price_snapshot or 0) > 0:
            name = (
                'Доставка до терминала' if self.delivery_method == DeliveryTypeChoices.TRANSPORT_COMPANY else 'Доставка'
            )
            items.append({'name': name, 'amount': self.delivery_price_snapshot})
        return items

    @property
    def latest_payment(self):
        """Последний по дате создания платёж заказа (или None)"""

        return self.payments.order_by('-created_at').first()

    def recalculate_totals(self) -> None:
        """Пересчитывает сумму товаров и итого на основе позиций заказа"""
        from django.db.models import F, Sum

        items_agg = self.items.exclude(status=OrderItemStatusChoices.REJECTED).aggregate(
            subtotal=Sum(F('retail_price_snapshot') * F('quantity')),
            discount=Sum(F('discount_snapshot') * F('quantity')),
        )
        self.subtotal_snapshot = items_agg['subtotal'] or 0
        self.total_snapshot = max(
            self.subtotal_snapshot
            - (items_agg['discount'] or 0)
            + self.delivery_price_snapshot
            + self.assembly_price_snapshot
            + self.pickup_price_snapshot,
            0,
        )

    def clean(self):  # noqa: C901
        """Проверяет согласованность выбранного способа, города и места получения"""
        super().clean()

        errors: dict[str, str] = {}

        if self.delivery_method == DeliveryTypeChoices.PICKUP_POINT:
            if not self.store_id:
                errors['store'] = 'Самовывоз требует указания магазина'
            if self.transport_company_code:
                errors['transport_company_code'] = 'Для самовывоза нельзя указывать транспортную компанию'
            if self.network_pickup_point_id:
                errors['network_pickup_point'] = 'Для самовывоза нельзя указывать сетевой ПВЗ'
            if self.delivery_address:
                errors['delivery_address'] = 'Для самовывоза адрес доставки не требуется'
            if self.store_id and self.city_id and self.store.seller_branch.city_id != self.city_id:
                errors['store'] = 'Город магазина должен совпадать с городом заказа'
            if self.store_id and self.seller_id:
                store_seller_id = self.store.seller_branch.seller_id
                if store_seller_id != self.seller_id:
                    errors['store'] = 'Магазин продавца недоступен'
        elif self.delivery_method == DeliveryTypeChoices.NETWORK_PICKUP_POINT:
            if not self.network_pickup_point_id:
                errors['network_pickup_point'] = 'Для доставки в сетевой ПВЗ необходимо указать сетевой ПВЗ'
            if self.store_id:
                errors['store'] = 'Для сетевого ПВЗ нельзя указывать ПВЗ продавца'
            if self.transport_company_code:
                errors['transport_company_code'] = 'Для сетевого ПВЗ нельзя указывать транспортную компанию'
            if self.delivery_address:
                errors['delivery_address'] = 'Для сетевого ПВЗ адрес доставки не требуется'
            if self.network_pickup_point_id and self.city_id and self.network_pickup_point.city_id != self.city_id:
                errors['network_pickup_point'] = 'Город сетевого ПВЗ должен совпадать с городом заказа'
        elif self.delivery_method in CARRIER_DELIVERY_METHODS:
            if not self.transport_company_code:
                errors['transport_company_code'] = 'Для доставки необходимо указать перевозчика'
            if not self.delivery_address and not self.carrier_pickup_point_id:
                errors['delivery_address'] = 'Для доставки необходимо указать адрес доставки'
            if self.store_id:
                errors['store'] = 'Для доставки нельзя указывать ПВЗ'

        if self.carrier_pickup_point_id:
            point = self.carrier_pickup_point
            if self.delivery_method not in CARRIER_DELIVERY_METHODS:
                errors['carrier_pickup_point'] = 'ПВЗ перевозчика доступен только для доставки'
            elif self.delivery_method == DeliveryTypeChoices.CITY_COURIER or self.delivery_address:
                errors['carrier_pickup_point'] = 'Выберите ПВЗ или курьерскую доставку по адресу'
            elif not point.is_active or not point.is_handout:
                errors['carrier_pickup_point'] = 'ПВЗ недоступен для получения'
            elif point.carrier_code != self.transport_company_code or point.city_id != self.city_id:
                errors['carrier_pickup_point'] = 'Перевозчик и город ПВЗ должны совпадать с заказом'

        if errors:
            raise ValidationError(errors)

        self._refresh_destination_snapshot()

    def _refresh_destination_snapshot(self):
        """Обновляет место получения до оплаты и запрещает его менять после внешних операций"""
        if not self.pk:
            return False
        previous = type(self).objects.filter(pk=self.pk).values(*DESTINATION_FIELDS).first()
        if not previous or all(getattr(self, name) == value for name, value in previous.items()):
            return False
        if self.carrier_request_started_at or self.payments.exclude(status='canceled').exists():
            raise ValidationError('Нельзя менять место получения после начала оплаты или отправки')
        self.delivery_destination_snapshot = {'address': self.delivery_address} if self.delivery_address else {}
        if self.carrier_pickup_point_id:
            point = self.carrier_pickup_point
            self.delivery_destination_snapshot = {
                'external_code': point.external_code,
                'carrier_code': point.carrier_code,
                'address': point.address,
                'name': point.name,
            }
        self.delivery_quote_confirmed = False
        return True

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        destination_fields = {*DESTINATION_FIELDS, *(name.removesuffix('_id') for name in DESTINATION_FIELDS)}
        if update_fields is None or destination_fields.intersection(update_fields):
            changed = self._refresh_destination_snapshot()
            if changed and update_fields is not None:
                kwargs['update_fields'] = [*update_fields, 'delivery_destination_snapshot', 'delivery_quote_confirmed']
        if self.pk is not None:
            self.recalculate_totals()
        update_fields = kwargs.get('update_fields')
        if update_fields is not None:
            kwargs['update_fields'] = [*set(update_fields), 'subtotal_snapshot', 'total_snapshot']
        super().save(*args, **kwargs)


class OrderDocument(BaseTimeStampedModel):
    """Документ или файл, привязанный к заказу"""

    order = SmartForeignKey(Order, on_delete=models.CASCADE, related_name='documents')
    document_type: str = models.CharField(
        verbose_name='Тип документа',
        max_length=OrderDocumentTypeChoices.get_max_length(),
        choices=OrderDocumentTypeChoices,
        default=OrderDocumentTypeChoices.OTHER,
    )
    file = SmartFileField(
        verbose_name='Файл',
        storage=private_media_storage,
        upload_to='order/documents',
        max_length=512,
    )
    uploaded_by = SmartForeignKey(
        User,
        verbose_name='Загрузил',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    comment: str = models.CharField(verbose_name='Комментарий', max_length=255, blank=True, default='')

    class Meta:
        verbose_name = 'Документ заказа'
        verbose_name_plural = 'Документы заказов'
        ordering = ('-created_at', '-id')
        indexes = [
            models.Index(fields=['order', 'document_type']),
        ]

    def __str__(self):
        return f'{self.order} / {self.get_document_type_display()}'


class OrderCargoPlace(BaseTimeStampedModel):
    """Упакованное грузовое место заказа для передачи перевозчику"""

    order = SmartForeignKey(Order, on_delete=models.CASCADE, related_name='cargo_places')
    number: int = models.PositiveSmallIntegerField(verbose_name='Номер места')
    length_cm: int = models.PositiveIntegerField(verbose_name='Длина, см', validators=[MinValueValidator(1)])
    width_cm: int = models.PositiveIntegerField(verbose_name='Ширина, см', validators=[MinValueValidator(1)])
    height_cm: int = models.PositiveIntegerField(verbose_name='Высота, см', validators=[MinValueValidator(1)])
    weight_kg = models.DecimalField(
        verbose_name='Вес, кг',
        max_digits=8,
        decimal_places=3,
        validators=[MinValueValidator(0.001)],
    )

    class Meta:
        verbose_name = 'Грузовое место заказа'
        verbose_name_plural = 'Грузовые места заказа'
        ordering = ('number',)
        constraints = [
            SmartUniqueConstraint(fields=('order', 'number'), name='uq_order_cargo_place_number'),
        ]

    def __str__(self) -> str:
        return f'{self.order} / место {self.number}'


class OrderItem(BaseTimeStampedModel):
    """Позиция заказа"""

    order: Order = SmartForeignKey(Order, on_delete=models.PROTECT)
    seller = SmartForeignKey(to='seller.Seller', on_delete=models.PROTECT)
    warehouse = SmartForeignKey(to='seller.Warehouse', on_delete=models.PROTECT)

    product = SmartForeignKey(to='catalog.Product', on_delete=models.PROTECT)

    status: str = models.CharField(
        verbose_name='Статус',
        max_length=OrderItemStatusChoices.get_max_length(),
        choices=OrderItemStatusChoices,
        default=OrderItemStatusChoices.PENDING,
        editable=False,
    )

    quantity: int = models.PositiveIntegerField(verbose_name='Количество', default=1)
    reserved_quantity: int = models.PositiveIntegerField(
        verbose_name='Зарезервировано',
        default=0,
        editable=False,
        help_text='Сколько единиц позиции сейчас удерживается в резерве остатка',
    )

    retail_price_snapshot: int = models.PositiveIntegerField(
        verbose_name='Розничная цена', null=True, blank=True, default=None
    )
    wholesale_price_snapshot: int = models.PositiveIntegerField(
        verbose_name='Оптовая цена', null=True, blank=True, default=None
    )
    discount_snapshot: int = models.PositiveIntegerField(
        verbose_name='Скидка за единицу',
        default=0,
        help_text='Сумма скидки на одну единицу товара',
    )

    reject_reason: str = models.CharField(verbose_name='Причина отклонения', max_length=255, null=True, blank=True)

    class Meta:
        verbose_name = 'Позиция заказа'
        verbose_name_plural = 'Позиции заказа'
        default_related_name = 'items'
        indexes = [
            models.Index(fields=['seller', 'status']),
        ]

    def __str__(self):
        return f'{self.order.number} -> {self.product} x {self.quantity}'

    @property
    def unit_price_after_discount(self) -> int:
        """Цена одной единицы после скидки"""

        return max((self.retail_price_snapshot or 0) - (self.discount_snapshot or 0), 0)

    @property
    def line_total(self) -> int:
        """Стоимость всей позиции после скидки"""

        return self.unit_price_after_discount * (self.quantity or 0)

    def _fill_prices_from_stock(self) -> None:
        """Автозаполняет цены из стока товара на выбранном складе"""

        if not self.product_id or not self.warehouse_id:
            return
        stock = self.product.stock_items.filter(warehouse=self.warehouse).first()
        if not stock:
            return
        if self.retail_price_snapshot is None:
            self.retail_price_snapshot = stock.price
        if self.wholesale_price_snapshot is None:
            self.wholesale_price_snapshot = stock.wholesale_price or 0

    def _set_seller_from_context(self) -> bool:
        """Денормализует продавца из заказа или товара"""

        if self.seller_id:
            return False

        if self.order_id and self.order.seller_id:
            self.seller_id = self.order.seller_id
            return True

        if self.product_id:
            self.seller_id = self.product.seller_id
            return True

        return False

    def clean_fields(self, exclude=None):
        # Заполняем seller и цены до стандартной проверки обязательных полей.
        self._set_seller_from_context()
        self._fill_prices_from_stock()
        super().clean_fields(exclude=exclude)

        # Проверяем доступный остаток на складе
        excluded = exclude or []
        if 'quantity' not in excluded and self.quantity and self.product_id and self.warehouse_id:
            from catalog.models import ProductStock
            from fulfillment.models import FulfillmentUnitStatusChoices

            # Если хотя бы одна единица уже покинула статус CREATED — товар физически
            # в движении (принят на ПВЗ, в пути, доставлен и т.д.) и со склада уже списан.
            # Проверять остаток в этом случае некорректно.
            units_in_motion = (
                self.pk and self.fulfillment_units.exclude(status=FulfillmentUnitStatusChoices.CREATED).exists()
            )

            if not units_in_motion:
                stock = (
                    ProductStock.objects.filter(product_id=self.product_id, warehouse_id=self.warehouse_id)
                    .only('qty', 'reserved_qty')
                    .first()
                )
                if stock is not None:
                    # available_qty = qty - reserved_qty; наш собственный резерв уже учтён в reserved_qty,
                    # поэтому для этой позиции реально доступно: available_qty + наш резерв
                    net_available = stock.available_qty + (self.reserved_quantity or 0)
                    if self.quantity > net_available:
                        raise ValidationError(
                            {
                                'quantity': (
                                    f'Недостаточно товара на складе: '
                                    f'доступно {net_available} ед., запрошено {self.quantity}'
                                )
                            }
                        )

    def clean(self):
        super().clean()
        self._set_seller_from_context()
        self._fill_prices_from_stock()

        from seller.models import WarehouseTypeChoices

        errors: dict[str, str] = {}

        # Нельзя уменьшить quantity ниже числа единиц, уже покинувших статус CREATED
        if self.pk and self.quantity is not None:
            from fulfillment.models import FulfillmentUnitStatusChoices

            non_created_count = self.fulfillment_units.exclude(status=FulfillmentUnitStatusChoices.CREATED).count()
            if self.quantity < non_created_count:
                errors['quantity'] = (
                    f'Нельзя уменьшить количество ниже {non_created_count}: часть единиц уже передана в обработку'
                )

        product_seller_id = self.product.seller_id if self.product_id else None
        order_seller_id = self.order.seller_id if self.order_id else None
        item_seller_id = self.seller_id

        if product_seller_id and item_seller_id and product_seller_id != item_seller_id:
            errors['product'] = 'Товар должен принадлежать продавцу позиции'

        # Проверка seller склада только для собственных складов
        if self.warehouse_id and self.warehouse.warehouse_type != WarehouseTypeChoices.VIRTUAL:
            warehouse_seller_id = self.warehouse.seller_branch.seller_id if self.warehouse.seller_branch_id else None
            if warehouse_seller_id and item_seller_id and warehouse_seller_id != item_seller_id:
                errors['warehouse'] = 'Склад позиции должен принадлежать продавцу позиции'

        if order_seller_id and item_seller_id and order_seller_id != item_seller_id:
            errors['order'] = 'Продавец заказа должен совпадать с продавцом позиции'

        if self.discount_snapshot > (self.retail_price_snapshot or 0):
            errors['discount_snapshot'] = 'Скидка не может превышать цену единицы товара'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        # Side-effects (пересчёт итогов заказа, создание единиц выполнения,
        # резервирование остатков) выполняются в order.services, а не в save().
        update_fields = kwargs.get('update_fields')
        seller_was_set = self._set_seller_from_context()
        self._fill_prices_from_stock()

        if seller_was_set and update_fields is not None:
            kwargs['update_fields'] = [*set(update_fields), 'seller']

        super().save(*args, **kwargs)
