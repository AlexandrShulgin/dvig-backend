from django.utils import timezone
from django.contrib import admin
from django.db.models import Sum, Count

from common.admin import BaseModelAdmin

from .models import (
    CashFlow,
    FinanceAccount,
    FinanceCategory,
    FinanceOperation,
    EmployeeRewardRule,
    EmployeeLedgerEntry,
    SupplierLedgerEntry,
    CashFlowDirectionChoices,
    EmployeeLedgerKindChoices,
    SupplierLedgerKindChoices,
    FinanceCategoryKindChoices,
    FinanceOperationTypeChoices,
    FinanceOperationStatusChoices,
)

from unfold.admin import TabularInline
from unfold.decorators import display
from unfold.contrib.filters.admin import (
    RangeNumericFilter,
    RangeDateTimeFilter,
    ChoicesDropdownFilter,
    AutocompleteSelectMultipleFilter,
)


OPERATION_STATUS_LABELS = {
    FinanceOperationStatusChoices.DRAFT: 'info',
    FinanceOperationStatusChoices.POSTED: 'success',
    FinanceOperationStatusChoices.CANCELED: 'danger',
}
OPERATION_TYPE_LABELS = {
    FinanceOperationTypeChoices.ORDER_INCOME: 'success',
    FinanceOperationTypeChoices.ORDER_REFUND: 'danger',
    FinanceOperationTypeChoices.SUPPLIER_PURCHASE: 'warning',
    FinanceOperationTypeChoices.SUPPLIER_PAYOUT: 'danger',
    FinanceOperationTypeChoices.PICKUP_REWARD: 'warning',
    FinanceOperationTypeChoices.ORDER_REWARD: 'success',
    FinanceOperationTypeChoices.BONUS: 'success',
    FinanceOperationTypeChoices.PENALTY: 'danger',
    FinanceOperationTypeChoices.WRITE_OFF: 'danger',
    FinanceOperationTypeChoices.EMPLOYEE_PAYOUT: 'warning',
    FinanceOperationTypeChoices.MANUAL_INCOME: 'success',
    FinanceOperationTypeChoices.MANUAL_EXPENSE: 'danger',
    FinanceOperationTypeChoices.TRANSFER: 'info',
    FinanceOperationTypeChoices.CORRECTION: 'warning',
}
CATEGORY_KIND_LABELS = {
    FinanceCategoryKindChoices.INCOME: 'success',
    FinanceCategoryKindChoices.EXPENSE: 'danger',
    FinanceCategoryKindChoices.EMPLOYEE: 'primary',
    FinanceCategoryKindChoices.TRANSFER: 'info',
    FinanceCategoryKindChoices.ADJUSTMENT: 'warning',
}
CASH_FLOW_DIRECTION_LABELS = {
    CashFlowDirectionChoices.INCOME: 'success',
    CashFlowDirectionChoices.OUTCOME: 'danger',
    CashFlowDirectionChoices.TRANSFER: 'info',
}
EMPLOYEE_ENTRY_KIND_LABELS = {
    EmployeeLedgerKindChoices.ACCRUAL: 'success',
    EmployeeLedgerKindChoices.PENALTY: 'danger',
    EmployeeLedgerKindChoices.PAYOUT: 'warning',
    EmployeeLedgerKindChoices.CORRECTION: 'info',
}
SUPPLIER_ENTRY_KIND_LABELS = {
    SupplierLedgerKindChoices.ACCRUAL: 'warning',
    SupplierLedgerKindChoices.PAYOUT: 'success',
    SupplierLedgerKindChoices.CORRECTION: 'info',
}


def format_money(value: int | None) -> str:
    return f'{int(value or 0):,} руб.'.replace(',', ' ')


class CashFlowInline(TabularInline):
    model = CashFlow
    extra = 0
    autocomplete_fields = ('account_from', 'account_to')
    fields = ('direction', 'account_from', 'account_to', 'amount', 'comment')


class EmployeeLedgerEntryInline(TabularInline):
    model = EmployeeLedgerEntry
    extra = 0
    autocomplete_fields = ('employee', 'seller', 'order')
    fields = ('employee', 'kind', 'amount', 'seller', 'order', 'comment')


