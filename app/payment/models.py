import contextlib

from django.db import models
from django.conf import settings
from django.utils import timezone
from django.core.exceptions import ValidationError

from common.fields import SmartForeignKey
from common.models import RandomIdModel, BaseTimeStampedModel
from common.choices import BaseTextChoices
from common.constraints import SmartUniqueConstraint


class PaymentProviderChoices(BaseTextChoices):
    YOOKASSA = 'yookassa', 'ЮKassa'
    CARD_TRANSFER = 'card_transfer', 'Перевод на карту'
    EXTERNAL_PLATFORM = 'external_platform', 'Внешняя платформа'
    MANUAL = 'manual', 'Ручная оплата'


class PaymentTypeChoices(BaseTextChoices):
    PREPAID = 'prepaid', 'Предоплата'
    COD = 'cod', 'Наложенный платёж (оплата при получении)'


class PaymentStatusChoices(BaseTextChoices):
    CREATED = 'created', 'Создан'
    PENDING = 'pending', 'Ожидает оплаты'
    PAID = 'paid', 'Оплачен'
    PARTIALLY_REFUNDED = 'partially_refunded', 'Частично возвращен'
    REFUNDED = 'refunded', 'Возвращен'
    CANCELED = 'canceled', 'Отменен'


class OrderPayment(RandomIdModel, BaseTimeStampedModel):
    """Черновой платеж по заказу для будущей интеграции с эквайрингом"""

    order = SmartForeignKey(to='order.Order', on_delete=models.PROTECT, related_name='payments')

    payment_type: str = models.CharField(
        verbose_name='Тип оплаты',
        max_length=PaymentTypeChoices.get_max_length(),
        choices=PaymentTypeChoices,
        default=PaymentTypeChoices.PREPAID,
    )
    provider: str = models.CharField(
        verbose_name='Провайдер',
        max_length=PaymentProviderChoices.get_max_length(),
        choices=PaymentProviderChoices,
        default=PaymentProviderChoices.MANUAL,
    )
    status: str = models.CharField(
        verbose_name='Статус',
        max_length=PaymentStatusChoices.get_max_length(),
        choices=PaymentStatusChoices,
        default=PaymentStatusChoices.CREATED,
    )

    amount: int = models.PositiveIntegerField(verbose_name='Сумма к оплате')
    paid_amount: int = models.PositiveIntegerField(verbose_name='Оплачено', default=0)
    refunded_amount: int = models.PositiveIntegerField(verbose_name='Возвращено', default=0)

    provider_payment_id: str = models.CharField(verbose_name='ID платежа провайдера', max_length=128, blank=True)
    creation_payload = models.JSONField('Запрос создания платежа', default=dict, blank=True, editable=False)
    creation_started_at = models.DateTimeField('Начало запроса провайдеру', null=True, blank=True, editable=False)
    external_reference: str = models.TextField(
        verbose_name='Внешняя ссылка / номер перевода',
        blank=True,
        default='',
        help_text=(
            'Для ЮKassa — ссылка на оплату. '
            'Для перевода на карту — номер/детали перевода. '
            'Для внешней платформы — номер заказа на площадке.'
        ),
    )

    paid_at = models.DateTimeField(verbose_name='Оплачен', null=True, blank=True)
    refunded_at = models.DateTimeField(verbose_name='Последний возврат', null=True, blank=True)
    verified_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Проверил оплату',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    verified_at = models.DateTimeField(verbose_name='Проверено', null=True, blank=True)
    comment: str = models.TextField(verbose_name='Комментарий', blank=True, default='')

    class Meta:
        verbose_name = 'Платеж заказа'
        verbose_name_plural = 'Платежи заказов'
        ordering = ('-created_at',)
        indexes = [
            models.Index(fields=['order', 'status']),
            models.Index(fields=['provider', 'status']),
        ]

    def __str__(self):
        return f'{self.order} / {self.get_provider_display()} / {self.amount}'

    def clean_fields(self, exclude=None):
        # Автозаполняем amount из суммы заказа, если поле не заполнено
        if not self.amount and self.order_id:
            with contextlib.suppress(Exception):
                self.amount = self.order.total_snapshot or 0
        super().clean_fields(exclude=exclude)

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}
        # amount/paid_amount/refunded_amount могут быть None при частичной валидации;
        # пропускаем кросс-польную проверку — clean_fields() сам поймает обязательные поля.
        if self.paid_amount is not None and self.amount is not None and self.paid_amount > self.amount:
            errors['paid_amount'] = 'Оплаченная сумма не может быть больше суммы к оплате'
        if (
            self.refunded_amount is not None
            and self.paid_amount is not None
            and self.refunded_amount > self.paid_amount
        ):
            errors['refunded_amount'] = 'Сумма возврата не может быть больше оплаченной суммы'
        if self.status in {PaymentStatusChoices.PAID, PaymentStatusChoices.PARTIALLY_REFUNDED} and not self.paid_at:
            errors['paid_at'] = 'Для оплаченного платежа укажите дату оплаты'

        if errors:
            raise ValidationError(errors)

    @property
    def is_cod(self) -> bool:
        return self.payment_type == PaymentTypeChoices.COD

    def mark_paid_manually(self, *, verified_by, paid_amount: int | None = None):
        """Фиксирует ручное подтверждение оплаты ответственным сотрудником"""

        self.status = PaymentStatusChoices.PAID
        self.paid_amount = paid_amount if paid_amount is not None else self.amount
        self.paid_at = self.paid_at or timezone.now()
        self.verified_by = verified_by
        self.verified_at = timezone.now()
        self.full_clean()
        self.save(
            update_fields=[
                'status',
                'paid_amount',
                'paid_at',
                'verified_by',
                'verified_at',
                'updated_at',
            ]
        )


