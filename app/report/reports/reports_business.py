from decimal import Decimal
from datetime import date
from collections import defaultdict

from django import forms
from django.utils import timezone
from django.db.models import F, Q, Sum, Count
from django.db.models.functions import TruncDate, TruncWeek, TruncMonth

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.styles import Font, Alignment, PatternFill

from core.models import User, FavoriteItem
from order.models import Order, OrderItem, OrderStatusChoices, OrderItemStatusChoices
from pickup.models import PickupPoint, PickupServiceCharge, PickupServiceChargeStatusChoices
from seller.models import Seller
from catalog.models import Product, Category
from payment.models import OrderPayment, PaymentStatusChoices
from report.wrapper import ReportWrapper, ReportParameter
from report.registry import register_report
from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices


HEADER_FILL = PatternFill(start_color='1F4E78', end_color='1F4E78', fill_type='solid')
HEADER_FONT = Font(color='FFFFFF', bold=True)
HEADER_ALIGNMENT = Alignment(horizontal='center')
TITLE_FONT = Font(size=16, bold=True)
MONEY_FORMAT = '#,##0.00 ₽'
DATE_FORMAT = 'DD.MM.YYYY'
PCT_FORMAT = '0.00%'


def _seller_choices():
    sellers = [(str(s.pk), s.name) for s in Seller.objects.only('pk', 'name').order_by('name').iterator()]
    return [('all', 'Все продавцы'), *sellers]


def _category_choices():
    categories = [(str(c.pk), str(c)) for c in Category.objects.only('pk', 'name').order_by('name').iterator()]
    return [('all', 'Все категории'), *categories]


def _pickup_point_choices():
    points = [
        (str(p.pk), str(p))
        for p in PickupPoint.objects.filter(is_active=True).only('pk', 'name', 'address').order_by('name').iterator()
    ]
    return [('all', 'Все ПВЗ'), *points]


def _tz_naive(dt):
    if dt is None:
        return None
    if hasattr(dt, 'tzinfo') and dt.tzinfo is not None:
        return timezone.localtime(dt).replace(tzinfo=None)
    return dt


def _write_title(sheet, cell, value):
    sheet[cell] = value
    sheet[cell].font = TITLE_FONT


def _style_header_row(sheet, row, *, max_column, min_column=1):
    for column in range(min_column, max_column + 1):
        cell = sheet.cell(row=row, column=column)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = HEADER_ALIGNMENT


def _apply_date_filter(queryset, *, start_date, end_date, date_field='created_at'):
    return queryset.filter(**{f'{date_field}__date__gte': start_date, f'{date_field}__date__lte': end_date})


def _add_line_chart(sheet, title, y_title, categories_ref, data_refs, anchor, height=10, width=18):
    """Добавляет линейный график на лист"""
    chart = LineChart()
    chart.title = title
    chart.y_axis.title = y_title
    chart.height = height
    chart.width = width
    for col, label in data_refs:
        chart.add_data(Reference(sheet, min_col=col, min_row=1, max_row=sheet.max_row), titles_from_data=True)
        chart.series[-1].name = label
    chart.set_categories(categories_ref)
    sheet.add_chart(chart, anchor)


def _add_bar_chart(sheet, title, y_title, categories_ref, data_refs, anchor, height=10, width=18):
    """Добавляет столбчатый график"""
    chart = BarChart()
    chart.title = title
    chart.y_axis.title = y_title
    chart.height = height
    chart.width = width
    for col, label in data_refs:
        chart.add_data(Reference(sheet, min_col=col, min_row=1, max_row=sheet.max_row), titles_from_data=True)
        chart.series[-1].name = label
    chart.set_categories(categories_ref)
    sheet.add_chart(chart, anchor)


# ═══════════════════════════════════════════════════════════════════════════════
# RevenueReport
# ═══════════════════════════════════════════════════════════════════════════════


