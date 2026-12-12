from django.db import models
from django.conf import settings
from django.utils import timezone
from django.core.exceptions import ValidationError

from order.models import DeliveryTypeChoices, TransportCompanyChoices, CARRIER_DELIVERY_METHODS
from common.fields import SmartFileField, SmartForeignKey, SmartImageField
from common.models import BaseTimeStampedModel, OnlyTimeStampedModel
from common.choices import BaseTextChoices
from project.storages import private_media_storage
from common.constraints import SmartUniqueConstraint


class FulfillmentUnitStatusChoices(BaseTextChoices):
    CREATED = 'created', 'Создана'
    IN_TRANSIT = 'in_transit', 'В пути'
    DELIVERED = 'delivered', 'Доставлена'
    RETURN_REQUESTED = 'return_requested', 'Запрошен возврат'
    RETURN_IN_TRANSIT = 'return_in_transit', 'Клиент отправил возврат'
    RETURN_WAIVED = 'return_waived', 'Товар оставлен клиенту'
    IN_DELIVERY = 'in_delivery', 'Передана в доставку'
    RETURNING_FROM_CARRIER = 'returning_from_carrier', 'Возвращается от ТК'
    DAMAGED = 'damaged', 'Отменена при приемке'
    ISSUED = 'issued', 'Выдана клиенту'
    RETURN_PENDING = 'return_pending', 'Ожидает возврата поставщику'
    RETURNED = 'returned', 'Возвращена поставщику'
    RETURN_REJECTED = 'return_rejected', 'В возврате отказано'
    REFUSED_AT_RECEIPT = 'refused_at_receipt', 'Отказано при доставке'
    CANCELED = 'canceled', 'Аннулирована'
    LOST = 'lost', 'Потеряна'


FULFILLMENT_UNIT_OPEN_STATUSES = {
    FulfillmentUnitStatusChoices.CREATED,
    FulfillmentUnitStatusChoices.IN_TRANSIT,
    FulfillmentUnitStatusChoices.DELIVERED,
    FulfillmentUnitStatusChoices.RETURN_REQUESTED,
    FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT,
}
# Единицы, которые ещё можно выдать клиенту или передать в доставку
# (товар физически на нашей стороне).
FULFILLMENT_UNIT_ISSUABLE_STATUSES = frozenset(
    {
        FulfillmentUnitStatusChoices.CREATED,
        FulfillmentUnitStatusChoices.IN_TRANSIT,
        FulfillmentUnitStatusChoices.DELIVERED,
    }
)
# Единицы, по которым выдача на ПВЗ уже «закрыта»: они не блокируют завершение
# заказа. Для доставки ТК к набору добавляется IN_DELIVERY
# (см. fulfillment.services.issue_resolved_statuses).
FULFILLMENT_UNIT_ISSUE_RESOLVED_STATUSES = frozenset(
    {
        FulfillmentUnitStatusChoices.ISSUED,
        FulfillmentUnitStatusChoices.RETURN_PENDING,
        FulfillmentUnitStatusChoices.RETURN_REQUESTED,
        FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT,
        FulfillmentUnitStatusChoices.RETURN_WAIVED,
        FulfillmentUnitStatusChoices.RETURNED,
        FulfillmentUnitStatusChoices.RETURN_REJECTED,
        FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT,
        FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER,
        FulfillmentUnitStatusChoices.DAMAGED,
        FulfillmentUnitStatusChoices.CANCELED,
        FulfillmentUnitStatusChoices.LOST,
    }
)
# Терминальные статусы (из них нет переходов) выводятся из таблицы переходов и
# доступны как fulfillment.services.FULFILLMENT_UNIT_FINAL_STATUSES.
FULFILLMENT_UNIT_DELIVERY_STATUSES = {
    FulfillmentUnitStatusChoices.IN_DELIVERY,
}


class FulfillmentEventTypeChoices(BaseTextChoices):
    STATUS_CHANGED = 'status_changed', 'Статус изменен'
    COMMENT = 'comment', 'Комментарий'


class FulfillmentAttachmentTypeChoices(BaseTextChoices):
    CUSTOMER_RETURN = 'customer_return', 'Возврат клиента'
    RETURN_REJECTION = 'return_rejection', 'Отказ в возврате'
    RECEIVING_PROBLEM = 'receiving_problem', 'Проблема при приемке'


