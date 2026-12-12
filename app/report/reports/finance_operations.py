from datetime import date

from django import forms
from django.db.models import Q, Sum, Count

from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill

from seller.models import Seller
from finance.models import (
    CashFlow,
    FinanceAccount,
    FinanceOperation,
    EmployeeLedgerEntry,
    SupplierLedgerEntry,
    CashFlowDirectionChoices,
    EmployeeLedgerKindChoices,
    SupplierLedgerKindChoices,
    FinanceOperationTypeChoices,
    FinanceOperationStatusChoices,
)
from report.wrapper import ReportWrapper, ReportParameter
from report.registry import register_report


HEADER_FILL = PatternFill(start_color='1F4E78', end_color='1F4E78', fill_type='solid')
HEADER_FONT = Font(color='FFFFFF', bold=True)
HEADER_ALIGNMENT = Alignment(horizontal='center')
TITLE_FONT = Font(size=16, bold=True)
MONEY_FORMAT = '#,##0 ₽'


def _get_seller_choices():
    """Возвращает список продавцов + опция «Все» для фильтра"""

    sellers = [(str(s.pk), s.name) for s in Seller.objects.only('pk', 'name').order_by('name').iterator()]
    return [('all', 'Все продавцы'), *sellers]


def _get_operation_type_choices():
    return [('all', 'Все типы'), *list(FinanceOperationTypeChoices.choices)]


def _get_operation_status_choices():
    return [('all', 'Все статусы'), *list(FinanceOperationStatusChoices.choices)]


def _tz_naive(dt):
    """Убирает timezone из datetime для совместимости с Excel"""

    if dt is None:
        return None
    if hasattr(dt, 'tzinfo') and dt.tzinfo is not None:
        from django.utils import timezone

        return timezone.localtime(dt).replace(tzinfo=None)
    return dt


def _write_header_row(sheet, headers: list[str], *, row: int = 1) -> None:
    for column, header in enumerate(headers, start=1):
        cell = sheet.cell(row=row, column=column, value=header)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = HEADER_ALIGNMENT


