from decimal import Decimal
from pathlib import Path
from datetime import time
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, RequestFactory
from django.urls import reverse
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError, PermissionDenied
from django.contrib.gis.geos import Point
from django.core.files.storage import FileSystemStorage
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile

from geo.models import City, Region, Country, District
from fulfillment import services
from order.admin import OrderAdmin
from order.models import Order, OrderItem, OrderStatusChoices, DeliveryTypeChoices
from payment.admin import OrderPaymentAdmin
from pickup.models import (
    PickupPoint,
    PickupServiceCharge,
    PickupPointMembership,
    PickupPointSellerContract,
    PickupContractStatusChoices,
    PickupFeeCalculationChoices,
    PickupServiceChargeTypeChoices,
    PickupServiceChargeStatusChoices,
)
from seller.models import Seller, Warehouse, SellerBranch
from catalog.models import Brand, Product, Category, PartType
from finance.models import FinanceOperation, FinanceOperationTypeChoices
from payment.models import OrderPayment, PaymentStatusChoices, PaymentProviderChoices
from fulfillment.admin import FulfillmentUnitAdmin, MSG_ORDER_OTHER_PICKUP
from fulfillment.models import (
    SupplierReturn,
    FulfillmentUnit,
    FulfillmentEvent,
    FulfillmentAttachment,
    SupplierReturnStatusChoices,
    FulfillmentUnitStatusChoices,
)
from pickup.permissions import PickupPointRoleChoices, PickupPointMembershipStatusChoices


User = get_user_model()


class FulfillmentTestMixin:
    def create_user(self, index: int, *, staff: bool = False, superuser: bool = False):
        create = User.objects.create_superuser if superuser else User.objects.create_user
        return create(
            username=f'fulfillment-user-{index}',
            email=f'fulfillment-user-{index}@example.com',
            phone=f'+79990400{index:03d}',
            first_name='Иван',
            last_name=f'Петров-{index}',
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
            name=f'Екатеринбург Fulfillment {index}',
            location=Point(x=60.6057 + index, y=56.8389, srid=settings.SRID),
        )

    def create_seller_stack(self, owner, city, index: int):
        seller = Seller.objects.create(
            owner=owner,
            name=f'Fulfillment Seller {index}',
            slug=f'fulfillment-seller-{index}',
            inn=f'77123456{index:02d}',
            kpp=f'77371{index:04d}',
            ogrn=f'1027702142{index:03d}',
        )
        branch = SellerBranch.objects.create(seller=seller, city=city)
        warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name=f'Fulfillment Warehouse {index}',
            address=f'Fulfillment Warehouse address {index}',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        return seller, warehouse

    def create_product(self, seller, index: int = 1):
        brand = Brand.objects.create(name=f'Fulfillment Brand {index}', slug=f'fulfillment-brand-{index}')
        category = Category.add_root(name=f'Fulfillment Category {index}', slug=f'fulfillment-category-{index}')
        part_type = PartType.objects.create(
            category=category,
            name=f'Fulfillment Part {index}',
            slug=f'fulfillment-part-{index}',
        )
        return Product.objects.create(
            seller=seller,
            brand=brand,
            category=category,
            part_type=part_type,
            sku=f'FULFILLMENT-SKU-{index}',
            oem=f'FULFILLMENT-OEM-{index}',
            name=f'Fulfillment Product {index}',
            slug=f'fulfillment-product-{index}',
        )

    def create_pickup_point(self, owner, city, index: int = 1):
        return PickupPoint.objects.create(
            owner=owner,
            city=city,
            name=f'Fulfillment Pickup {index}',
            slug=f'fulfillment-pickup-{index}',
            address=f'Fulfillment Pickup address {index}',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )

    def create_order_item(self, *, customer, pickup_point, seller, warehouse, index: int = 1, quantity: int = 4):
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

    def create_manager_membership(self, *, manager, pickup_point):
        return PickupPointMembership.objects.create(
            pickup_point=pickup_point,
            user=manager,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )


