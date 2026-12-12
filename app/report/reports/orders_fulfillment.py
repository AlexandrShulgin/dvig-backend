from decimal import Decimal
from datetime import date

from django import forms
from django.utils import timezone
from django.db.models import (
    F,
    Q,
    Sum,
    Count,
    Value,
    OuterRef,
    Subquery,
    CharField,
    IntegerField,
)
from django.db.models.functions import Coalesce

from openpyxl import Workbook
from openpyxl.chart import BarChart, PieChart, LineChart, Reference
from openpyxl.styles import Font, Alignment, PatternFill

from order.models import Order, OrderItem, OrderStatusChoices, DeliveryTypeChoices, OrderItemStatusChoices
from pickup.models import PickupPoint
from seller.models import Seller
from payment.models import OrderPayment
from report.wrapper import ReportWrapper, ReportParameter
from report.registry import register_report
from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices


# Константы стилей
HEADER_FILL = PatternFill(start_color='1F4E78', end_color='1F4E78', fill_type='solid')
HEADER_FONT = Font(color='FFFFFF', bold=True)
HEADER_ALIGNMENT = Alignment(horizontal='center')
TITLE_FONT = Font(size=16, bold=True)
MONEY_FORMAT = '#,##0.00 ₽'
DATE_FORMAT = 'DD.MM.YYYY'
FULFILLMENT_RETURN_STATUSES = {
    FulfillmentUnitStatusChoices.RETURN_REQUESTED,
    FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT,
    FulfillmentUnitStatusChoices.RETURN_WAIVED,
    FulfillmentUnitStatusChoices.RETURN_PENDING,
    FulfillmentUnitStatusChoices.RETURNED,
    FulfillmentUnitStatusChoices.RETURN_REJECTED,
}


def _get_seller_choices():
    """Возвращает список продавцов + опция «Все» для фильтра"""
    sellers = [(str(s.pk), s.name) for s in Seller.objects.only('pk', 'name').order_by('name').iterator()]
    return [('all', 'Все продавцы'), *sellers]


def _get_delivery_method_choices():
    """Возвращает способы доставки + опция «Все» для фильтра"""
    return [('all', 'Все способы'), *list(DeliveryTypeChoices.choices)]


def _get_status_choices():
    """Возвращает статусы заказа + опция «Все» для фильтра"""
    return [('all', 'Все статусы'), *list(OrderStatusChoices.choices)]


def _format_money(value: int | Decimal | None) -> Decimal:
    """Приводит денежное значение к Decimal для записи в Excel"""
    if value is None:
        return Decimal(0)
    return Decimal(value)


def _tz_naive(dt):
    """Убирает timezone из datetime для совместимости с Excel"""
    if dt is None:
        return None
    if hasattr(dt, 'tzinfo') and dt.tzinfo is not None:
        return timezone.localtime(dt).replace(tzinfo=None)
    return dt


def _local_date(value):
    return timezone.localtime(value).date()


def _full_name(user) -> str:
    """Возвращает ФИО пользователя или username"""
    if not user:
        return '-'
    parts = [part for part in (user.last_name, user.first_name) if part]
    if parts:
        return ' '.join(parts)
    return user.get_username()


def _customer_display(user) -> str:
    """Возвращает ФИО + телефон клиента"""
    name = _full_name(user)
    phone = getattr(user, 'phone', '') or ''
    if phone:
        return f'{name} ({phone})'
    return name


