from decimal import Decimal

from django.db import models
from django.conf import settings
from django.utils import timezone
from django.contrib.gis.db import models as gis_models
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.contrib.postgres.fields import ArrayField

from common.fields import AddressField, SmartForeignKey
from common.models import RandomIdModel, BaseTimeStampedModel, OnlyTimeStampedModel
from common.choices import WeekdayChoices, BaseTextChoices
from common.constraints import SmartUniqueConstraint
from pickup.permissions import (
    PickupPointRoleChoices,
    PickupPointMembershipStatusChoices,
    get_invalid_pickup_point_permissions,
    has_pickup_point_membership_permission,
    get_pickup_point_membership_permissions,
)


class PickupPoint(RandomIdModel, BaseTimeStampedModel):
    """Независимый сетевой пункт выдачи заказов"""

    owner = SmartForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='Владелец', on_delete=models.PROTECT, related_name='owned_pickup_points'
    )
    assembly_minutes = models.PositiveIntegerField('Сборка и упаковка, минут', null=True, blank=True)
    pickup_price = models.PositiveIntegerField('Получение заказа в пункте, ₽', default=0)
    city = SmartForeignKey(to='geo.City', on_delete=models.PROTECT)
    point_type: PickupPointType = SmartForeignKey(
        to='pickup.PickupPointType', on_delete=models.SET_NULL, null=True, blank=True, related_name='pickup_points'
    )

    name: str = models.CharField(verbose_name='Название', max_length=128)
    slug: str = models.SlugField(max_length=128, unique=True)
    address: str = AddressField(verbose_name='Адрес', max_length=255, geo_field='location')

    location = gis_models.PointField(verbose_name='Координаты', srid=settings.SRID)

    phone: str = models.CharField(verbose_name='Телефон', max_length=32, blank=True, default='')
    comment: str = models.TextField(verbose_name='Комментарий', blank=True, default='')

    class Meta:
        verbose_name = 'Сетевой ПВЗ'
        verbose_name_plural = 'Сетевые ПВЗ'
        default_related_name = 'network_pickup_points'
        constraints = [SmartUniqueConstraint(fields=['city', 'address'])]
        indexes = [
            models.Index(fields=['owner', 'is_active']),
            models.Index(fields=['city', 'is_active']),
        ]

    def __str__(self):
        return self.name


class PickupPointMembership(BaseTimeStampedModel):
    """Доступ пользователя к конкретному сетевому ПВЗ"""

    pickup_point = SmartForeignKey(PickupPoint, on_delete=models.PROTECT, related_name='memberships')
    user = SmartForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='pickup_memberships')

    role: str = models.CharField(
        verbose_name='Роль',
        max_length=PickupPointRoleChoices.get_max_length(),
        choices=PickupPointRoleChoices,
        default=PickupPointRoleChoices.VIEWER,
    )
    status: str = models.CharField(
        verbose_name='Статус',
        max_length=PickupPointMembershipStatusChoices.get_max_length(),
        choices=PickupPointMembershipStatusChoices,
        default=PickupPointMembershipStatusChoices.ACTIVE,
    )
    extra_permissions: list[str] = ArrayField(
        models.CharField(max_length=64), verbose_name='Дополнительные права', default=list, blank=True
    )
    denied_permissions: list[str] = ArrayField(
        models.CharField(max_length=64), verbose_name='Запрещённые права', default=list, blank=True
    )

    invited_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Пригласил',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    accepted_at = models.DateTimeField(verbose_name='Принято', null=True, blank=True)
    last_used_at = models.DateTimeField(verbose_name='Последнее использование', null=True, blank=True)

    class Meta:
        verbose_name = 'Сотрудник ПВЗ'
        verbose_name_plural = 'Сотрудники ПВЗ'
        constraints = [SmartUniqueConstraint(fields=['pickup_point', 'user'])]
        indexes = [
            models.Index(fields=['user', 'status']),
            models.Index(fields=['pickup_point', 'status']),
        ]

    def __str__(self):
        return f'{self.user} -> {self.pickup_point} ({self.get_role_display()})'

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}
        invalid_extra = get_invalid_pickup_point_permissions(self.extra_permissions or [])
        invalid_denied = get_invalid_pickup_point_permissions(self.denied_permissions or [])
        duplicated_permissions = set(self.extra_permissions or []) & set(self.denied_permissions or [])

        if invalid_extra:
            errors['extra_permissions'] = f'Неизвестные права: {", ".join(sorted(invalid_extra))}'
        if invalid_denied:
            errors['denied_permissions'] = f'Неизвестные права: {", ".join(sorted(invalid_denied))}'
        if duplicated_permissions:
            errors['extra_permissions'] = 'Одно право нельзя одновременно добавить и запретить'
        if self.role == PickupPointRoleChoices.OWNER and self.denied_permissions:
            errors['denied_permissions'] = 'Нельзя урезать права владельца ПВЗ'

        if errors:
            raise ValidationError(errors)

    @property
    def permissions(self) -> set[str]:
        return get_pickup_point_membership_permissions(self)

    def has_permission(self, permission: str) -> bool:
        return has_pickup_point_membership_permission(self, permission)