class FulfillmentUnitTests(FulfillmentTestMixin, TestCase):
    def test_validation_handles_missing_unit_number(self):
        with self.assertRaises(ValidationError) as error:
            FulfillmentUnit().full_clean()

        self.assertIn('unit_number', error.exception.message_dict)

    def test_carrier_destination_uses_company_display_name(self):
        owner = self.create_user(1)
        city = self.create_city()
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        unit = FulfillmentUnit(
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            transport_company_code='luch',
            network_pickup_point=pickup_point,
        )

        self.assertEqual(unit.destination_display, f'Луч из {pickup_point}')

    def test_unit_amount_and_profit_include_per_unit_discount(self):
        owner = self.create_user(1, staff=True)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        order_item.discount_snapshot = 150
        order_item.save(update_fields=['discount_snapshot', 'updated_at'])

        unit = services.ensure_units_for_order(order)[0]

        self.assertEqual(unit.retail_amount, 850)
        self.assertEqual(unit.profit_amount, 250)

    def test_ensure_units_creates_one_unit_per_order_item_quantity(self):
        owner = self.create_user(1, staff=True)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=4,
        )

        units = services.ensure_units_for_order(order)

        self.assertEqual(len(units), 4)
        self.assertEqual(set(FulfillmentUnit.objects.values_list('unit_number', flat=True)), {1, 2, 3, 4})
        self.assertEqual(FulfillmentUnit.objects.filter(order_item=order_item).count(), 4)
        self.assertEqual(FulfillmentUnit.objects.first().network_pickup_point, pickup_point)

    def test_partial_delivery_and_customer_refusal_work_per_unit(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=4,
        )
        services.ensure_units_for_order(order)

        services.apply_order_item_action(
            user=manager,
            order=order,
            order_item_id=order_item.pk,
            action='delivered',
            count=2,
        )
        self.assertEqual(FulfillmentUnit.objects.filter(status=FulfillmentUnitStatusChoices.DELIVERED).count(), 2)
        self.assertEqual(FulfillmentUnit.objects.filter(status=FulfillmentUnitStatusChoices.IN_TRANSIT).count(), 2)

        services.apply_order_item_action(
            user=manager,
            order=order,
            order_item_id=order_item.pk,
            action='return_pending',
            count=1,
        )

        refused_unit = FulfillmentUnit.objects.get(status=FulfillmentUnitStatusChoices.RETURN_PENDING)
        self.assertEqual(refused_unit.refused_by, manager)
        self.assertIsNotNone(refused_unit.refused_at)
        self.assertEqual(FulfillmentUnit.objects.filter(status=FulfillmentUnitStatusChoices.ISSUED).count(), 0)
        self.assertEqual(FulfillmentEvent.objects.count(), 5)

    def test_manager_cannot_receive_units_from_foreign_pickup_point(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        own_point = self.create_pickup_point(owner=owner, city=city, index=1)
        other_point = self.create_pickup_point(owner=owner, city=city, index=2)
        self.create_manager_membership(manager=manager, pickup_point=own_point)
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=other_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)

        with self.assertRaises(PermissionDenied):
            services.apply_order_item_action(
                user=manager,
                order=order,
                order_item_id=order_item.pk,
                action='delivered',
                count=1,
            )

    def test_issued_units_accrue_pickup_service_charge(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=seller,
            status=PickupContractStatusChoices.ACTIVE,
            issue_fee_value=Decimal('10.00'),
        )
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=1
        )

        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='issued', count=1
        )

        charge = order.pickup_service_charges.get()
        self.assertEqual(charge.amount, 10)
        self.assertEqual(charge.basis_amount_snapshot, 1000)

    def test_returned_units_accrue_pickup_supplier_return_charge(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=seller,
            status=PickupContractStatusChoices.ACTIVE,
            return_fee_value=Decimal('30.00'),
        )
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=2,
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=2
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='return_pending', count=2
        )

        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='returned', count=2
        )

        charge = order.pickup_service_charges.get(charge_type=PickupServiceChargeTypeChoices.SUPPLIER_RETURN)
        self.assertEqual(charge.amount, 30)
        self.assertEqual(charge.seller, seller)
        self.assertEqual(charge.pickup_point, pickup_point)

        operation = FinanceOperation.objects.get(
            type=FinanceOperationTypeChoices.PICKUP_REWARD,
            pickup_charge=charge,
        )
        self.assertEqual(operation.amount, 30)
        self.assertIsNone(operation.employee)
        self.assertEqual(operation.order, order)

        from pickup import services as pickup_services

        repeated = pickup_services.accrue_pickup_supplier_return_charges(
            order=order,
            pickup_point=pickup_point,
            created_by=manager,
        )
        self.assertEqual(repeated[0].pk, charge.pk)
        self.assertEqual(
            FinanceOperation.objects.filter(
                type=FinanceOperationTypeChoices.PICKUP_REWARD,
                pickup_charge=charge,
            ).count(),
            1,
        )

    def test_returned_remainder_after_partial_issue_does_not_accrue_supplier_return_charge(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=seller,
            status=PickupContractStatusChoices.ACTIVE,
            return_fee_value=Decimal('30.00'),
        )
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=2,
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=2
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='issued', count=1
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='return_pending', count=1
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='returned', count=1
        )

        self.assertFalse(
            order.pickup_service_charges.filter(charge_type=PickupServiceChargeTypeChoices.SUPPLIER_RETURN).exists()
        )
        self.assertFalse(
            FinanceOperation.objects.filter(
                type=FinanceOperationTypeChoices.PICKUP_REWARD,
                pickup_charge__order=order,
                pickup_charge__charge_type=PickupServiceChargeTypeChoices.SUPPLIER_RETURN,
            ).exists()
        )