@register_report
class RevenueReport(ReportWrapper):
    """Выручка, средний чек и выплаты ПВЗ"""

    permission_required = 'report.add_report'
    input_parameters = (
        ReportParameter(
            name='seller',
            field_class=forms.ChoiceField,
            label='Продавец',
            initial='all',
            choices=_seller_choices,
        ),
        ReportParameter(
            name='group_by',
            field_class=forms.ChoiceField,
            label='Группировка',
            initial='day',
            choices=(('day', 'По дням'), ('week', 'По неделям'), ('month', 'По месяцам')),
        ),
    )

    def build_workbook(self, *, requested_by, start_date: date, end_date: date, seller: str, group_by: str):
        workbook = Workbook()

        truncation = {'day': TruncDate, 'week': TruncWeek, 'month': TruncMonth}[group_by]
        payments = OrderPayment.objects.filter(
            status__in=(PaymentStatusChoices.PAID, PaymentStatusChoices.PARTIALLY_REFUNDED),
            paid_at__date__gte=start_date,
            paid_at__date__lte=end_date,
        )
        payments = self.scope_sellers(payments, seller, field='order__seller_id')
        grouped_payments = (
            payments.annotate(period=truncation('paid_at'))
            .values('period')
            .annotate(
                revenue=Sum(F('paid_amount') - F('refunded_amount')),
                orders_count=Count('order_id', distinct=True),
            )
            .order_by('period')
        )
        payments_by_period = {
            row['period']: (Decimal(row['revenue'] or 0), row['orders_count']) for row in grouped_payments
        }
        total_orders = payments.values('order_id').distinct().count()

        charges_qs = PickupServiceCharge.objects.filter(
            status=PickupServiceChargeStatusChoices.ACCRUED,
            calculated_at__date__gte=start_date,
            calculated_at__date__lte=end_date,
        )
        charges_qs = self.scope_sellers(charges_qs, seller)
        grouped_charges = (
            charges_qs.annotate(period=truncation('calculated_at'))
            .values('period')
            .annotate(total=Sum('amount'))
            .order_by('period')
        )
        charges_by_period = {row['period']: Decimal(row['total'] or 0) for row in grouped_charges}
        rows = [
            (period, *payments_by_period.get(period, (Decimal(0), 0)))
            for period in sorted(set(payments_by_period) | set(charges_by_period))
        ]
        total_revenue = sum(row[1] for row in rows)
        total_charges = sum(charges_by_period.values())
        revenue_after_pickup = total_revenue - total_charges

        # Сводка
        ws = workbook.active
        ws.title = 'Сводка'
        _write_title(ws, 'A1', 'Выручка и выплаты')
        ws.append([])
        ws.append(['Период', f'{start_date:%d.%m.%Y} – {end_date:%d.%m.%Y}'])
        ws.append(['Заказов', total_orders])
        ws.append(['Выручка', total_revenue])
        ws.append(['Средний чек', total_revenue / total_orders if total_orders else Decimal(0)])
        ws.append(['Выплаты ПВЗ', total_charges])
        ws.append(['Выручка после выплат ПВЗ', revenue_after_pickup])
        ws.column_dimensions['A'].width = 24
        ws.column_dimensions['B'].width = 20
        for row in range(3, 10):
            col_b = ws.cell(row=row, column=2)
            if row == 4:
                col_b.number_format = '#,##0'
            else:
                col_b.number_format = MONEY_FORMAT

        group_labels = {'day': 'По дням', 'week': 'По неделям', 'month': 'По месяцам'}
        ws2 = workbook.create_sheet(group_labels[group_by])
        ws2.append(['Период', 'Выручка', 'Заказов', 'Средний чек', 'Выплаты ПВЗ', 'После выплат ПВЗ'])
        _style_header_row(ws2, 1, max_column=6)
        for period, revenue, count in rows:
            charge = charges_by_period.get(period, Decimal(0))
            ws2.append(
                [_tz_naive(period), revenue, count, revenue / count if count else Decimal(0), charge, revenue - charge]
            )
        for col in ('B', 'D', 'E', 'F'):
            for cell in ws2[col][1:]:
                cell.number_format = MONEY_FORMAT
        for cell in ws2['A'][1:]:
            cell.number_format = DATE_FORMAT
        for col, w in {'A': 14, 'B': 16, 'C': 12, 'D': 16, 'E': 16, 'F': 16}.items():
            ws2.column_dimensions[col].width = w
        ws2.freeze_panes = 'A2'
        ws2.auto_filter.ref = ws2.dimensions

        if len(rows) > 1:
            max_row = ws2.max_row
            cat_ref = Reference(ws2, min_col=1, min_row=2, max_row=max_row)
            _add_line_chart(
                ws2, 'Выручка и выплаты ПВЗ', '₽', cat_ref, [(2, 'Выручка'), (6, 'После ПВЗ')], 'H2', height=9, width=20
            )
            _add_bar_chart(ws2, 'Заказов по дням', 'Шт.', cat_ref, [(3, 'Заказов')], 'H18', height=9, width=20)

        return workbook


# ═══════════════════════════════════════════════════════════════════════════════
# UserReport
# ═══════════════════════════════════════════════════════════════════════════════


@register_report
class UserReport(ReportWrapper):
    """Регистрации и активность пользователей"""

    permission_required = ('report.add_report', 'core.view_user')

    def build_workbook(self, *, requested_by, start_date: date, end_date: date):
        workbook = Workbook()

        registrations = (
            User.objects.filter(date_joined__date__gte=start_date, date_joined__date__lte=end_date)
            .annotate(day=TruncDate('date_joined'))
            .values('day')
            .annotate(count=Count('id'))
            .order_by('day')
        )
        active_users = (
            User.objects.filter(last_activity__date__gte=start_date, last_activity__date__lte=end_date)
            .annotate(day=TruncDate('last_activity'))
            .values('day')
            .annotate(count=Count('id'))
            .order_by('day')
        )

        total_users = User.objects.filter(date_joined__date__lte=end_date).count()
        reg_in_period = sum(r['count'] for r in registrations)
        active_in_period = User.objects.filter(
            last_activity__date__gte=start_date, last_activity__date__lte=end_date
        ).count()

        ws = workbook.active
        ws.title = 'Сводка'
        _write_title(ws, 'A1', 'Пользователи')
        ws.append([])
        ws.append(['Период', f'{start_date:%d.%m.%Y} – {end_date:%d.%m.%Y}'])
        ws.append(['Всего пользователей', total_users])
        ws.append(['Новых за период', reg_in_period])
        ws.append(['Активных за период', active_in_period])
        ws.column_dimensions['A'].width = 28
        ws.column_dimensions['B'].width = 16

        geo = (
            User.objects.filter(date_joined__date__lte=end_date)
            .values(city_name=F('city__name'))
            .annotate(count=Count('id'))
            .order_by('-count')
        )
        ws.append([])
        ws.append(['Город', 'Пользователей'])
        _style_header_row(ws, 9, max_column=2)
        for offset, g in enumerate(geo, start=1):
            ws.cell(row=9 + offset, column=1, value=g['city_name'] or 'Не указан')
            ws.cell(row=9 + offset, column=2, value=g['count'])

        # Регистрации по дням
        ws2 = workbook.create_sheet('Регистрации')
        ws2.append(['Дата', 'Новых пользователей'])
        _style_header_row(ws2, 1, max_column=2)
        for r in registrations:
            ws2.append([r['day'], r['count']])
        ws2.column_dimensions['A'].width = 14
        ws2.column_dimensions['B'].width = 22

        # Истории всех сессий нет: честно показываем snapshot последней активности
        ws3 = workbook.create_sheet('Последняя активность')
        ws3.append(['Дата', 'Пользователей с последней активностью'])
        _style_header_row(ws3, 1, max_column=2)
        for r in active_users:
            ws3.append([r['day'], r['count']])
        ws3.column_dimensions['A'].width = 14
        ws3.column_dimensions['B'].width = 24

        # Совмещённый лист + график
        reg_map = {r['day']: r['count'] for r in registrations}
        act_map = {r['day']: r['count'] for r in active_users}
        all_days = sorted(set(reg_map) | set(act_map))
        ws4 = workbook.create_sheet('Совмещённый')
        ws4.append(['Дата', 'Регистраций', 'Последняя активность'])
        _style_header_row(ws4, 1, max_column=3)
        for d in all_days:
            ws4.append([d, reg_map.get(d, 0), act_map.get(d, 0)])
        ws4.column_dimensions['A'].width = 14
        ws4.column_dimensions['B'].width = 16
        ws4.column_dimensions['C'].width = 16

        if all_days:
            max_row = ws4.max_row
            cat_ref = Reference(ws4, min_col=1, min_row=2, max_row=max_row)
            _add_line_chart(
                ws4,
                'Регистрации и последняя активность',
                'Пользователей',
                cat_ref,
                [(2, 'Регистраций'), (3, 'Последняя активность')],
                'E2',
            )

        return workbook


