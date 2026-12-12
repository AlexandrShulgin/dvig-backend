from decimal import Decimal
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.contrib.gis.geos import Point
from django.contrib.auth.models import Permission

from yookassa.domain.exceptions import BadRequestError

from pickup import services, issue_services
from geo.models import City, Region, Country, District
from order.models import Order, OrderItem, OrderCargoPlace, OrderStatusChoices, DeliveryTypeChoices
from payment.base import get_payment_provider, PaymentProviderError, ProviderPaymentState, ProviderPaymentResult
from pickup.admin import PickupPointAdmin, PickupStatisticsFilterForm
from pickup.models import (
    PickupPoint,
    PickupServiceCharge,
    PickupPointMembership,
    PickupPointSellerContract,
    PickupContractStatusChoices,
    PickupIssueSessionStatusChoices,
)
from seller.models import Seller, Warehouse, SellerBranch
from catalog.models import Brand, Product, Category, PartType
from order.services import change_order_status
from payment.models import PaymentTypeChoices, PaymentStatusChoices, PaymentProviderChoices
from payment.services import create_payment_for_order, apply_provider_payment_state
from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices
from pickup.permissions import (
    PickupPointPermission,
    PickupPointRoleChoices,
    has_pickup_point_permission,
    PickupPointMembershipStatusChoices,
)
from fulfillment.services import set_unit_status, ensure_units_for_order, apply_order_item_action

from unfold.widgets import UnfoldAdminDateWidget, UnfoldAdminSelectWidget, UnfoldAdminSelect2Widget


User = get_user_model()


class PickupTestMixin:
    def create_user(self, index: int, *, staff: bool = False, superuser: bool = False):
        create = User.objects.create_superuser if superuser else User.objects.create_user
        return create(
            username=f'pickup-user-{index}',
            email=f'pickup-user-{index}@example.com',
            phone=f'+79990300{index:03d}',
            first_name='Иван',
            last_name=f'Иванов-{index}',
            is_staff=staff,
        )

    def create_city(self, index: int = 1):
        country, _ = Country.objects.get_or_create(name='Россия', iso_code='RU')
        district, _ = District.objects.get_or_create(name='Уральский')
        region, _ = Region.objects.get_or_create(
            country=country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )
        return City.objects.create(
            region=region,
            name=f'Екатеринбург Pickup {index}',
            location=Point(x=60.6057 + index, y=56.8389, srid=settings.SRID),
        )

    def create_seller_stack(self, owner, city, index: int):
        seller = Seller.objects.create(
            owner=owner,
            name=f'Pickup Seller {index}',
            slug=f'pickup-seller-{index}',
            inn=f'77071839{index:02d}',
            kpp=f'77371{index:04d}',
            ogrn=f'1027702142{index:03d}',
        )
        branch = SellerBranch.objects.create(seller=seller, city=city)
        warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name=f'Pickup Warehouse {index}',
            address=f'Pickup Warehouse address {index}',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        return seller, warehouse

    def create_product(self, seller, index: int = 1):
        brand = Brand.objects.create(name=f'Pickup Brand {index}', slug=f'pickup-brand-{index}')
        category = Category.add_root(name=f'Pickup Category {index}', slug=f'pickup-category-{index}')
        part_type = PartType.objects.create(category=category, name=f'Pickup Part {index}', slug=f'pickup-part-{index}')
        return Product.objects.create(
            seller=seller,
            brand=brand,
            category=category,
            part_type=part_type,
            sku=f'PICKUP-SKU-{index}',
            oem=f'PICKUP-OEM-{index}',
            name=f'Pickup Product {index}',
            slug=f'pickup-product-{index}',
        )

    def create_pickup_point(self, owner, city, index: int = 1):
        return PickupPoint.objects.create(
            owner=owner,
            city=city,
            name=f'Network Pickup {index}',
            slug=f'network-pickup-{index}',
            address=f'Network Pickup address {index}',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )

    def create_order_item(
        self,
        *,
        customer,
        pickup_point,
        seller,
        warehouse,
        index: int = 1,
        quantity: int = 2,
    ):
        product = self.create_product(seller=seller, index=index)
        order = Order.objects.create(
            customer=customer,
            city=pickup_point.city,
            seller=seller,
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            network_pickup_point=pickup_point,
            total_snapshot=quantity * 1000,
        )
        order_item = OrderItem.objects.create(
            order=order,
            seller=seller,
            warehouse=warehouse,
            product=product,
            quantity=quantity,
            retail_price_snapshot=1000,
            wholesale_price_snapshot=600,
        )
        return order, order_item