class SupplierLedgerEntryInline(TabularInline):
    model = SupplierLedgerEntry
    extra = 0
    autocomplete_fields = ('supplier_order',)
    fields = ('supplier_code', 'kind', 'amount', 'supplier_order', 'comment')


@admin.register(FinanceAccount)
class FinanceAccountAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'name',
        'type',
        'seller',
        'incoming_cash_flow_count',
        'outgoing_cash_flow_count',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (('type', ChoicesDropdownFilter), ('seller', AutocompleteSelectMultipleFilter), 'is_active')
    list_select_related = ('seller',)
    autocomplete_fields = ('seller',)
    search_fields = ('id', 'name', 'seller__name')
    readonly_fields = ('id', 'created_at', 'updated_at')
    list_fullwidth = True
    list_horizontal_scrollbar_top = True

    fieldsets = (
        (
            'Счёт',
            {
                'fields': (
                    ('name', 'type'),
                    'seller',
                    'description',
                    'is_active',
                )
            },
        ),
        (
            'Служебное',
            {'fields': (('id',), ('created_at', 'updated_at'))},
        ),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                incoming_cash_flow_total=Count('incoming_cash_flows', distinct=True),
                outgoing_cash_flow_total=Count('outgoing_cash_flows', distinct=True),
            )
        )

    @display(description='Приходов', ordering='incoming_cash_flow_total')
    def incoming_cash_flow_count(self, obj):
        return obj.incoming_cash_flow_total

    @display(description='Расходов', ordering='outgoing_cash_flow_total')
    def outgoing_cash_flow_count(self, obj):
        return obj.outgoing_cash_flow_total


@admin.register(FinanceCategory)
class FinanceCategoryAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'name',
        'code',
        'kind_badge',
        'seller',
        'operation_count',
        'operation_amount',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (('kind', ChoicesDropdownFilter), ('seller', AutocompleteSelectMultipleFilter), 'is_active')
    list_select_related = ('seller',)
    autocomplete_fields = ('seller',)
    search_fields = ('id', 'name', 'code', 'seller__name')
    readonly_fields = ('id', 'created_at', 'updated_at')
    list_fullwidth = True
    list_horizontal_scrollbar_top = True

    fieldsets = (
        (
            'Статья учёта',
            {
                'fields': (
                    ('name', 'code'),
                    ('kind', 'seller'),
                    'description',
                    'is_active',
                )
            },
        ),
        (
            'Служебное',
            {'fields': (('id',), ('created_at', 'updated_at'))},
        ),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                operation_total=Count('operations', distinct=True),
                operation_amount_total=Sum('operations__amount'),
            )
        )

    @display(description='Вид', ordering='kind', label=CATEGORY_KIND_LABELS)
    def kind_badge(self, obj):
        return obj.kind, obj.get_kind_display()

    @display(description='Операций', ordering='operation_total')
    def operation_count(self, obj):
        return obj.operation_total

    @display(description='Сумма', ordering='operation_amount_total')
    def operation_amount(self, obj):
        return format_money(obj.operation_amount_total)


