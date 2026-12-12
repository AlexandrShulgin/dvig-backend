from django.db import models
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator

from common.fields import SmartForeignKey
from common.models import BaseTimeStampedModel
from common.choices import BaseTextChoices
from suppliers.choices import get_supplier_choices
from common.constraints import SmartUniqueConstraint


User = get_user_model()


class FinanceAccountTypeChoices(BaseTextChoices):
    """Типы финансовых счетов"""

    CASH = 'cash', 'Касса'
    BANK = 'bank', 'Банк'
    ACQUIRING = 'acquiring', 'Эквайринг'
    EMPLOYEE_PAYABLE = 'employee_payable', 'Расчёты с сотрудниками'
    EXPENSE = 'expense', 'Расходы'
    INCOME = 'income', 'Доходы'
    ADJUSTMENT = 'adjustment', 'Корректировки'


class FinanceOperationTypeChoices(BaseTextChoices):
    """Типы финансовых операций"""

    ORDER_INCOME = 'order_income', 'Оплата заказа'
    ORDER_REFUND = 'order_refund', 'Возврат оплаты заказа'
    ORDER_REWARD = 'order_reward', 'Вознаграждение за выдачу заказа'
    BONUS = 'bonus', 'Премия'
    PENALTY = 'penalty', 'Штраф'
    WRITE_OFF = 'write_off', 'Списание'
    EMPLOYEE_PAYOUT = 'employee_payout', 'Выплата сотруднику'
    SUPPLIER_PURCHASE = 'supplier_purchase', 'Закупка у поставщика'
    SUPPLIER_PAYOUT = 'supplier_payout', 'Оплата поставщику'
    PICKUP_REWARD = 'pickup_reward', 'Вознаграждение ПВЗ'
    MANUAL_INCOME = 'manual_income', 'Ручной приход'
    MANUAL_EXPENSE = 'manual_expense', 'Ручной расход'
    TRANSFER = 'transfer', 'Перевод между счетами'
    CORRECTION = 'correction', 'Корректировка'


class FinanceOperationStatusChoices(BaseTextChoices):
    """Статусы финансовых операций"""

    DRAFT = 'draft', 'Черновик'
    POSTED = 'posted', 'Проведена'
    CANCELED = 'canceled', 'Отменена'


class FinanceCategoryKindChoices(BaseTextChoices):
    """Виды статей управленческого учёта"""

    INCOME = 'income', 'Доход'
    EXPENSE = 'expense', 'Расход'
    EMPLOYEE = 'employee', 'Сотрудники'
    SUPPLIER = 'supplier', 'Поставщики'
    TRANSFER = 'transfer', 'Переводы'
    ADJUSTMENT = 'adjustment', 'Корректировки'


class CashFlowDirectionChoices(BaseTextChoices):
    """Направления движения денежных средств"""

    INCOME = 'income', 'Приход'
    OUTCOME = 'outcome', 'Расход'
    TRANSFER = 'transfer', 'Перевод'


class EmployeeLedgerKindChoices(BaseTextChoices):
    """Виды записей расчётов с сотрудниками"""

    ACCRUAL = 'accrual', 'Начисление'
    PENALTY = 'penalty', 'Штраф'
    PAYOUT = 'payout', 'Выплата'
    CORRECTION = 'correction', 'Корректировка'


class SupplierLedgerKindChoices(BaseTextChoices):
    """Виды записей взаиморасчётов с поставщиками"""

    ACCRUAL = 'accrual', 'Начисление за закупку'
    PAYOUT = 'payout', 'Оплата поставщику'
    CORRECTION = 'correction', 'Корректировка'


class EmployeeRewardTriggerChoices(BaseTextChoices):
    """События для автоматического начисления вознаграждений"""

    ORDER_COMPLETED = 'order_completed', 'Заказ завершён'
    ORDER_ISSUED = 'order_issued', 'Заказ выдан'


class RewardCalculationChoices(BaseTextChoices):
    """Способы расчёта вознаграждений"""

    FIXED = 'fixed', 'Фиксированная сумма'
    PERCENT = 'percent', 'Процент от суммы заказа'