class FulfillmentReturnReasonTypeChoices(BaseTextChoices):
    NO_SHOW = 'no_show', 'Невыкуп'
    CUSTOMER_REFUSAL = 'customer_refusal', 'Отказ клиента'
    CUSTOMER_RETURN_QUALITY = 'customer_return_quality', 'Возврат надлежащего качества'
    WARRANTY = 'warranty', 'Возврат товара по гарантии'
    OTHER = 'other', 'Иное'


class FulfillmentUnit(BaseTimeStampedModel):
    """Физическая единица товара внутри позиции заказа"""

    order = SmartForeignKey('order.Order', on_delete=models.PROTECT, related_name='fulfillment_units')
    order_item = SmartForeignKey('order.OrderItem', on_delete=models.PROTECT, related_name='fulfillment_units')

    seller = SmartForeignKey('seller.Seller', on_delete=models.PROTECT, related_name='fulfillment_units')
    product = SmartForeignKey('catalog.Product', on_delete=models.PROTECT, related_name='fulfillment_units')
    warehouse = SmartForeignKey(
        'seller.Warehouse', on_delete=models.PROTECT, related_name='fulfillment_units', null=True, blank=True
    )

    unit_number: int = models.PositiveIntegerField(verbose_name='Номер в позиции')
    status: str = models.CharField(
        verbose_name='Статус',
        max_length=FulfillmentUnitStatusChoices.get_max_length(),
        choices=FulfillmentUnitStatusChoices,
        default=FulfillmentUnitStatusChoices.CREATED,
        db_index=True,
    )
    delivery_method: str = models.CharField(
        verbose_name='Способ доставки',
        max_length=DeliveryTypeChoices.get_max_length(),
        choices=DeliveryTypeChoices,
    )

    network_pickup_point = SmartForeignKey(
        'pickup.PickupPoint',
        verbose_name='Сетевой ПВЗ',
        on_delete=models.PROTECT,
        related_name='fulfillment_units',
        null=True,
        blank=True,
    )
    store = SmartForeignKey(
        'seller.Store',
        verbose_name='Магазин',
        on_delete=models.PROTECT,
        related_name='fulfillment_units',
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

    received_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Принял',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    issued_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Выдал',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    refused_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Оформил отказ',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    return_received_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Принял возврат от клиента',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    return_rejected_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Отказал в возврате',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    customer_refunded_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Вернул деньги клиенту',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    customer_refund_payment = SmartForeignKey(
        'payment.OrderPayment',
        verbose_name='Платеж возврата клиенту',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    returned_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Вернул поставщику',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )

    received_at = models.DateTimeField(verbose_name='Принята', null=True, blank=True)
    issued_at = models.DateTimeField(verbose_name='Выдана', null=True, blank=True)
    refused_at = models.DateTimeField(verbose_name='Отказ клиента', null=True, blank=True)
    return_received_at = models.DateTimeField(verbose_name='Возврат принят от клиента', null=True, blank=True)
    return_tracking_number = models.CharField('Обратный трек-номер', max_length=128, blank=True)
    return_shipped_at = models.DateTimeField('Клиент отправил возврат', null=True, blank=True)
    return_rejected_at = models.DateTimeField(verbose_name='В возврате отказано', null=True, blank=True)
    customer_refunded_at = models.DateTimeField(verbose_name='Деньги возвращены клиенту', null=True, blank=True)
    customer_refunded_amount: int = models.PositiveIntegerField(verbose_name='Сумма возврата клиенту', default=0)
    returned_at = models.DateTimeField(verbose_name='Возвращена поставщику', null=True, blank=True)

    problem_reason: str = models.CharField(verbose_name='Причина проблемы', max_length=255, blank=True, default='')
    customer_refusal_reason: str = models.CharField(
        verbose_name='Причина отказа клиента', max_length=255, blank=True, default=''
    )
    return_rejection_reason: str = models.CharField(
        verbose_name='Причина отказа в возврате', max_length=255, blank=True, default=''
    )
    return_reason_type: str = models.CharField(
        verbose_name='Тип возврата',
        max_length=FulfillmentReturnReasonTypeChoices.get_max_length(),
        choices=FulfillmentReturnReasonTypeChoices,
        blank=True,
        default='',
    )
    comment: str = models.CharField(verbose_name='Комментарий', max_length=255, blank=True, default='')

    class Meta:
        verbose_name = 'Единица выполнения заказа'
        verbose_name_plural = 'Единицы выполнения заказов'
        ordering = ('-created_at', '-id')
        constraints = [SmartUniqueConstraint(fields=['order_item', 'unit_number'])]
        indexes = [
            models.Index(fields=['order', 'status']),
            models.Index(fields=['order_item', 'status']),
            models.Index(fields=['network_pickup_point', 'status']),
            models.Index(fields=['store', 'status']),
            models.Index(fields=['delivery_method', 'status']),
            models.Index(fields=['seller', 'status']),
        ]

    def __str__(self):
        return f'#{self.unit_number} | {self.order} - {self.product}'

    @property
    def retail_amount(self) -> int:
        """Фактическая цена единицы с учётом скидки"""

        return self.order_item.unit_price_after_discount

    @property
    def profit_amount(self) -> int:
        return max(self.retail_amount - (self.order_item.wholesale_price_snapshot or 0), 0)

    @property
    def destination_display(self) -> str:
        if self.delivery_method == DeliveryTypeChoices.NETWORK_PICKUP_POINT and self.network_pickup_point_id:
            return str(self.network_pickup_point)
        if self.delivery_method == DeliveryTypeChoices.PICKUP_POINT and self.store_id:
            return str(self.store)
        if self.delivery_method in CARRIER_DELIVERY_METHODS and self.network_pickup_point_id:
            return f'{self.get_transport_company_code_display()} из {self.network_pickup_point}'
        if self.delivery_method in CARRIER_DELIVERY_METHODS and self.transport_company_code:
            return self.get_transport_company_code_display()
        return self.get_delivery_method_display()

    def _fill_from_order_item(self) -> set[str]:
        changed: set[str] = set()
        if not self.order_item_id:
            return changed

        order_item = self.order_item
        order = order_item.order
        values = {
            'order_id': order_item.order_id,
            'seller_id': order.seller_id,
            'product_id': order_item.product_id,
            'warehouse_id': order_item.warehouse_id,
            'delivery_method': order.delivery_method,
            'network_pickup_point_id': order.network_pickup_point_id,
            'store_id': order.store_id,
            'transport_company_code': order.transport_company_code,
        }
        for field, value in values.items():
            if value and getattr(self, field) != value:
                setattr(self, field, value)
                changed.add(field.removesuffix('_id'))

        return changed

    def clean(self):
        super().clean()
        self._fill_from_order_item()

        errors: dict[str, str] = {}
        if self.order_item_id and self.order_id and self.order_item.order_id != self.order_id:
            errors['order'] = 'Заказ должен совпадать с позицией заказа'
        if self.unit_number is not None and self.unit_number < 1:
            errors['unit_number'] = 'Номер единицы должен быть больше нуля'

        if self.delivery_method == DeliveryTypeChoices.NETWORK_PICKUP_POINT and not self.network_pickup_point_id:
            errors['network_pickup_point'] = 'Для сетевого ПВЗ нужно указать точку назначения'
        if self.delivery_method == DeliveryTypeChoices.PICKUP_POINT and not self.store_id:
            errors['store'] = 'Для самовывоза нужно указать магазин'
        if self.delivery_method in CARRIER_DELIVERY_METHODS and not self.transport_company_code:
            errors['transport_company_code'] = 'Для доставки нужно указать перевозчика'

        if (
            self.status
            in (
                FulfillmentUnitStatusChoices.RETURN_REQUESTED,
                FulfillmentUnitStatusChoices.RETURN_PENDING,
                FulfillmentUnitStatusChoices.RETURN_REJECTED,
            )
            and not self.comment
        ):
            errors['comment'] = 'Комментарий обязателен для возвратов'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        changed = self._fill_from_order_item()
        if changed and update_fields is not None:
            kwargs['update_fields'] = [*set(update_fields), *changed]

        super().save(*args, **kwargs)


class FulfillmentAttachment(BaseTimeStampedModel):
    """Фото и документы по операционным действиям с единицей выполнения"""

    unit = SmartForeignKey(FulfillmentUnit, on_delete=models.CASCADE, related_name='attachments')
    attachment_type: str = models.CharField(
        verbose_name='Тип вложения',
        max_length=FulfillmentAttachmentTypeChoices.get_max_length(),
        choices=FulfillmentAttachmentTypeChoices,
        default=FulfillmentAttachmentTypeChoices.CUSTOMER_RETURN,
    )
    image = SmartImageField(verbose_name='Фото', upload_to='fulfillment/attachments')
    uploaded_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Загрузил',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    comment: str = models.CharField(verbose_name='Комментарий', max_length=255, blank=True, default='')

    class Meta:
        verbose_name = 'Вложение единицы выполнения'
        verbose_name_plural = 'Вложения единиц выполнения'
        ordering = ('-created_at', '-id')
        indexes = [
            models.Index(fields=['unit', 'attachment_type']),
        ]

    def __str__(self):
        return f'{self.unit} / {self.get_attachment_type_display()}'


class FulfillmentEvent(OnlyTimeStampedModel):
    """История изменений физической единицы заказа"""

    unit = SmartForeignKey(FulfillmentUnit, on_delete=models.PROTECT, related_name='events')
    event_type: str = models.CharField(
        verbose_name='Тип события',
        max_length=FulfillmentEventTypeChoices.get_max_length(),
        choices=FulfillmentEventTypeChoices,
        default=FulfillmentEventTypeChoices.STATUS_CHANGED,
    )
    from_status: str = models.CharField(
        verbose_name='Статус до',
        max_length=FulfillmentUnitStatusChoices.get_max_length(),
        choices=FulfillmentUnitStatusChoices,
        blank=True,
        default='',
    )
    to_status: str = models.CharField(
        verbose_name='Статус после',
        max_length=FulfillmentUnitStatusChoices.get_max_length(),
        choices=FulfillmentUnitStatusChoices,
        blank=True,
        default='',
    )
    created_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Создал',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    happened_at = models.DateTimeField(verbose_name='Дата события', default=timezone.now)
    comment: str = models.TextField(verbose_name='Комментарий', blank=True, default='')

    class Meta:
        verbose_name = 'Событие выполнения заказа'
        verbose_name_plural = 'События выполнения заказов'
        ordering = ('-happened_at', '-id')
        indexes = [
            models.Index(fields=['unit', 'happened_at']),
            models.Index(fields=['event_type', 'happened_at']),
        ]

    def __str__(self):
        return f'{self.unit}: {self.from_status} -> {self.to_status}'


class SupplierReturnStatusChoices(BaseTextChoices):
    DRAFT = 'draft', 'Сформирован'
    COMPLETED = 'completed', 'Передан поставщику'
    CANCELED = 'canceled', 'Отменён'


class SupplierReturn(BaseTimeStampedModel):
    """Документ возврата товаров поставщику.

    Создаётся суперпользователем: группирует единицы в статусе RETURN_PENDING одного
    поставщика на одном сетевом ПВЗ, к нему прикрепляется акт (из ЛК поставщика).
    Менеджер ПВЗ по этому документу физически передаёт товары и отмечает выдачу.
    """

    pickup_point = SmartForeignKey(
        'pickup.PickupPoint',
        verbose_name='Сетевой ПВЗ',
        on_delete=models.PROTECT,
        related_name='supplier_returns',
    )
    warehouse = SmartForeignKey(
        'seller.Warehouse',
        verbose_name='Поставщик',
        on_delete=models.PROTECT,
        related_name='supplier_returns',
    )
    units = models.ManyToManyField(
        FulfillmentUnit,
        verbose_name='Позиции к возврату',
        related_name='supplier_returns',
        blank=True,
    )
    status: str = models.CharField(
        verbose_name='Статус',
        max_length=SupplierReturnStatusChoices.get_max_length(),
        choices=SupplierReturnStatusChoices,
        default=SupplierReturnStatusChoices.DRAFT,
        db_index=True,
    )
    act_document = SmartFileField(
        verbose_name='Акт возврата',
        storage=private_media_storage,
        upload_to='fulfillment/supplier_returns',
        max_length=512,
        null=True,
        blank=True,
    )
    act_number: str = models.CharField(verbose_name='Номер акта', max_length=64, blank=True, default='')
    act_date = models.DateField(verbose_name='Дата акта', null=True, blank=True)
    comment: str = models.TextField(verbose_name='Комментарий', blank=True, default='')

    created_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Создал',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    completed_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Передал',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    completed_at = models.DateTimeField(verbose_name='Передан', null=True, blank=True)

    class Meta:
        verbose_name = 'Возврат поставщику'
        verbose_name_plural = 'Возвраты поставщикам'
        ordering = ('-created_at', '-id')
        indexes = [
            models.Index(fields=['pickup_point', 'status']),
            models.Index(fields=['warehouse', 'status']),
        ]

    def __str__(self):
        return f'Возврат #{self.pk} · {self.warehouse} · {self.pickup_point}'

    @property
    def is_open(self) -> bool:
        return self.status == SupplierReturnStatusChoices.DRAFT
