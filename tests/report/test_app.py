from zlib import crc32
from types import SimpleNamespace
from pathlib import Path
from datetime import date, datetime
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.contrib.admin import AdminSite
from django.contrib.gis.geos import Point
from django.core.files.storage import storages
from django.contrib.auth.models import Permission

from openpyxl import Workbook, load_workbook

from geo.models import City, Region, Country, District
from order.models import Order, DeliveryTypeChoices
from report.admin import ReportAdmin
from report.forms import build_report_run_form
from report.tasks import run_registered_report
from report.models import Report, ReportStatus
from seller.models import Seller
from payment.models import OrderPayment, PaymentStatusChoices
from report.wrapper import ReportWrapper, ReportParameter
from report.registry import register_report, get_registered_reports
from project.storages import PrivateMediaStorage
from report.reports.reports_business import (
    UserReport,
    FunnelReport,
    SellerReport,
    ProductReport,
    ReturnsReport,
    RevenueReport,
    FavoritesReport,
    RetentionReport,
    PickupPointLoadReport,
    RepeatPurchasesReport,
)
from report.reports.finance_operations import FinanceOperationsReport
from report.reports.orders_fulfillment import OrdersFulfillmentReport

from unfold.widgets import UnfoldAdminDateWidget, UnfoldAdminTextInputWidget


@register_report(slug='TestSalesReport')
class TestSalesReport(ReportWrapper):
    """Тестовый отчет продаж."""

    __test__ = False
    permission_required = 'report.add_report'
    input_parameters = (ReportParameter(name='seller_name', label='Продавец', required=False),)

    def build_workbook(self, *, requested_by, start_date, end_date, seller_name=''):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Report'
        sheet.append(['requested_by', requested_by.username])
        sheet.append(['start_date', start_date.isoformat()])
        sheet.append(['end_date', end_date.isoformat()])
        sheet.append(['seller_name', seller_name])
        return workbook


def create_staff_user(username: str, *, with_report_permission: bool = False):
    phone_suffix = crc32(username.encode()) % 10_000_000
    user = get_user_model().objects.create_user(
        username=username,
        email=f'{username}@example.com',
        password='password',
        first_name='Report',
        last_name='User',
        phone=f'+7999{phone_suffix:07d}',
        is_staff=True,
    )
    if with_report_permission:
        user.user_permissions.add(Permission.objects.get(codename='add_report'))

    return user


def private_storage_settings(location: str) -> dict:
    return {
        **settings.STORAGES,
        'private': {
            'BACKEND': 'django.core.files.storage.FileSystemStorage',
            'OPTIONS': {'location': location},
        },
    }