class PickupPointWorkingHours(OnlyTimeStampedModel):
    """График работы сетевого ПВЗ"""

    pickup_point = SmartForeignKey(PickupPoint, on_delete=models.PROTECT, related_name='working_hours')
    weekday: int = models.PositiveSmallIntegerField(verbose_name='День недели', choices=WeekdayChoices)

    opens_at = models.TimeField(verbose_name='Открытие', null=True, blank=True)
    closes_at = models.TimeField(verbose_name='Закрытие', null=True, blank=True)
    is_closed: bool = models.BooleanField(verbose_name='Выходной', default=False)

    class Meta:
        verbose_name = 'График работы сетевого ПВЗ'
        verbose_name_plural = 'Графики работы сетевых ПВЗ'
        constraints = [SmartUniqueConstraint(fields=['pickup_point', 'weekday'])]

    def __str__(self):
        return f'{self.pickup_point}: {self.get_weekday_display()}'


class PickupPointType(BaseTimeStampedModel):
    """Тип партнёрского ПВЗ (CDEK, OZON, Wildberries, Яндекс Маркет и т.д.)"""

    code: str = models.CharField(verbose_name='Код', max_length=32, unique=True)  # TODO: Удалить?
    name: str = models.CharField(verbose_name='Название', max_length=64)

    class Meta:
        verbose_name = 'Тип ПВЗ'
        verbose_name_plural = 'Типы ПВЗ'
        ordering = ('name',)

    def __str__(self):
        return self.name


class PickupContractStatusChoices(BaseTextChoices):
    DRAFT = 'draft', 'Черновик'
    ACTIVE = 'active', 'Активен'
    SUSPENDED = 'suspended', 'Приостановлен'
    TERMINATED = 'terminated', 'Завершен'


class PickupFeeCalculationChoices(BaseTextChoices):
    FIXED = 'fixed', 'Фиксированная сумма'
    ORDER_PERCENT = 'order_percent', 'Процент от суммы заказа'
    PROFIT_PERCENT = 'profit_percent', 'Процент от чистых денег'