class FinanceAccount(BaseTimeStampedModel):
    """Финансовый счёт для ДДС и технических расчётов"""

    seller = SmartForeignKey(
        to='seller.Seller',
        verbose_name='Продавец',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='finance_accounts',
    )
    name: str = models.CharField(verbose_name='Название', max_length=128)
    type: str = models.CharField(
        verbose_name='Тип',
        max_length=FinanceAccountTypeChoices.get_max_length(),
        choices=FinanceAccountTypeChoices,
    )
    description: str = models.TextField(verbose_name='Описание', blank=True)

    class Meta:
        verbose_name = 'Финансовый счёт'
        verbose_name_plural = 'Финансовые счета'
        ordering = ('seller__name', 'type', 'name')
        constraints = [
            SmartUniqueConstraint(fields=['seller', 'name']),
        ]
        indexes = [
            models.Index(fields=['seller', 'type']),
            models.Index(fields=['type', 'is_active']),
        ]

    def __str__(self):
        return f'{self.name} ({self.get_type_display()})'


class FinanceCategory(BaseTimeStampedModel):
    """Статья управленческого учёта для аналитики финансовых операций"""

    seller = SmartForeignKey(
        to='seller.Seller',
        verbose_name='Продавец',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='finance_categories',
    )
    name: str = models.CharField(verbose_name='Название', max_length=128)
    code: str = models.SlugField(verbose_name='Код', max_length=64)
    kind: str = models.CharField(
        verbose_name='Вид',
        max_length=FinanceCategoryKindChoices.get_max_length(),
        choices=FinanceCategoryKindChoices,
    )
    description: str = models.TextField(verbose_name='Описание', blank=True)

    class Meta:
        verbose_name = 'Статья учёта'
        verbose_name_plural = 'Статьи учёта'
        ordering = ('seller__name', 'kind', 'name')
        constraints = [
            SmartUniqueConstraint(fields=['code'], condition=models.Q(seller__isnull=True)),
            SmartUniqueConstraint(fields=['seller', 'code'], condition=models.Q(seller__isnull=False)),
        ]
        indexes = [
            models.Index(fields=['seller', 'kind']),
            models.Index(fields=['kind', 'is_active']),
        ]

    def __str__(self):
        return self.name


OPERATION_CATEGORY_KINDS = {
    FinanceOperationTypeChoices.ORDER_REFUND: FinanceCategoryKindChoices.EXPENSE,
    FinanceOperationTypeChoices.ORDER_INCOME: FinanceCategoryKindChoices.INCOME,
    FinanceOperationTypeChoices.ORDER_REWARD: FinanceCategoryKindChoices.EMPLOYEE,
    FinanceOperationTypeChoices.BONUS: FinanceCategoryKindChoices.EMPLOYEE,
    FinanceOperationTypeChoices.PENALTY: FinanceCategoryKindChoices.EMPLOYEE,
    FinanceOperationTypeChoices.EMPLOYEE_PAYOUT: FinanceCategoryKindChoices.EMPLOYEE,
    FinanceOperationTypeChoices.SUPPLIER_PURCHASE: FinanceCategoryKindChoices.SUPPLIER,
    FinanceOperationTypeChoices.SUPPLIER_PAYOUT: FinanceCategoryKindChoices.SUPPLIER,
    FinanceOperationTypeChoices.PICKUP_REWARD: FinanceCategoryKindChoices.EXPENSE,
    FinanceOperationTypeChoices.MANUAL_INCOME: FinanceCategoryKindChoices.INCOME,
    FinanceOperationTypeChoices.MANUAL_EXPENSE: FinanceCategoryKindChoices.EXPENSE,
    FinanceOperationTypeChoices.WRITE_OFF: FinanceCategoryKindChoices.EXPENSE,
    FinanceOperationTypeChoices.TRANSFER: FinanceCategoryKindChoices.TRANSFER,
    FinanceOperationTypeChoices.CORRECTION: FinanceCategoryKindChoices.ADJUSTMENT,
}