class ReportWrapperTests(TestCase):
    def test_private_storage_url_uses_public_endpoint_for_presigned_links(self):
        storage = PrivateMediaStorage()
        storage.access_key = 'minio'
        storage.secret_key = 'minio_password'
        storage.bucket_name = 'dvig-private'
        storage.location = 'private'
        storage.region_name = 'us-east-1'
        storage.signature_version = 's3v4'
        storage.addressing_style = 'path'

        with override_settings(AWS_PRIVATE_S3_PUBLIC_ENDPOINT_URL='https://s3p.dvig.test'):
            url = storage.url('reports/RevenueReport/report.xlsx', expire=300)

        self.assertTrue(url.startswith('https://s3p.dvig.test/dvig-private/private/reports/RevenueReport/report.xlsx?'))
        self.assertIn('X-Amz-Expires=300', url)
        self.assertNotIn('minio:9000', url)

    def test_build_report_run_form_includes_default_dates_and_custom_parameters(self):
        form_cls = build_report_run_form(TestSalesReport)
        form = form_cls(
            data={
                'start_date': '2026-01-01',
                'end_date': '2026-01-31',
                'seller_name': 'DVIG',
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['start_date'], date(2026, 1, 1))
        self.assertEqual(form.cleaned_data['end_date'], date(2026, 1, 31))
        self.assertEqual(form.cleaned_data['seller_name'], 'DVIG')
        self.assertIsInstance(form.fields['start_date'].widget, UnfoldAdminDateWidget)
        self.assertIsInstance(form.fields['end_date'].widget, UnfoldAdminDateWidget)
        self.assertIsInstance(form.fields['seller_name'].widget, UnfoldAdminTextInputWidget)

    def test_report_period_is_ordered_and_limited_to_one_year(self):
        form_cls = build_report_run_form(TestSalesReport)

        reversed_period = form_cls(data={'start_date': '2026-02-01', 'end_date': '2026-01-01'})
        oversized_period = form_cls(data={'start_date': '2025-01-01', 'end_date': '2026-01-02'})

        self.assertFalse(reversed_period.is_valid())
        self.assertFalse(oversized_period.is_valid())
        self.assertIn('Дата окончания', reversed_period.non_field_errors()[0])
        self.assertIn('366 дней', oversized_period.non_field_errors()[0])

    def test_wrapper_saves_excel_result_to_private_storage_and_passes_requested_by(self):
        user = create_staff_user('report-owner', with_report_permission=True)

        with TemporaryDirectory() as tmpdir, override_settings(STORAGES=private_storage_settings(tmpdir)):
            storages._storages.clear()
            storage_name = TestSalesReport(requested_by=user).run(
                start_date=date(2026, 1, 1),
                end_date=date(2026, 1, 31),
                seller_name='DVIG',
            )

            report = Report.objects.get(name=TestSalesReport.__name__)
            result_path = Path(tmpdir) / storage_name
            result_path_exists = result_path.exists()
            workbook = load_workbook(result_path)

        self.assertTrue(result_path_exists)
        self.assertEqual(report.status, ReportStatus.SUCCESS)
        self.assertEqual(report.requested_by, user)
        self.assertEqual(report.result_file.name, storage_name)
        self.assertEqual(
            report.run_parameters,
            {
                'parameters': {
                    'start_date': '2026-01-01',
                    'end_date': '2026-01-31',
                    'seller_name': 'DVIG',
                }
            },
        )
        self.assertEqual(workbook.active['B1'].value, user.username)

    def test_registered_report_permission_is_checked_per_report(self):
        user = create_staff_user('report-perm')

        self.assertFalse(TestSalesReport.has_run_permission(user))

        user.user_permissions.add(Permission.objects.get(codename='add_report'))

        user = get_user_model().objects.get(pk=user.pk)

        self.assertTrue(TestSalesReport.has_run_permission(user))
        self.assertIn('TestSalesReport', get_registered_reports())


class BusinessReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(
            username='business-report-owner',
            email='business-report-owner@example.com',
            phone='+79995550001',
        )
        cls.other_owner = get_user_model().objects.create_user(
            username='business-report-other',
            email='business-report-other@example.com',
            phone='+79995550002',
        )
        cls.superuser = get_user_model().objects.create_superuser(
            username='business-report-admin',
            email='business-report-admin@example.com',
            phone='+79995550003',
            password='password',
        )
        cls.seller = Seller.objects.create(
            owner=cls.owner,
            name='Report seller',
            slug='report-seller',
            inn='7707083893',
            kpp='770701001',
            ogrn='1027700132195',
        )
        cls.other_seller = Seller.objects.create(
            owner=cls.other_owner,
            name='Other report seller',
            slug='other-report-seller',
            inn='7707083894',
            kpp='770701002',
            ogrn='1027700132196',
        )
        country = Country.objects.create(name='Россия', iso_code='RX')
        district = District.objects.create(name='Отчётный')
        region = Region.objects.create(
            country=country,
            district=district,
            name='Отчётная область',
            iso_code='RX-RE',
        )
        cls.city = City.objects.create(region=region, name='Отчётный', location=Point(60, 56))

    def test_seller_scope_rejects_foreign_seller_and_limits_all(self):
        report = RevenueReport(requested_by=self.owner)

        visible = report.scope_sellers(Seller.objects.all(), field='pk')
        form = build_report_run_form(RevenueReport, requested_by=self.owner)()
        visible_choices = dict(form.fields['seller'].choices)

        self.assertEqual(list(visible), [self.seller])
        self.assertIn(str(self.seller.pk), visible_choices)
        self.assertNotIn(str(self.other_seller.pk), visible_choices)
        with self.assertRaises(PermissionError):
            report.scope_sellers(Seller.objects.all(), str(self.other_seller.pk), field='pk')

    def test_revenue_uses_paid_amount_minus_refunds_and_real_grouping(self):
        first_order = Order.objects.create(
            city=self.city,
            customer=self.owner,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
        )
        second_order = Order.objects.create(
            city=self.city,
            customer=self.owner,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
        )
        paid_at = datetime(2026, 1, 2, 12, tzinfo=timezone.get_current_timezone())
        OrderPayment.objects.create(
            order=first_order,
            amount=1000,
            paid_amount=1000,
            status=PaymentStatusChoices.PAID,
            paid_at=paid_at,
        )
        OrderPayment.objects.create(
            order=second_order,
            amount=800,
            paid_amount=800,
            refunded_amount=300,
            status=PaymentStatusChoices.PARTIALLY_REFUNDED,
            paid_at=paid_at,
        )

        workbook = RevenueReport(requested_by=self.superuser).build_workbook(
            requested_by=self.superuser,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 1, 31),
            seller='all',
            group_by='week',
        )

        self.assertEqual(workbook['Сводка']['B4'].value, 2)
        self.assertEqual(workbook['Сводка']['B5'].value, 1500)
        self.assertEqual(workbook['По неделям'].max_row, 2)

    def test_fulfillment_report_excludes_rejected_item_costs_and_discounts(self):
        from order.models import OrderItem, OrderItemStatusChoices
        from seller.models import Warehouse, SellerBranch
        from catalog.models import Product, Category, PartType

        branch = SellerBranch.objects.create(seller=self.seller, city=self.city)
        warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='Report warehouse',
            address='Report address',
            location=Point(60, 56),
        )
        category = Category.add_root(name='Report category', slug='report-category')
        part_type = PartType.objects.create(category=category, name='Report type', slug='report-type')
        product = Product.objects.create(
            seller=self.seller,
            category=category,
            part_type=part_type,
            name='Report product',
            slug='report-product',
            sku='R1',
        )
        order = Order.objects.create(
            customer=self.owner,
            city=self.city,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
        )
        for status, cost, discount in [
            (OrderItemStatusChoices.CONFIRMED, 100, 10),
            (OrderItemStatusChoices.REJECTED, 900, 90),
        ]:
            OrderItem.objects.create(
                order=order,
                seller=self.seller,
                product=product,
                warehouse=warehouse,
                quantity=2,
                retail_price_snapshot=2000,
                wholesale_price_snapshot=cost,
                discount_snapshot=discount,
                status=status,
            )
        today = timezone.localdate()
        report = OrdersFulfillmentReport(requested_by=self.superuser)
        row = report._get_orders_queryset(today, today, 'all', 'all', 'all').get(pk=order.pk)
        self.assertEqual((row.cost, row.discount_total, row.item_count), (200, 20, 1))
        order.recalculate_totals()
        self.assertEqual(order.total_snapshot, 3980)

    def test_all_business_reports_build_for_empty_period(self):
        period = {'start_date': date(2020, 1, 1), 'end_date': date(2020, 1, 31)}
        reports = (
            (RevenueReport, {'seller': 'all', 'group_by': 'day'}),
            (UserReport, {}),
            (ProductReport, {'seller': 'all', 'category': 'all', 'top_limit': 10}),
            (RetentionReport, {'cohorts': 2}),
            (SellerReport, {}),
            (FunnelReport, {'seller': 'all'}),
            (PickupPointLoadReport, {'pickup_point': 'all'}),
            (ReturnsReport, {'seller': 'all'}),
            (RepeatPurchasesReport, {}),
            (FavoritesReport, {'seller': 'all', 'top_limit': 10}),
            (OrdersFulfillmentReport, {'seller': 'all', 'delivery_method': 'all', 'status': 'all'}),
            (FinanceOperationsReport, {'seller': 'all', 'operation_type': 'all', 'status': 'posted'}),
        )

        for report_cls, parameters in reports:
            with self.subTest(report=report_cls.__name__):
                workbook = report_cls(requested_by=self.superuser).build_workbook(
                    requested_by=self.superuser,
                    **period,
                    **parameters,
                )
                self.assertGreaterEqual(len(workbook.sheetnames), 1)