# ═══════════════════════════════════════════════════════════════════════════════
# ProductReport
# ═══════════════════════════════════════════════════════════════════════════════


@register_report
class ProductReport(ReportWrapper):
    """Топ продаж и неликвидные товары"""

    permission_required = 'report.add_report'
    input_parameters = (
        ReportParameter(
            name='seller',
            field_class=forms.ChoiceField,
            label='Продавец',
            initial='all',
            choices=_seller_choices,
        ),
        ReportParameter(
            name='category',
            field_class=forms.ChoiceField,
            label='Категория',
            initial='all',
            choices=_category_choices,
        ),
        ReportParameter(
            name='top_limit',
            field_class=forms.IntegerField,
            label='Топ N товаров',
            initial=50,
            field_kwargs={'min_value': 1, 'max_value': 1000},
        ),
    )

    def build_workbook(  # noqa: C901
        self, *, requested_by, start_date: date, end_date: date, seller: str, category: str, top_limit: int
    ):
        workbook = Workbook()

        items = OrderItem.objects.filter(
            status=OrderItemStatusChoices.CONFIRMED,
            order__status=OrderStatusChoices.COMPLETED,
            order__created_at__date__gte=start_date,
            order__created_at__date__lte=end_date,
        )
        items = self.scope_sellers(items, seller)
        if category != 'all':
            items = items.filter(product__category_id=int(category))

        revenue_expression = (F('retail_price_snapshot') - F('discount_snapshot')) * F('quantity')
        totals = items.aggregate(qty=Sum('quantity'), revenue=Sum(revenue_expression))
        top_products = list(
            items.values(
                'product_id',
                product_name=F('product__name'),
                product_sku=F('product__sku'),
                brand_name=F('product__brand__name'),
                category_name=F('product__category__name'),
            )
            .annotate(qty=Sum('quantity'), revenue=Sum(revenue_expression))
            .order_by('-revenue')[:top_limit]
        )
        top_brands = (
            items.values(brand_name=F('product__brand__name'))
            .annotate(qty=Sum('quantity'), revenue=Sum(revenue_expression))
            .order_by('-revenue')
        )
        top_categories = (
            items.values(category_name=F('product__category__name'))
            .annotate(qty=Sum('quantity'), revenue=Sum(revenue_expression))
            .order_by('-revenue')
        )

        ws = workbook.active
        ws.title = 'Сводка'
        _write_title(ws, 'A1', 'Товары: топ продаж')
        ws.append([])
        ws.append(['Период', f'{start_date:%d.%m.%Y} – {end_date:%d.%m.%Y}'])
        ws.append(['Всего продано единиц', totals['qty'] or 0])
        ws.append(['Всего выручка', Decimal(totals['revenue'] or 0)])
        ws.column_dimensions['A'].width = 28
        ws.column_dimensions['B'].width = 20

        ws2 = workbook.create_sheet('Топ товаров')
        ws2.append(['Артикул', 'Товар', 'Бренд', 'Категория', 'Продано', 'Выручка'])
        _style_header_row(ws2, 1, max_column=6)
        for p in top_products:
            ws2.append(
                [
                    p['product_sku'] or '',
                    p['product_name'],
                    p['brand_name'] or '',
                    p['category_name'] or '',
                    p['qty'],
                    Decimal(p['revenue'] or 0),
                ]
            )
        for cell in ws2['F'][1:]:
            cell.number_format = MONEY_FORMAT
        for col, w in {'A': 20, 'B': 36, 'C': 20, 'D': 24, 'E': 12, 'F': 18}.items():
            ws2.column_dimensions[col].width = w
        ws2.freeze_panes = 'A2'
        ws2.auto_filter.ref = ws2.dimensions

        if top_products:
            max_row = ws2.max_row
            _add_bar_chart(
                ws2,
                'Топ товаров по выручке',
                '₽',
                Reference(ws2, min_col=2, min_row=2, max_row=min(max_row, 21)),
                [(6, 'Выручка')],
                'H2',
            )

        ws3 = workbook.create_sheet('По брендам')
        ws3.append(['Бренд', 'Продано', 'Выручка'])
        _style_header_row(ws3, 1, max_column=3)
        for b in top_brands:
            ws3.append([b['brand_name'] or 'Без бренда', b['qty'], Decimal(b['revenue'] or 0)])
        for cell in ws3['C'][1:]:
            cell.number_format = MONEY_FORMAT
        for col, w in {'A': 24, 'B': 12, 'C': 18}.items():
            ws3.column_dimensions[col].width = w
        ws3.freeze_panes = 'A2'
        if top_brands:
            _add_bar_chart(
                ws3,
                'Выручка по брендам',
                '₽',
                Reference(ws3, min_col=1, min_row=2, max_row=min(ws3.max_row, 21)),
                [(3, 'Выручка')],
                'E2',
            )

        ws4 = workbook.create_sheet('По категориям')
        ws4.append(['Категория', 'Продано', 'Выручка'])
        _style_header_row(ws4, 1, max_column=3)
        for c in top_categories:
            ws4.append([c['category_name'] or 'Без категории', c['qty'], Decimal(c['revenue'] or 0)])
        for cell in ws4['C'][1:]:
            cell.number_format = MONEY_FORMAT
        for col, w in {'A': 28, 'B': 12, 'C': 18}.items():
            ws4.column_dimensions[col].width = w
        ws4.freeze_panes = 'A2'
        if top_categories:
            _add_bar_chart(
                ws4,
                'Выручка по категориям',
                '₽',
                Reference(ws4, min_col=1, min_row=2, max_row=min(ws4.max_row, 21)),
                [(3, 'Выручка')],
                'E2',
            )

        sold_product_ids = set(items.values_list('product_id', flat=True).distinct())
        dead_products = Product.objects.filter(is_active=True).exclude(id__in=sold_product_ids)
        dead_products = self.scope_sellers(dead_products, seller)
        if category != 'all':
            dead_products = dead_products.filter(category_id=int(category))
        dead_products = dead_products.select_related('brand', 'category', 'seller')[:top_limit]

        ws5 = workbook.create_sheet('Без продаж')
        ws5.append(['Артикул', 'Товар', 'Бренд', 'Категория', 'Продавец'])
        _style_header_row(ws5, 1, max_column=5)
        for p in dead_products:
            ws5.append(
                [
                    p.sku or '',
                    str(p),
                    str(p.brand) if p.brand_id else '',
                    str(p.category) if p.category_id else '',
                    str(p.seller),
                ]
            )
        for col, w in {'A': 20, 'B': 36, 'C': 20, 'D': 24, 'E': 20}.items():
            ws5.column_dimensions[col].width = w
        ws5.freeze_panes = 'A2'
        ws5.auto_filter.ref = ws5.dimensions

        return workbook