class PaymentRefund(BaseTimeStampedModel):
    """Сохранённое поручение на возврат, исполняемое после фиксации транзакции"""

    payment = SmartForeignKey(OrderPayment, on_delete=models.PROTECT, related_name='refunds')
    request_key = models.CharField('Ключ операции', max_length=64)
    amount = models.PositiveIntegerField('Сумма')
    receipt_items = models.JSONField('Позиции чека', default=list)
    unit_ids = models.JSONField('Единицы товара', default=list)
    unit_amounts = models.JSONField('Суммы по единицам', default=dict, blank=True)
    recorded_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Оформил возврат',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    occurred_at = models.DateTimeField('Дата фактического возврата', null=True, blank=True)
    external_reference = models.CharField('Подтверждение внешнего возврата', max_length=255, blank=True)
    comment = models.TextField('Комментарий', blank=True)
    finance_operation = SmartForeignKey(
        'finance.FinanceOperation',
        verbose_name='Финансовая операция',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='+',
    )
    status = models.CharField(
        'Статус',
        max_length=16,
        default='pending',
        choices=(
            ('pending', 'В обработке'),
            ('succeeded', 'Выполнен'),
            ('canceled', 'Отменён'),
            ('review', 'Нужна проверка'),
        ),
    )
    provider_refund_id = models.CharField('ID возврата провайдера', max_length=128, blank=True)
    first_attempt_at = models.DateTimeField('Первый запрос', null=True, blank=True)
    last_error = models.TextField('Последняя ошибка', blank=True)

    class Meta:
        verbose_name = 'Возврат платежа'
        verbose_name_plural = 'Возвраты платежей'
        constraints = [
            SmartUniqueConstraint(fields=('payment', 'request_key'), name='uq_payment_refund_request'),
            SmartUniqueConstraint(
                fields=('provider_refund_id',),
                condition=~models.Q(provider_refund_id=''),
                name='uq_external_refund_id',
            ),
        ]


class CardBrand(BaseTimeStampedModel):
    """Платёжная система / бренд карты (Visa, Mastercard, Мир, …)"""

    code = models.CharField(verbose_name='Код', max_length=32, unique=True)
    name = models.CharField(verbose_name='Название', max_length=64)

    class Meta:
        verbose_name = 'Бренд карты'
        verbose_name_plural = 'Бренды карт'
        ordering = ('name',)
        constraints = [
            SmartUniqueConstraint(fields=['code', 'name']),
        ]

    def __str__(self) -> str:
        return self.name


