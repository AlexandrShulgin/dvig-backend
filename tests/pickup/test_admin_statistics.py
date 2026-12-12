from datetime import time, datetime, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from order.models import DeliveryTypeChoices
from pickup.models import PickupServiceCharge, PickupPointMembership, PickupPointSellerContract
from fulfillment.models import FulfillmentEvent, FulfillmentUnitStatusChoices
from pickup.permissions import PickupPointRoleChoices
from fulfillment.services import ensure_units_for_order
from tests.pickup.test_app import PickupTestMixin


class PickupChargeStatisticsTests(PickupTestMixin, TestCase):
    def test_carrier_shipments_use_events_and_do_not_double_count_later_delivery(self):
        order, charge = self.create_activity(self.point, 1)
        order.delivery_method = DeliveryTypeChoices.TRANSPORT_COMPANY
        order.save(update_fields=['delivery_method'])
        charge.basis_amount_snapshot = 1800
        charge.save(update_fields=['basis_amount_snapshot'])
        units = list(order.fulfillment_units.order_by('pk'))
        for unit in units[:2]:
            for happened_at in (self.start, self.start + timedelta(hours=1)):
                FulfillmentEvent.objects.create(
                    unit=unit,
                    to_status=FulfillmentUnitStatusChoices.IN_DELIVERY,
                    happened_at=happened_at,
                    created_by=self.employee,
                )
        # Третья единица передана в следующем периоде, а чужая точка недоступна
        FulfillmentEvent.objects.create(
            unit=units[2],
            to_status=FulfillmentUnitStatusChoices.IN_DELIVERY,
            happened_at=self.end,
            created_by=self.employee,
        )
        foreign_order, _ = self.create_activity(self.foreign_point, 2)
        foreign_order.delivery_method = DeliveryTypeChoices.TRANSPORT_COMPANY
        foreign_order.save(update_fields=['delivery_method'])
        FulfillmentEvent.objects.create(
            unit=foreign_order.fulfillment_units.first(),
            to_status=FulfillmentUnitStatusChoices.IN_DELIVERY,
            happened_at=self.start,
            created_by=self.stranger,
        )
        response = self.client.get(self.url, self.filters, secure=True)
        totals = response.context['totals']
        self.assertEqual(totals['orders'], 0)
        self.assertEqual(totals['shipped_orders'], 1)
        self.assertEqual(totals['shipped_items'], 2)
        self.assertEqual(totals['shipped_turnover'], 1800)
        self.assertEqual(totals['processed_turnover'], 1800)
        self.assertEqual(totals['order_total'], 2700)
        self.assertEqual(totals['charge_basis'], 1800)
        employee = response.context['staff_rows'][0]
        self.assertEqual(employee['shipped_items'], 2)
        self.assertEqual(employee['shipped_turnover'], 1800)
        point = next(row for row in response.context['point_rows'] if row['name'] == self.point.name)
        self.assertEqual(point['shipped_items'], 2)
        # Текущий статус не влияет на историческую передачу
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.RETURNED)
        response = self.client.get(self.url, self.filters, secure=True)
        self.assertEqual(response.context['totals']['shipped_turnover'], 1800)

    def test_shipments_and_pickup_combine_without_mixing_employee_metrics(self):
        self.create_activity(self.point, 1)
        order, _ = self.create_activity(self.second_point, 2)
        order.delivery_method = DeliveryTypeChoices.CITY_COURIER
        order.save(update_fields=['delivery_method'])
        order.fulfillment_units.update(issued_at=None, issued_by=None)
        FulfillmentEvent.objects.create(
            unit=order.fulfillment_units.first(),
            to_status=FulfillmentUnitStatusChoices.IN_DELIVERY,
            happened_at=self.start,
            created_by=None,
        )
        response = self.client.get(self.url, self.filters, secure=True)
        self.assertEqual(response.context['totals']['turnover'], 1800)
        self.assertEqual(response.context['totals']['shipped_turnover'], 900)
        self.assertEqual(response.context['totals']['processed_turnover'], 2700)
        unknown = next(row for row in response.context['staff_rows'] if row['name'] == 'Без сотрудника')
        self.assertEqual(unknown['shipped_items'], 1)
        self.assertEqual(unknown['accrued'], 0)
        response = self.client.get(self.url, self.filters | {'city': self.city.pk}, secure=True)
        self.assertEqual(response.context['totals']['shipped_items'], 0)

    def setUp(self):
        self.owner = self.create_user(1, staff=True)
        self.employee = self.create_user(2, staff=True)
        self.stranger = self.create_user(3, staff=True)
        self.city = self.create_city()
        self.other_city = self.create_city(2)
        self.point = self.create_pickup_point(self.owner, self.city)
        self.second_point = self.create_pickup_point(self.owner, self.other_city, 2)
        self.foreign_point = self.create_pickup_point(self.stranger, self.city, 3)
        self.seller, self.warehouse = self.create_seller_stack(self.owner, self.city, 1)
        self.today = timezone.localdate()
        self.start = timezone.make_aware(datetime.combine(self.today, time.min))
        self.end = self.start + timedelta(days=1)
        self.url = reverse('admin:pickup_pickupservicecharge_statistics')
        self.filters = {'start_date': self.today.isoformat(), 'end_date': self.today.isoformat()}
        self.client.force_login(self.owner)

    def create_activity(self, point, index, *, status='accrued', actor=True):
        order, item = self.create_order_item(
            customer=self.owner,
            pickup_point=point,
            seller=self.seller,
            warehouse=self.warehouse,
            index=index,
            quantity=3,
        )
        item.discount_snapshot = 100
        item.save(update_fields=['discount_snapshot'])
        units = ensure_units_for_order(order)
        order.fulfillment_units.filter(pk__in=[unit.pk for unit in units[:2]]).update(
            issued_at=self.start,
            issued_by=self.employee if actor else None,
        )
        contract, _ = PickupPointSellerContract.objects.get_or_create(pickup_point=point, seller=self.seller)
        charge = PickupServiceCharge.objects.create(
            order=order,
            pickup_point=point,
            seller=self.seller,
            contract=contract,
            amount=200,
            status=status,
            calculation='fixed',
            calculated_at=self.start,
            created_by=self.employee if actor else None,
        )
        return order, charge

    def test_owner_sees_all_owned_points_and_deduplicated_amounts(self):
        order, charge = self.create_activity(self.point, 1)
        self.create_activity(self.second_point, 2)
        self.create_activity(self.foreign_point, 3)
        PickupServiceCharge.objects.create(
            order=order,
            pickup_point=self.point,
            seller=self.seller,
            contract=charge.contract,
            charge_type='supplier_return',
            amount=30,
            calculation='fixed',
            calculated_at=self.start,
            created_by=self.employee,
        )
        response = self.client.get(self.url, self.filters, secure=True)
        self.assertEqual(response.status_code, 200)
        totals = response.context['totals']
        self.assertEqual(totals['orders'], 2)
        self.assertEqual(totals['items'], 4)
        self.assertEqual(totals['turnover'], 3600)
        self.assertEqual(totals['order_total'], 5400)
        self.assertEqual(totals['accrued'], 430)
        self.assertEqual(totals['issue'], 400)
        self.assertEqual(totals['supplier_return'], 30)
        self.assertEqual(len(response.context['staff_rows']), 2)
        self.assertEqual(sum(row['accrued'] for row in response.context['staff_rows']), 430)
        self.assertNotContains(response, self.foreign_point.name)
        self.assertContains(response, 'Начисления ПВЗ по сотрудникам')

    def test_city_and_point_filters(self):
        self.create_activity(self.point, 1)
        self.create_activity(self.second_point, 2)
        for filters in (
            {'city': self.city.pk},
            {'pickup_point': self.point.pk},
            {'city': self.city.pk, 'pickup_point': self.point.pk},
        ):
            with self.subTest(filters=filters):
                response = self.client.get(self.url, self.filters | filters, secure=True)
                self.assertEqual(response.context['totals']['orders'], 1)
                self.assertEqual(response.context['totals']['accrued'], 200)

    def test_invalid_filters_show_errors_without_statistics(self):
        cases = (
            {'pickup_point': self.foreign_point.pk},
            {'city': self.create_city(3).pk},
            {'city': self.city.pk, 'pickup_point': self.second_point.pk},
            {'start_date': 'invalid'},
            {'end_date': (self.today - timedelta(days=1)).isoformat()},
            {'end_date': (self.today + timedelta(days=366)).isoformat()},
        )
        for filters in cases:
            with self.subTest(filters=filters):
                response = self.client.get(self.url, self.filters | filters, secure=True)
                self.assertTrue(response.context['filter_form'].errors)
                self.assertNotIn('totals', response.context)

    def test_pending_canceled_and_missing_employee(self):
        self.create_activity(self.point, 1, status='pending')
        self.create_activity(self.point, 2, status='canceled')
        self.create_activity(self.point, 3, actor=False)
        response = self.client.get(self.url, self.filters, secure=True)
        totals = response.context['totals']
        self.assertEqual(totals['accrued'], 200)
        self.assertEqual(totals['pending'], 200)
        self.assertEqual(totals['canceled'], 200)
        unknown = next(row for row in response.context['staff_rows'] if row['name'] == 'Без сотрудника')
        self.assertEqual(unknown['accrued'], 200)
        self.assertEqual(unknown['items'], 2)

    def test_dates_include_start_exclude_next_day(self):
        order, charge = self.create_activity(self.point, 1)
        order.fulfillment_units.filter(issued_at__isnull=False).update(issued_at=self.end)
        charge.calculated_at = self.end
        charge.save(update_fields=['calculated_at'])
        response = self.client.get(self.url, self.filters, secure=True)
        self.assertEqual(response.context['totals']['orders'], 0)
        self.assertEqual(response.context['totals']['accrued'], 0)
        self.assertEqual(response.context['totals']['order_total'], 0)

    def test_employee_cannot_open_page_or_action_even_with_model_permission(self):
        from django.contrib.auth.models import Permission

        PickupPointMembership.objects.create(
            pickup_point=self.point, user=self.employee, role=PickupPointRoleChoices.MANAGER
        )
        self.employee.user_permissions.add(
            Permission.objects.get(
                content_type__app_label='pickup',
                codename='view_pickupservicecharge',
            )
        )
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(self.url, secure=True).status_code, 403)
        response = self.client.get(reverse('admin:pickup_pickupservicecharge_changelist'), secure=True)
        self.assertNotContains(response, 'Статистика начислений')

    def test_button_and_superuser_scope(self):
        response = self.client.get(reverse('admin:pickup_pickupservicecharge_changelist'), secure=True)
        self.assertContains(response, 'Статистика начислений')
        self.create_activity(self.foreign_point, 1)
        self.client.force_login(self.create_user(4, staff=True, superuser=True))
        response = self.client.get(self.url, self.filters, secure=True)
        self.assertEqual(response.context['totals']['accrued'], 200)