class ReportAdminTests(TestCase):
    def test_admin_run_views_render_for_user_with_report_permission(self):
        user = create_staff_user('report-admin', with_report_permission=True)
        self.client.force_login(user)

        response = self.client.get(reverse('admin:report_report_changelist'), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Сформировать отчет')

        response = self.client.get(reverse('admin:report_report_run_list'), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'TestSalesReport')

        response = self.client.get(reverse('admin:report_report_run', args=('TestSalesReport',)), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Дата начала')
        self.assertContains(response, 'Продавец')

    def test_admin_run_post_queues_celery_task_and_serializes_parameters(self):
        user = create_staff_user('report-queue-admin', with_report_permission=True)
        self.client.force_login(user)

        with patch(
            'report.admin.run_registered_report.delay', return_value=SimpleNamespace(id='report-task-1')
        ) as delay:
            response = self.client.post(
                reverse('admin:report_report_run', args=('TestSalesReport',)),
                data={
                    'start_date': '2026-01-01',
                    'end_date': '2026-01-31',
                    'seller_name': 'DVIG',
                },
                secure=True,
                follow=False,
            )

        report = Report.objects.get(name=TestSalesReport.__name__)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(report.status, ReportStatus.NEW)
        self.assertEqual(report.requested_by, user)
        self.assertIsNotNone(report.queued_at)
        self.assertEqual(report.celery_task_id, 'report-task-1')
        self.assertEqual(
            report.run_parameters,
            {
                'parameters': {
                    'start_date': '2026-01-01',
                    'end_date': '2026-01-31',
                    'seller_name': 'DVIG',
                }
            },
        )
        delay.assert_called_once_with(
            report_id=report.pk,
            slug='TestSalesReport',
            parameters={
                'start_date': '2026-01-01',
                'end_date': '2026-01-31',
                'seller_name': 'DVIG',
            },
        )

    def test_admin_run_post_requires_report_permission(self):
        user = create_staff_user('report-no-perm')
        self.client.force_login(user)

        response = self.client.post(
            reverse('admin:report_report_run', args=('TestSalesReport',)),
            data={
                'start_date': '2026-01-01',
                'end_date': '2026-01-31',
            },
            secure=True,
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Report.objects.filter(name=TestSalesReport.__name__).exists())

    def test_task_restores_dates_and_uses_report_requested_by(self):
        user = create_staff_user('report-task-owner', with_report_permission=True)
        report = Report.objects.create(
            name=TestSalesReport.__name__,
            description='Тестовый отчет продаж',
            status=ReportStatus.NEW,
            requested_by=user,
            run_parameters={
                'parameters': {
                    'start_date': '2026-01-01',
                    'end_date': '2026-01-31',
                    'seller_name': 'DVIG',
                }
            },
        )

        with TemporaryDirectory() as tmpdir, override_settings(STORAGES=private_storage_settings(tmpdir)):
            storages._storages.clear()
            run_registered_report(
                report_id=report.pk,
                slug='TestSalesReport',
                parameters={
                    'start_date': '2026-01-01',
                    'end_date': '2026-01-31',
                    'seller_name': 'DVIG',
                },
            )
            report.refresh_from_db()
            workbook = load_workbook(Path(tmpdir) / report.result_file.name)

        self.assertEqual(report.status, ReportStatus.SUCCESS)
        self.assertEqual(workbook.active['B1'].value, user.username)
        self.assertEqual(workbook.active['B2'].value, '2026-01-01')

    def test_non_superuser_queryset_is_limited_to_own_reports(self):
        user = create_staff_user('report-own', with_report_permission=True)
        other_user = create_staff_user('report-other', with_report_permission=True)
        own_report = Report.objects.create(name='OwnReport', status=ReportStatus.SUCCESS, requested_by=user)
        Report.objects.create(name='OtherReport', status=ReportStatus.SUCCESS, requested_by=other_user)

        request = RequestFactory().get('/admin/report/report/')
        request.user = user
        queryset = ReportAdmin(Report, AdminSite()).get_queryset(request)

        self.assertEqual(list(queryset), [own_report])

    def test_repeat_report_uses_saved_parameters_and_current_user(self):
        repeat_user = create_staff_user('report-repeat', with_report_permission=True)
        self.client.force_login(repeat_user)
        original = Report.objects.create(
            name=TestSalesReport.__name__,
            description='Тестовый отчет продаж',
            status=ReportStatus.SUCCESS,
            requested_by=repeat_user,
            run_parameters={
                'parameters': {
                    'start_date': '2026-01-01',
                    'end_date': '2026-01-31',
                    'seller_name': 'DVIG',
                }
            },
        )

        with patch(
            'report.admin.run_registered_report.delay', return_value=SimpleNamespace(id='report-repeat')
        ) as delay:
            response = self.client.post(reverse('admin:report_report_repeat', args=(original.pk,)), secure=True)

        repeated = Report.objects.exclude(pk=original.pk).get()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(repeated.requested_by, repeat_user)
        self.assertEqual(repeated.celery_task_id, 'report-repeat')
        delay.assert_called_once_with(
            report_id=repeated.pk,
            slug='TestSalesReport',
            parameters={
                'start_date': '2026-01-01',
                'end_date': '2026-01-31',
                'seller_name': 'DVIG',
            },
        )