class PickupPermissionTests(PickupTestMixin, TestCase):
    def test_user_sees_only_owned_and_member_pickup_points(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        stranger = self.create_user(3, staff=True)
        city = self.create_city()
        owned_point = self.create_pickup_point(owner=owner, city=city, index=1)
        member_point = self.create_pickup_point(owner=stranger, city=city, index=2)
        self.create_pickup_point(owner=stranger, city=city, index=3)
        PickupPointMembership.objects.create(
            pickup_point=member_point,
            user=manager,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )

        self.assertEqual(set(services.get_accessible_pickup_points(owner)), {owned_point})
        self.assertEqual(set(services.get_accessible_pickup_points(manager)), {member_point})
        self.assertTrue(has_pickup_point_permission(manager, member_point, PickupPointPermission.ORDERS_ISSUE))

    def test_scoped_admin_ignores_global_view_permission_for_pickup_member(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        stranger = self.create_user(3, staff=True)
        city = self.create_city()
        member_point = self.create_pickup_point(owner=owner, city=city, index=1)
        other_point = self.create_pickup_point(owner=stranger, city=city, index=2)
        PickupPointMembership.objects.create(
            pickup_point=member_point,
            user=manager,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )
        manager.user_permissions.add(
            Permission.objects.get(content_type__app_label='pickup', codename='view_pickuppoint')
        )
        request = RequestFactory().get('/admin/pickup/pickuppoint/')
        request.user = manager
        admin_obj = PickupPointAdmin(PickupPoint, admin.site)

        self.assertIn(member_point, admin_obj.get_queryset(request))
        self.assertNotIn(other_point, admin_obj.get_queryset(request))
        self.assertTrue(admin_obj.has_view_permission(request, member_point))
        self.assertFalse(admin_obj.has_view_permission(request, other_point))


class PickupPointSelectionTests(PickupTestMixin, TestCase):
    def test_selected_pickup_point_is_saved_and_scopes_orders(self):
        owner = self.create_user(1, staff=True)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        first_point = self.create_pickup_point(owner=owner, city=city, index=1)
        selected_point = self.create_pickup_point(owner=owner, city=city, index=2)
        first_order, _ = self.create_order_item(
            customer=customer,
            pickup_point=first_point,
            seller=seller,
            warehouse=warehouse,
            index=1,
        )
        selected_order, _ = self.create_order_item(
            customer=customer,
            pickup_point=selected_point,
            seller=seller,
            warehouse=warehouse,
            index=2,
        )

        self.client.force_login(owner)
        response = self.client.post(
            reverse('admin:pickup_pickuppoint_select_current'),
            {'pickup_point': selected_point.pk, 'next': reverse('admin:order_order_changelist')},
            secure=True,
        )

        self.assertRedirects(response, reverse('admin:order_order_changelist'), fetch_redirect_response=False)
        self.assertEqual(self.client.session['current_pickup_point_id'], selected_point.pk)

        dashboard_response = self.client.get(reverse('admin:index'), secure=True)
        switcher_form = dashboard_response.context['pickup_point_switcher_form']
        self.assertIsInstance(switcher_form.fields['pickup_point'].widget, UnfoldAdminSelect2Widget)
        self.assertEqual(switcher_form['pickup_point'].value(), selected_point.pk)
        self.assertContains(dashboard_response, 'name="pickup_point"', count=1)

        response = self.client.get(reverse('admin:order_order_changelist'), secure=True)
        self.assertEqual(list(response.context['cl'].queryset), [selected_order])
        self.assertNotContains(response, first_order.number)
        self.assertNotEqual(
            self.client.get(reverse('admin:order_order_change', args=[first_order.pk]), secure=True).status_code,
            200,
        )

    def test_user_cannot_select_foreign_pickup_point(self):
        owner = self.create_user(1, staff=True)
        stranger = self.create_user(2, staff=True)
        city = self.create_city()
        own_point = self.create_pickup_point(owner=owner, city=city, index=1)
        foreign_point = self.create_pickup_point(owner=stranger, city=city, index=2)

        self.client.force_login(owner)
        response = self.client.post(
            reverse('admin:pickup_pickuppoint_select_current'),
            {'pickup_point': foreign_point.pk, 'next': reverse('admin:index')},
            secure=True,
        )

        self.assertRedirects(response, reverse('admin:index'), fetch_redirect_response=False)
        self.assertEqual(self.client.session['current_pickup_point_id'], own_point.pk)


class PickupPointAdminMapTests(PickupTestMixin, TestCase):
    def test_schedule_inline_does_not_add_queries_per_row(self):
        from datetime import time

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from seller.models import WarehouseDeliverySchedule

        owner = self.create_user(1, staff=True, superuser=True)
        city = self.create_city()
        point = self.create_pickup_point(owner=owner, city=city)
        _, warehouse = self.create_seller_stack(owner, city, 1)
        self.client.force_login(owner)
        url = reverse('admin:pickup_pickuppoint_change', args=[point.pk])

        def add_schedule(day):
            WarehouseDeliverySchedule.objects.create(
                warehouse=warehouse,
                pickup_point=point,
                weekday=day,
                delivery_window_start=time(9),
                delivery_window_end=time(10),
                order_cutoff_time=time(8),
            )

        add_schedule(1)
        with CaptureQueriesContext(connection) as one:
            self.assertEqual(self.client.get(url, secure=True).status_code, 200)
        for day in range(2, 8):
            add_schedule(day)
        with CaptureQueriesContext(connection) as seven:
            self.assertEqual(self.client.get(url, secure=True).status_code, 200)
        self.assertLessEqual(len(seven), len(one) + 2, f'1 row: {len(one)}, 7 rows: {len(seven)}')

    def test_copy_link_opens_schedules_for_current_point(self):
        from datetime import time

        from seller.models import WarehouseDeliverySchedule

        owner = self.create_user(1, staff=True, superuser=True)
        city = self.create_city()
        point = self.create_pickup_point(owner=owner, city=city)
        other_point = self.create_pickup_point(owner=owner, city=city, index=2)
        _, warehouse = self.create_seller_stack(owner, city, 1)
        for item in (point, other_point):
            WarehouseDeliverySchedule.objects.create(
                warehouse=warehouse,
                pickup_point=item,
                weekday=1,
                delivery_window_start=time(9),
                delivery_window_end=time(10),
                order_cutoff_time=time(8),
            )
        self.client.force_login(owner)
        response = self.client.get(reverse('admin:pickup_pickuppoint_change', args=[point.pk]), secure=True)
        link = f'{reverse("admin:seller_warehousedeliveryschedule_changelist")}?pickup_point__id__exact={point.pk}'
        self.assertContains(response, link)
        self.assertContains(
            response,
            f'{reverse("admin:seller_delivery_schedule_create_many")}?pickup_point={point.pk}',
        )
        response = self.client.get(link, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context['cl'].queryset.values_list('pickup_point_id', flat=True)), [point.pk])

    def test_delivery_schedules_are_ordered_by_warehouse_day_and_window(self):
        from datetime import time

        from seller.models import WarehouseDeliverySchedule

        owner = self.create_user(1, staff=True, superuser=True)
        city = self.create_city()
        point = self.create_pickup_point(owner=owner, city=city)
        _, warehouse_b = self.create_seller_stack(owner, city, 2)
        _, warehouse_a = self.create_seller_stack(owner, city, 1)

        def create_schedule(warehouse, weekday, hour):
            return WarehouseDeliverySchedule.objects.create(
                warehouse=warehouse,
                pickup_point=point,
                weekday=weekday,
                delivery_window_start=time(hour),
                delivery_window_end=time(hour + 1),
                order_cutoff_time=time(8),
            )

        b = create_schedule(warehouse_b, 1, 9)
        tuesday = create_schedule(warehouse_a, 2, 9)
        monday_late = create_schedule(warehouse_a, 1, 12)
        monday_early = create_schedule(warehouse_a, 1, 9)
        self.client.force_login(owner)
        response = self.client.get(reverse('admin:pickup_pickuppoint_change', args=[point.pk]), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'Склад: {warehouse_a}', count=1)
        self.assertContains(response, f'Склад: {warehouse_b}', count=1)
        self.assertContains(response, 'Как заполнить график доставки')
        self.assertContains(response, 'Смещение не пропускает выходные автоматически')
        inline = next(
            item for item in response.context['inline_admin_formsets'] if item.opts.model == WarehouseDeliverySchedule
        )
        self.assertEqual(
            [form.instance.pk for form in inline.formset.initial_forms],
            [monday_early.pk, monday_late.pk, tuesday.pk, b.pk],
        )
        widget = inline.formset.initial_forms[0].fields['warehouse'].widget.widget
        options = widget.optgroups('warehouse', [str(warehouse_b.pk)])
        self.assertEqual(options[0][1][0]['label'], str(warehouse_b))

    def test_staff_activity_does_not_include_previous_day_near_midnight(self):
        owner = self.create_user(1, staff=True)
        today_employee = self.create_user(2, staff=True)
        yesterday_employee = self.create_user(3, staff=True)
        pickup_point = self.create_pickup_point(owner=owner, city=self.create_city())
        now = timezone.localtime().replace(hour=0, minute=5, second=0, microsecond=0)
        for user, activity in [
            (today_employee, now - timedelta(minutes=2)),
            (yesterday_employee, now - timedelta(minutes=6)),
        ]:
            PickupPointMembership.objects.create(
                pickup_point=pickup_point,
                user=user,
                role=PickupPointRoleChoices.MANAGER,
                status=PickupPointMembershipStatusChoices.ACTIVE,
            )
            User.objects.filter(pk=user.pk).update(last_activity=activity)
        with patch('pickup.admin.timezone.now', return_value=now):
            activity = PickupPointAdmin(PickupPoint, admin.site).get_staff_activity(pickup_point)
        self.assertEqual(len(activity['rows']), 1)
        self.assertEqual(activity['online_count'], 1)
        self.assertEqual(activity['absent_count'], 1)

    def test_change_view_shows_staff_active_today(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        online_employee = self.create_user(3, staff=True)
        earlier_employee = self.create_user(4, staff=True)
        absent_employee = self.create_user(5, staff=True)
        city = self.create_city()
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        for user in (manager, online_employee, earlier_employee, absent_employee):
            PickupPointMembership.objects.create(
                pickup_point=pickup_point,
                user=user,
                role=PickupPointRoleChoices.MANAGER,
                status=PickupPointMembershipStatusChoices.ACTIVE,
            )

        now = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0)
        User.objects.filter(pk=manager.pk).update(last_activity=now)
        User.objects.filter(pk=online_employee.pk).update(last_activity=now - timedelta(minutes=6))
        User.objects.filter(pk=earlier_employee.pk).update(last_activity=now - timedelta(hours=2))
        User.objects.filter(pk=absent_employee.pk).update(last_activity=now - timedelta(days=1))

        self.client.force_login(manager)
        with patch('pickup.admin.timezone.now', return_value=now):
            response = self.client.get(
                reverse('admin:pickup_pickuppoint_change', args=[pickup_point.pk]),
                secure=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Активность сотрудников сегодня')
        self.assertContains(response, 'Сейчас активны: 2')
        self.assertContains(response, 'Всего сегодня: 3')
        self.assertContains(response, online_employee.get_full_name())
        self.assertIsNone(
            next(
                row
                for row in response.context['staff_activity']['rows']
                if row['name'] == online_employee.get_full_name()
            )['url']
        )
        self.assertContains(response, earlier_employee.get_full_name())
        self.assertNotContains(response, absent_employee.get_full_name())
        self.assertContains(response, 'Сегодня ещё не появлялись: 1')

    def test_staff_activity_links_to_user_for_superuser(self):
        owner = self.create_user(1, staff=True, superuser=True)
        employee = self.create_user(2, staff=True)
        point = self.create_pickup_point(owner=owner, city=self.create_city())
        PickupPointMembership.objects.create(
            pickup_point=point,
            user=employee,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )
        User.objects.filter(pk=employee.pk).update(last_activity=timezone.now())
        self.client.force_login(owner)
        response = self.client.get(reverse('admin:pickup_pickuppoint_change', args=[point.pk]), secure=True)
        self.assertContains(response, reverse('admin:core_user_change', args=[employee.pk]))

    @override_settings(YANDEX_MAPS_API_KEY='test-key')
    def test_map_view_renders_pickup_points(self):
        owner = self.create_user(1, staff=True)
        superuser = self.create_user(2, staff=True, superuser=True)
        city = self.create_city()
        active_point = self.create_pickup_point(owner=owner, city=city, index=1)
        inactive_point = self.create_pickup_point(owner=owner, city=city, index=2)
        inactive_point.is_active = False
        inactive_point.save(update_fields=['is_active'])

        self.client.force_login(superuser)
        response = self.client.get(reverse('admin:pickup_pickuppoint_map'), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Карта ПВЗ')
        self.assertContains(response, 'Активные: 1')
        self.assertContains(response, 'Деактивированные: 1')
        self.assertContains(response, active_point.name)
        self.assertContains(response, inactive_point.name)
        self.assertContains(response, reverse('admin:pickup_pickuppoint_change', args=[active_point.pk]))
        self.assertContains(response, reverse('admin:pickup_pickuppoint_change', args=[inactive_point.pk]))

    @override_settings(YANDEX_MAPS_API_KEY='test-key')
    def test_map_view_is_superuser_only(self):
        staff_user = self.create_user(1, staff=True)

        self.client.force_login(staff_user)
        response = self.client.get(reverse('admin:pickup_pickuppoint_map'), secure=True)

        self.assertEqual(response.status_code, 403)


class PickupDashboardTests(PickupTestMixin, TestCase):
    def test_partially_delivered_order_is_not_counted_as_ready(self):
        owner = self.create_user(1, staff=True)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        order, _order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=2,
        )
        ensure_units_for_order(order)
        FulfillmentUnit.objects.filter(order=order, unit_number=1).update(status=FulfillmentUnitStatusChoices.DELIVERED)
        FulfillmentUnit.objects.filter(order=order, unit_number=2).update(
            status=FulfillmentUnitStatusChoices.IN_TRANSIT
        )

        self.client.force_login(owner)
        response = self.client.get(reverse('admin:index'), secure=True)

        cards = {card['title']: card['metric'] for card in response.context['pickup_mws']['cards']}
        self.assertEqual(cards['Готовы к выдаче'], '0 (1 тов.)')


class PickupPointStatisticsTests(PickupTestMixin, TestCase):
    def test_statistics_view_is_owner_only(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        city = self.create_city()
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        PickupPointMembership.objects.create(
            pickup_point=pickup_point,
            user=manager,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )

        self.client.force_login(owner)
        owner_response = self.client.get(reverse('admin:pickup_pickuppoint_statistics'), secure=True)
        self.client.force_login(manager)
        manager_response = self.client.get(reverse('admin:pickup_pickuppoint_statistics'), secure=True)

        self.assertEqual(owner_response.status_code, 200)
        self.assertContains(owner_response, 'Статистика ПВЗ')
        self.assertIsInstance(owner_response.context['filter_form'], PickupStatisticsFilterForm)
        self.assertIsInstance(owner_response.context['filter_form'].fields['start_date'].widget, UnfoldAdminDateWidget)
        self.assertIsInstance(
            owner_response.context['filter_form'].fields['pickup_point'].widget,
            UnfoldAdminSelectWidget,
        )
        self.assertEqual(manager_response.status_code, 403)

    def test_statistics_filters_metrics_by_pickup_point(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        selected_point = self.create_pickup_point(owner=owner, city=city, index=1)
        other_point = self.create_pickup_point(owner=owner, city=city, index=2)
        contract = PickupPointSellerContract.objects.create(
            pickup_point=selected_point,
            seller=seller,
            status=PickupContractStatusChoices.ACTIVE,
            issue_fee_calculation='fixed',
            issue_fee_value=Decimal('250.00'),
        )
        selected_order, selected_item = self.create_order_item(
            customer=customer,
            pickup_point=selected_point,
            seller=seller,
            warehouse=warehouse,
            index=1,
            quantity=1,
        )
        other_order, _other_item = self.create_order_item(
            customer=customer,
            pickup_point=other_point,
            seller=seller,
            warehouse=warehouse,
            index=2,
            quantity=1,
        )
        ensure_units_for_order(selected_order)
        ensure_units_for_order(other_order)
        shipped_order, _shipped_item = self.create_order_item(
            customer=customer,
            pickup_point=selected_point,
            seller=seller,
            warehouse=warehouse,
            index=3,
            quantity=2,
        )
        shipped_order.delivery_method = DeliveryTypeChoices.TRANSPORT_COMPANY
        shipped_order.transport_company_code = 'cdek'
        shipped_order.delivery_address = 'Test address'
        shipped_order.save(update_fields=['delivery_method', 'transport_company_code', 'delivery_address'])
        ensure_units_for_order(shipped_order)
        now = timezone.now()
        FulfillmentUnit.objects.filter(order=selected_order).update(
            status=FulfillmentUnitStatusChoices.ISSUED,
            received_by=manager,
            received_at=now - timedelta(hours=2),
            issued_by=manager,
            issued_at=now,
        )
        FulfillmentUnit.objects.filter(order=other_order).update(
            status=FulfillmentUnitStatusChoices.ISSUED,
            issued_by=owner,
            issued_at=now,
        )
        for unit in shipped_order.fulfillment_units.all():
            set_unit_status(
                unit=unit,
                status=FulfillmentUnitStatusChoices.IN_DELIVERY,
                user=manager,
                occurred_at=now,
            )
        PickupServiceCharge.objects.create(
            order=selected_order,
            contract=contract,
            pickup_point=selected_point,
            seller=seller,
            calculation='fixed',
            fee_value_snapshot=Decimal('250.00'),
            basis_amount_snapshot=selected_item.retail_price_snapshot,
            amount=250,
            calculated_at=now,
        )

        self.client.force_login(owner)
        today = timezone.localdate().isoformat()
        response = self.client.get(
            reverse('admin:pickup_pickuppoint_statistics'),
            {'start_date': today, 'end_date': today, 'pickup_point': selected_point.pk},
            secure=True,
        )

        cards = {card['title']: card['value'] for card in response.context['statistics']['cards']}
        self.assertEqual(response.status_code, 200)
        self.assertEqual(cards['Выдано заказов'], 1)
        self.assertEqual(cards['Выдано товаров'], 1)
        self.assertEqual(cards['Начислено ПВЗ'], 250)
        self.assertEqual(len(response.context['statistics']['point_rows']), 1)
        self.assertEqual(
            response.context['statistics']['staff_rows'][0]['name'],
            f'{manager.last_name} {manager.first_name}',
        )
        self.assertEqual(response.context['statistics']['staff_rows'][0]['issued'], 1)
        self.assertEqual(response.context['statistics']['staff_rows'][0]['shipped'], 2)
        self.assertEqual(response.context['statistics']['staff_rows'][0]['shipped_orders'], 1)
        self.assertContains(response, 'Отправлено через ТК')


class PickupServiceChargeTests(PickupTestMixin, TestCase):
    def test_completed_pickup_order_accrues_service_charge(self):
        owner = self.create_user(1)
        manager = self.create_user(2)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=seller,
            status=PickupContractStatusChoices.ACTIVE,
            issue_fee_value=Decimal('100.00'),
        )
        order, _order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        ensure_units_for_order(order)
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.ISSUED)
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=manager)
        change_order_status(order, OrderStatusChoices.READY_FOR_PICKUP, user=manager)

        self.assertFalse(order.pickup_service_charges.exists())

        change_order_status(order, OrderStatusChoices.COMPLETED, user=manager)

        charge = order.pickup_service_charges.get()
        self.assertEqual(charge.amount, 100)
        self.assertEqual(charge.created_by, manager)

    def test_transferred_carrier_order_accrues_service_charge(self):
        owner = self.create_user(1)
        manager = self.create_user(2)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=seller,
            status=PickupContractStatusChoices.ACTIVE,
            issue_fee_value=Decimal('100.00'),
        )

        for index, delivery_method in enumerate(
            (DeliveryTypeChoices.TRANSPORT_COMPANY, DeliveryTypeChoices.CITY_COURIER),
            start=1,
        ):
            with self.subTest(delivery_method=delivery_method):
                order, _order_item = self.create_order_item(
                    customer=customer,
                    pickup_point=pickup_point,
                    seller=seller,
                    warehouse=warehouse,
                    index=index,
                    quantity=1,
                )
                order.delivery_method = delivery_method
                order.transport_company_code = 'cdek'
                order.delivery_address = 'Test address'
                order.save(
                    update_fields=['delivery_method', 'transport_company_code', 'delivery_address', 'updated_at']
                )
                ensure_units_for_order(order)
                order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.IN_DELIVERY)
                OrderCargoPlace.objects.create(
                    order=order,
                    number=1,
                    length_cm=10,
                    width_cm=10,
                    height_cm=10,
                    weight_kg=1,
                )
                change_order_status(order, OrderStatusChoices.CONFIRMED, user=manager)
                change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=manager)

                self.assertFalse(order.pickup_service_charges.exists())

                change_order_status(order, OrderStatusChoices.TRANSFERRED_TO_DELIVERY, user=manager)

                charge = order.pickup_service_charges.get()
                self.assertEqual(charge.amount, 100)
                self.assertEqual(charge.basis_amount_snapshot, 1000)
                self.assertEqual(charge.created_by, manager)

    def test_percentage_charge_respects_max_amount(self):
        owner = self.create_user(1)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=seller,
            status=PickupContractStatusChoices.ACTIVE,
            issue_fee_calculation='order_percent',
            issue_fee_value=Decimal('4.25'),
            max_amount=Decimal('400.00'),
        )
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        order_item.retail_price_snapshot = 10_000
        order_item.save(update_fields=['retail_price_snapshot'])
        ensure_units_for_order(order)
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.ISSUED)

        charge = services.accrue_pickup_service_charges(order=order, pickup_point=pickup_point)[0]

        self.assertEqual(charge.basis_amount_snapshot, 10_000)
        self.assertEqual(charge.amount, 400)
        self.assertEqual(charge.finance_operations.get().amount, 400)

    def test_fixed_charge_ignores_percentage_max_amount(self):
        owner = self.create_user(1)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        contract = PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=seller,
            issue_fee_calculation='fixed',
            issue_fee_value=Decimal('500.00'),
            max_amount=Decimal('400.00'),
        )
        order, _order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        ensure_units_for_order(order)
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.ISSUED)

        amount, _basis_amount = services.calculate_pickup_service_charge_amount(order=order, contract=contract)

        self.assertEqual(amount, 500)

    def test_charge_uses_issued_fulfillment_units(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        PickupPointMembership.objects.create(
            pickup_point=pickup_point,
            user=manager,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )
        PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=seller,
            status=PickupContractStatusChoices.ACTIVE,
            issue_fee_calculation='profit_percent',
            issue_fee_value=Decimal('50.00'),
        )
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=2,
        )
        ensure_units_for_order(order)
        apply_order_item_action(
            user=manager,
            order=order,
            order_item_id=order_item.pk,
            action='delivered',
            count=2,
        )
        apply_order_item_action(
            user=manager,
            order=order,
            order_item_id=order_item.pk,
            action='issued',
            count=1,
        )

        charge = order.pickup_service_charges.get()
        self.assertEqual(charge.basis_amount_snapshot, 400)
        self.assertEqual(charge.amount, 200)
        self.assertEqual(
            FulfillmentUnit.objects.filter(status=FulfillmentUnitStatusChoices.ISSUED).count(),
            1,
        )