class FinanceOperation(BaseTimeStampedModel):
    """Финансовая операция, объединяющая ДДС и расчёты с сотрудниками"""

    type: str = models.CharField(
        verbose_name='Тип',
        max_length=FinanceOperationTypeChoices.get_max_length(),
        choices=FinanceOperationTypeChoices,
    )
    status: str = models.CharField(
        verbose_name='Статус',
        max_length=FinanceOperationStatusChoices.get_max_length(),
        choices=FinanceOperationStatusChoices,
        default=FinanceOperationStatusChoices.DRAFT,
        db_index=True,
    )
    amount: int = models.PositiveBigIntegerField(verbose_name='Сумма', validators=[MinValueValidator(1)])
    occurred_at = models.DateTimeField(verbose_name='Дата операции', default=timezone.now, db_index=True)

    seller = SmartForeignKey(
        to='seller.Seller',
        verbose_name='Продавец',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='finance_operations',
    )
    employee: User = SmartForeignKey(
        User,
        verbose_name='Сотрудник',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='finance_operations',
    )
    order = SmartForeignKey(
        to='order.Order',
        verbose_name='Заказ',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='finance_operations',
    )
    payment = SmartForeignKey(
        to='payment.OrderPayment',
        verbose_name='Платёж',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='finance_operations',
    )
    supplier_order = SmartForeignKey(
        to='suppliers_common.SupplierOrder',
        verbose_name='Заказ поставщику',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='finance_operations',
    )
    pickup_charge = SmartForeignKey(
        to='pickup.PickupServiceCharge',
        verbose_name='Начисление ПВЗ',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='finance_operations',
    )
    category: FinanceCategory = SmartForeignKey(
        FinanceCategory,
        verbose_name='Статья учёта',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='operations',
    )

    comment: str = models.TextField(verbose_name='Комментарий', blank=True)

    created_by: User = SmartForeignKey(
        User,
        verbose_name='Создал',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    posted_by: User = SmartForeignKey(
        User,
        verbose_name='Провёл',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    posted_at = models.DateTimeField(verbose_name='Проведена', null=True, blank=True, db_index=True)
    canceled_by: User = SmartForeignKey(
        User,
        verbose_name='Отменил',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    canceled_at = models.DateTimeField(verbose_name='Отменена', null=True, blank=True)

    class Meta:
        verbose_name = 'Финансовая операция'
        verbose_name_plural = 'Финансовые операции'
        ordering = ('-occurred_at', '-created_at')
        indexes = [
            models.Index(fields=['type', 'status']),
            models.Index(fields=['category', 'status']),
            models.Index(fields=['seller', 'status']),
            models.Index(fields=['employee', 'status']),
            models.Index(fields=['order', 'status']),
        ]

    def __str__(self):
        return f'{self.get_type_display()} на {_format_money(self.amount)}'

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}
        employee_required_types = {
            FinanceOperationTypeChoices.ORDER_REWARD,
            FinanceOperationTypeChoices.BONUS,
            FinanceOperationTypeChoices.PENALTY,
            FinanceOperationTypeChoices.EMPLOYEE_PAYOUT,
        }

        if self.type in employee_required_types and not self.employee_id:
            errors['employee'] = 'Для этой операции нужно указать сотрудника'

        if self.category_id:
            category_kind = OPERATION_CATEGORY_KINDS.get(self.type)
            if category_kind and self.category.kind != category_kind:
                errors['category'] = 'Статья учёта не подходит для типа операции'

            if self.category.seller_id and not self.seller_id:
                errors['seller'] = 'Для статьи учёта продавца нужно указать продавца'
            elif self.category.seller_id and self.category.seller_id != self.seller_id:
                errors['category'] = 'Статья учёта должна принадлежать выбранному продавцу'

        if self.order_id and self.seller_id and self.order.seller_id != self.seller_id:
            errors['order'] = 'Заказ должен принадлежать выбранному продавцу'

        if self.status == FinanceOperationStatusChoices.POSTED and not self.posted_at:
            self.posted_at = timezone.now()

        if self.status == FinanceOperationStatusChoices.CANCELED and not self.canceled_at:
            self.canceled_at = timezone.now()

        if errors:
            raise ValidationError(errors)


class CashFlow(BaseTimeStampedModel):
    """Строка движения денежных средств по финансовой операции"""

    operation: FinanceOperation = SmartForeignKey(
        FinanceOperation,
        verbose_name='Операция',
        on_delete=models.PROTECT,
        related_name='cash_flows',
    )
    direction: str = models.CharField(
        verbose_name='Направление',
        max_length=CashFlowDirectionChoices.get_max_length(),
        choices=CashFlowDirectionChoices,
    )
    account_from: FinanceAccount = SmartForeignKey(
        FinanceAccount,
        verbose_name='Счёт списания',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='outgoing_cash_flows',
    )
    account_to: FinanceAccount = SmartForeignKey(
        FinanceAccount,
        verbose_name='Счёт зачисления',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='incoming_cash_flows',
    )
    amount: int = models.PositiveBigIntegerField(verbose_name='Сумма', validators=[MinValueValidator(1)])
    comment: str = models.TextField(verbose_name='Комментарий', blank=True)

    class Meta:
        verbose_name = 'Движение ДДС'
        verbose_name_plural = 'Движения ДДС'
        ordering = ('-operation__occurred_at', '-created_at')
        indexes = [
            models.Index(fields=['direction']),
            models.Index(fields=['account_from']),
            models.Index(fields=['account_to']),
        ]

    def __str__(self):
        return f'{self.get_direction_display()} на {_format_money(self.amount)}'

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}
        if self.direction == CashFlowDirectionChoices.INCOME:
            if self.account_from_id:
                errors['account_from'] = 'Для прихода счёт списания не указывается'
            if not self.account_to_id:
                errors['account_to'] = 'Для прихода нужно указать счёт зачисления'

        if self.direction == CashFlowDirectionChoices.OUTCOME:
            if not self.account_from_id:
                errors['account_from'] = 'Для расхода нужно указать счёт списания'
            if self.account_to_id:
                errors['account_to'] = 'Для расхода счёт зачисления не указывается'

        if self.direction == CashFlowDirectionChoices.TRANSFER:
            if not self.account_from_id:
                errors['account_from'] = 'Для перевода нужно указать счёт списания'
            if not self.account_to_id:
                errors['account_to'] = 'Для перевода нужно указать счёт зачисления'
            if self.account_from_id and self.account_from_id == self.account_to_id:
                errors['account_to'] = 'Счета списания и зачисления должны отличаться'

        if errors:
            raise ValidationError(errors)


class EmployeeLedgerEntry(BaseTimeStampedModel):
    """Запись взаиморасчётов с сотрудником"""

    operation: FinanceOperation = SmartForeignKey(
        FinanceOperation,
        verbose_name='Операция',
        on_delete=models.PROTECT,
        related_name='employee_entries',
    )
    employee: User = SmartForeignKey(
        User,
        verbose_name='Сотрудник',
        on_delete=models.PROTECT,
        related_name='employee_ledger_entries',
    )
    kind: str = models.CharField(
        verbose_name='Вид',
        max_length=EmployeeLedgerKindChoices.get_max_length(),
        choices=EmployeeLedgerKindChoices,
    )
    amount: int = models.PositiveBigIntegerField(verbose_name='Сумма', validators=[MinValueValidator(1)])
    seller = SmartForeignKey(
        to='seller.Seller',
        verbose_name='Продавец',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='employee_ledger_entries',
    )
    order = SmartForeignKey(
        to='order.Order',
        verbose_name='Заказ',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='employee_ledger_entries',
    )
    comment: str = models.TextField(verbose_name='Комментарий', blank=True)

    class Meta:
        verbose_name = 'Расчёт с сотрудником'
        verbose_name_plural = 'Расчёты с сотрудниками'
        ordering = ('-operation__occurred_at', '-created_at')
        indexes = [
            models.Index(fields=['employee', 'kind']),
            models.Index(fields=['seller', 'kind']),
            models.Index(fields=['order', 'kind']),
        ]

    def __str__(self):
        return f'{self.employee} - {self.get_kind_display()} на {_format_money(self.amount)}'

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}
        if self.operation_id and self.operation.employee_id and self.operation.employee_id != self.employee_id:
            errors['employee'] = 'Сотрудник должен совпадать с сотрудником операции'

        if self.order_id and self.seller_id and self.order.seller_id != self.seller_id:
            errors['order'] = 'Заказ должен принадлежать выбранному продавцу'

        if errors:
            raise ValidationError(errors)