class FulfillmentAdminTests(FulfillmentTestMixin, TestCase):
    def test_canceled_order_receive_badge_warns_about_supplier_return(self):
        meta = FulfillmentUnitAdmin._delivery_meta(Order(status=OrderStatusChoices.CANCELED))

        self.assertEqual(meta['label'], 'Заказ отменён — можно отказаться при курьере')
        self.assertEqual(meta['variant'], 'danger')

    def test_canceled_order_receive_offers_refusal_or_acceptance_for_return(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, _order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=2,
        )
        order.status = OrderStatusChoices.CANCELED
        order.save(update_fields=['status', 'updated_at'])
        units = services.ensure_units_for_order(order)
        self.client.force_login(manager)

        response = self.client.get(reverse('admin:fulfillment_fulfillmentunit_receive'), secure=True)
        self.assertContains(response, 'Отказаться при курьере')
        self.assertContains(response, 'Принять для последующего возврата')

        self.client.post(
            reverse('admin:fulfillment_fulfillmentunit_receive'),
            {'unit_id': units[0].pk, 'action': 'refuse_at_courier'},
            secure=True,
        )
        self.client.post(
            reverse('admin:fulfillment_fulfillmentunit_receive'),
            {'unit_id': units[1].pk, 'action': 'accept_for_return'},
            secure=True,
        )
        units[0].refresh_from_db()
        units[1].refresh_from_db()
        self.assertEqual(units[0].status, FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT)
        self.assertEqual(units[1].status, FulfillmentUnitStatusChoices.RETURN_PENDING)

    def test_fulfillment_units_cannot_be_created_manually(self):
        request = RequestFactory().get('/admin/fulfillment/fulfillmentunit/add/')
        request.user = self.create_user(1, staff=True, superuser=True)

        self.assertFalse(FulfillmentUnitAdmin(FulfillmentUnit, admin.site).has_add_permission(request))

    def test_supplier_return_add_requires_unit_created_from_order(self):
        superuser = self.create_user(1, staff=True, superuser=True)
        city = self.create_city()
        _seller, warehouse = self.create_seller_stack(owner=superuser, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=superuser, city=city)
        self.client.force_login(superuser)

        response = self.client.post(
            reverse('admin:fulfillment_supplierreturn_add'),
            {'pickup_point': pickup_point.pk, 'warehouse': warehouse.pk, 'units': []},
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Сначала оформите возврат товара из заказа')
        self.assertFalse(SupplierReturn.objects.exists())

    def test_workplace_search_redirects_to_filtered_unit_changelist(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, _ = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        self.client.force_login(manager)

        response = self.client.get(
            reverse('admin:fulfillment_fulfillmentunit_workplace_search'),
            {'q': str(order.number)},
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse('admin:order_order_issue', args=(order.pk,)),
        )

    def test_workplace_search_shows_other_pickup_point_address(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        own_point = self.create_pickup_point(owner=owner, city=city, index=1)
        other_point = self.create_pickup_point(owner=owner, city=city, index=2)
        self.create_manager_membership(manager=manager, pickup_point=own_point)
        order, _ = self.create_order_item(
            customer=customer,
            pickup_point=other_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        self.client.force_login(manager)

        response = self.client.get(
            reverse('admin:fulfillment_fulfillmentunit_workplace_search'),
            {'q': str(order.number)},
            secure=True,
            follow=True,
        )

        messages_list = list(response.context['messages'])
        self.assertEqual(len(messages_list), 1)
        self.assertEqual(messages_list[0].level, messages.WARNING)
        self.assertEqual(
            messages_list[0].message,
            MSG_ORDER_OTHER_PICKUP.format(address='Fulfillment Pickup address 2'),
        )

    def test_receive_workplace_receives_one_unit(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, _order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=4,
        )
        services.ensure_units_for_order(order)
        self.client.force_login(manager)
        unit = FulfillmentUnit.objects.filter(order=order).order_by('unit_number').first()

        response = self.client.post(
            reverse('admin:fulfillment_fulfillmentunit_receive'),
            {'unit_id': unit.pk, 'action': 'accept'},
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(FulfillmentUnit.objects.filter(status=FulfillmentUnitStatusChoices.DELIVERED).count(), 1)
        self.assertEqual(FulfillmentUnit.objects.filter(status=FulfillmentUnitStatusChoices.IN_TRANSIT).count(), 3)

    def test_receive_workplace_shows_transport_company_units_for_linked_pickup_point(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        product = self.create_product(seller=seller)
        order = Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            tracking_number='TC-1',
            delivery_address='Recipient address',
        )
        OrderItem.objects.create(
            order=order,
            seller=seller,
            warehouse=warehouse,
            product=product,
            quantity=1,
            retail_price_snapshot=1000,
            wholesale_price_snapshot=600,
        )
        services.ensure_units_for_order(order)
        unit = FulfillmentUnit.objects.get(order=order)
        self.client.force_login(manager)

        response = self.client.get(reverse('admin:fulfillment_fulfillmentunit_receive'), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, product.name)
        self.assertContains(response, product.brand.name)
        self.assertContains(response, str(unit.order.number))

    def test_network_pickup_order_assembles_after_first_unit_and_ready_after_all_units(self):
        owner = self.create_user(1, staff=True)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        product = self.create_product(seller=seller)
        order = Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            status=OrderStatusChoices.CONFIRMED,
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            network_pickup_point=pickup_point,
        )
        OrderItem.objects.create(
            order=order,
            seller=seller,
            warehouse=warehouse,
            product=product,
            quantity=2,
            retail_price_snapshot=1000,
            wholesale_price_snapshot=600,
        )
        services.ensure_units_for_order(order)
        units = list(FulfillmentUnit.objects.filter(order=order).order_by('unit_number'))

        services.set_unit_status(
            unit=units[0],
            status=FulfillmentUnitStatusChoices.DELIVERED,
            user=owner,
            comment='Первый товар принят в ПВЗ',
        )
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatusChoices.ASSEMBLING)

        services.set_unit_status(
            unit=units[1],
            status=FulfillmentUnitStatusChoices.DELIVERED,
            user=owner,
            comment='Все товары приняты в ПВЗ',
        )
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatusChoices.READY_FOR_PICKUP)

    def test_transport_company_order_assembles_after_first_unit_and_awaits_assembly_after_all_units(self):
        owner = self.create_user(1, staff=True)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        product = self.create_product(seller=seller)
        order = Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            status=OrderStatusChoices.CONFIRMED,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Recipient address',
        )
        OrderItem.objects.create(
            order=order,
            seller=seller,
            warehouse=warehouse,
            product=product,
            quantity=2,
            retail_price_snapshot=1000,
            wholesale_price_snapshot=600,
        )
        services.ensure_units_for_order(order)
        units = list(FulfillmentUnit.objects.filter(order=order).order_by('unit_number'))

        services.set_unit_status(
            unit=units[0],
            status=FulfillmentUnitStatusChoices.DELIVERED,
            user=owner,
            comment='Первый товар принят в ПВЗ',
        )
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatusChoices.ASSEMBLING)

        services.set_unit_status(
            unit=units[1],
            status=FulfillmentUnitStatusChoices.DELIVERED,
            user=owner,
            comment='Все товары приняты в ПВЗ',
        )

        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatusChoices.AWAITING_ASSEMBLY)

    def test_dashboard_receive_card_counts_transport_company_units_for_linked_pickup_point(self):
        from project.unfold import dashboard_callback

        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        product = self.create_product(seller=seller)
        order = Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Recipient address',
        )
        OrderItem.objects.create(
            order=order,
            seller=seller,
            warehouse=warehouse,
            product=product,
            quantity=1,
            retail_price_snapshot=1000,
            wholesale_price_snapshot=600,
        )
        services.ensure_units_for_order(order)
        request = RequestFactory().get('/admin/')
        request.user = manager

        context = dashboard_callback(request, {})
        in_transit_card = next(card for card in context['pickup_mws']['cards'] if card['title'] == 'В пути')

        self.assertEqual(in_transit_card['metric'], '1 (1 тов.)')

    def test_pickup_manager_with_global_view_permissions_is_scoped_to_own_pickup_point(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        own_point = self.create_pickup_point(owner=owner, city=city, index=1)
        other_point = self.create_pickup_point(owner=owner, city=city, index=2)
        self.create_manager_membership(manager=manager, pickup_point=own_point)
        manager.user_permissions.add(
            Permission.objects.get(content_type__app_label='order', codename='view_order'),
            Permission.objects.get(content_type__app_label='payment', codename='view_orderpayment'),
            Permission.objects.get(content_type__app_label='fulfillment', codename='view_fulfillmentunit'),
        )
        own_order, _own_item = self.create_order_item(
            customer=customer,
            pickup_point=own_point,
            seller=seller,
            warehouse=warehouse,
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
        services.ensure_units_for_order(own_order)
        services.ensure_units_for_order(other_order)
        own_payment = OrderPayment.objects.create(order=own_order, amount=1000)
        other_payment = OrderPayment.objects.create(order=other_order, amount=1000)
        own_unit = own_order.fulfillment_units.get()
        other_unit = other_order.fulfillment_units.get()
        request = RequestFactory().get('/admin/')
        request.user = manager

        order_admin = OrderAdmin(Order, admin.site)
        payment_admin = OrderPaymentAdmin(OrderPayment, admin.site)
        unit_admin = FulfillmentUnitAdmin(FulfillmentUnit, admin.site)

        self.assertIn(own_order, order_admin.get_queryset(request))
        self.assertNotIn(other_order, order_admin.get_queryset(request))
        self.assertTrue(order_admin.has_view_permission(request, own_order))
        self.assertFalse(order_admin.has_view_permission(request, other_order))

        self.assertIn(own_payment, payment_admin.get_queryset(request))
        self.assertNotIn(other_payment, payment_admin.get_queryset(request))
        self.assertTrue(payment_admin.has_view_permission(request, own_payment))
        self.assertFalse(payment_admin.has_view_permission(request, other_payment))

        self.assertIn(own_unit, unit_admin.get_queryset(request))
        self.assertNotIn(other_unit, unit_admin.get_queryset(request))
        self.assertTrue(unit_admin.has_view_permission(request, own_unit))
        self.assertFalse(unit_admin.has_view_permission(request, other_unit))

        workplace_units = unit_admin._get_workplace_queryset(
            request,
            {FulfillmentUnitStatusChoices.CREATED, FulfillmentUnitStatusChoices.IN_TRANSIT},
        )
        self.assertIn(own_unit, workplace_units)
        self.assertNotIn(other_unit, workplace_units)
        self.assertEqual(list(unit_admin._get_workplace_pickup_points(request)), [own_point])

        own_return = SupplierReturn.objects.create(pickup_point=own_point, warehouse=warehouse)
        other_return = SupplierReturn.objects.create(pickup_point=other_point, warehouse=warehouse)
        self.assertIn(own_return, unit_admin._scoped_supplier_returns(request))
        self.assertNotIn(other_return, unit_admin._scoped_supplier_returns(request))

    def test_saved_fulfillment_unit_identity_fields_are_readonly(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, _order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        unit = order.fulfillment_units.get()
        request = RequestFactory().get('/admin/fulfillment/fulfillmentunit/add/')
        request.user = manager
        unit_admin = FulfillmentUnitAdmin(FulfillmentUnit, admin.site)

        self.assertNotIn('order', unit_admin.get_readonly_fields(request, None))
        self.assertNotIn('order_item', unit_admin.get_readonly_fields(request, None))
        self.assertNotIn('product', unit_admin.get_readonly_fields(request, None))
        self.assertIn('order', unit_admin.get_readonly_fields(request, unit))
        self.assertIn('order_item', unit_admin.get_readonly_fields(request, unit))
        self.assertIn('product', unit_admin.get_readonly_fields(request, unit))

    def test_unit_changelist_has_no_direct_issue_action(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=1
        )
        unit = FulfillmentUnit.objects.get(order=order)
        self.client.force_login(manager)

        response = self.client.get(reverse('admin:fulfillment_fulfillmentunit_changelist'), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Выдать')
        self.assertContains(response, reverse('admin:fulfillment_fulfillmentunit_change', args=(unit.pk,)))
        unit.refresh_from_db()
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.DELIVERED)

    def test_receive_workplace_requires_reason_for_damaged_action(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, _order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        unit = FulfillmentUnit.objects.get(order=order)
        self.client.force_login(manager)

        response = self.client.post(
            reverse('admin:fulfillment_fulfillmentunit_receive'),
            {'unit_id': unit.pk, 'action': 'reject'},
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        unit.refresh_from_db()
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.CREATED)

    def test_supplier_return_workplace_returns_refused_units_to_supplier(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=seller,
            status=PickupContractStatusChoices.ACTIVE,
            return_fee_value=Decimal('30.00'),
        )
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=2,
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=2
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='return_pending', count=2
        )
        units = list(order.fulfillment_units.order_by('pk'))

        # Суперпользователь формирует согласованный документ возврата.
        supplier_return = SupplierReturn.objects.create(
            pickup_point=pickup_point,
            warehouse=warehouse,
            created_by=owner,
        )
        supplier_return.units.set(units)

        self.client.force_login(manager)
        response = self.client.post(
            reverse('admin:fulfillment_fulfillmentunit_supplier_returns'),
            {
                'action': 'confirm_handover',
                'supplier_return_id': supplier_return.pk,
                'unit_id': [unit.pk for unit in units],
            },
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            FulfillmentUnit.objects.filter(order=order, status=FulfillmentUnitStatusChoices.RETURNED).count(),
            2,
        )
        supplier_return.refresh_from_db()
        self.assertEqual(supplier_return.status, SupplierReturnStatusChoices.COMPLETED)
        self.assertEqual(supplier_return.completed_by, manager)
        self.assertIsNotNone(supplier_return.completed_at)
        charge = order.pickup_service_charges.get(charge_type=PickupServiceChargeTypeChoices.SUPPLIER_RETURN)
        self.assertEqual(charge.amount, 30)

    def test_supplier_return_admin_add_keeps_uploaded_act_document(self):
        superuser = self.create_user(1, staff=True, superuser=True)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=superuser, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=superuser, city=city)
        order, _ = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        unit = order.fulfillment_units.get()
        unit.status = FulfillmentUnitStatusChoices.RETURN_PENDING
        unit.save(update_fields=['status', 'updated_at'])
        field = SupplierReturn._meta.get_field('act_document')
        original_storage = field.storage

        with TemporaryDirectory() as tmpdir:
            field.storage = FileSystemStorage(location=tmpdir)
            try:
                self.client.force_login(superuser)
                get_response = self.client.get(reverse('admin:fulfillment_supplierreturn_add'), secure=True)
                self.assertContains(get_response, 'enctype="multipart/form-data"')

                response = self.client.post(
                    reverse('admin:fulfillment_supplierreturn_add'),
                    {
                        'pickup_point': pickup_point.pk,
                        'warehouse': warehouse.pk,
                        'act_document': SimpleUploadedFile(
                            name='supplier-return.pdf',
                            content=b'%PDF-1.4 supplier return',
                            content_type='application/pdf',
                        ),
                        'act_number': 'A-1',
                        'act_date': '2026-06-30',
                        'units': [unit.pk],
                        'comment': '',
                        '_continue': 'Сохранить и продолжить',
                    },
                    secure=True,
                )
                supplier_return = SupplierReturn.objects.get()
            finally:
                field.storage = original_storage

            self.assertEqual(response.status_code, 302)
            self.assertTrue(supplier_return.act_document.name)
            self.assertTrue((Path(tmpdir) / supplier_return.act_document.name).exists())

    def test_supplier_return_admin_add_notifies_pvz_owner_and_manager_after_units_saved(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        superuser = self.create_user(3, staff=True, superuser=True)
        customer = self.create_user(4)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, _ = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        unit = order.fulfillment_units.get()
        unit.status = FulfillmentUnitStatusChoices.RETURN_PENDING
        unit.save(update_fields=['status', 'updated_at'])
        supplier_return = SupplierReturn.objects.create(
            pickup_point=pickup_point,
            warehouse=warehouse,
            created_by=superuser,
        )

        class Form:
            instance = supplier_return

            def save_m2m(self):
                supplier_return.units.add(unit)

        request = RequestFactory().post(reverse('admin:fulfillment_supplierreturn_add'))
        request.user = superuser
        model_admin = admin.site._registry[SupplierReturn]

        with patch('order.notifications._send_to_user') as send:
            with self.captureOnCommitCallbacks(execute=True):
                model_admin.save_related(request, Form(), [], change=False)

        self.assertEqual(supplier_return.units.count(), 1)
        recipients = {call.args[0] for call in send.call_args_list}
        self.assertEqual(recipients, {owner, manager})
        self.assertEqual({call.args[1]['title'] for call in send.call_args_list}, {'Новый возврат поставщику'})
        supplier_returns_url = reverse('admin:fulfillment_fulfillmentunit_supplier_returns')
        self.assertTrue(all(supplier_returns_url in call.args[1]['url'] for call in send.call_args_list))

    def test_supplier_return_units_autocomplete_shows_only_available_return_pending_units(self):
        superuser = self.create_user(1, staff=True, superuser=True)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=superuser, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=superuser, city=city)
        order, _ = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=3,
        )
        services.ensure_units_for_order(order)
        pending_unit, drafted_unit, created_unit = order.fulfillment_units.order_by('pk')
        pending_unit.status = FulfillmentUnitStatusChoices.RETURN_PENDING
        pending_unit.save(update_fields=['status', 'updated_at'])
        drafted_unit.status = FulfillmentUnitStatusChoices.RETURN_PENDING
        drafted_unit.save(update_fields=['status', 'updated_at'])
        supplier_return = SupplierReturn.objects.create(
            pickup_point=pickup_point,
            warehouse=warehouse,
            created_by=superuser,
        )
        supplier_return.units.add(drafted_unit)

        self.client.force_login(superuser)
        response = self.client.get(
            reverse('admin:autocomplete'),
            {
                'app_label': 'fulfillment',
                'model_name': 'supplierreturn',
                'field_name': 'units',
                'term': str(order.number),
            },
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        result_ids = {int(item['id']) for item in response.json()['results']}
        self.assertEqual(result_ids, {pending_unit.pk})
        self.assertNotIn(drafted_unit.pk, result_ids)
        self.assertNotIn(created_unit.pk, result_ids)

    def test_customer_return_workplace_can_reject_return_with_reason(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        superuser = self.create_user(3, staff=True, superuser=True)
        customer = self.create_user(4)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=1
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='issued', count=1
        )
        services.apply_order_item_action(
            user=superuser, order=order, order_item_id=order_item.pk, action='return_requested', count=1
        )
        unit = FulfillmentUnit.objects.get(order=order)
        self.client.force_login(manager)

        response = self.client.post(
            reverse('admin:fulfillment_fulfillmentunit_customer_returns'),
            {'unit_id': unit.pk, 'action': 'reject_return', 'reason': 'Товар установлен'},
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        unit.refresh_from_db()
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.RETURN_REJECTED)
        self.assertEqual(unit.return_rejection_reason, 'Товар установлен')
        self.assertEqual(FulfillmentAttachment.objects.count(), 0)

    def test_superuser_can_request_customer_return_from_order_page(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        superuser = self.create_user(3, staff=True, superuser=True)
        customer = self.create_user(4)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=1
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='issued', count=1
        )
        unit = FulfillmentUnit.objects.get(order=order)
        self.client.force_login(superuser)

        response = self.client.post(
            reverse('admin:order_order_request_return', args=(order.pk, unit.pk)),
            {'return_reason_type': 'warranty', 'comment': 'Гарантийное обращение'},
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        unit.refresh_from_db()
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.RETURN_REQUESTED)
        self.assertEqual(unit.return_reason_type, 'warranty')
        self.assertEqual(unit.comment, 'Гарантийное обращение')

    def test_manager_cannot_request_customer_return_from_order_page(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=1
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='issued', count=1
        )
        unit = FulfillmentUnit.objects.get(order=order)
        self.client.force_login(manager)

        response = self.client.post(
            reverse('admin:order_order_request_return', args=(order.pk, unit.pk)),
            {'return_reason_type': 'warranty', 'comment': 'Гарантийное обращение'},
            secure=True,
        )

        self.assertEqual(response.status_code, 403)
        unit.refresh_from_db()
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.ISSUED)

    def test_pickup_service_charge_admin_change_page_renders_without_is_active(self):
        owner = self.create_user(1, staff=True)
        superuser = self.create_user(2, staff=True, superuser=True)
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
        contract = PickupPointSellerContract.objects.create(
            pickup_point=pickup_point,
            seller=seller,
            status=PickupContractStatusChoices.ACTIVE,
            issue_fee_value=Decimal('100.00'),
        )
        charge = PickupServiceCharge.objects.create(
            order=order,
            contract=contract,
            pickup_point=pickup_point,
            seller=seller,
            status=PickupServiceChargeStatusChoices.ACCRUED,
            charge_type=PickupServiceChargeTypeChoices.ISSUE,
            calculation=PickupFeeCalculationChoices.FIXED,
            fee_value_snapshot=Decimal('100.00'),
            amount=100,
            created_by=superuser,
        )
        self.client.force_login(superuser)

        response = self.client.get(reverse('admin:pickup_pickupservicecharge_change', args=(charge.pk,)), secure=True)

        self.assertEqual(response.status_code, 200)

    def test_superuser_can_refund_accepted_customer_return_once(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        superuser = self.create_user(3, staff=True, superuser=True)
        customer = self.create_user(4)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, order_item = self.create_order_item(
            customer=customer,
            pickup_point=pickup_point,
            seller=seller,
            warehouse=warehouse,
            quantity=1,
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=1
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='issued', count=1
        )
        services.apply_order_item_action(
            user=superuser, order=order, order_item_id=order_item.pk, action='return_requested', count=1
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='return_pending', count=1
        )
        unit = FulfillmentUnit.objects.get(order=order)
        unit_admin = FulfillmentUnitAdmin(FulfillmentUnit, admin.site)
        self.assertIn('customer_refund_status', unit_admin.list_display)
        self.assertEqual(unit_admin.customer_refund_status(unit), 'Нужно вернуть')
        payment = OrderPayment.objects.create(
            order=order,
            provider=PaymentProviderChoices.YOOKASSA,
            status=PaymentStatusChoices.PAID,
            amount=unit.retail_amount,
            paid_amount=unit.retail_amount,
            provider_payment_id='yk-paid',
        )

        class Provider:
            def create_refund(self, payment, *, refund_amount: int, receipt_items: list[dict]):
                self.payment = payment
                self.refund_amount = refund_amount
                self.receipt_items = receipt_items

        provider = Provider()
        with patch('payment.services.get_payment_provider', return_value=provider):
            services.refund_customer_return_unit(unit=unit, user=superuser)

        from payment.base import ProviderRefundResult
        from payment.models import PaymentRefund
        from payment.refunds import apply_refund_result

        refund = PaymentRefund.objects.get(payment=payment)
        self.assertEqual(refund.amount, unit.retail_amount)
        self.assertEqual(len(refund.receipt_items), 1)
        self.assertFalse(hasattr(provider, 'refund_amount'))
        apply_refund_result(refund.pk, ProviderRefundResult('refund-1', 'succeeded'))
        unit.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(payment.refunded_amount, unit.retail_amount)
        self.assertEqual(payment.status, PaymentStatusChoices.REFUNDED)
        self.assertIsNotNone(payment.refunded_at)
        self.assertEqual(unit.customer_refunded_by, superuser)
        self.assertEqual(unit.customer_refund_payment, payment)
        self.assertEqual(unit.customer_refunded_amount, unit.retail_amount)
        self.assertEqual(unit_admin.customer_refund_status(unit), 'Возвращено')

        with self.assertRaises(ValidationError):
            services.refund_customer_return_unit(unit=unit, user=superuser)


class DeliveryDeadlineTests(FulfillmentTestMixin, TestCase):
    """Тесты расчёта срока доставки"""

    @classmethod
    def setUpTestData(cls):
        cls.owner = cls._create_user_static(1, staff=True)
        cls.customer = cls._create_user_static(2)
        cls.city = cls._create_city_static(1)
        cls.pickup_point = cls._create_pickup_point_static(cls.owner, cls.city, 1)
        cls.seller, cls.warehouse = cls._create_seller_stack_static(cls.owner, cls.city, 1)
        _, cls.warehouse2 = cls._create_seller_stack_static(cls.owner, cls.city, 2)

    @staticmethod
    def _create_user_static(index, **kwargs):
        is_staff = kwargs.pop('staff', False)
        user = User.objects.create_user(
            username=f'dd-user-{index}',
            email=f'dd-user-{index}@example.com',
            phone=f'+79991100{index:03d}',
            first_name='Тест',
            last_name=f'Доставка-{index}',
            **kwargs,
        )
        if is_staff:
            user.is_staff = True
            user.save(update_fields=['is_staff'])
        return user

    @staticmethod
    def _create_city_static(index):
        country, _ = Country.objects.get_or_create(name='Россия', iso_code='RU')
        district, _ = District.objects.get_or_create(name='Сибирский')
        region, _ = Region.objects.get_or_create(
            country=country, district=district, name='Красноярский край', iso_code='RU-KYA'
        )
        return City.objects.create(
            region=region,
            name=f'Красноярск DD {index}',
            location=Point(x=92.8936, y=56.0105, srid=settings.SRID),
        )

    @staticmethod
    def _create_pickup_point_static(owner, city, index):
        return PickupPoint.objects.create(
            owner=owner,
            city=city,
            name=f'ПВЗ Доставка {index}',
            slug=f'dd-pickup-{index}',
            address=f'Адрес ПВЗ {index}',
            location=Point(x=92.8936, y=56.0105, srid=settings.SRID),
        )

    @staticmethod
    def _create_seller_stack_static(owner, city, index):
        seller = Seller.objects.create(
            owner=owner,
            name=f'DD Seller {index}',
            slug=f'dd-seller-{index}',
            inn=f'99001122{index:02d}',
            kpp=f'99001{index:04d}',
            ogrn=f'99001122334{index:02d}',
        )
        branch = SellerBranch.objects.create(seller=seller, city=city)
        warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name=f'DD Склад {index}',
            address=f'Адрес склада {index}',
            location=Point(x=92.8936, y=56.0105, srid=settings.SRID),
        )
        return seller, warehouse

    def _make_order(self, warehouse=None):
        wh = warehouse or self.warehouse
        product = self.create_product(seller=self.seller, index=99)
        order = Order.objects.create(
            customer=self.customer,
            city=self.city,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            network_pickup_point=self.pickup_point,
            total_snapshot=1000,
        )
        OrderItem.objects.create(
            order=order,
            seller=self.seller,
            warehouse=wh,
            product=product,
            quantity=1,
            retail_price_snapshot=1000,
            wholesale_price_snapshot=600,
        )
        return order

    def _make_schedule(self, warehouse=None, pickup_point=None, **overrides):
        from seller.models import WarehouseDeliverySchedule

        wh = warehouse or self.warehouse
        pp = pickup_point or self.pickup_point
        defaults = {
            'warehouse': wh,
            'pickup_point': pp,
            'weekday': 1,
            'delivery_window_start': time(9, 0),
            'delivery_window_end': time(12, 30),
            'order_cutoff_time': time(18, 0),
            'order_cutoff_day_offset': -1,
        }
        defaults.update(overrides)
        return WarehouseDeliverySchedule.objects.create(**defaults)

    # --- no pickup_point / no items ---

    def test_no_pickup_point_returns_unknown(self):

        from django.utils import timezone as tz

        product = self.create_product(seller=self.seller, index=98)
        order = Order.objects.create(
            customer=self.customer,
            city=self.city,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            total_snapshot=1000,
        )
        OrderItem.objects.create(
            order=order,
            seller=self.seller,
            warehouse=self.warehouse,
            product=product,
            quantity=1,
        )
        pt = tz.now()
        result = services.calculate_delivery_deadline(order, placement_time=pt)
        self.assertIsNone(result)

    def test_no_items_returns_unknown(self):

        from django.utils import timezone as tz

        order = Order.objects.create(
            customer=self.customer,
            city=self.city,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            network_pickup_point=self.pickup_point,
            total_snapshot=0,
        )
        pt = tz.now()
        result = services.calculate_delivery_deadline(order, placement_time=pt)
        self.assertIsNone(result)

    # --- одно окно ---

    def test_single_window_before_cutoff_returns_this_week(self):
        """Заказ до дедлайна: доставка в окно этой недели"""
        from datetime import datetime

        from django.utils import timezone as tz

        self._make_schedule()
        order = self._make_order()

        sun_17 = datetime(2026, 6, 7, 17, 0, tzinfo=tz.get_current_timezone())
        result = services.calculate_delivery_deadline(order, placement_time=sun_17)

        expected = datetime(2026, 6, 8, 12, 30, tzinfo=tz.get_current_timezone())
        self.assertEqual(result, expected)

    def test_single_window_after_cutoff_returns_next_week(self):
        """Заказ после дедлайна: доставка на следующей неделе"""
        from datetime import datetime

        from django.utils import timezone as tz

        self._make_schedule()
        order = self._make_order()

        mon_10 = datetime(2026, 6, 8, 10, 0, tzinfo=tz.get_current_timezone())
        result = services.calculate_delivery_deadline(order, placement_time=mon_10)

        expected = datetime(2026, 6, 15, 12, 30, tzinfo=tz.get_current_timezone())
        self.assertEqual(result, expected)

    # --- несколько окон в день ---

    def test_multiple_windows_picks_earliest_available(self):
        """Несколько окон в день: заказ попадает в первое доступное"""
        from datetime import datetime

        from django.utils import timezone as tz

        self._make_schedule(
            weekday=1,
            delivery_window_start=time(9, 0),
            delivery_window_end=time(12, 30),
            order_cutoff_time=time(11, 0),
            order_cutoff_day_offset=0,
        )
        self._make_schedule(
            weekday=1,
            delivery_window_start=time(14, 0),
            delivery_window_end=time(18, 0),
            order_cutoff_time=time(13, 0),
            order_cutoff_day_offset=0,
        )
        order = self._make_order()

        mon_12 = datetime(2026, 6, 8, 12, 0, tzinfo=tz.get_current_timezone())
        result = services.calculate_delivery_deadline(order, placement_time=mon_12)

        self.assertEqual(result, datetime(2026, 6, 8, 18, 0, tzinfo=tz.get_current_timezone()))

    # --- дедлайн со смещением ---

    def test_cutoff_with_offset_minus_two(self):
        """Дедлайн за 2 дня до доставки (offset -2)"""
        from datetime import datetime

        from django.utils import timezone as tz

        self._make_schedule(
            weekday=3,
            delivery_window_start=time(9, 0),
            delivery_window_end=time(12, 30),
            order_cutoff_time=time(18, 0),
            order_cutoff_day_offset=-2,
        )
        order = self._make_order()

        tue_10 = datetime(2026, 6, 9, 10, 0, tzinfo=tz.get_current_timezone())
        result = services.calculate_delivery_deadline(order, placement_time=tue_10)

        expected = datetime(2026, 6, 17, 12, 30, tzinfo=tz.get_current_timezone())
        self.assertEqual(result, expected)

    # --- срочная доставка ---

    def test_urgent_before_cutoff_returns_urgent_time(self):
        """Срочная доставка: заказ до дедлайна — доставка через N минут"""
        from datetime import datetime, timedelta

        from django.utils import timezone as tz

        self._make_schedule(
            weekday=2,
            supports_urgent=True,
            urgent_cutoff_time=time(17, 0),
            urgent_delivery_minutes=120,
        )
        order = self._make_order()

        tue_16_30 = datetime(2026, 6, 9, 16, 30, tzinfo=tz.get_current_timezone())
        result = services.calculate_delivery_deadline(order, placement_time=tue_16_30)

        expected = tue_16_30 + timedelta(minutes=120)
        self.assertEqual(result, expected)

    def test_urgent_after_cutoff_falls_back_to_regular(self):
        """Срочная доставка: после дедлайна — обычное окно"""
        from datetime import datetime

        from django.utils import timezone as tz

        self._make_schedule(
            weekday=2,
            supports_urgent=True,
            urgent_cutoff_time=time(17, 0),
            urgent_delivery_minutes=120,
        )
        self._make_schedule(
            weekday=2,
            delivery_window_start=time(18, 0),
            delivery_window_end=time(21, 0),
            order_cutoff_time=time(18, 0),
            order_cutoff_day_offset=0,
        )
        order = self._make_order()

        tue_17_30 = datetime(2026, 6, 9, 17, 30, tzinfo=tz.get_current_timezone())
        result = services.calculate_delivery_deadline(order, placement_time=tue_17_30)

        self.assertEqual(result, datetime(2026, 6, 9, 21, 0, tzinfo=tz.get_current_timezone()))

    # --- несколько складов ---

    def test_multiple_warehouses_returns_max_delivery_time(self):
        """Два склада: итоговое время — максимум из доставок"""
        from datetime import datetime

        from django.utils import timezone as tz

        self._make_schedule(
            warehouse=self.warehouse,
            weekday=1,
            delivery_window_start=time(9, 0),
            delivery_window_end=time(12, 30),
            order_cutoff_time=time(10, 0),
            order_cutoff_day_offset=0,
        )
        self._make_schedule(
            warehouse=self.warehouse2,
            weekday=1,
            delivery_window_start=time(14, 0),
            delivery_window_end=time(18, 0),
            order_cutoff_time=time(12, 0),
            order_cutoff_day_offset=0,
        )

        order = self._make_order(warehouse=self.warehouse)
        product = self.create_product(seller=self.seller, index=98)
        OrderItem.objects.create(
            order=order,
            seller=self.seller,
            warehouse=self.warehouse2,
            product=product,
            quantity=1,
            retail_price_snapshot=1000,
            wholesale_price_snapshot=600,
        )

        mon_9_30 = datetime(2026, 6, 8, 9, 30, tzinfo=tz.get_current_timezone())
        result = services.calculate_delivery_deadline(order, placement_time=mon_9_30)

        self.assertEqual(result, datetime(2026, 6, 8, 18, 0, tzinfo=tz.get_current_timezone()))

    def test_warehouse_without_schedule_makes_entire_deadline_unknown(self):
        """Склад без расписания запрещает обещать срок всего заказа"""
        from datetime import datetime

        from django.utils import timezone as tz

        self._make_schedule(
            warehouse=self.warehouse,
            weekday=1,
            delivery_window_start=time(9, 0),
            delivery_window_end=time(12, 0),
            order_cutoff_time=time(10, 0),
            order_cutoff_day_offset=0,
        )

        order = self._make_order(warehouse=self.warehouse)
        product = self.create_product(seller=self.seller, index=98)
        OrderItem.objects.create(
            order=order,
            seller=self.seller,
            warehouse=self.warehouse2,
            product=product,
            quantity=1,
        )

        mon_9 = datetime(2026, 6, 8, 9, 0, tzinfo=tz.get_current_timezone())
        result = services.calculate_delivery_deadline(order, placement_time=mon_9)

        self.assertIsNone(result)

    # --- выходной день ---

    def test_day_off_skips_to_next_available(self):
        """Выходной (нет записей на день) — переход к следующему дню"""
        from datetime import datetime

        from django.utils import timezone as tz

        self._make_schedule(
            weekday=2,
            delivery_window_start=time(9, 0),
            delivery_window_end=time(12, 0),
            order_cutoff_time=time(10, 0),
            order_cutoff_day_offset=0,
        )
        self._make_schedule(
            weekday=4,
            delivery_window_start=time(9, 0),
            delivery_window_end=time(12, 0),
            order_cutoff_time=time(10, 0),
            order_cutoff_day_offset=0,
        )
        order = self._make_order()

        wed_9 = datetime(2026, 6, 10, 9, 0, tzinfo=tz.get_current_timezone())
        result = services.calculate_delivery_deadline(order, placement_time=wed_9)

        expected = datetime(2026, 6, 11, 12, 0, tzinfo=tz.get_current_timezone())
        self.assertEqual(result, expected)

    # --- суббота ---

    def test_saturday_single_window(self):
        """Суббота: одно окно, дедлайн ПТ 23:00"""
        from datetime import datetime

        from django.utils import timezone as tz

        self._make_schedule(
            weekday=6,
            delivery_window_start=time(9, 0),
            delivery_window_end=time(18, 0),
            order_cutoff_time=time(23, 0),
            order_cutoff_day_offset=-1,
        )
        order = self._make_order()

        fri_22 = datetime(2026, 6, 5, 22, 0, tzinfo=tz.get_current_timezone())
        result = services.calculate_delivery_deadline(order, placement_time=fri_22)

        expected = datetime(2026, 6, 6, 18, 0, tzinfo=tz.get_current_timezone())
        self.assertEqual(result, expected)


class FulfillmentTransitionTableTests(FulfillmentTestMixin, TestCase):
    """Явная таблица переходов единиц выполнения (fulfillment.services)."""

    S = FulfillmentUnitStatusChoices

    def test_return_pending_can_recover_to_returned_canceled_or_lost(self):
        self.assertTrue(services.can_transition_unit(self.S.RETURN_PENDING, self.S.RETURNED))
        self.assertTrue(services.can_transition_unit(self.S.RETURN_PENDING, self.S.CANCELED))
        self.assertTrue(services.can_transition_unit(self.S.RETURN_PENDING, self.S.LOST))

    def test_issued_can_start_customer_return(self):
        self.assertTrue(services.can_transition_unit(self.S.ISSUED, self.S.RETURN_REQUESTED))
        self.assertTrue(services.can_transition_unit(self.S.RETURN_REQUESTED, self.S.RETURN_REJECTED))
        self.assertFalse(services.can_transition_unit(self.S.RETURN_REQUESTED, self.S.RETURNED))

    def test_in_delivery_can_start_carrier_return(self):
        self.assertTrue(services.can_transition_unit(self.S.IN_DELIVERY, self.S.RETURNING_FROM_CARRIER))
        self.assertTrue(services.can_transition_unit(self.S.RETURNING_FROM_CARRIER, self.S.RETURN_PENDING))
        self.assertFalse(services.can_transition_unit(self.S.IN_DELIVERY, self.S.RETURN_PENDING))

    def test_refusal_at_receipt_can_be_corrected_to_supplier_return(self):
        self.assertTrue(services.can_transition_unit(self.S.CREATED, self.S.REFUSED_AT_RECEIPT))
        self.assertTrue(services.can_transition_unit(self.S.IN_TRANSIT, self.S.REFUSED_AT_RECEIPT))
        self.assertTrue(services.can_transition_unit(self.S.REFUSED_AT_RECEIPT, self.S.RETURN_PENDING))

    def test_terminal_statuses_have_no_outgoing_transitions(self):
        terminal = {
            self.S.RETURN_WAIVED,
            self.S.DAMAGED,
            self.S.RETURNED,
            self.S.RETURN_REJECTED,
            self.S.CANCELED,
            self.S.LOST,
        }
        for status in terminal:
            for target, _label in self.S.choices:
                self.assertFalse(
                    services.can_transition_unit(status, target),
                    msg=f'{status} -> {target} должен быть запрещён',
                )

    def test_final_statuses_derived_from_table(self):
        self.assertEqual(
            services.FULFILLMENT_UNIT_FINAL_STATUSES,
            frozenset(
                {
                    self.S.RETURN_WAIVED,
                    self.S.DAMAGED,
                    self.S.RETURNED,
                    self.S.RETURN_REJECTED,
                    self.S.CANCELED,
                    self.S.LOST,
                }
            ),
        )

    def test_delivered_cannot_jump_to_returned(self):
        self.assertFalse(services.can_transition_unit(self.S.DELIVERED, self.S.RETURNED))

    def test_set_unit_status_rejects_invalid_transition(self):
        owner = self.create_user(1, staff=True)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        order, order_item = self.create_order_item(
            customer=customer, pickup_point=pickup_point, seller=seller, warehouse=warehouse, quantity=1
        )
        services.ensure_units_for_order(order)
        unit = FulfillmentUnit.objects.get(order_item=order_item)

        with self.assertRaises(services.FulfillmentTransitionError):
            services.set_unit_status(unit=unit, status=self.S.RETURNED, user=owner, comment='x')

        unit.refresh_from_db()
        self.assertEqual(unit.status, self.S.CREATED)

    def test_return_pending_unit_can_be_returned_to_supplier(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, order_item = self.create_order_item(
            customer=customer, pickup_point=pickup_point, seller=seller, warehouse=warehouse, quantity=2
        )
        services.ensure_units_for_order(order)

        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=2
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='return_pending', count=1, comment='отказ'
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='returned', count=1, comment='возврат'
        )

        returned = FulfillmentUnit.objects.get(status=self.S.RETURNED)
        self.assertEqual(returned.returned_by, manager)
        self.assertIsNotNone(returned.returned_at)

    def test_only_superuser_can_create_return_after_issue(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        superuser = self.create_user(3, staff=True, superuser=True)
        customer = self.create_user(4)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, order_item = self.create_order_item(
            customer=customer, pickup_point=pickup_point, seller=seller, warehouse=warehouse, quantity=1
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=1
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='issued', count=1
        )

        with self.assertRaises(PermissionDenied):
            services.apply_order_item_action(
                user=manager, order=order, order_item_id=order_item.pk, action='return_requested', count=1
            )

        services.apply_order_item_action(
            user=superuser, order=order, order_item_id=order_item.pk, action='return_requested', count=1
        )
        unit = FulfillmentUnit.objects.get(order_item=order_item)
        self.assertEqual(unit.status, self.S.RETURN_REQUESTED)
        self.assertIsNone(unit.return_received_by)
        self.assertIsNone(unit.return_received_at)

        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='return_pending', count=1
        )
        unit.refresh_from_db()
        self.assertEqual(unit.status, self.S.RETURN_PENDING)
        self.assertEqual(unit.return_received_by, manager)
        self.assertIsNotNone(unit.return_received_at)

    def test_return_requested_unit_can_be_rejected_with_reason(self):
        owner = self.create_user(1, staff=True)
        manager = self.create_user(2, staff=True)
        superuser = self.create_user(3, staff=True, superuser=True)
        customer = self.create_user(4)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(owner=owner, city=city, index=1)
        pickup_point = self.create_pickup_point(owner=owner, city=city)
        self.create_manager_membership(manager=manager, pickup_point=pickup_point)
        order, order_item = self.create_order_item(
            customer=customer, pickup_point=pickup_point, seller=seller, warehouse=warehouse, quantity=1
        )
        services.ensure_units_for_order(order)
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='delivered', count=1
        )
        services.apply_order_item_action(
            user=manager, order=order, order_item_id=order_item.pk, action='issued', count=1
        )
        services.apply_order_item_action(
            user=superuser, order=order, order_item_id=order_item.pk, action='return_requested', count=1
        )

        with self.assertRaises(ValidationError):
            services.apply_order_item_action(
                user=manager, order=order, order_item_id=order_item.pk, action='return_rejected', count=1
            )

        services.apply_order_item_action(
            user=manager,
            order=order,
            order_item_id=order_item.pk,
            action='return_rejected',
            count=1,
            comment='Следы установки',
        )
        unit = FulfillmentUnit.objects.get(order_item=order_item)
        self.assertEqual(unit.status, self.S.RETURN_REJECTED)
        self.assertEqual(unit.return_rejected_by, manager)
        self.assertEqual(unit.return_rejection_reason, 'Следы установки')