@register_report
class FinanceOperationsReport(ReportWrapper):
    """Финансовый отчёт: операции, ДДС, статьи и взаиморасчёты"""

    permission_required = 'finance.view_financeoperation'
    input_parameters = (
        ReportParameter(
            name='seller',
            field_class=forms.ChoiceField,
            label='Продавец',
            initial='all',
            choices=_get_seller_choices,
        ),
        ReportParameter(
            name='operation_type',
            field_class=forms.ChoiceField,
            label='Тип операции',
            initial='all',
            choices=_get_operation_type_choices,
        ),
        ReportParameter(
            name='status',
            field_class=forms.ChoiceField,
            label='Статус операции',
            initial=FinanceOperationStatusChoices.POSTED,
            choices=_get_operation_status_choices,
        ),
    )

    def build_workbook(
        self,
        *,
        requested_by,
        start_date: date,
        end_date: date,
        seller: str = 'all',
        operation_type: str = 'all',
        status: str = FinanceOperationStatusChoices.POSTED,
    ) -> Workbook:
        """Формирует Excel-файл финансового отчёта за период"""

        operations = list(self._get_operations_queryset(start_date, end_date, seller, operation_type, status))
        operation_ids = [operation.pk for operation in operations]
        cash_flows = list(
            CashFlow.objects.filter(operation_id__in=operation_ids)
            .select_related('operation', 'account_from', 'account_to')
            .order_by('-operation__occurred_at', '-id')
        )

        workbook = Workbook()
        summary_sheet = workbook.active
        summary_sheet.title = 'Сводка'
        self._fill_summary_sheet(
            summary_sheet,
            operations=operations,
            cash_flows=cash_flows,
            requested_by=requested_by,
            start_date=start_date,
            end_date=end_date,
            seller=seller,
            operation_type=operation_type,
            status=status,
        )
        self._fill_operations_sheet(workbook.create_sheet('Операции'), operations)
        self._fill_cash_flow_sheet(workbook.create_sheet('ДДС'), cash_flows)
        self._fill_accounts_sheet(workbook.create_sheet('Счета'), cash_flows, end_date, seller)
        self._fill_categories_sheet(workbook.create_sheet('По статьям'), operations)
        self._fill_counterparties_sheet(workbook.create_sheet('Взаиморасчёты'), start_date, end_date, seller)

        return workbook

    # ======================== Query methods ========================

    def _get_operations_queryset(self, start_date, end_date, seller: str, operation_type: str, status: str):
        queryset = (
            FinanceOperation.objects.filter(
                occurred_at__date__gte=start_date,
                occurred_at__date__lte=end_date,
            )
            .select_related(
                'seller',
                'employee',
                'order',
                'payment',
                'supplier_order',
                'pickup_charge',
                'pickup_charge__pickup_point',
                'category',
                'created_by',
            )
            .order_by('-occurred_at', '-id')
        )
        if seller != 'all':
            queryset = queryset.filter(seller_id=int(seller))
        if operation_type != 'all':
            queryset = queryset.filter(type=operation_type)
        if status != 'all':
            queryset = queryset.filter(status=status)
        return self.scope_sellers(queryset, seller)

    # ======================== Sheets ========================

    def _fill_summary_sheet(
        self,
        sheet,
        *,
        operations,
        cash_flows,
        requested_by,
        start_date,
        end_date,
        seller,
        operation_type,
        status,
    ) -> None:
        type_labels = dict(FinanceOperationTypeChoices.choices)
        status_labels = dict(FinanceOperationStatusChoices.choices)

        sheet.cell(row=1, column=1, value='Финансовый отчёт').font = TITLE_FONT
        sheet.append([])
        sheet.append(['Период', f'{start_date:%d.%m.%Y} - {end_date:%d.%m.%Y}'])
        sheet.append(['Сформировал', requested_by.get_username()])
        sheet.append(['Продавец', dict(_get_seller_choices()).get(seller, seller)])
        sheet.append(['Тип операции', type_labels.get(operation_type, 'Все типы')])
        sheet.append(['Статус операции', status_labels.get(status, 'Все статусы')])
        sheet.append([])

        income = sum(flow.amount for flow in cash_flows if flow.direction == CashFlowDirectionChoices.INCOME)
        outcome = sum(flow.amount for flow in cash_flows if flow.direction == CashFlowDirectionChoices.OUTCOME)
        transfers = sum(flow.amount for flow in cash_flows if flow.direction == CashFlowDirectionChoices.TRANSFER)

        sheet.append(['Приход (ДДС)', income])
        sheet.append(['Расход (ДДС)', outcome])
        sheet.append(['Сальдо', income - outcome])
        sheet.append(['Переводы между счетами', transfers])
        for row in range(9, 13):
            sheet.cell(row=row, column=2).number_format = MONEY_FORMAT
        sheet.append([])

        start_row = sheet.max_row + 1
        _write_header_row(sheet, ['Тип операции', 'Количество', 'Сумма'], row=start_row)
        totals_by_type: dict[str, list[int]] = {}
        for operation in operations:
            totals_by_type.setdefault(operation.type, [0, 0])
            totals_by_type[operation.type][0] += 1
            totals_by_type[operation.type][1] += operation.amount
        for operation_type_code, (count, total) in sorted(totals_by_type.items(), key=lambda kv: -kv[1][1]):
            sheet.append([type_labels.get(operation_type_code, operation_type_code), count, total])
            sheet.cell(row=sheet.max_row, column=3).number_format = MONEY_FORMAT

        sheet.column_dimensions['A'].width = 36
        sheet.column_dimensions['B'].width = 22
        sheet.column_dimensions['C'].width = 18

    def _fill_operations_sheet(self, sheet, operations) -> None:
        _write_header_row(
            sheet,
            [
                'Дата',
                'Тип',
                'Статус',
                'Сумма',
                'Статья',
                'Продавец',
                'Заказ',
                'Платёж',
                'Заказ поставщику',
                'Начисление ПВЗ',
                'Сотрудник',
                'Комментарий',
            ],
        )
        for operation in operations:
            sheet.append(
                [
                    _tz_naive(operation.occurred_at),
                    operation.get_type_display(),
                    operation.get_status_display(),
                    operation.amount,
                    operation.category.name if operation.category_id else '',
                    operation.seller.name if operation.seller_id else '',
                    str(operation.order.number) if operation.order_id else '',
                    str(operation.payment) if operation.payment_id else '',
                    str(operation.supplier_order) if operation.supplier_order_id else '',
                    str(operation.pickup_charge) if operation.pickup_charge_id else '',
                    operation.employee.get_username() if operation.employee_id else '',
                    operation.comment,
                ]
            )
            sheet.cell(row=sheet.max_row, column=1).number_format = 'DD.MM.YYYY HH:MM'
            sheet.cell(row=sheet.max_row, column=4).number_format = MONEY_FORMAT

        for column, width in zip('ABCDEFGHIJKL', (18, 26, 12, 14, 22, 22, 12, 24, 24, 28, 18, 40), strict=False):
            sheet.column_dimensions[column].width = width

    def _fill_cash_flow_sheet(self, sheet, cash_flows) -> None:
        _write_header_row(
            sheet,
            [
                'Дата операции',
                'Направление',
                'Счёт списания',
                'Счёт зачисления',
                'Сумма',
                'Тип операции',
                'Комментарий',
            ],
        )
        for flow in cash_flows:
            sheet.append(
                [
                    _tz_naive(flow.operation.occurred_at),
                    flow.get_direction_display(),
                    flow.account_from.name if flow.account_from_id else '',
                    flow.account_to.name if flow.account_to_id else '',
                    flow.amount,
                    flow.operation.get_type_display(),
                    flow.comment,
                ]
            )
            sheet.cell(row=sheet.max_row, column=1).number_format = 'DD.MM.YYYY HH:MM'
            sheet.cell(row=sheet.max_row, column=5).number_format = MONEY_FORMAT

        for column, width in zip('ABCDEFG', (18, 14, 22, 22, 14, 26, 40), strict=False):
            sheet.column_dimensions[column].width = width

    def _fill_accounts_sheet(self, sheet, cash_flows, end_date, seller) -> None:
        """Приход/расход по счетам за период + баланс счёта на конец периода (по проведённым операциям)"""

        _write_header_row(sheet, ['Счёт', 'Тип', 'Приход за период', 'Расход за период', 'Баланс на конец периода'])

        period_income: dict[int, int] = {}
        period_outcome: dict[int, int] = {}
        for flow in cash_flows:
            if flow.account_to_id:
                period_income[flow.account_to_id] = period_income.get(flow.account_to_id, 0) + flow.amount
            if flow.account_from_id:
                period_outcome[flow.account_from_id] = period_outcome.get(flow.account_from_id, 0) + flow.amount

        balance_flows = self.scope_sellers(
            CashFlow.objects.filter(
                operation__status=FinanceOperationStatusChoices.POSTED,
                operation__occurred_at__date__lte=end_date,
            ),
            seller,
            field='operation__seller_id',
        )
        balance_rows = balance_flows.values('account_to_id', 'account_from_id').annotate(total=Sum('amount'))
        balances: dict[int, int] = {}
        for row in balance_rows:
            if row['account_to_id']:
                balances[row['account_to_id']] = balances.get(row['account_to_id'], 0) + (row['total'] or 0)
            if row['account_from_id']:
                balances[row['account_from_id']] = balances.get(row['account_from_id'], 0) - (row['total'] or 0)

        accounts = self.scope_sellers(FinanceAccount.objects.filter(is_active=True), seller)
        for account in accounts.order_by('type', 'name'):
            sheet.append(
                [
                    account.name,
                    account.get_type_display(),
                    period_income.get(account.pk, 0),
                    period_outcome.get(account.pk, 0),
                    balances.get(account.pk, 0),
                ]
            )
            for column in (3, 4, 5):
                sheet.cell(row=sheet.max_row, column=column).number_format = MONEY_FORMAT

        for column, width in zip('ABCDE', (26, 24, 20, 20, 24), strict=False):
            sheet.column_dimensions[column].width = width

    def _fill_categories_sheet(self, sheet, operations) -> None:
        _write_header_row(sheet, ['Статья учёта', 'Вид', 'Количество', 'Сумма'])

        totals: dict[str, list] = {}
        for operation in operations:
            if operation.category_id:
                key = operation.category.name
                kind = operation.category.get_kind_display()
            else:
                key = 'Без статьи'
                kind = '-'
            totals.setdefault(key, [kind, 0, 0])
            totals[key][1] += 1
            totals[key][2] += operation.amount

        for name, (kind, count, total) in sorted(totals.items(), key=lambda kv: -kv[1][2]):
            sheet.append([name, kind, count, total])
            sheet.cell(row=sheet.max_row, column=4).number_format = MONEY_FORMAT

        for column, width in zip('ABCD', (30, 18, 14, 18), strict=False):
            sheet.column_dimensions[column].width = width

    def _fill_counterparties_sheet(self, sheet, start_date, end_date, seller) -> None:
        """Взаиморасчёты с поставщиками и сотрудниками (по проведённым операциям)"""

        posted = Q(operation__status=FinanceOperationStatusChoices.POSTED)
        period = Q(operation__occurred_at__date__gte=start_date, operation__occurred_at__date__lte=end_date)

        sheet.cell(row=1, column=1, value='Поставщики').font = TITLE_FONT
        _write_header_row(
            sheet,
            ['Поставщик', 'Начислено за период', 'Оплачено за период', 'Баланс (всего)'],
            row=2,
        )
        supplier_entries = self.scope_sellers(
            SupplierLedgerEntry.objects.filter(posted), seller, field='operation__seller_id'
        )
        supplier_rows = supplier_entries.values('supplier_code', 'kind').annotate(
            total=Sum('amount'), period_total=Sum('amount', filter=period)
        )
        suppliers: dict[str, dict] = {}
        for row in supplier_rows:
            data = suppliers.setdefault(
                row['supplier_code'],
                {'accrued': 0, 'paid': 0, 'period_accrued': 0, 'period_paid': 0},
            )
            if row['kind'] == SupplierLedgerKindChoices.ACCRUAL:
                data['accrued'] += row['total'] or 0
                data['period_accrued'] += row['period_total'] or 0
            elif row['kind'] == SupplierLedgerKindChoices.PAYOUT:
                data['paid'] += row['total'] or 0
                data['period_paid'] += row['period_total'] or 0
        for supplier_code in sorted(suppliers):
            data = suppliers[supplier_code]
            sheet.append([supplier_code, data['period_accrued'], data['period_paid'], data['accrued'] - data['paid']])
            for column in (2, 3, 4):
                sheet.cell(row=sheet.max_row, column=column).number_format = MONEY_FORMAT

        sheet.append([])
        title_row = sheet.max_row + 1
        sheet.cell(row=title_row, column=1, value='Сотрудники').font = TITLE_FONT
        _write_header_row(
            sheet,
            ['Сотрудник', 'Начислено за период', 'Штрафы за период', 'Выплачено за период', 'Баланс (всего)'],
            row=title_row + 1,
        )
        employee_entries = self.scope_sellers(EmployeeLedgerEntry.objects.filter(posted), seller)
        employee_rows = (
            employee_entries.select_related('employee')
            .values('employee__username', 'kind')
            .annotate(total=Sum('amount'), period_total=Sum('amount', filter=period), entries=Count('pk'))
        )
        employees: dict[str, dict] = {}
        for row in employee_rows:
            data = employees.setdefault(
                row['employee__username'],
                {'accrued': 0, 'penalty': 0, 'paid': 0, 'period_accrued': 0, 'period_penalty': 0, 'period_paid': 0},
            )
            if row['kind'] == EmployeeLedgerKindChoices.ACCRUAL:
                data['accrued'] += row['total'] or 0
                data['period_accrued'] += row['period_total'] or 0
            elif row['kind'] == EmployeeLedgerKindChoices.PENALTY:
                data['penalty'] += row['total'] or 0
                data['period_penalty'] += row['period_total'] or 0
            elif row['kind'] == EmployeeLedgerKindChoices.PAYOUT:
                data['paid'] += row['total'] or 0
                data['period_paid'] += row['period_total'] or 0
        for username in sorted(employees):
            data = employees[username]
            balance = data['accrued'] - data['penalty'] - data['paid']
            sheet.append([username, data['period_accrued'], data['period_penalty'], data['period_paid'], balance])
            for column in (2, 3, 4, 5):
                sheet.cell(row=sheet.max_row, column=column).number_format = MONEY_FORMAT

        for column, width in zip('ABCDE', (26, 20, 20, 20, 18), strict=False):
            sheet.column_dimensions[column].width = width