class SupplierLedgerEntry(BaseTimeStampedModel):
    """Запись взаиморасчётов с поставщиком.

    Начисление за закупку - наше обязательство перед поставщиком,
    оплата - его погашение. Баланс = начисления - оплаты ± корректировки.
    """

    operation: FinanceOperation = SmartForeignKey(
        FinanceOperation,
        verbose_name='Операция',
        on_delete=models.PROTECT,
        related_name='supplier_entries',
    )
    supplier_code: str = models.CharField(
        verbose_name='Поставщик',
        max_length=32,
        choices=get_supplier_choices,
        db_index=True,
    )
    supplier_order = SmartForeignKey(
        to='suppliers_common.SupplierOrder',
        verbose_name='Заказ поставщику',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='supplier_ledger_entries',
    )
    kind: str = models.CharField(
        verbose_name='Вид',
        max_length=SupplierLedgerKindChoices.get_max_length(),
        choices=SupplierLedgerKindChoices,
    )
    amount: int = models.PositiveBigIntegerField(verbose_name='Сумма', validators=[MinValueValidator(1)])
    comment: str = models.TextField(verbose_name='Комментарий', blank=True)

    class Meta:
        verbose_name = 'Расчёт с поставщиком'
        verbose_name_plural = 'Расчёты с поставщиками'
        ordering = ('-operation__occurred_at', '-created_at')
        indexes = [
            models.Index(fields=['supplier_code', 'kind']),
            models.Index(fields=['supplier_order', 'kind']),
        ]

    def __str__(self):
        return f'{self.get_supplier_code_display()} - {self.get_kind_display()} на {_format_money(self.amount)}'

    def clean(self):
        super().clean()

        if self.supplier_order_id and self.supplier_code and self.supplier_order.supplier_code != self.supplier_code:
            raise ValidationError({'supplier_order': 'Заказ должен принадлежать выбранному поставщику'})