class PickupPointSellerContract(BaseTimeStampedModel):
    """Договор сетевого ПВЗ с продавцом"""

    pickup_point = SmartForeignKey(PickupPoint, on_delete=models.PROTECT, related_name='seller_contracts')
    seller = SmartForeignKey(to='seller.Seller', on_delete=models.PROTECT, related_name='pickup_contracts')

    status: str = models.CharField(
        verbose_name='Статус',
        max_length=PickupContractStatusChoices.get_max_length(),
        choices=PickupContractStatusChoices,
        default=PickupContractStatusChoices.DRAFT,
    )
    issue_fee_calculation: str = models.CharField(
        verbose_name='Расчет вознаграждения за выдачу',
        max_length=PickupFeeCalculationChoices.get_max_length(),
        choices=PickupFeeCalculationChoices,
        default=PickupFeeCalculationChoices.FIXED,
    )
    issue_fee_value = models.DecimalField(
        verbose_name='Ставка вознаграждения',
        max_digits=10,
        decimal_places=2,
        default=Decimal(0),
        validators=[MinValueValidator(Decimal(0))],
        help_text='Для фиксированной суммы - рубли, для процентов - процентная ставка',
    )
    return_fee_value = models.DecimalField(
        verbose_name='Вознаграждение ПВЗ за возврат поставщику',
        max_digits=10,
        decimal_places=2,
        default=Decimal('30.00'),
        validators=[MinValueValidator(Decimal(0))],
        help_text='Рубли за возврат товаров одного заказа поставщику',
    )
    min_amount = models.DecimalField(
        verbose_name='Мин. сумма вознаграждения',
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal(0))],
        help_text='Для процентной системы — минимальная сумма вознаграждения за заказ',
    )
    max_amount = models.DecimalField(
        verbose_name='Макс. сумма вознаграждения',
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal(0))],
        help_text='Для процентной системы — максимальная сумма вознаграждения за заказ',
    )
    starts_at = models.DateField(verbose_name='Начало действия', null=True, blank=True)
    ends_at = models.DateField(verbose_name='Окончание действия', null=True, blank=True)
    comment: str = models.TextField(verbose_name='Комментарий', blank=True, default='')

    class Meta:
        verbose_name = 'Договор ПВЗ с продавцом'
        verbose_name_plural = 'Договоры ПВЗ с продавцами'
        constraints = [SmartUniqueConstraint(fields=['pickup_point', 'seller'])]
        indexes = [
            models.Index(fields=['pickup_point', 'status']),
            models.Index(fields=['seller', 'status']),
        ]

    def __str__(self):
        return f'{self.pickup_point} -> {self.seller}'

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}
        if self.starts_at and self.ends_at and self.ends_at < self.starts_at:
            errors['ends_at'] = 'Дата окончания не может быть раньше даты начала'
        if self.min_amount is not None and self.max_amount is not None and self.min_amount > self.max_amount:
            errors['min_amount'] = 'Минимальная сумма не может быть больше максимальной'
        if self.issue_fee_calculation in [
            PickupFeeCalculationChoices.ORDER_PERCENT,
            PickupFeeCalculationChoices.PROFIT_PERCENT,
        ]:
            if self.issue_fee_value <= 0:
                errors['issue_fee_calculation'] = 'Процент не может быть меньше или равен 0'
            elif self.issue_fee_value >= 50:
                errors['issue_fee_calculation'] = 'Процент не может быть больше или равен 50'

        # Проверка пересечения активных договоров по датам
        if self.pickup_point_id and self.seller_id and self.status == PickupContractStatusChoices.ACTIVE:
            overlapping = PickupPointSellerContract.objects.filter(
                pickup_point_id=self.pickup_point_id,
                seller_id=self.seller_id,
                status=PickupContractStatusChoices.ACTIVE,
            )
            if self.pk:
                overlapping = overlapping.exclude(pk=self.pk)

            for other in overlapping:
                if self._overlaps(other):
                    errors['starts_at'] = (
                        f'Даты пересекаются с активным договором №{other.pk} '
                        f'({other.starts_at or "…"} — {other.ends_at or "…"})'
                    )
                    break

        if errors:
            raise ValidationError(errors)

    def _overlaps(self, other: PickupPointSellerContract) -> bool:
        """Проверяет пересечение интервалов [starts_at, ends_at]"""
        a_start = self.starts_at
        a_end = self.ends_at
        b_start = other.starts_at
        b_end = other.ends_at

        # Если у одного нет начала — пересечение со всем
        if a_start is None or b_start is None:
            return True

        # Интервалы пересекаются если start_a < end_b AND start_b < end_a
        a_before_b_end = a_end is None or b_end is None or a_start < b_end
        b_before_a_end = a_end is None or b_end is None or b_start < a_end

        return a_before_b_end and b_before_a_end


class PickupServiceChargeStatusChoices(BaseTextChoices):
    PENDING = 'pending', 'Ожидает расчета'
    ACCRUED = 'accrued', 'Начислено'
    CANCELED = 'canceled', 'Отменено'


class PickupServiceChargeTypeChoices(BaseTextChoices):
    ISSUE = 'issue', 'Выдача заказа'
    SUPPLIER_RETURN = 'supplier_return', 'Возврат поставщику'


class PickupServiceCharge(OnlyTimeStampedModel):
    """Начисление вознаграждения сетевому ПВЗ"""

    order = SmartForeignKey('order.Order', on_delete=models.PROTECT, related_name='pickup_service_charges')
    contract = SmartForeignKey(PickupPointSellerContract, on_delete=models.PROTECT, related_name='service_charges')
    pickup_point = SmartForeignKey(PickupPoint, on_delete=models.PROTECT, related_name='service_charges')
    seller = SmartForeignKey(to='seller.Seller', on_delete=models.PROTECT, related_name='pickup_service_charges')

    status: str = models.CharField(
        verbose_name='Статус',
        max_length=PickupServiceChargeStatusChoices.get_max_length(),
        choices=PickupServiceChargeStatusChoices,
        default=PickupServiceChargeStatusChoices.ACCRUED,
    )
    charge_type: str = models.CharField(
        verbose_name='Тип начисления',
        max_length=PickupServiceChargeTypeChoices.get_max_length(),
        choices=PickupServiceChargeTypeChoices,
        default=PickupServiceChargeTypeChoices.ISSUE,
    )
    calculation: str = models.CharField(
        verbose_name='Расчет',
        max_length=PickupFeeCalculationChoices.get_max_length(),
        choices=PickupFeeCalculationChoices,
    )
    fee_value_snapshot = models.DecimalField(verbose_name='Ставка', max_digits=10, decimal_places=2, default=Decimal(0))
    basis_amount_snapshot: int = models.PositiveIntegerField(verbose_name='База расчета', default=0)
    amount: int = models.PositiveIntegerField(verbose_name='Сумма начисления', default=0)
    calculated_at = models.DateTimeField(verbose_name='Рассчитано', default=timezone.now)
    created_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Создал',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )

    class Meta:
        verbose_name = 'Начисление ПВЗ'
        verbose_name_plural = 'Начисления ПВЗ'
        constraints = [SmartUniqueConstraint(fields=['order', 'contract', 'charge_type'])]
        indexes = [
            models.Index(fields=['pickup_point', 'status']),
            models.Index(fields=['seller', 'status']),
            models.Index(fields=['order', 'status']),
            models.Index(fields=['charge_type', 'status']),
        ]

    def __str__(self):
        return f'{self.order} / {self.seller} / {self.get_charge_type_display()}: {self.amount}'

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}
        if self.contract_id:
            if self.pickup_point_id and self.contract.pickup_point_id != self.pickup_point_id:
                errors['pickup_point'] = 'ПВЗ начисления должен совпадать с договором'
            if self.seller_id and self.contract.seller_id != self.seller_id:
                errors['seller'] = 'Продавец начисления должен совпадать с договором'
        if self.order_id and self.pickup_point_id and self.order.network_pickup_point_id != self.pickup_point_id:
            errors['pickup_point'] = 'ПВЗ начисления должен совпадать с заказом'

        if errors:
            raise ValidationError(errors)