# ═══════════════════════════════════════════════════════════════════════════════
# RetentionReport
# ═══════════════════════════════════════════════════════════════════════════════


@register_report
class RetentionReport(ReportWrapper):
    """Когортный анализ удержания пользователей"""

    permission_required = ('report.add_report', 'core.view_user')
    input_parameters = (
        ReportParameter(
            name='cohorts',
            field_class=forms.IntegerField,
            label='Число когорт (месяцев)',
            initial=6,
            field_kwargs={'min_value': 1, 'max_value': 24},
        ),
    )

    def build_workbook(self, *, requested_by, start_date: date, end_date: date, cohorts: int):
        workbook = Workbook()

        cohort_starts = []
        cursor = start_date.replace(day=1)
        for _ in range(cohorts):
            next_month = (cursor.month % 12) + 1
            next_year = cursor.year + (1 if cursor.month == 12 else 0)
            cohort_starts.append((cursor, date(next_year, next_month, 1)))
            cursor = date(next_year, next_month, 1)
        cohort_starts = [period for period in cohort_starts if period[0] <= end_date]

        ws = workbook.active
        ws.title = 'Retention'
        headers = ['Когорта', 'Пользователей']
        headers.extend(f'Месяц {m}' for m in range(cohorts))
        ws.append(headers)
        _style_header_row(ws, 1, max_column=len(headers))

        for _idx, (cohort_start, cohort_end) in enumerate(cohort_starts):
            cohort_users = User.objects.filter(
                date_joined__date__gte=cohort_start.replace(day=1),
                date_joined__date__lt=cohort_end,
                date_joined__date__lte=end_date,
            ).values_list('id', flat=True)
            user_ids = list(cohort_users)
            total = len(user_ids)
            if total == 0:
                row = [f'{cohort_start:%m.%Y}', 0] + ['-'] * cohorts
                ws.append(row)
                continue

            row = [f'{cohort_start:%m.%Y}', total]
            for m in range(cohorts):
                month_start = date(cohort_start.year, cohort_start.month, 1)
                m_year = month_start.year + (month_start.month + m - 1) // 12
                m_month = ((month_start.month + m - 1) % 12) + 1
                period_start = date(m_year, m_month, 1)
                period_end = date(m_year + (1 if m_month == 12 else 0), (m_month % 12) + 1, 1)
                if period_end > end_date + date.resolution:
                    row.append('-')
                    continue
                active = (
                    Order.objects.filter(
                        customer_id__in=user_ids,
                        status=OrderStatusChoices.COMPLETED,
                        created_at__date__gte=period_start,
                        created_at__date__lt=period_end,
                    )
                    .values('customer_id')
                    .distinct()
                    .count()
                )
                row.append(active / total if total else 0)
            ws.append(row)

        ws.column_dimensions['A'].width = 14
        ws.column_dimensions['B'].width = 16
        for col_idx in range(3, 3 + cohorts):
            col_letter = (
                chr(64 + col_idx) if col_idx <= 26 else chr(64 + (col_idx - 1) // 26) + chr(65 + (col_idx - 1) % 26)
            )
            ws.column_dimensions[col_letter].width = 14
            for row in range(2, 2 + cohorts):
                ws.cell(row=row, column=col_idx).number_format = PCT_FORMAT
        ws.freeze_panes = 'C2'

        # График retention по когортам
        if ws.max_row > 1 and cohorts > 0:
            chart = LineChart()
            chart.title = 'Удержание по когортам'
            chart.y_axis.title = '%'
            chart.height = 10
            chart.width = 22
            for row_idx in range(2, ws.max_row + 1):
                values = Reference(ws, min_col=3, max_col=2 + cohorts, min_row=row_idx, max_row=row_idx)
                chart.add_data(values, from_rows=True)
                chart.series[-1].name = str(ws.cell(row=row_idx, column=1).value)
            chart.set_categories(Reference(ws, min_col=3, max_col=2 + cohorts, min_row=1, max_row=1))
            last_col_letter = chr(64 + 2 + cohorts) if 2 + cohorts <= 26 else 'Z'
            ws.add_chart(chart, f'{last_col_letter}2')

        return workbook


# ═══════════════════════════════════════════════════════════════════════════════
# SellerReport
# ═══════════════════════════════════════════════════════════════════════════════


@register_report
class SellerReport(ReportWrapper):
    """Сравнение продавцов"""

    permission_required = 'report.add_report'

    def build_workbook(self, *, requested_by, start_date: date, end_date: date):
        workbook = Workbook()

        sellers = self.scope_sellers(Seller.objects.filter(is_active=True), field='pk').only('pk', 'name')

        ws = workbook.active
        ws.title = 'Продавцы'
        ws.append(
            ['Продавец', 'Заказов', 'Выручка', 'Средний чек', 'Отменено', '% отмен', 'Позиций', 'Среднее позиций']
        )
        _style_header_row(ws, 1, max_column=8)

        for s in sellers:
            orders = Order.objects.filter(
                seller=s,
                created_at__date__gte=start_date,
                created_at__date__lte=end_date,
            )
            total = orders.count()
            cancelled = orders.filter(status=OrderStatusChoices.CANCELED).count()
            successful_orders = orders.filter(status=OrderStatusChoices.COMPLETED)
            successful = successful_orders.count()
            revenue = successful_orders.aggregate(s=Sum('total_snapshot'))['s'] or 0
            items_qs = OrderItem.objects.filter(
                seller=s,
                order__created_at__date__gte=start_date,
                order__created_at__date__lte=end_date,
                order__status=OrderStatusChoices.COMPLETED,
                status=OrderItemStatusChoices.CONFIRMED,
            )
            total_items = items_qs.aggregate(s=Sum('quantity'))['s'] or 0
            ws.append(
                [
                    s.name,
                    total,
                    Decimal(revenue),
                    Decimal(revenue) / successful if successful else Decimal(0),
                    cancelled,
                    cancelled / total if total else Decimal(0),
                    total_items,
                    round(total_items / successful, 1) if successful else Decimal(0),
                ]
            )

        for col, fmt in {'C': MONEY_FORMAT, 'D': MONEY_FORMAT, 'F': PCT_FORMAT}.items():
            for cell in ws[col][1:]:
                cell.number_format = fmt
        for col, w in {'A': 28, 'B': 12, 'C': 18, 'D': 18, 'E': 12, 'F': 12, 'G': 12, 'H': 16}.items():
            ws.column_dimensions[col].width = w
        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = ws.dimensions

        if sellers.count() > 1:
            max_row = ws.max_row
            cat_ref = Reference(ws, min_col=1, min_row=2, max_row=max_row)
            _add_bar_chart(ws, 'Выручка по продавцам', '₽', cat_ref, [(3, 'Выручка')], 'J2')
            _add_bar_chart(ws, 'Заказов по продавцам', 'Шт.', cat_ref, [(2, 'Заказов')], 'J18')
            _add_bar_chart(ws, '% отмен по продавцам', '%', cat_ref, [(6, '% отмен')], 'Z2')
            _add_bar_chart(ws, 'Средний чек по продавцам', '₽', cat_ref, [(4, 'Средний чек')], 'Z18')

        return workbook


# ═══════════════════════════════════════════════════════════════════════════════
# FunnelReport
# ═══════════════════════════════════════════════════════════════════════════════


@register_report
class FunnelReport(ReportWrapper):
    """Воронка заказов: создание → подтверждение → завершение"""

    permission_required = 'report.add_report'
    input_parameters = (
        ReportParameter(
            name='seller',
            field_class=forms.ChoiceField,
            label='Продавец',
            initial='all',
            choices=_seller_choices,
        ),
    )

    def build_workbook(self, *, requested_by, start_date: date, end_date: date, seller: str):
        workbook = Workbook()

        orders_base = Order.objects.filter(created_at__date__gte=start_date, created_at__date__lte=end_date)
        orders_base = self.scope_sellers(orders_base, seller)
        total_orders = orders_base.count()
        confirmed_orders = orders_base.exclude(status__in=(OrderStatusChoices.NEW, OrderStatusChoices.CANCELED)).count()
        completed_orders = orders_base.filter(status=OrderStatusChoices.COMPLETED).count()

        ws = workbook.active
        ws.title = 'Воронка'
        _write_title(ws, 'A1', 'Воронка заказов')
        ws.append([])
        funnel_rows = [
            ('Создано заказов', total_orders, None),
            ('Подтверждено заказов', confirmed_orders, confirmed_orders / total_orders if total_orders else 0),
            ('Завершено заказов', completed_orders, completed_orders / confirmed_orders if confirmed_orders else 0),
        ]
        ws.append(['Этап', 'Количество', 'Конверсия'])
        _style_header_row(ws, 4, max_column=3)
        for offset, (label, value, rate) in enumerate(funnel_rows, start=1):
            ws.cell(row=4 + offset, column=1, value=label)
            ws.cell(row=4 + offset, column=2, value=value)
            if rate is not None:
                ws.cell(row=4 + offset, column=3, value=rate)
                ws.cell(row=4 + offset, column=3).number_format = PCT_FORMAT
        ws.column_dimensions['A'].width = 32
        ws.column_dimensions['B'].width = 18
        ws.column_dimensions['C'].width = 14

        # По дням недели
        days_map = {1: 'Пн', 2: 'Вт', 3: 'Ср', 4: 'Чт', 5: 'Пт', 6: 'Сб', 7: 'Вс'}
        orders_by_dow = (
            orders_base.annotate(dow=F('created_at__iso_week_day'))
            .values('dow')
            .annotate(count=Count('id'))
            .order_by('dow')
        )
        ws2 = workbook.create_sheet('По дням недели')
        ws2.append(['День недели', 'Заказов'])
        _style_header_row(ws2, 1, max_column=2)
        for row_data in orders_by_dow:
            ws2.append([days_map.get(row_data['dow'], str(row_data['dow'])), row_data['count']])
        ws2.column_dimensions['A'].width = 16
        ws2.column_dimensions['B'].width = 14

        # По дням (датам)
        orders_daily = (
            orders_base.annotate(day=TruncDate('created_at')).values('day').annotate(count=Count('id')).order_by('day')
        )
        ws3 = workbook.create_sheet('По дням')
        ws3.append(['Дата', 'Заказов'])
        _style_header_row(ws3, 1, max_column=2)
        for r in orders_daily:
            ws3.append([r['day'], r['count']])
        ws3.column_dimensions['A'].width = 14
        ws3.column_dimensions['B'].width = 14
        if orders_daily:
            max_row = ws3.max_row
            _add_line_chart(
                ws3,
                'Заказов по дням',
                'Шт.',
                Reference(ws3, min_col=1, min_row=2, max_row=max_row),
                [(2, 'Заказов')],
                'D2',
                height=9,
                width=18,
            )

        return workbook


# ═══════════════════════════════════════════════════════════════════════════════
# PickupPointLoadReport
# ═══════════════════════════════════════════════════════════════════════════════


@register_report
class PickupPointLoadReport(ReportWrapper):
    """Загрузка и эффективность ПВЗ"""

    permission_required = 'report.add_report'
    input_parameters = (
        ReportParameter(
            name='pickup_point',
            field_class=forms.ChoiceField,
            label='Сетевой ПВЗ',
            initial='all',
            choices=_pickup_point_choices,
        ),
    )

    def build_workbook(self, *, requested_by, start_date: date, end_date: date, pickup_point: str):
        workbook = Workbook()

        units = self.scope_pickup_points(
            FulfillmentUnit.objects.filter(network_pickup_point__isnull=False),
            pickup_point,
            field='network_pickup_point_id',
        )

        points_data = (
            units.values('network_pickup_point_id', point_name=F('network_pickup_point__name'))
            .annotate(
                received=Count('id', filter=Q(received_at__date__gte=start_date, received_at__date__lte=end_date)),
                issued=Count('id', filter=Q(issued_at__date__gte=start_date, issued_at__date__lte=end_date)),
                refused=Count('id', filter=Q(refused_at__date__gte=start_date, refused_at__date__lte=end_date)),
                returned=Count(
                    'id', filter=Q(return_received_at__date__gte=start_date, return_received_at__date__lte=end_date)
                ),
                ready=Count('id', filter=Q(status=FulfillmentUnitStatusChoices.DELIVERED)),
            )
            .order_by('-received')
        )

        charges = self.scope_pickup_points(
            PickupServiceCharge.objects.filter(
                status=PickupServiceChargeStatusChoices.ACCRUED,
                calculated_at__date__gte=start_date,
                calculated_at__date__lte=end_date,
            ),
            pickup_point,
        )
        income_by_point = {
            row['pickup_point_id']: Decimal(row['total'] or 0)
            for row in charges.values('pickup_point_id').annotate(total=Sum('amount'))
        }

        ws = workbook.active
        ws.title = 'ПВЗ'
        ws.append(
            ['ПВЗ', 'Принято', 'Текущая очередь', 'Выдано', 'Отказов', 'Возвратов', 'Выдано / принято', 'Начислено']
        )
        _style_header_row(ws, 1, max_column=8)

        for p in points_data:
            name = p['point_name'] or 'Без ПВЗ'
            received = p['received']
            ws.append(
                [
                    name,
                    received,
                    p['ready'],
                    p['issued'],
                    p['refused'],
                    p['returned'],
                    p['issued'] / received if received else 0,
                    income_by_point.get(p['network_pickup_point_id'], Decimal(0)),
                ]
            )

        for cell in ws['G'][1:]:
            cell.number_format = PCT_FORMAT
        for cell in ws['H'][1:]:
            cell.number_format = MONEY_FORMAT
        for col, w in {'A': 28, 'B': 16, 'C': 14, 'D': 12, 'E': 16, 'F': 14, 'G': 12, 'H': 18}.items():
            ws.column_dimensions[col].width = w
        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = ws.dimensions

        if points_data:
            max_row = ws.max_row
            cat_ref = Reference(ws, min_col=1, min_row=2, max_row=max_row)
            _add_bar_chart(
                ws,
                'Операции ПВЗ (единиц)',
                'Шт.',
                cat_ref,
                [(2, 'Принято'), (3, 'Очередь'), (4, 'Выдано')],
                'J2',
                height=10,
                width=22,
            )
            _add_bar_chart(ws, 'Начисления ПВЗ', '₽', cat_ref, [(8, 'Начислено')], 'J18', height=10, width=22)

        return workbook


# ═══════════════════════════════════════════════════════════════════════════════
# ReturnsReport
# ═══════════════════════════════════════════════════════════════════════════════


@register_report
class ReturnsReport(ReportWrapper):
    """Возвраты и причины отказов"""

    permission_required = 'report.add_report'
    input_parameters = (
        ReportParameter(
            name='seller',
            field_class=forms.ChoiceField,
            label='Продавец',
            initial='all',
            choices=_seller_choices,
        ),
    )

    def build_workbook(self, *, requested_by, start_date: date, end_date: date, seller: str):
        workbook = Workbook()

        items = OrderItem.objects.filter(
            status=OrderItemStatusChoices.REJECTED,
            updated_at__date__gte=start_date,
            updated_at__date__lte=end_date,
        )
        items = self.scope_sellers(items, seller)
        reject_reasons = items.values('reject_reason').annotate(count=Count('id')).order_by('-count')

        units = self.scope_sellers(FulfillmentUnit.objects.all(), seller)
        problems = units.filter(received_at__date__gte=start_date, received_at__date__lte=end_date).exclude(
            problem_reason=''
        )
        problem_reasons = problems.values('problem_reason').annotate(count=Count('id')).order_by('-count')

        refusal_reasons = (
            units.filter(refused_at__date__gte=start_date, refused_at__date__lte=end_date)
            .values('customer_refusal_reason')
            .annotate(count=Count('id'))
            .order_by('-count')
        )
        returns = units.filter(return_received_at__date__gte=start_date, return_received_at__date__lte=end_date)
        returns_by_seller = returns.values(seller_name=F('seller__name')).annotate(count=Count('id')).order_by('-count')

        ws = workbook.active
        ws.title = 'Сводка'
        _write_title(ws, 'A1', 'Возвраты и отказы')
        ws.append([])
        ws.append(['Период', f'{start_date:%d.%m.%Y} – {end_date:%d.%m.%Y}'])
        ws.append(['Отклонено позиций', sum(r['count'] for r in reject_reasons)])
        ws.append(['Единиц с проблемами', sum(r['count'] for r in problem_reasons)])
        ws.append(['Отказов клиентов', sum(r['count'] for r in refusal_reasons)])
        ws.append(['Возвратов от клиентов', returns.count()])
        ws.column_dimensions['A'].width = 28
        ws.column_dimensions['B'].width = 16

        ws2 = workbook.create_sheet('Отказы позиций')
        ws2.append(['Причина', 'Количество'])
        _style_header_row(ws2, 1, max_column=2)
        for r in reject_reasons:
            ws2.append([r['reject_reason'] or 'Не указана', r['count']])
        ws2.column_dimensions['A'].width = 48
        ws2.column_dimensions['B'].width = 16

        ws3 = workbook.create_sheet('Проблемы единиц')
        ws3.append(['Причина', 'Количество'])
        _style_header_row(ws3, 1, max_column=2)
        for r in problem_reasons:
            ws3.append([r['problem_reason'], r['count']])
        ws3.column_dimensions['A'].width = 48
        ws3.column_dimensions['B'].width = 16
        if problem_reasons:
            _add_bar_chart(
                ws3,
                'Проблемы единиц',
                'Шт.',
                Reference(ws3, min_col=1, min_row=2, max_row=min(ws3.max_row, 21)),
                [(2, 'Количество')],
                'D2',
            )

        ws4 = workbook.create_sheet('Отказы клиентов')
        ws4.append(['Причина', 'Количество'])
        _style_header_row(ws4, 1, max_column=2)
        for r in refusal_reasons:
            ws4.append([r['customer_refusal_reason'] or 'Не указана', r['count']])
        ws4.column_dimensions['A'].width = 48
        ws4.column_dimensions['B'].width = 16

        ws5 = workbook.create_sheet('По продавцам')
        ws5.append(['Продавец', 'Возвратов'])
        _style_header_row(ws5, 1, max_column=2)
        for r in returns_by_seller:
            ws5.append([r['seller_name'], r['count']])
        ws5.column_dimensions['A'].width = 32
        ws5.column_dimensions['B'].width = 16

        return workbook


# ═══════════════════════════════════════════════════════════════════════════════
# RepeatPurchasesReport
# ═══════════════════════════════════════════════════════════════════════════════


@register_report
class RepeatPurchasesReport(ReportWrapper):
    """Повторные покупки клиентов"""

    permission_required = 'report.add_report'

    def build_workbook(self, *, requested_by, start_date: date, end_date: date):
        workbook = Workbook()

        orders = self.scope_sellers(
            Order.objects.filter(
                status=OrderStatusChoices.COMPLETED,
                created_at__date__gte=start_date,
                created_at__date__lte=end_date,
            )
        )
        order_counts = orders.values('customer_id').annotate(total=Count('id'))
        distribution = defaultdict(int)
        for row in order_counts:
            distribution[row['total']] += 1

        previous_dates: dict[int, date] = {}
        gaps = []
        for customer_id, created_at in orders.order_by('customer_id', 'created_at').values_list(
            'customer_id', 'created_at'
        ):
            order_date = timezone.localdate(created_at)
            if customer_id in previous_dates:
                gaps.append((order_date - previous_dates[customer_id]).days)
            previous_dates[customer_id] = order_date

        total_customers = sum(distribution.values())
        repeat_customers = sum(count for orders_count, count in distribution.items() if orders_count >= 2)

        ws = workbook.active
        ws.title = 'Повторные покупки'
        _write_title(ws, 'A1', 'Повторные покупки')
        ws.append([])
        ws.append(['Период', f'{start_date:%d.%m.%Y} – {end_date:%d.%m.%Y}'])
        ws.append(['Клиентов за период', total_customers])
        ws.append(['С повторами', repeat_customers])
        ws.append(['Доля повторных', repeat_customers / total_customers if total_customers else 0])
        ws.append(['Средний интервал (дней)', round(sum(gaps) / len(gaps)) if gaps else '-'])
        ws.column_dimensions['A'].width = 32
        ws.column_dimensions['B'].width = 16

        ws2 = workbook.create_sheet('Распределение')
        ws2.append(['Заказов у клиента', 'Клиентов', '%'])
        _style_header_row(ws2, 1, max_column=3)
        for n in sorted(distribution):
            count = distribution[n]
            ws2.append([n, count, count / total_customers if total_customers else 0])
        for cell in ws2['C'][1:]:
            cell.number_format = PCT_FORMAT
        ws2.column_dimensions['A'].width = 20
        ws2.column_dimensions['B'].width = 14
        ws2.column_dimensions['C'].width = 12
        ws2.freeze_panes = 'A2'

        if distribution:
            _add_bar_chart(
                ws2,
                'Распределение заказов на клиента',
                'Клиентов',
                Reference(ws2, min_col=1, min_row=2, max_row=ws2.max_row),
                [(2, 'Клиентов')],
                'E2',
            )

        return workbook


# ═══════════════════════════════════════════════════════════════════════════════
# FavoritesReport
# ═══════════════════════════════════════════════════════════════════════════════


@register_report
class FavoritesReport(ReportWrapper):
    """Спрос без покупок: избранное vs продажи"""

    permission_required = 'report.add_report'
    input_parameters = (
        ReportParameter(
            name='seller',
            field_class=forms.ChoiceField,
            label='Продавец',
            initial='all',
            choices=_seller_choices,
        ),
        ReportParameter(
            name='top_limit',
            field_class=forms.IntegerField,
            label='Топ N товаров',
            initial=30,
            field_kwargs={'min_value': 1, 'max_value': 1000},
        ),
    )

    def build_workbook(self, *, requested_by, start_date: date, end_date: date, seller: str, top_limit: int):
        workbook = Workbook()

        favs = FavoriteItem.objects.filter(
            created_at__date__gte=start_date,
            created_at__date__lte=end_date,
        )
        favs = self.scope_sellers(favs, seller, field='product__seller_id')

        fav_counts = (
            favs.values(
                'product_id',
                product_name=F('product__name'),
                product_sku=F('product__sku'),
                brand_name=F('product__brand__name'),
                category_name=F('product__category__name'),
            )
            .annotate(fav_count=Count('id'))
            .order_by('-fav_count')[:top_limit]
        )

        sold_items = OrderItem.objects.filter(
            status=OrderItemStatusChoices.CONFIRMED,
            order__status=OrderStatusChoices.COMPLETED,
            order__created_at__date__gte=start_date,
            order__created_at__date__lte=end_date,
        )
        sold_items = self.scope_sellers(sold_items, seller)
        sold_by_product = dict(
            sold_items.values('product_id').annotate(sold_qty=Sum('quantity')).values_list('product_id', 'sold_qty')
        )

        ws = workbook.active
        ws.title = 'Избранное vs Продажи'
        ws.append(
            ['Артикул', 'Товар', 'Бренд', 'Категория', 'Добавлений в избранное', 'Продано', 'Продаж / добавления']
        )
        _style_header_row(ws, 1, max_column=7)
        for f in fav_counts:
            pid = f['product_id']
            sold_qty = sold_by_product.get(pid, 0) or 0
            ws.append(
                [
                    f['product_sku'] or '',
                    f['product_name'],
                    f['brand_name'] or '',
                    f['category_name'] or '',
                    f['fav_count'],
                    sold_qty,
                    sold_qty / f['fav_count'] if f['fav_count'] else 0,
                ]
            )

        for cell in ws['G'][1:]:
            cell.number_format = '0.00'
        for col, w in {'A': 20, 'B': 36, 'C': 20, 'D': 24, 'E': 14, 'F': 12, 'G': 14}.items():
            ws.column_dimensions[col].width = w
        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = ws.dimensions

        if fav_counts:
            max_row = ws.max_row
            cat_ref = Reference(ws, min_col=2, min_row=2, max_row=min(max_row, 21))
            _add_bar_chart(ws, 'Избранное vs Продажи', 'Шт.', cat_ref, [(5, 'В избранном'), (6, 'Продано')], 'I2')

        ws2 = workbook.create_sheet('Избранное без продаж')
        ws2.append(['Артикул', 'Товар', 'Бренд', 'Категория', 'В избранном'])
        _style_header_row(ws2, 1, max_column=5)
        high_demand_no_sales = [f for f in fav_counts if sold_by_product.get(f['product_id'], 0) == 0]
        high_demand_no_sales.sort(key=lambda x: x['fav_count'], reverse=True)
        for f in high_demand_no_sales[:top_limit]:
            ws2.append(
                [
                    f['product_sku'] or '',
                    f['product_name'],
                    f['brand_name'] or '',
                    f['category_name'] or '',
                    f['fav_count'],
                ]
            )
        for col, w in {'A': 20, 'B': 36, 'C': 20, 'D': 24, 'E': 16}.items():
            ws2.column_dimensions[col].width = w
        ws2.freeze_panes = 'A2'
        ws2.auto_filter.ref = ws2.dimensions

        return workbook