class EmployeeRewardRule(BaseTimeStampedModel):
    """Правило начисления вознаграждения сотруднику"""

    name: str = models.CharField(verbose_name='Название', max_length=128)
    seller = SmartForeignKey(
        to='seller.Seller',
        verbose_name='Продавец',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='employee_reward_rules',
    )
    store = SmartForeignKey(
        to='seller.Store',
        verbose_name='Магазин',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='employee_reward_rules',
    )
    trigger: str = models.CharField(
        verbose_name='Событие',
        max_length=EmployeeRewardTriggerChoices.get_max_length(),
        choices=EmployeeRewardTriggerChoices,
    )
    calculation: str = models.CharField(
        verbose_name='Расчёт',
        max_length=RewardCalculationChoices.get_max_length(),
        choices=RewardCalculationChoices,
    )
    amount: int | None = models.PositiveBigIntegerField(
        verbose_name='Фиксированная сумма',
        validators=[MinValueValidator(1)],
        null=True,
        blank=True,
    )
    percent = models.DecimalField(
        verbose_name='Процент',
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        null=True,
        blank=True,
    )

    class Meta:
        verbose_name = 'Правило вознаграждения'
        verbose_name_plural = 'Правила вознаграждений'
        ordering = ('seller__name', 'store__name', 'name')
        indexes = [
            models.Index(fields=['seller', 'trigger', 'is_active']),
            models.Index(fields=['store', 'trigger', 'is_active']),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}
        if self.calculation == RewardCalculationChoices.FIXED:
            if not self.amount:
                errors['amount'] = 'Для фиксированного расчёта нужно указать сумму'
            if self.percent is not None:
                errors['percent'] = 'Для фиксированного расчёта процент не указывается'

        if self.calculation == RewardCalculationChoices.PERCENT:
            if self.percent is None:
                errors['percent'] = 'Для процентного расчёта нужно указать процент'
            if self.amount:
                errors['amount'] = 'Для процентного расчёта фиксированная сумма не указывается'

        if self.seller_id and self.store_id:
            store_seller_id = self.store.seller_branch.seller_id
            if store_seller_id != self.seller_id:
                errors['store'] = 'Магазин должен принадлежать выбранному продавцу'

        if errors:
            raise ValidationError(errors)


def _format_money(value: int | None) -> str:
    return f'{int(value or 0):,} руб.'.replace(',', ' ')