class CardProduct(BaseTimeStampedModel):
    """Карточный продукт банка-эмитента (например, MIR Privilege)"""

    code = models.CharField(verbose_name='Код', max_length=32, unique=True)
    name = models.CharField(verbose_name='Название', max_length=128)

    class Meta:
        verbose_name = 'Карточный продукт'
        verbose_name_plural = 'Карточные продукты'
        ordering = ('name',)
        constraints = [
            SmartUniqueConstraint(fields=['code', 'name']),
        ]

    def __str__(self) -> str:
        return self.name


class CardIssuer(BaseTimeStampedModel):
    """Банк-эмитент карты"""

    name = models.CharField(verbose_name='Банк-эмитент', max_length=128)
    country = models.CharField(verbose_name='Страна', max_length=2, blank=True)

    class Meta:
        verbose_name = 'Банк-эмитент'
        verbose_name_plural = 'Банки-эмитенты'
        ordering = ('name',)
        constraints = [
            SmartUniqueConstraint(fields=['name', 'country']),
        ]

    def __str__(self) -> str:
        return f'{self.name} ({self.country})' if self.country else self.name


class SavedCard(BaseTimeStampedModel):
    """Сохранённая карта пользователя для рекуррентных платежей.

    payment_method_id — идентификатор метода оплаты в платёжном шлюзе
    (например, YooKassa payment_method.id). Используется для повторного
    списания без ввода реквизитов карты.
    """

    user = SmartForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='saved_cards')

    provider: str = models.CharField(
        verbose_name='Провайдер',
        max_length=PaymentProviderChoices.get_max_length(),
        choices=PaymentProviderChoices,
        default=PaymentProviderChoices.YOOKASSA,
    )

    payment_method_id: str = models.CharField(verbose_name='ID метода оплаты у провайдера', max_length=128)

    brand = SmartForeignKey(CardBrand, on_delete=models.SET_NULL, null=True, blank=True, related_name='cards')
    product = SmartForeignKey(CardProduct, on_delete=models.SET_NULL, null=True, blank=True, related_name='cards')
    issuer = SmartForeignKey(CardIssuer, on_delete=models.SET_NULL, null=True, blank=True, related_name='cards')

    last4: str = models.CharField(verbose_name='Последние 4 цифры', max_length=4)
    first6: str = models.CharField(verbose_name='Первые 6 цифр (BIN)', max_length=6, blank=True)
    title: str = models.CharField(verbose_name='Название карты', max_length=128, blank=True)

    expires_month: int = models.PositiveSmallIntegerField(verbose_name='Месяц окончания')
    expires_year: int = models.PositiveSmallIntegerField(verbose_name='Год окончания')
    is_default: bool = models.BooleanField(verbose_name='Основная карта?', default=False)

    class Meta:
        verbose_name = 'Сохранённая карта'
        verbose_name_plural = 'Сохранённые карты'
        ordering = ('-is_default', '-created_at')
        constraints = [
            SmartUniqueConstraint(
                fields=['user', 'provider', 'payment_method_id'],
            )
        ]
        indexes = [
            models.Index(fields=['user', 'is_active']),
        ]

    def __str__(self) -> str:
        return f'{self.card_type_display} •••• {self.last4} ({self.expires_month:02d}/{self.expires_year})'

    @property
    def card_type(self) -> str:
        """Код бренда карты (для обратной совместимости со старым полем)"""

        return self.brand.code if self.brand_id else ''

    @property
    def card_type_display(self) -> str:
        """Человекочитаемое название бренда карты"""

        return self.brand.name if self.brand_id else 'Карта'

    def set_as_default(self) -> None:
        """Устанавливает эту карту как основную, снимая флаг с остальных"""

        SavedCard.objects.filter(user=self.user, is_default=True).exclude(pk=self.pk).update(is_default=False)
        if not self.is_default:
            self.is_default = True
            self.save(update_fields=['is_default', 'updated_at'])