@admin.register(FinanceOperation)
class FinanceOperationAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'type_badge',
        'status_badge',
        'category',
        'amount_display',
        'seller',
        'employee',
        'order',
        'cash_flow_count',
        'employee_entry_count',
        'occurred_at',
        'posted_at',
    )
    list_display_links = ('id', 'type_badge')
    list_filter = (
        ('type', ChoicesDropdownFilter),
        ('status', ChoicesDropdownFilter),
        ('category', AutocompleteSelectMultipleFilter),
        ('amount', RangeNumericFilter),
        ('seller', AutocompleteSelectMultipleFilter),
        ('employee', AutocompleteSelectMultipleFilter),
        ('occurred_at', RangeDateTimeFilter),
        'is_active',
    )
    list_select_related = (
        'seller',
        'employee',
        'order',
        'order__city',
        'order__customer',
        'payment',
        'supplier_order',
        'pickup_charge',
        'category',
        'created_by',
        'posted_by',
        'canceled_by',
    )
    autocomplete_fields = (
        'seller',
        'employee',
        'order',
        'payment',
        'supplier_order',
        'pickup_charge',
        'category',
        'created_by',
        'posted_by',
        'canceled_by',
    )
    readonly_fields = ('created_at', 'updated_at', 'posted_at', 'canceled_at')
    search_fields = (
        'id',
        'comment',
        'seller__name',
        'category__name',
        'category__code',
        'employee__username',
        'employee__email',
        'employee__phone',
        'order__number',
    )
    date_hierarchy = 'occurred_at'
    actions = ('post_operations', 'cancel_operations')
    inlines = (CashFlowInline, EmployeeLedgerEntryInline, SupplierLedgerEntryInline)
    list_fullwidth = True
    list_horizontal_scrollbar_top = True
    list_per_page = 50

    fieldsets = (
        (
            'Операция',
            {
                'fields': (
                    ('type', 'status'),
                    'category',
                    ('amount', 'occurred_at'),
                    'comment',
                    'is_active',
                )
            },
        ),
        (
            'Связи',
            {
                'fields': (
                    ('seller', 'employee'),
                    ('order', 'payment'),
                    ('supplier_order', 'pickup_charge'),
                )
            },
        ),
        (
            'Проведение',
            {
                'fields': (
                    ('created_by',),
                    ('posted_by', 'posted_at'),
                    ('canceled_by', 'canceled_at'),
                )
            },
        ),
        (
            'Служебное',
            {'fields': (('created_at', 'updated_at'),)},
        ),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                cash_flow_total=Count('cash_flows', distinct=True),
                employee_entry_total=Count('employee_entries', distinct=True),
            )
        )

    @display(description='Тип', ordering='type', label=OPERATION_TYPE_LABELS)
    def type_badge(self, obj):
        return obj.type, obj.get_type_display()

    @display(description='Статус', ordering='status', label=OPERATION_STATUS_LABELS)
    def status_badge(self, obj):
        return obj.status, obj.get_status_display()

    @display(description='Сумма', ordering='amount')
    def amount_display(self, obj):
        return format_money(obj.amount)

    @display(description='ДДС', ordering='cash_flow_total')
    def cash_flow_count(self, obj):
        return obj.cash_flow_total

    @display(description='Расчётов', ordering='employee_entry_total')
    def employee_entry_count(self, obj):
        return obj.employee_entry_total

    @admin.action(description='Провести выбранные операции')
    def post_operations(self, request, queryset):
        for operation in queryset.filter(status=FinanceOperationStatusChoices.DRAFT):
            operation.status = FinanceOperationStatusChoices.POSTED
            operation.posted_by = request.user
            operation.posted_at = timezone.now()
            operation.full_clean()
            operation.save(update_fields=['status', 'posted_by', 'posted_at', 'updated_at'])

    @admin.action(description='Отменить выбранные операции')
    def cancel_operations(self, request, queryset):
        for operation in queryset.exclude(status=FinanceOperationStatusChoices.CANCELED):
            operation.status = FinanceOperationStatusChoices.CANCELED
            operation.canceled_by = request.user
            operation.canceled_at = timezone.now()
            operation.full_clean()
            operation.save(update_fields=['status', 'canceled_by', 'canceled_at', 'updated_at'])

    def save_model(self, request, obj, form, change):
        if not change and not obj.created_by_id:
            obj.created_by = request.user

        if obj.status == FinanceOperationStatusChoices.POSTED and not obj.posted_by_id:
            obj.posted_by = request.user
            obj.posted_at = obj.posted_at or timezone.now()

        if obj.status == FinanceOperationStatusChoices.CANCELED and not obj.canceled_by_id:
            obj.canceled_by = request.user
            obj.canceled_at = obj.canceled_at or timezone.now()

        super().save_model(request, obj, form, change)


@admin.register(CashFlow)
class CashFlowAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'operation',
        'direction_badge',
        'account_from',
        'account_to',
        'amount_display',
        'created_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('direction', ChoicesDropdownFilter),
        ('operation', AutocompleteSelectMultipleFilter),
        ('account_from', AutocompleteSelectMultipleFilter),
        ('account_to', AutocompleteSelectMultipleFilter),
        ('amount', RangeNumericFilter),
        'is_active',
    )
    list_select_related = ('operation', 'account_from', 'account_to')
    autocomplete_fields = ('operation', 'account_from', 'account_to')
    search_fields = ('id', 'operation__comment', 'account_from__name', 'account_to__name', 'comment')
    readonly_fields = ('id', 'created_at', 'updated_at')
    list_fullwidth = True
    list_horizontal_scrollbar_top = True

    @display(description='Направление', ordering='direction', label=CASH_FLOW_DIRECTION_LABELS)
    def direction_badge(self, obj):
        return obj.direction, obj.get_direction_display()

    @display(description='Сумма', ordering='amount')
    def amount_display(self, obj):
        return format_money(obj.amount)