@register_report
class OrdersFulfillmentReport(ReportWrapper):
    """Отчёт по заказам и выдаче"""

    permission_required = 'report.add_report'
    input_parameters = (
        ReportParameter(
            name='seller',
            field_class=forms.ChoiceField,
            label='Продавец',
            initial='all',
            choices=_get_seller_choices,
        ),
        ReportParameter(
            name='delivery_method',
            field_class=forms.ChoiceField,
            label='Способ доставки',
            initial='all',
            choices=_get_delivery_method_choices,
        ),
        ReportParameter(
            name='status',
            field_class=forms.ChoiceField,
            label='Статус заказа',
            initial='all',
            choices=_get_status_choices,
        ),
    )

    def build_workbook(
        self,
        *,
        requested_by,
        start_date: date,
        end_date: date,
        seller: str = 'all',
        delivery_method: str = 'all',
        status: str = 'all',
    ) -> Workbook:
        """Формирует Excel-файл отчёта по заказам и выдаче"""
        workbook = Workbook()
        orders_qs = self._get_orders_queryset(start_date, end_date, seller, delivery_method, status)
        units_qs = self._get_units_queryset(start_date, end_date, seller, delivery_method, status)

        orders = list(orders_qs)
        units = list(units_qs)

        self._fill_summary_sheet(
            workbook.active,
            orders=orders,
            units=units,
            requested_by=requested_by,
            start_date=start_date,
            end_date=end_date,
            seller=seller,
            delivery_method=delivery_method,
            status=status,
        )
        workbook.active.title = 'Сводка'

        self._fill_orders_sheet(workbook.create_sheet('Заказы'), orders)
        self._fill_units_sheet(workbook.create_sheet('Единицы выполнения'), units)
        self._fill_status_sheet(workbook.create_sheet('По статусам'), orders)
        self._fill_daily_sheet(workbook.create_sheet('Нагрузка по дням'), orders, units, start_date, end_date)
        self._fill_seller_sheet(workbook.create_sheet('По продавцам'), orders, units, start_date, end_date)
        self._fill_staff_sheet(workbook.create_sheet('По сотрудникам'), units, start_date, end_date)
        self._fill_pickup_sheet(workbook.create_sheet('По ПВЗ'), orders, units, start_date, end_date)
        self._fill_point_type_sheet(workbook.create_sheet('По типам ПВЗ'), orders, units, start_date, end_date)
        self._fill_charts_sheet(workbook.create_sheet('Графики'), orders, units, start_date, end_date)

        return workbook

    # ======================== Query methods ========================

    def _apply_order_filters(self, qs, seller: str, delivery_method: str, status: str):
        """Применяет фильтры к queryset заказов"""
        qs = self.scope_sellers(qs, seller)
        if delivery_method != 'all':
            qs = qs.filter(delivery_method=delivery_method)
        if status != 'all':
            qs = qs.filter(status=status)
        return qs

    def _get_orders_queryset(self, start_date: date, end_date: date, seller: str, delivery_method: str, status: str):
        """Формирует queryset заказов с аннотацией payment_status"""
        latest_payment = OrderPayment.objects.filter(order=OuterRef('pk')).order_by('-created_at').values('status')[:1]
        billable_items = OrderItem.objects.filter(order=OuterRef('pk')).exclude(status=OrderItemStatusChoices.REJECTED)
        item_cost = (
            billable_items.values('order')
            .annotate(total_cost=Sum(F('wholesale_price_snapshot') * F('quantity')))
            .values('total_cost')[:1]
        )
        item_discount = (
            billable_items.values('order')
            .annotate(total_discount=Sum(F('discount_snapshot') * F('quantity')))
            .values('total_discount')[:1]
        )
        qs = (
            Order.objects.filter(created_at__date__gte=start_date, created_at__date__lte=end_date)
            .select_related('customer', 'seller', 'city')
            .annotate(
                payment_status=Coalesce(Subquery(latest_payment), Value(''), output_field=CharField()),
                item_count=Coalesce(
                    Subquery(
                        billable_items.values('order').annotate(total=Count('pk')).values('total')[:1],
                    ),
                    Value(0),
                ),
                cost=Coalesce(Subquery(item_cost), Value(0), output_field=IntegerField()),
                discount_total=Coalesce(Subquery(item_discount), Value(0), output_field=IntegerField()),
            )
            .order_by('-created_at')
        )
        return self._apply_order_filters(qs, seller, delivery_method, status)

    def _get_units_queryset(self, start_date: date, end_date: date, seller: str, delivery_method: str, status: str):
        """Формирует queryset единиц выполнения за период"""
        qs = (
            FulfillmentUnit.objects.filter(
                Q(order__created_at__date__gte=start_date, order__created_at__date__lte=end_date)
                | Q(received_at__date__gte=start_date, received_at__date__lte=end_date)
                | Q(issued_at__date__gte=start_date, issued_at__date__lte=end_date)
                | Q(refused_at__date__gte=start_date, refused_at__date__lte=end_date)
                | Q(return_received_at__date__gte=start_date, return_received_at__date__lte=end_date)
                | Q(returned_at__date__gte=start_date, returned_at__date__lte=end_date)
            )
            .select_related(
                'order',
                'product',
                'seller',
                'received_by',
                'issued_by',
                'refused_by',
                'return_received_by',
                'returned_by',
                'network_pickup_point',
            )
            .order_by('order__created_at')
        )
        qs = self.scope_sellers(qs, seller)
        if delivery_method != 'all':
            qs = qs.filter(delivery_method=delivery_method)
        if status != 'all':
            qs = qs.filter(order__status=status)
        return qs

    # ======================== Sheet: Сводка ========================

    def _fill_summary_sheet(
        self,
        sheet,
        *,
        orders: list[Order],
        units: list[FulfillmentUnit],
        requested_by,
        start_date: date,
        end_date: date,
        seller: str,
        delivery_method: str,
        status: str,
    ):
        """Заполняет лист сводки с параметрами и метриками"""
        self._write_title(sheet, 'A1', 'Отчёт по заказам и выдаче')
        sheet.append([])

        seller_display = dict(Seller.objects.values_list('pk', 'name')) if seller != 'all' else {}
        seller_label = seller_display.get(int(seller), seller) if seller != 'all' else 'Все продавцы'
        delivery_label = (
            dict(DeliveryTypeChoices.choices).get(delivery_method, delivery_method)
            if delivery_method != 'all'
            else 'Все способы'
        )
        status_label = dict(OrderStatusChoices.choices).get(status, status) if status != 'all' else 'Все статусы'

        total_orders = len(orders)
        total_sum = sum((order.total_snapshot or 0 for order in orders), 0)
        avg_check = Decimal(total_sum) / total_orders if total_orders > 0 else Decimal(0)
        total_items = sum((getattr(order, 'item_count', 0) for order in orders), 0)

        issued_count = sum(1 for u in units if u.issued_at and start_date <= _local_date(u.issued_at) <= end_date)
        in_delivery_count = sum(1 for u in units if u.status == FulfillmentUnitStatusChoices.IN_DELIVERY)
        returned_count = sum(
            1 for u in units if u.return_received_at and start_date <= _local_date(u.return_received_at) <= end_date
        )
        damaged_count = sum(
            1
            for u in units
            if u.status == FulfillmentUnitStatusChoices.DAMAGED
            and u.received_at
            and start_date <= _local_date(u.received_at) <= end_date
        )
        canceled_count = sum(1 for u in units if u.status == FulfillmentUnitStatusChoices.CANCELED)
        lost_count = sum(1 for u in units if u.status == FulfillmentUnitStatusChoices.LOST)

        rows = [
            ('Период', f'{start_date:%d.%m.%Y} - {end_date:%d.%m.%Y}'),
            ('Запросил', requested_by.get_username() if requested_by else '-'),
            ('Фильтр продавца', seller_label),
            ('Способ доставки', delivery_label),
            ('Статус заказа', status_label),
            ('', ''),
            ('Всего заказов', total_orders),
            ('Сумма заказов', Decimal(total_sum)),
            ('Средний чек', avg_check),
            ('Количество позиций', total_items),
            ('', ''),
            ('Выдано клиенту', issued_count),
            ('Сейчас в доставке', in_delivery_count),
            ('Возвратов принято', returned_count),
            ('Отмен при приёмке', damaged_count),
            ('Аннулировано', canceled_count),
            ('Потеряно', lost_count),
        ]
        for row in rows:
            sheet.append(list(row))

        self._style_header_row(sheet, 3, max_column=2)
        sheet.column_dimensions['A'].width = 26
        sheet.column_dimensions['B'].width = 35

        money_rows = (9, 10)
        for row_num in money_rows:
            sheet.cell(row=row_num, column=2).number_format = MONEY_FORMAT

    # ======================== Sheet: Заказы ========================

    def _fill_orders_sheet(self, sheet, orders: list[Order]):
        """Заполняет детальную таблицу заказов"""
        headers = [
            'Номер',
            'Дата создания',
            'Клиент',
            'Продавец',
            'Город',
            'Статус',
            'Способ доставки',
            'Сумма',
            'Скидка',
            'Доставка',
            'Итого',
            'Себестоимость',
            'Чистая прибыль',
            'Кол-во позиций',
            'Статус оплаты',
            'Комментарий',
        ]
        sheet.append(headers)
        self._style_header_row(sheet, 1, max_column=len(headers))

        for order in orders:
            cost = getattr(order, 'cost', 0) or 0
            profit = (order.subtotal_snapshot or 0) - order.discount_total - cost
            row = [
                order.number,
                _tz_naive(order.created_at),
                _customer_display(order.customer),
                str(order.seller) if order.seller_id else '-',
                str(order.city) if order.city_id else '-',
                order.get_status_display(),
                order.get_delivery_method_display(),
                _format_money(order.subtotal_snapshot),
                _format_money(order.discount_total),
                _format_money(order.delivery_price_snapshot),
                _format_money(order.total_snapshot),
                _format_money(cost),
                _format_money(profit),
                getattr(order, 'item_count', 0),
                dict(OrderPayment._meta.get_field('status').choices).get(getattr(order, 'payment_status', ''), '')
                if getattr(order, 'payment_status', '')
                else '-',
                order.comment or '',
            ]
            sheet.append(row)

        # Форматирование
        date_cols = (2,)
        money_cols = (8, 9, 10, 11, 12, 13)
        for row_idx in range(2, sheet.max_row + 1):
            for col in date_cols:
                sheet.cell(row=row_idx, column=col).number_format = DATE_FORMAT
            for col in money_cols:
                sheet.cell(row=row_idx, column=col).number_format = MONEY_FORMAT

        widths = {
            'A': 14,
            'B': 14,
            'C': 28,
            'D': 20,
            'E': 16,
            'F': 20,
            'G': 22,
            'H': 16,
            'I': 14,
            'J': 14,
            'K': 16,
            'L': 18,
            'M': 18,
            'N': 16,
            'O': 28,
            'P': 28,
        }
        for col_letter, width in widths.items():
            sheet.column_dimensions[col_letter].width = width

        sheet.freeze_panes = 'A2'
        sheet.auto_filter.ref = sheet.dimensions

    # ======================== Sheet: Единицы выполнения ========================

    def _fill_units_sheet(self, sheet, units: list[FulfillmentUnit]):
        """Заполняет таблицу единиц выполнения"""
        headers = [
            'Заказ №',
            'Товар',
            'Продавец',
            'Статус',
            'Способ доставки',
            'Назначение',
            'Дата приёмки',
            'Дата выдачи',
            'Дата приёма возврата',
            'Дата возврата поставщику',
            'Принял',
            'Выдал',
            'Принял возврат',
            'Вернул поставщику',
            'Тип возврата',
            'Комментарий',
        ]
        sheet.append(headers)
        self._style_header_row(sheet, 1, max_column=len(headers))

        for unit in units:
            product_display = f'{unit.product.sku} {unit.product.name}' if unit.product_id else '-'
            row = [
                unit.order.number if unit.order_id else '-',
                product_display,
                str(unit.seller) if unit.seller_id else '-',
                unit.get_status_display(),
                unit.get_delivery_method_display(),
                unit.destination_display,
                _tz_naive(unit.received_at),
                _tz_naive(unit.issued_at),
                _tz_naive(unit.return_received_at),
                _tz_naive(unit.returned_at),
                _full_name(unit.received_by),
                _full_name(unit.issued_by),
                _full_name(unit.return_received_by),
                _full_name(unit.returned_by),
                dict(FulfillmentUnit._meta.get_field('return_reason_type').choices).get(unit.return_reason_type, '')
                if unit.return_reason_type
                else '-',
                unit.comment or '',
            ]
            sheet.append(row)

        date_cols = (7, 8, 9, 10)
        for row_idx in range(2, sheet.max_row + 1):
            for col in date_cols:
                sheet.cell(row=row_idx, column=col).number_format = DATE_FORMAT

        widths = {
            'A': 14,
            'B': 30,
            'C': 18,
            'D': 22,
            'E': 20,
            'F': 26,
            'G': 16,
            'H': 16,
            'I': 18,
            'J': 18,
            'K': 20,
            'L': 20,
            'M': 20,
            'N': 22,
            'O': 22,
            'P': 26,
        }
        for col_letter, width in widths.items():
            sheet.column_dimensions[col_letter].width = width

        sheet.freeze_panes = 'A2'
        sheet.auto_filter.ref = sheet.dimensions

    # ======================== Sheet: По статусам ========================

    def _fill_status_sheet(self, sheet, orders: list[Order]):
        """Заполняет таблицу и круговую диаграмму по статусам заказов"""
        self._write_title(sheet, 'A1', 'Заказы по статусам')
        sheet.append([])
        headers = ['Статус заказа', 'Количество', 'Сумма']
        for col_idx, header in enumerate(headers, start=1):
            sheet.cell(row=3, column=col_idx, value=header)
        self._style_header_row(sheet, 3, max_column=3)

        status_agg: dict[str, dict] = {}
        for order in orders:
            status_key = order.status
            if status_key not in status_agg:
                status_agg[status_key] = {'label': order.get_status_display(), 'count': 0, 'sum': 0}
            status_agg[status_key]['count'] += 1
            status_agg[status_key]['sum'] += order.total_snapshot or 0

        row = 4
        for key in sorted(status_agg):
            data = status_agg[key]
            sheet.cell(row=row, column=1, value=data['label'])
            sheet.cell(row=row, column=2, value=data['count'])
            sheet.cell(row=row, column=3, value=Decimal(data['sum']))
            sheet.cell(row=row, column=3).number_format = MONEY_FORMAT
            row += 1

        data_end_row = row - 1

        sheet.column_dimensions['A'].width = 24
        sheet.column_dimensions['B'].width = 16
        sheet.column_dimensions['C'].width = 18

        # Круговая диаграмма
        if data_end_row >= 4:
            chart = PieChart()
            chart.title = 'Заказы по статусам'
            chart.add_data(Reference(sheet, min_col=2, min_row=3, max_row=data_end_row), titles_from_data=True)
            chart.set_categories(Reference(sheet, min_col=1, min_row=4, max_row=data_end_row))
            chart.height = 10
            chart.width = 14
            sheet.add_chart(chart, 'E2')

    # ======================== Sheet: Нагрузка по дням ========================

    def _fill_daily_sheet(
        self, sheet, orders: list[Order], units: list[FulfillmentUnit], start_date: date, end_date: date
    ):
        """Заполняет таблицу и линейный график нагрузки по дням"""
        self._write_title(sheet, 'A1', 'Нагрузка по дням')
        sheet.append([])
        headers = ['Дата', 'Заказов', 'Принято', 'Выдано', 'Возвратов', 'Сумма заказов']
        for col_idx, header in enumerate(headers, start=1):
            sheet.cell(row=3, column=col_idx, value=header)
        self._style_header_row(sheet, 3, max_column=len(headers))

        daily_orders: dict[date, int] = {}
        daily_sum: dict[date, int] = {}
        for order in orders:
            order_date = _local_date(order.created_at)
            daily_orders[order_date] = daily_orders.get(order_date, 0) + 1
            daily_sum[order_date] = daily_sum.get(order_date, 0) + (order.total_snapshot or 0)

        daily_received: dict[date, int] = {}
        daily_issued: dict[date, int] = {}
        daily_returns: dict[date, int] = {}
        for unit in units:
            for timestamp, target in (
                (unit.received_at, daily_received),
                (unit.issued_at, daily_issued),
                (unit.return_received_at, daily_returns),
            ):
                if timestamp and start_date <= _local_date(timestamp) <= end_date:
                    event_date = _local_date(timestamp)
                    target[event_date] = target.get(event_date, 0) + 1

        all_dates = sorted(set(daily_orders) | set(daily_received) | set(daily_issued) | set(daily_returns))
        row = 4
        for current_date in all_dates:
            sheet.cell(row=row, column=1, value=current_date)
            sheet.cell(row=row, column=1).number_format = DATE_FORMAT
            sheet.cell(row=row, column=2, value=daily_orders.get(current_date, 0))
            sheet.cell(row=row, column=3, value=daily_received.get(current_date, 0))
            sheet.cell(row=row, column=4, value=daily_issued.get(current_date, 0))
            sheet.cell(row=row, column=5, value=daily_returns.get(current_date, 0))
            sheet.cell(row=row, column=6, value=Decimal(daily_sum.get(current_date, 0)))
            sheet.cell(row=row, column=6).number_format = MONEY_FORMAT
            row += 1

        data_end_row = row - 1

        sheet.column_dimensions['A'].width = 14
        sheet.column_dimensions['B'].width = 14
        sheet.column_dimensions['C'].width = 14
        sheet.column_dimensions['D'].width = 14
        sheet.column_dimensions['E'].width = 14
        sheet.column_dimensions['F'].width = 18

        # Линейный график
        if data_end_row >= 4:
            chart = LineChart()
            chart.title = 'Заказы и выдачи по дням'
            chart.y_axis.title = 'Количество'
            chart.x_axis.title = 'Дата'
            chart.add_data(
                Reference(sheet, min_col=2, min_row=3, max_col=5, max_row=data_end_row), titles_from_data=True
            )
            chart.set_categories(Reference(sheet, min_col=1, min_row=4, max_row=data_end_row))
            chart.height = 10
            chart.width = 18
            sheet.add_chart(chart, 'G2')

    # ======================== Sheet: По продавцам ========================

    def _fill_seller_sheet(self, sheet, orders: list[Order], units: list[FulfillmentUnit], start_date, end_date):
        """Заполняет таблицу и столбчатую диаграмму по продавцам"""
        self._write_title(sheet, 'A1', 'Выручка по продавцам')
        sheet.append([])
        headers = ['Продавец', 'Заказов', 'Сумма', 'Средний чек', 'Выдано', 'Возвратов']
        for col_idx, header in enumerate(headers, start=1):
            sheet.cell(row=3, column=col_idx, value=header)
        self._style_header_row(sheet, 3, max_column=6)

        seller_orders: dict[int, dict] = {}
        for order in orders:
            if order.status != OrderStatusChoices.COMPLETED:
                continue
            sid = order.seller_id
            if sid not in seller_orders:
                seller_orders[sid] = {'name': str(order.seller), 'count': 0, 'sum': 0}
            seller_orders[sid]['count'] += 1
            seller_orders[sid]['sum'] += order.total_snapshot or 0

        seller_issued: dict[int, int] = {}
        seller_returned: dict[int, int] = {}
        for unit in units:
            sid = unit.seller_id
            if unit.issued_at and start_date <= _local_date(unit.issued_at) <= end_date:
                seller_issued[sid] = seller_issued.get(sid, 0) + 1
            if unit.return_received_at and start_date <= _local_date(unit.return_received_at) <= end_date:
                seller_returned[sid] = seller_returned.get(sid, 0) + 1

        row = 4
        for sid in sorted(seller_orders):
            data = seller_orders[sid]
            avg = Decimal(data['sum']) / data['count'] if data['count'] > 0 else Decimal(0)
            sheet.cell(row=row, column=1, value=data['name'])
            sheet.cell(row=row, column=2, value=data['count'])
            sheet.cell(row=row, column=3, value=Decimal(data['sum']))
            sheet.cell(row=row, column=4, value=avg)
            sheet.cell(row=row, column=5, value=seller_issued.get(sid, 0))
            sheet.cell(row=row, column=6, value=seller_returned.get(sid, 0))
            for col in (3, 4):
                sheet.cell(row=row, column=col).number_format = MONEY_FORMAT
            row += 1

        data_end_row = row - 1

        sheet.column_dimensions['A'].width = 22
        sheet.column_dimensions['B'].width = 14
        sheet.column_dimensions['C'].width = 18
        sheet.column_dimensions['D'].width = 16
        sheet.column_dimensions['E'].width = 14
        sheet.column_dimensions['F'].width = 14

        # Столбчатая диаграмма
        if data_end_row >= 4:
            chart = BarChart()
            chart.title = 'Выручка по продавцам'
            chart.y_axis.title = 'Сумма'
            chart.add_data(Reference(sheet, min_col=3, min_row=3, max_row=data_end_row), titles_from_data=True)
            chart.set_categories(Reference(sheet, min_col=1, min_row=4, max_row=data_end_row))
            chart.height = 10
            chart.width = 16
            sheet.add_chart(chart, 'H2')

    # ======================== Sheet: По сотрудникам ========================

    def _fill_staff_sheet(self, sheet, units: list[FulfillmentUnit], start_date: date, end_date: date):
        """Заполняет таблицу по сотрудникам"""
        self._write_title(sheet, 'A1', 'Нагрузка по сотрудникам')
        sheet.append([])
        headers = [
            'Сотрудник',
            'Принято единиц',
            'Принято заказов',
            'Выдано единиц',
            'Выдано заказов',
            'Отказов оформлено',
            'Возвратов принято',
            'Возвратов поставщику',
        ]
        for col_idx, header in enumerate(headers, start=1):
            sheet.cell(row=3, column=col_idx, value=header)
        self._style_header_row(sheet, 3, max_column=len(headers))

        staff_stats: dict[int, dict] = {}
        order_sets: dict[int, dict] = {}  # uid -> {'received': set, 'issued': set}
        for unit in units:
            for user_field, date_field, stat_key in (
                ('received_by', 'received_at', 'received'),
                ('issued_by', 'issued_at', 'issued'),
                ('refused_by', 'refused_at', 'refused'),
                ('return_received_by', 'return_received_at', 'return_received'),
                ('returned_by', 'returned_at', 'returned'),
            ):
                user = getattr(unit, user_field, None)
                happened_at = getattr(unit, date_field)
                if not user or not user.pk or not happened_at or not start_date <= _local_date(happened_at) <= end_date:
                    continue
                uid = user.pk
                if uid not in staff_stats:
                    staff_stats[uid] = {
                        'name': _full_name(user),
                        'received': 0,
                        'issued': 0,
                        'refused': 0,
                        'return_received': 0,
                        'returned': 0,
                    }
                    order_sets[uid] = {'received': set(), 'issued': set()}
                staff_stats[uid][stat_key] += 1
                if unit.order_id and stat_key in order_sets[uid]:
                    order_sets[uid][stat_key].add(unit.order_id)

        row = 4
        for uid in sorted(staff_stats, key=lambda k: staff_stats[k]['name']):
            data = staff_stats[uid]
            orders = order_sets.get(uid, {'received': set(), 'issued': set()})
            sheet.cell(row=row, column=1, value=data['name'])
            sheet.cell(row=row, column=2, value=data['received'])
            sheet.cell(row=row, column=3, value=len(orders['received']))
            sheet.cell(row=row, column=4, value=data['issued'])
            sheet.cell(row=row, column=5, value=len(orders['issued']))
            sheet.cell(row=row, column=6, value=data['refused'])
            sheet.cell(row=row, column=7, value=data['return_received'])
            sheet.cell(row=row, column=8, value=data['returned'])
            row += 1

        sheet.column_dimensions['A'].width = 28
        for col in ('B', 'C', 'D', 'E', 'F', 'G', 'H'):
            sheet.column_dimensions[col].width = 18

        sheet.freeze_panes = 'A4'
        sheet.auto_filter.ref = sheet.dimensions

    # ======================== Sheet: По ПВЗ ========================

    def _fill_pickup_sheet(self, sheet, orders: list[Order], units: list[FulfillmentUnit], start_date, end_date):
        """Заполняет таблицу по сетевым ПВЗ"""
        self._write_title(sheet, 'A1', 'Заказы по сетевым ПВЗ')
        sheet.append([])
        headers = ['Сетевой ПВЗ', 'Заказов', 'Выдано', 'Возвратов']
        for col_idx, header in enumerate(headers, start=1):
            sheet.cell(row=3, column=col_idx, value=header)
        self._style_header_row(sheet, 3, max_column=4)

        pickup_orders: dict[int, dict] = {}
        for order in orders:
            ppid = order.network_pickup_point_id
            if not ppid:
                continue
            if ppid not in pickup_orders:
                pickup_orders[ppid] = {'name': str(order.network_pickup_point), 'orders': 0, 'issued': 0, 'returned': 0}
            pickup_orders[ppid]['orders'] += 1

        for unit in units:
            ppid = unit.network_pickup_point_id
            if not ppid:
                continue
            if ppid not in pickup_orders:
                pickup_orders[ppid] = {
                    'name': str(unit.network_pickup_point) if unit.network_pickup_point_id else f'ID:{ppid}',
                    'orders': 0,
                    'issued': 0,
                    'returned': 0,
                }
            if unit.issued_at and start_date <= _local_date(unit.issued_at) <= end_date:
                pickup_orders[ppid]['issued'] += 1
            if unit.return_received_at and start_date <= _local_date(unit.return_received_at) <= end_date:
                pickup_orders[ppid]['returned'] += 1

        # Дополняем названия для ПВЗ, встретившихся только в units
        missing_ppids = [ppid for ppid in pickup_orders if pickup_orders[ppid]['name'].startswith('ID:')]
        if missing_ppids:
            pp_map = dict(PickupPoint.objects.filter(pk__in=missing_ppids).values_list('pk', 'name'))
            for ppid in missing_ppids:
                if ppid in pp_map:
                    pickup_orders[ppid]['name'] = pp_map[ppid]

        row = 4
        for ppid in sorted(pickup_orders, key=lambda k: pickup_orders[k]['name']):
            data = pickup_orders[ppid]
            sheet.cell(row=row, column=1, value=data['name'])
            sheet.cell(row=row, column=2, value=data['orders'])
            sheet.cell(row=row, column=3, value=data['issued'])
            sheet.cell(row=row, column=4, value=data['returned'])
            row += 1

        sheet.column_dimensions['A'].width = 32
        sheet.column_dimensions['B'].width = 14
        sheet.column_dimensions['C'].width = 14
        sheet.column_dimensions['D'].width = 14

        sheet.freeze_panes = 'A4'
        sheet.auto_filter.ref = sheet.dimensions

    # ======================== Sheet: По типам ПВЗ ========================

    def _fill_point_type_sheet(self, sheet, orders: list[Order], units: list[FulfillmentUnit], start_date, end_date):
        """Заполняет таблицу по типам партнёрских ПВЗ"""
        self._write_title(sheet, 'A1', 'Статистика по типам ПВЗ')
        sheet.append([])
        headers = ['Тип ПВЗ', 'ПВЗ', 'Заказов', 'Выдано', 'В доставке', 'Возвратов']
        for col_idx, header in enumerate(headers, start=1):
            sheet.cell(row=3, column=col_idx, value=header)
        self._style_header_row(sheet, 3, max_column=len(headers))

        # Собираем данные: pp_id → {type_name, pp_name, orders, issued, in_delivery, returned}
        pp_data: dict[int, dict] = {}
        pp_ids = set()
        for order in orders:
            if order.network_pickup_point_id:
                pp_ids.add(order.network_pickup_point_id)
        for unit in units:
            if unit.network_pickup_point_id:
                pp_ids.add(unit.network_pickup_point_id)

        if pp_ids:
            pp_map = {
                pp.pk: {'name': pp.name, 'type_name': str(pp.point_type) if pp.point_type_id else '—'}
                for pp in PickupPoint.objects.filter(pk__in=pp_ids).select_related('point_type')
            }
            for ppid in pp_ids:
                info = pp_map.get(ppid, {'name': f'ПВЗ #{ppid}', 'type_name': '—'})
                pp_data[ppid] = {
                    'type_name': info['type_name'],
                    'pp_name': info['name'],
                    'orders': 0,
                    'issued': 0,
                    'in_delivery': 0,
                    'returned': 0,
                }

            for order in orders:
                ppid = order.network_pickup_point_id
                if ppid and ppid in pp_data:
                    pp_data[ppid]['orders'] += 1

            for unit in units:
                ppid = unit.network_pickup_point_id
                if not ppid or ppid not in pp_data:
                    continue
                if unit.issued_at and start_date <= _local_date(unit.issued_at) <= end_date:
                    pp_data[ppid]['issued'] += 1
                elif unit.status == FulfillmentUnitStatusChoices.IN_DELIVERY:
                    pp_data[ppid]['in_delivery'] += 1
                if unit.return_received_at and start_date <= _local_date(unit.return_received_at) <= end_date:
                    pp_data[ppid]['returned'] += 1

        # Группируем по типам
        type_agg: dict[str, dict] = {}
        for data in pp_data.values():
            tn = data['type_name']
            if tn not in type_agg:
                type_agg[tn] = {'pp_count': 0, 'orders': 0, 'issued': 0, 'in_delivery': 0, 'returned': 0}
            type_agg[tn]['pp_count'] += 1
            type_agg[tn]['orders'] += data['orders']
            type_agg[tn]['issued'] += data['issued']
            type_agg[tn]['in_delivery'] += data['in_delivery']
            type_agg[tn]['returned'] += data['returned']

        row = 4
        for type_name in sorted(type_agg):
            data = type_agg[type_name]
            sheet.cell(row=row, column=1, value=type_name)
            sheet.cell(row=row, column=2, value=data['pp_count'])
            sheet.cell(row=row, column=3, value=data['orders'])
            sheet.cell(row=row, column=4, value=data['issued'])
            sheet.cell(row=row, column=5, value=data['in_delivery'])
            sheet.cell(row=row, column=6, value=data['returned'])
            row += 1

        sheet.column_dimensions['A'].width = 22
        for col in ('B', 'C', 'D', 'E', 'F'):
            sheet.column_dimensions[col].width = 14

        sheet.freeze_panes = 'A4'
        sheet.auto_filter.ref = sheet.dimensions

    # ======================== Sheet: Графики ========================

    def _fill_charts_sheet(self, sheet, orders: list[Order], units: list[FulfillmentUnit], start_date, end_date):
        """Заполняет сводный лист со всеми диаграммами"""
        self._write_title(sheet, 'A1', 'Сводные графики')

        # Данные для графиков — размещаем в отдельных блоках на этом листе
        # Блок 1: Статусы (столбцы A-C)
        status_agg: dict[str, dict] = {}
        for order in orders:
            sk = order.status
            if sk not in status_agg:
                status_agg[sk] = {'label': order.get_status_display(), 'count': 0, 'sum': 0}
            status_agg[sk]['count'] += 1
            status_agg[sk]['sum'] += order.total_snapshot or 0

        sheet.cell(row=3, column=1, value='Статус')
        sheet.cell(row=3, column=2, value='Количество')
        sheet.cell(row=3, column=3, value='Сумма')
        self._style_header_row(sheet, 3, max_column=3)
        sr = 4
        for key in sorted(status_agg):
            d = status_agg[key]
            sheet.cell(row=sr, column=1, value=d['label'])
            sheet.cell(row=sr, column=2, value=d['count'])
            sheet.cell(row=sr, column=3, value=Decimal(d['sum']))
            sheet.cell(row=sr, column=3).number_format = MONEY_FORMAT
            sr += 1
        status_end = sr - 1

        # Блок 2: По дням (столбцы E-G)
        daily_orders: dict[date, int] = {}
        daily_issued: dict[date, int] = {}
        for order in orders:
            od = _local_date(order.created_at)
            daily_orders[od] = daily_orders.get(od, 0) + 1
        for unit in units:
            if unit.issued_at and start_date <= _local_date(unit.issued_at) <= end_date:
                ud = _local_date(unit.issued_at)
                daily_issued[ud] = daily_issued.get(ud, 0) + 1

        sheet.cell(row=3, column=5, value='Дата')
        sheet.cell(row=3, column=6, value='Заказов')
        sheet.cell(row=3, column=7, value='Выдано')
        self._style_header_row(sheet, 3, min_column=5, max_column=7)
        all_dates = sorted(set(daily_orders) | set(daily_issued))
        dr = 4
        for current_date in all_dates:
            sheet.cell(row=dr, column=5, value=current_date)
            sheet.cell(row=dr, column=5).number_format = DATE_FORMAT
            sheet.cell(row=dr, column=6, value=daily_orders.get(current_date, 0))
            sheet.cell(row=dr, column=7, value=daily_issued.get(current_date, 0))
            dr += 1
        daily_end = dr - 1

        # Блок 3: По продавцам (столбцы I-J)
        seller_sum: dict[int, dict] = {}
        for order in orders:
            if order.status != OrderStatusChoices.COMPLETED:
                continue
            sid = order.seller_id
            if sid not in seller_sum:
                seller_sum[sid] = {'name': str(order.seller), 'sum': 0}
            seller_sum[sid]['sum'] += order.total_snapshot or 0

        sheet.cell(row=3, column=9, value='Продавец')
        sheet.cell(row=3, column=10, value='Сумма')
        self._style_header_row(sheet, 3, min_column=9, max_column=10)
        vr = 4
        for sid in sorted(seller_sum):
            d = seller_sum[sid]
            sheet.cell(row=vr, column=9, value=d['name'])
            sheet.cell(row=vr, column=10, value=Decimal(d['sum']))
            sheet.cell(row=vr, column=10).number_format = MONEY_FORMAT
            vr += 1
        seller_end = vr - 1

        # Ширины колонок
        for col_letter in ('A', 'E', 'I'):
            sheet.column_dimensions[col_letter].width = 24
        for col_letter in ('B', 'C', 'F', 'G', 'J'):
            sheet.column_dimensions[col_letter].width = 16

        # Круговая диаграмма: статусы
        if status_end >= 4:
            chart1 = PieChart()
            chart1.title = 'Заказы по статусам'
            chart1.add_data(Reference(sheet, min_col=2, min_row=3, max_row=status_end), titles_from_data=True)
            chart1.set_categories(Reference(sheet, min_col=1, min_row=4, max_row=status_end))
            chart1.height = 10
            chart1.width = 14
            sheet.add_chart(chart1, 'A12')

        # Линейный график: по дням
        if daily_end >= 4:
            chart2 = LineChart()
            chart2.title = 'Заказы и выдачи по дням'
            chart2.y_axis.title = 'Количество'
            chart2.x_axis.title = 'Дата'
            chart2.add_data(Reference(sheet, min_col=6, min_row=3, max_col=7, max_row=daily_end), titles_from_data=True)
            chart2.set_categories(Reference(sheet, min_col=5, min_row=4, max_row=daily_end))
            chart2.height = 10
            chart2.width = 18
            sheet.add_chart(chart2, 'E12')

        # Столбчатая диаграмма: продавцы
        if seller_end >= 4:
            chart3 = BarChart()
            chart3.title = 'Выручка по продавцам'
            chart3.y_axis.title = 'Сумма'
            chart3.add_data(Reference(sheet, min_col=10, min_row=3, max_row=seller_end), titles_from_data=True)
            chart3.set_categories(Reference(sheet, min_col=9, min_row=4, max_row=seller_end))
            chart3.height = 10
            chart3.width = 16
            sheet.add_chart(chart3, 'I12')

    # ======================== Style helpers ========================

    @staticmethod
    def _write_title(sheet, cell: str, value: str):
        sheet[cell] = value
        sheet[cell].font = TITLE_FONT

    @staticmethod
    def _style_header_row(sheet, row: int, *, max_column: int, min_column: int = 1):
        for column in range(min_column, max_column + 1):
            cell = sheet.cell(row=row, column=column)
            cell.font = HEADER_FONT
            cell.fill = HEADER_FILL
            cell.alignment = HEADER_ALIGNMENT