class PickupIssueSessionStatusChoices(BaseTextChoices):
    DRAFT = 'draft', 'Черновик'
    AWAITING_PAYMENT = 'awaiting_payment', 'Ожидает оплаты'
    PAID = 'paid', 'Оплачена'
    COMPLETED = 'completed', 'Выдача завершена'
    CANCELED = 'canceled', 'Отменена'
    EXPIRED = 'expired', 'Истекла'


#: Статусы, в которых сеанс «занимает» ПВЗ (виден на публичной странице /pvz/{id})
PICKUP_ISSUE_SESSION_ACTIVE_STATUSES = (
    PickupIssueSessionStatusChoices.AWAITING_PAYMENT,
    PickupIssueSessionStatusChoices.PAID,
)


class PickupIssueSession(RandomIdModel, OnlyTimeStampedModel):
    """Сеанс выдачи заказа на ПВЗ с динамической оплатой.

    Привязывает текущий заказ к публичной странице ПВЗ (`/pvz/{pickup_point_id}`):
    клиент видит состав/сумму и оплачивает, менеджер завершает выдачу.
    На один ПВЗ допускается только один активный сеанс.
    """

    pickup_point = SmartForeignKey(PickupPoint, on_delete=models.PROTECT, related_name='issue_sessions')
    order = SmartForeignKey(to='order.Order', on_delete=models.PROTECT, related_name='issue_sessions')
    manager = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Менеджер',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    payment = SmartForeignKey(
        to='payment.OrderPayment',
        verbose_name='Платёж',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='issue_sessions',
    )

    status: str = models.CharField(
        verbose_name='Статус',
        max_length=PickupIssueSessionStatusChoices.get_max_length(),
        choices=PickupIssueSessionStatusChoices,
        default=PickupIssueSessionStatusChoices.DRAFT,
        db_index=True,
    )
    amount: int = models.PositiveIntegerField(verbose_name='Сумма к оплате', default=0)
    expires_at = models.DateTimeField(verbose_name='Действует до', null=True, blank=True)
    completed_at = models.DateTimeField(verbose_name='Завершена', null=True, blank=True)

    # Замороженный на момент оплаты выбор клиента. «Отказ» не храним — он
    # выводится как issuable-единицы заказа за вычетом выбранных.
    taken_units = models.ManyToManyField(
        to='fulfillment.FulfillmentUnit', verbose_name='Забираемые единицы', related_name='+', blank=True
    )

    class Meta:
        verbose_name = 'Сеанс выдачи ПВЗ'
        verbose_name_plural = 'Сеансы выдачи ПВЗ'
        ordering = ('-created_at',)
        constraints = [
            # Один активный сеанс на ПВЗ: /pvz/{id} всегда резолвит ровно один заказ
            SmartUniqueConstraint(
                fields=['pickup_point'],
                condition=models.Q(status__in=PICKUP_ISSUE_SESSION_ACTIVE_STATUSES),
            ),
        ]
        indexes = [
            models.Index(fields=['pickup_point', 'status'], name='pickup_iss_pp_status_idx'),
            models.Index(fields=['order', 'status'], name='pickup_iss_order_status_idx'),
        ]

    def __str__(self):
        return f'Выдача #{self.pk} — заказ {self.order_id} на {self.pickup_point_id}'

    @property
    def is_active(self) -> bool:
        return self.status in PICKUP_ISSUE_SESSION_ACTIVE_STATUSES

    @property
    def is_expired(self) -> bool:
        return bool(self.expires_at and self.expires_at <= timezone.now())