@admin.register(EmployeeLedgerEntry)
class EmployeeLedgerEntryAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'employee',
        'kind_badge',
        'amount_display',
        'operation',
        'seller',
        'order',
        'created_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('kind', ChoicesDropdownFilter),
        ('employee', AutocompleteSelectMultipleFilter),
        ('seller', AutocompleteSelectMultipleFilter),
        ('order', AutocompleteSelectMultipleFilter),
        ('amount', RangeNumericFilter),
        'is_active',
    )
    list_select_related = ('operation', 'employee', 'seller', 'order', 'order__city', 'order__customer')
    autocomplete_fields = ('operation', 'employee', 'seller', 'order')
    search_fields = (
        'id',
        'employee__username',
        'employee__email',
        'employee__phone',
        'seller__name',
        'order__number',
        'comment',
    )
    readonly_fields = ('id', 'created_at', 'updated_at')
    list_fullwidth = True
    list_horizontal_scrollbar_top = True

    @display(description='Вид', ordering='kind', label=EMPLOYEE_ENTRY_KIND_LABELS)
    def kind_badge(self, obj):
        return obj.kind, obj.get_kind_display()

    @display(description='Сумма', ordering='amount')
    def amount_display(self, obj):
        return format_money(obj.amount)


@admin.register(SupplierLedgerEntry)
class SupplierLedgerEntryAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'supplier_code',
        'kind_badge',
        'amount_display',
        'operation',
        'supplier_order',
        'created_at',
    )
    list_display_links = ('id', 'supplier_code')
    list_filter = (
        ('supplier_code', ChoicesDropdownFilter),
        ('kind', ChoicesDropdownFilter),
        ('supplier_order', AutocompleteSelectMultipleFilter),
        ('amount', RangeNumericFilter),
        'is_active',
    )
    list_select_related = ('operation', 'supplier_order')
    autocomplete_fields = ('operation', 'supplier_order')
    search_fields = ('id', 'supplier_code', 'supplier_order__external_id', 'comment')
    readonly_fields = ('id', 'created_at', 'updated_at')
    list_fullwidth = True
    list_horizontal_scrollbar_top = True

    @display(description='Вид', ordering='kind', label=SUPPLIER_ENTRY_KIND_LABELS)
    def kind_badge(self, obj):
        return obj.kind, obj.get_kind_display()

    @display(description='Сумма', ordering='amount')
    def amount_display(self, obj):
        return format_money(obj.amount)


@admin.register(EmployeeRewardRule)
class EmployeeRewardRuleAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'name',
        'seller',
        'store',
        'trigger',
        'calculation',
        'amount_display',
        'percent',
        'is_active',
    )
    list_display_links = ('name',)
    list_filter = (
        ('trigger', ChoicesDropdownFilter),
        ('calculation', ChoicesDropdownFilter),
        ('seller', AutocompleteSelectMultipleFilter),
        ('store', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('seller', 'store')
    autocomplete_fields = ('seller', 'store')
    search_fields = ('id', 'name', 'seller__name', 'store__name', 'store__address')
    readonly_fields = ('id', 'created_at', 'updated_at')
    list_fullwidth = True
    list_horizontal_scrollbar_top = True

    fieldsets = (
        (
            'Правило',
            {
                'fields': (
                    'name',
                    ('seller', 'store'),
                    ('trigger', 'calculation'),
                    ('amount', 'percent'),
                    'is_active',
                )
            },
        ),
        (
            'Служебное',
            {'fields': (('id',), ('created_at', 'updated_at'))},
        ),
    )

    @display(description='Сумма', ordering='amount')
    def amount_display(self, obj):
        return format_money(obj.amount) if obj.amount else '-'