class PickupIssueSessionAmountTests(PickupTestMixin, TestCase):
    def test_session_amount_uses_discounted_price_for_each_selected_unit(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=2,
        )
        order_item.discount_snapshot = 125
        order_item.save(update_fields=['discount_snapshot', 'updated_at'])
        ensure_units_for_order(order)

        session = issue_services.start_issue_session(
            order=order,
            pickup_point=pickup_point,
            manager=manager,
            taken_units=list(order.fulfillment_units.all()),
        )

        self.assertEqual(session.amount, 1750)
        response = self.client.get(reverse('pvz_page', args=(pickup_point.pk,)), secure=True)
        self.assertContains(response, 'скидка 125 ₽')
        self.assertContains(response, '1\xa0750 ₽')
        self.assertContains(response, 'form="pickup-payment-form"')
        self.assertContains(response, f'name="issue_amount" value="{response.context["amount"]}"')
        self.assertNotContains(response, 'Построить маршрут')

    def test_session_amount_includes_delivery_and_assembly(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        order, _order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        order.delivery_price_snapshot = 300
        order.assembly_price_snapshot = 200
        order.save()
        ensure_units_for_order(order)

        session = issue_services.start_issue_session(
            order=order,
            pickup_point=pickup_point,
            manager=manager,
            taken_units=list(order.fulfillment_units.all()),
        )

        self.assertEqual(session.amount, 1500)

    def test_session_amount_refreshes_after_service_change(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        order, _order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        ensure_units_for_order(order)
        session = issue_services.start_issue_session(
            order=order,
            pickup_point=pickup_point,
            manager=manager,
            taken_units=list(order.fulfillment_units.all()),
        )

        order.delivery_price_snapshot = 300
        order.assembly_price_snapshot = 200
        order.save()
        session = issue_services.refresh_session_amount(session)

        self.assertEqual(session.amount, 1500)

    def test_complete_issue_notifies_seller_about_issued_units(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        PickupPointMembership.objects.create(
            pickup_point=pickup_point,
            user=manager,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=2,
        )
        ensure_units_for_order(order)
        apply_order_item_action(
            user=manager,
            order=order,
            order_item_id=order_item.pk,
            action='delivered',
            count=2,
        )
        selected_unit = order.fulfillment_units.order_by('pk').first()
        session = issue_services.start_issue_session(
            order=order,
            pickup_point=pickup_point,
            manager=manager,
            taken_units=[selected_unit],
        )
        session.status = PickupIssueSessionStatusChoices.PAID
        session.save(update_fields=['status', 'updated_at'])

        with patch('order.notifications._send_to_user') as send:
            with self.captureOnCommitCallbacks(execute=True):
                issue_services.complete_issue(session, manager=manager)

        self.assertEqual(
            [(call.args[0], call.args[1]['title']) for call in send.call_args_list],
            [(owner, 'Заказ выдан покупателю')],
        )


class PickupPublicPaymentReturnTests(PickupTestMixin, TestCase):
    def create_session(self, *, quantity=1, start=True):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        order, _order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=quantity,
        )
        ensure_units_for_order(order)
        session = (
            issue_services.start_issue_session(
                order=order,
                pickup_point=pickup_point,
                manager=manager,
                taken_units=list(order.fulfillment_units.order_by('unit_number')[:1]),
            )
            if start
            else None
        )
        return pickup_point, order, session

    @staticmethod
    def payment_form(session):
        return {'issue_session': str(session.pk), 'issue_amount': str(session.amount)}

    def test_canceling_order_closes_issue_and_late_payment_still_goes_to_refund(self):
        pickup_point, order, session = self.create_session()
        reserved_session, _ = issue_services._reserve_session_payment(session)
        payment = reserved_session.payment
        payment.provider_payment_id = 'yk-late-issue'
        payment.save(update_fields=['provider_payment_id'])

        change_order_status(order, OrderStatusChoices.CANCELED)
        self.assertIsNone(issue_services.get_active_session(pickup_point))
        state = ProviderPaymentState(
            provider_payment_id='yk-late-issue', status='succeeded', paid=True, amount=session.amount
        )
        payment = apply_provider_payment_state(state)
        apply_provider_payment_state(state)
        session.refresh_from_db()
        self.assertEqual(session.status, PickupIssueSessionStatusChoices.CANCELED)
        self.assertEqual(session.payment_id, payment.pk)
        self.assertTrue(payment.refunds.exists())

    @override_settings(YOOKASSA_SHOP_ID='shop', YOOKASSA_SECRET_KEY='secret')
    def test_first_ambiguous_failure_needs_reconciliation_but_definitive_rejection_allows_cancel(self):
        pickup_point, _order, session = self.create_session()
        rejection = BadRequestError({'code': 'invalid_request'})
        with patch('yookassa.Payment.create', side_effect=TimeoutError), self.assertRaises(PaymentProviderError):
            issue_services.create_session_payment_link(session)
        session.refresh_from_db()
        payment = session.payment
        provider = get_payment_provider(payment.provider)
        with patch('yookassa.Payment.create', side_effect=rejection), self.assertRaises(PaymentProviderError):
            provider.create_payment(payment)
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatusChoices.CREATED)
        payment.creation_started_at -= timedelta(hours=24)
        payment.save(update_fields=['creation_started_at'])
        with self.assertRaisesMessage(issue_services.IssueSessionError, f'Сверьте платёж №{payment.pk}'):
            issue_services.cancel_session(session)

        # Ручное подтверждение отсутствия платежа даёт завершить старый сеанс.
        payment.status = PaymentStatusChoices.CANCELED
        payment.save(update_fields=['status'])
        with patch('yookassa.Payment.create', side_effect=rejection), self.assertRaises(PaymentProviderError):
            issue_services.create_session_payment_link(session)
        session.refresh_from_db()
        self.assertNotEqual(session.payment_id, payment.pk)
        self.assertEqual(session.payment.status, PaymentStatusChoices.CANCELED)
        issue_services.cancel_session(session)
        self.assertIsNone(issue_services.get_active_session(pickup_point))

    def test_pvz_pay_return_url_points_to_pvz_page(self):
        pickup_point, order, session = self.create_session()
        pay_url = reverse('pvz_pay', args=(pickup_point.pk,))

        with patch(
            'pickup.issue_services.create_session_payment_link',
            return_value='https://pay.example.test/pvz',
        ) as create_link:
            response = self.client.post(pay_url, self.payment_form(session), secure=True)

        return_url = create_link.call_args.kwargs['return_url']
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, 'https://pay.example.test/pvz')
        self.assertFalse(create_link.call_args.kwargs['save_payment_method'])
        self.assertTrue(return_url.endswith(reverse('pvz_page', args=(pickup_point.pk,))))
        self.assertNotIn(f'/order/{order.number}', return_url)

    def test_pvz_pay_shows_provider_error_after_redirect(self):
        pickup_point, _order, session = self.create_session()

        with patch('pickup.issue_services.create_session_payment_link', side_effect=PaymentProviderError):
            response = self.client.post(
                reverse('pvz_pay', args=(pickup_point.pk,)), self.payment_form(session), secure=True, follow=True
            )

        self.assertContains(response, 'name="save_card" disabled')
        self.assertNotContains(response, 'name="save_card" checked')
        self.assertContains(response, 'Платёжный сервис недоступен, попробуйте позже.')

    def test_sms_and_pvz_use_same_payment_for_selected_quantity(self):
        pickup_point, order, session = self.create_session(quantity=2)
        order_url = reverse('public_order_page', args=(order.number,))
        pay_url = reverse('pvz_pay', args=(pickup_point.pk,))
        payment_url = 'https://pay.example.test/session'
        payment_form = self.payment_form(session)
        pending = ProviderPaymentState(
            provider_payment_id='yk-session', status='pending', paid=False, amount=session.amount
        )

        def create_payment(payment, **options):
            session.refresh_from_db()
            self.assertEqual(session.payment_id, payment.pk)
            self.assertEqual(payment.amount, 1000)
            self.assertEqual(payment.payment_type, PaymentTypeChoices.COD)
            self.assertEqual(len(options['receipt_items']), 1)
            self.assertTrue(options['return_url'].endswith(order_url))

            # Пока запрос ещё выполняется, на ПВЗ уже виден зарезервированный платёж.
            response = self.client.post(pay_url, payment_form, secure=True)
            self.assertEqual(response.status_code, 302)
            self.assertNotEqual(response.url, payment_url)
            with self.assertRaisesMessage(ValidationError, 'Оплата уже начата'):
                issue_services.charge_session_with_card(session, card=None)
            return ProviderPaymentResult(provider_payment_id='yk-session', confirmation_url=payment_url)

        response = self.client.get(order_url, secure=True)
        self.assertEqual(response.context['amount'], 1000)
        self.assertEqual(response.context['items'][0]['quantity'], 1)
        self.assertContains(response, 'name="issue_session"')
        with patch('payment.base.get_payment_provider') as get_provider:
            provider = get_provider.return_value
            provider.create_payment.side_effect = create_payment
            provider.fetch_payment.return_value = pending
            stale = self.client.post(order_url, secure=True)
            self.assertContains(stale, 'Состав заказа изменился')
            stale_amount = self.client.post(order_url, {**payment_form, 'issue_amount': '2000'}, secure=True)
            self.assertContains(stale_amount, 'Сумма выдачи изменилась')
            stale_pvz = self.client.post(pay_url, {**payment_form, 'issue_session': '0'}, secure=True)
            self.assertEqual(stale_pvz.url, reverse('pvz_page', args=(pickup_point.pk,)))
            provider.create_payment.assert_not_called()

            self.assertEqual(self.client.post(order_url, payment_form, secure=True).url, payment_url)
            self.assertEqual(self.client.post(pay_url, payment_form, secure=True).url, payment_url)
            provider.create_payment.assert_called_once()
        self.assertEqual(order.payments.count(), 1)

        apply_provider_payment_state(
            ProviderPaymentState(provider_payment_id='yk-session', status='succeeded', paid=True, amount=1000)
        )
        session.refresh_from_db()
        self.assertEqual(session.status, PickupIssueSessionStatusChoices.PAID)
        response = self.client.get(order_url, secure=True)
        self.assertEqual(response.context['paid_amount'], 1000)
        self.assertFalse(response.context['can_pay'])
        selected_id = session.taken_units.get().pk
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.DELIVERED)
        issue_services.complete_issue(session, manager=session.manager)
        self.assertEqual(order.fulfillment_units.get(pk=selected_id).status, FulfillmentUnitStatusChoices.ISSUED)
        self.assertEqual(
            order.fulfillment_units.exclude(pk=selected_id).get().status, FulfillmentUnitStatusChoices.RETURN_PENDING
        )

    def test_full_payment_cannot_be_created_during_active_issue(self):
        _pickup_point, order, _session = self.create_session()
        with self.assertRaisesMessage(ValidationError, 'Открыта выдача'):
            create_payment_for_order(order=order)
        self.assertFalse(order.payments.exists())

    def test_unresolved_full_payment_blocks_starting_issue(self):
        pickup_point, order, _session = self.create_session(start=False)
        payment = order.payments.create(
            status=PaymentStatusChoices.PENDING, provider=PaymentProviderChoices.YOOKASSA, amount=order.total_snapshot
        )
        options = {
            'order': order,
            'pickup_point': pickup_point,
            'manager': pickup_point.owner,
            'taken_units': list(order.fulfillment_units.all()),
        }
        with self.assertRaisesMessage(ValidationError, 'Покупатель уже начал оплату'):
            issue_services.start_issue_session(**options)
        self.assertFalse(order.issue_sessions.exists())

        payment.provider_payment_id = 'yk-full'
        payment.save(update_fields=['provider_payment_id'])
        with patch('payment.base.get_payment_provider') as get_provider:
            get_provider.return_value.fetch_payment.return_value = ProviderPaymentState(
                provider_payment_id='yk-full', status='succeeded', paid=True, amount=payment.amount
            )
            issue_services.reconcile_previous_order_payments(order)
        with self.assertRaisesMessage(ValidationError, 'Заказ уже оплачен'):
            issue_services.start_issue_session(**options)
        self.assertFalse(order.issue_sessions.exists())

    def test_pvz_return_without_payment_redirects_to_pvz_page(self):
        pickup_point, _order, _session = self.create_session()

        response = self.client.get(reverse('pvz_return', args=(pickup_point.pk,)), secure=True)

        self.assertRedirects(
            response,
            reverse('pvz_page', args=(pickup_point.pk,)),
            fetch_redirect_response=False,
        )

    def test_pvz_return_after_payment_redirects_to_order_page(self):
        pickup_point, order, session = self.create_session()
        session.status = PickupIssueSessionStatusChoices.PAID
        session.save(update_fields=['status', 'updated_at'])

        response = self.client.get(reverse('pvz_return', args=(pickup_point.pk,)), secure=True)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f'https://{settings.DOMAIN}/order/{order.number}')
