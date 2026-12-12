import json

from pathlib import Path
from datetime import UTC, time, datetime, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.db import connection, transaction, IntegrityError
from django.conf import settings
from django.test import TestCase, RequestFactory
from django.urls import reverse
from django.utils import timezone
from django.contrib import admin
from django.test.utils import CaptureQueriesContext
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.contrib.gis.geos import Point
from django.core.files.storage import FileSystemStorage
from django.contrib.admin.widgets import AutocompleteSelectMultiple
from django.core.files.uploadedfile import SimpleUploadedFile

from geo.models import City, Region, Country, District
from core.models import CartItem
from order.admin import (
    OrderAdmin,
    OrderItemInline,
    PaidAssemblyFilter,
    PaidDeliveryFilter,
    OrderDocumentInline,
    OrderCargoPlaceInline,
)
from order.models import (
    Order,
    OrderItem,
    OrderDocument,
    OrderCargoPlace,
    OrderStatusChoices,
    DeliveryTypeChoices,
    OrderItemStatusChoices,
)
from payment.base import ProviderPaymentResult
from pickup.models import PickupPoint, PickupPointMembership, PickupPointWorkingHours
from seller.models import (
    Store,
    Seller,
    Warehouse,
    SellerBranch,
    SellerMembership,
    StoreWorkingHours,
    WarehouseTypeChoices,
)
from catalog.models import Brand, Picture, Product, Category, PartType, ProductStock
from common.choices import WeekdayChoices
from order.services import (
    OrderLine,
    place_order,
    cancel_order,
    hard_delete_orders,
    change_order_status,
    OrderHardDeleteError,
    OrderTransitionError,
)
from payment.models import OrderPayment, PaymentRefund, PaymentStatusChoices, PaymentProviderChoices
from catalog.services import InsufficientStockError
from fulfillment.models import FulfillmentUnitStatusChoices, FulfillmentReturnReasonTypeChoices
from pickup.permissions import PickupPointRoleChoices, PickupPointMembershipStatusChoices
from seller.permissions import SellerRoleChoices, SellerMembershipStatusChoices
from tests.helpers.warehouse import warehouse_test_city


User = get_user_model()


class OrderTestBase(TestCase):
    def create_user(self, index: int):
        return User.objects.create_user(
            username=f'order-user{index}',
            email=f'order-user{index}@example.com',
            phone=f'+79990002{index:03d}',
            first_name='Иван',
            last_name='Иванов',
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
            name=f'Екатеринбург {index}',
            location=Point(x=60.6057 + index, y=56.8389, srid=settings.SRID),
        )

    def create_seller_stack(self, owner, city, index: int):
        seller = Seller.objects.create(
            owner=owner,
            name=f'Order Seller {index}',
            slug=f'order-seller-{index}',
            inn=f'77070839{index:02d}',
            kpp=f'77361{index:04d}',
            ogrn=f'1027700142{index:03d}',
        )
        branch = SellerBranch.objects.create(seller=seller, city=city)
        warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name=f'Warehouse {index}',
            address=f'Warehouse address {index}',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        store = Store.objects.create(
            seller_branch=branch,
            warehouse=warehouse,
            name=f'Store {index}',
            address=f'Store address {index}',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        return seller, warehouse, store

    def create_product(self, seller, index: int = 1):
        brand = Brand.objects.create(name=f'Brand {index}', slug=f'brand-{index}')
        category = Category.add_root(name=f'Category {index}', slug=f'category-{index}')
        part_type = PartType.objects.create(category=category, name=f'Part type {index}', slug=f'part-type-{index}')
        return Product.objects.create(
            seller=seller,
            brand=brand,
            category=category,
            part_type=part_type,
            sku=f'SKU-{index}',
            oem=f'OEM-{index}',
            name=f'Product {index}',
            slug=f'product-{index}',
        )

    def create_pickup_point(self, owner, city, index: int = 1):
        return PickupPoint.objects.create(
            owner=owner,
            city=city,
            name=f'Order Pickup {index}',
            slug=f'order-pickup-{index}',
            address=f'Order Pickup address {index}',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )

    def connect_pickup_point(self, warehouse, point):
        from seller.models import WarehouseDeliverySchedule

        return WarehouseDeliverySchedule.objects.create(
            warehouse=warehouse,
            pickup_point=point,
            weekday=1,
            order_cutoff_time=time(8),
            delivery_window_start=time(10),
            delivery_window_end=time(12),
        )

    def create_stock(
        self,
        product,
        warehouse,
        *,
        qty: int = 10,
        price: int = 1000,
        wholesale_price: int = 600,
    ):
        return ProductStock.objects.create(
            product=product,
            warehouse=warehouse,
            qty=qty,
            price=price,
            wholesale_price=wholesale_price,
        )


class OrderTests(OrderTestBase):
    def test_paid_service_filters_use_non_zero_amount(self):
        owner = self.create_user(1)
        city = self.create_city()
        seller, _warehouse, store = self.create_seller_stack(owner=owner, city=city, index=1)
        customer = self.create_user(2)
        free_order = Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            store=store,
        )
        assembly_order = Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            store=store,
            assembly_price_snapshot=100,
        )
        Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            store=store,
            delivery_price_snapshot=200,
        )
        request = RequestFactory().get('/admin/order/order/', {'paid_assembly': 'yes'})
        admin_obj = OrderAdmin(Order, admin.site)
        assembly_filter = PaidAssemblyFilter(request, request.GET.copy(), Order, admin_obj)

        self.assertQuerySetEqual(
            assembly_filter.queryset(request, Order.objects.all()),
            [assembly_order],
            ordered=False,
        )

        request = RequestFactory().get('/admin/order/order/', {'paid_delivery': 'no'})
        delivery_filter = PaidDeliveryFilter(request, request.GET.copy(), Order, admin_obj)
        self.assertQuerySetEqual(
            delivery_filter.queryset(request, Order.objects.all()),
            [free_order, assembly_order],
            ordered=False,
        )

    def test_order_item_inline_warehouse_depends_on_product(self):
        request = RequestFactory().get('/admin/order/order/add/')
        request.user = self.create_user(1)
        inline = OrderItemInline(Order, admin.site)

        formset = inline.get_formset(request)
        widget_attrs = formset.form.base_fields['warehouse'].widget.attrs

        self.assertEqual(widget_attrs['data-depends-on'], 'product')
        self.assertEqual(widget_attrs['data-forward-field'], 'stock_items__product')

    def test_order_item_inline_shows_wholesale_price_only_to_superusers(self):
        request = RequestFactory().get('/admin/order/order/add/')
        request.user = self.create_user(1)
        inline = OrderItemInline(Order, admin.site)

        self.assertNotIn('wholesale_price_snapshot', inline.get_fields(request))

        request.user.is_superuser = True
        self.assertIn('wholesale_price_snapshot', inline.get_fields(request))

    def test_paid_terms_are_readonly_after_payment_is_created(self):
        owner = self.create_user(1)
        owner.is_staff = True
        owner.is_superuser = True
        owner.save(update_fields=['is_staff', 'is_superuser'])
        customer = self.create_user(2)
        city = self.create_city()
        seller, _warehouse, store = self.create_seller_stack(owner=owner, city=city, index=1)
        order = Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            store=store,
        )
        OrderPayment.objects.create(order=order, amount=1000, status=PaymentStatusChoices.PENDING)
        request = RequestFactory().get(f'/admin/order/order/{order.pk}/change/')
        request.user = owner

        inline = OrderItemInline(Order, admin.site)
        order_admin = OrderAdmin(Order, admin.site)

        self.assertFalse(inline.has_change_permission(request, order))
        self.assertFalse(inline.has_add_permission(request, order))
        self.assertFalse(inline.has_delete_permission(request, order))
        self.assertIn('delivery_price_snapshot', order_admin.get_readonly_fields(request, order))
        self.assertIn('assembly_price_snapshot', order_admin.get_readonly_fields(request, order))

    def test_warehouse_autocomplete_filters_by_product_available_stock(self):
        owner = self.create_user(1)
        owner.is_staff = True
        owner.is_superuser = True
        owner.save(update_fields=['is_staff', 'is_superuser'])
        city = self.create_city()
        seller, warehouse, _ = self.create_seller_stack(owner=owner, city=city, index=1)
        branch = warehouse.seller_branch
        empty_warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='Warehouse empty',
            address='Warehouse empty address',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        reserved_warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='Warehouse reserved',
            address='Warehouse reserved address',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        other_product_warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='Warehouse other product',
            address='Warehouse other product address',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        product = self.create_product(seller=seller, index=1)
        other_product = self.create_product(seller=seller, index=2)
        self.create_stock(product=product, warehouse=warehouse, qty=2)
        reserved_stock = self.create_stock(product=product, warehouse=reserved_warehouse, qty=2)
        reserved_stock.reserved_qty = 2
        reserved_stock.save(update_fields=['reserved_qty'])
        self.create_stock(product=other_product, warehouse=other_product_warehouse, qty=2)

        request = RequestFactory().get(
            '/admin/autocomplete/',
            {
                'app_label': 'order',
                'model_name': 'orderitem',
                'field_name': 'warehouse',
                'term': 'Warehouse',
                'forward': json.dumps({'stock_items__product': product.pk}),
            },
        )
        request.user = owner
        admin_obj = admin.site._registry[Warehouse]

        queryset, _ = admin_obj.get_search_results(request, admin_obj.get_queryset(request), 'Warehouse')
        result_ids = set(queryset.values_list('id', flat=True))

        self.assertEqual(result_ids, {warehouse.pk})
        self.assertNotIn(empty_warehouse.pk, result_ids)

    def test_warehouse_autocomplete_keeps_virtual_warehouses_when_forwarding_seller(self):
        owner = self.create_user(1)
        owner.is_staff = True
        owner.is_superuser = True
        owner.save(update_fields=['is_staff', 'is_superuser'])
        city = self.create_city()
        seller, warehouse, _ = self.create_seller_stack(owner=owner, city=city, index=1)
        _, other_warehouse, _ = self.create_seller_stack(owner=owner, city=city, index=2)
        virtual_warehouse = Warehouse.objects.create(
            city=warehouse_test_city(),
            name='Virtual supplier warehouse',
            warehouse_type=WarehouseTypeChoices.VIRTUAL,
            supplier_code='autotrade',
            address='Virtual warehouse address',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        request = RequestFactory().get(
            '/admin/autocomplete/',
            {
                'app_label': 'order',
                'model_name': 'orderitem',
                'field_name': 'warehouse',
                'term': 'warehouse',
                'forward': json.dumps({'seller_branch__seller': seller.pk}),
            },
        )
        request.user = owner
        admin_obj = admin.site._registry[Warehouse]

        queryset, _ = admin_obj.get_search_results(request, admin_obj.get_queryset(request), 'warehouse')
        result_ids = set(queryset.values_list('id', flat=True))

        self.assertIn(warehouse.pk, result_ids)
        self.assertIn(virtual_warehouse.pk, result_ids)
        self.assertNotIn(other_warehouse.pk, result_ids)

    def test_order_pickup_validation_handles_missing_pickup_point(self):
        """Проверяет, что заказ с самовывозом требует выбранный пункт выдачи."""

        customer = self.create_user(1)
        city = self.create_city()
        order = Order(
            customer=customer,
            city=city,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )

        with self.assertRaises(ValidationError) as error:
            order.full_clean()

        self.assertIn('store', error.exception.error_dict)

    def test_order_validates_pickup_point_belongs_to_seller(self):
        """Проверяет, что заказ не принимает пункт выдачи другого продавца."""

        owner = self.create_user(1)
        customer = self.create_user(2)
        city = self.create_city()
        seller, _, _ = self.create_seller_stack(owner=owner, city=city, index=1)
        _, _, other_store = self.create_seller_stack(owner=owner, city=city, index=2)
        order = Order(
            customer=customer,
            city=city,
            seller=seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            store=other_store,
        )

        with self.assertRaises(ValidationError) as error:
            order.full_clean()

        self.assertIn('store', error.exception.error_dict)

    def test_order_item_autofills_seller_from_order(self):
        """Проверяет автозаполнение seller у позиции заказа из родительского заказа."""

        owner = self.create_user(1)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse, store = self.create_seller_stack(owner=owner, city=city, index=1)
        product = self.create_product(seller=seller)
        order = Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            store=store,
        )
        item = OrderItem(
            order=order,
            warehouse=warehouse,
            product=product,
            quantity=2,
            retail_price_snapshot=1000,
            wholesale_price_snapshot=600,
        )

        item.full_clean()
        item.save()

        self.assertEqual(item.seller, seller)

    def test_order_item_rejects_mismatched_seller(self):
        """Проверяет запрет привязки позиции товара к заказу другого продавца."""

        owner = self.create_user(1)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse, store = self.create_seller_stack(owner=owner, city=city, index=1)
        other_seller, _, _ = self.create_seller_stack(owner=owner, city=city, index=2)
        product = self.create_product(seller=seller)
        order = Order.objects.create(
            customer=customer,
            city=city,
            seller=other_seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            store=store,
        )
        item = OrderItem(
            order=order,
            warehouse=warehouse,
            product=product,
            quantity=1,
            retail_price_snapshot=1000,
            wholesale_price_snapshot=600,
        )

        with self.assertRaises(ValidationError) as error:
            item.full_clean()

        self.assertIn('product', error.exception.error_dict)

    def test_order_item_rejects_discount_above_unit_price(self):
        owner = self.create_user(1)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse, store = self.create_seller_stack(owner=owner, city=city, index=1)
        product = self.create_product(seller=seller)
        order = Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            store=store,
        )
        item = OrderItem(
            order=order,
            seller=seller,
            warehouse=warehouse,
            product=product,
            quantity=2,
            retail_price_snapshot=1000,
            discount_snapshot=1001,
        )

        with self.assertRaises(ValidationError) as error:
            item.full_clean()

        self.assertIn('discount_snapshot', error.exception.error_dict)

    def test_order_item_calculates_discounted_unit_and_line_amounts(self):
        item = OrderItem(quantity=3, retail_price_snapshot=1000, discount_snapshot=125)

        self.assertEqual(item.unit_price_after_discount, 875)
        self.assertEqual(item.line_total, 2625)


class OrderServiceTests(OrderTestBase):
    def setUp(self):
        self.owner = self.create_user(1)
        self.customer = self.create_user(2)
        self.city = self.create_city()
        self.seller, self.warehouse, self.store = self.create_seller_stack(owner=self.owner, city=self.city, index=1)
        self.product = self.create_product(seller=self.seller, index=1)
        self.stock = self.create_stock(self.product, self.warehouse, qty=10, price=1000, wholesale_price=600)

    def place(self, quantity: int = 2):
        return place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=quantity)],
            store=self.store,
        )

    def test_order_creates_chat_and_reuses_product_conversation_only_once(self):
        from chat.models import ChatRoom
        from chat.services import send_message, ensure_order_room, get_or_create_room

        room, _ = get_or_create_room(customer=self.customer, product=self.product)
        send_message(room=room, sender=self.customer, text='Есть в наличии?')
        first = self.place(quantity=1)
        room.refresh_from_db()
        self.assertEqual(room.order_id, first.pk)
        event = room.messages.get(event_type='order_created')
        self.assertEqual(event.kind, 'system')
        self.assertEqual(ensure_order_room(order=first).pk, room.pk)
        self.assertEqual(room.messages.filter(event_type='order_created').count(), 1)

        second = self.place(quantity=1)
        second_room = ChatRoom.objects.get(order=second)
        self.assertNotEqual(second_room.pk, room.pk)
        self.assertEqual(second_room.messages.filter(event_type='order_created').count(), 1)

    def test_order_with_multiple_products_uses_most_recent_conversation(self):
        from chat.services import send_message, get_or_create_room

        other_product = self.create_product(seller=self.seller, index=2)
        other_stock = self.create_stock(other_product, self.warehouse, qty=10, price=1000)
        first_room, _ = get_or_create_room(customer=self.customer, product=self.product)
        second_room, _ = get_or_create_room(customer=self.customer, product=other_product)
        send_message(room=first_room, sender=self.customer, text='Первый товар')
        send_message(room=second_room, sender=self.customer, text='Второй товар')
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            lines=[
                OrderLine(stock_item_id=self.stock.pk, quantity=1),
                OrderLine(stock_item_id=other_stock.pk, quantity=1),
            ],
            store=self.store,
        )
        first_room.refresh_from_db()
        second_room.refresh_from_db()
        self.assertIsNone(first_room.order_id)
        self.assertEqual(second_room.order_id, order.pk)

    def test_order_ignores_empty_product_room(self):
        from chat.services import get_or_create_room

        room, _ = get_or_create_room(customer=self.customer, product=self.product)
        order = self.place(quantity=1)
        room.refresh_from_db()
        self.assertIsNone(room.order_id)
        self.assertNotEqual(order.chat_rooms.get().pk, room.pk)

    def test_order_telegram_notification_after_commit(self):
        with (
            patch('order.notifications.notify_telegram_order_created') as notify,
            self.captureOnCommitCallbacks(execute=True),
        ):
            order = self.place(quantity=1)
        notify.assert_called_once_with(order.pk)

    def test_order_telegram_message_contains_order_details(self):
        from order.notifications import notify_telegram_order_created

        order = self.place(quantity=2)
        with (
            patch('utils.telegram.send_telegram_message') as send,
            patch('utils.telegram.config') as config,
        ):
            config.TELEGRAM_MAIN_CHAT_ID = 100
            config.TELEGRAM_ORDERS_THREAD_ID = 200
            notify_telegram_order_created(order.pk)
        payload = send.call_args.kwargs
        self.assertEqual(payload['chat_id'], 100)
        self.assertEqual(payload['message_thread_id'], 200)
        self.assertIn(str(order.number), payload['text'])
        self.assertIn(self.product.name, payload['text'])
        self.assertIn(str(order.total_snapshot), payload['text'])
        self.assertIn(f'/admin/order/order/{order.pk}/change/', payload['text'])

    def test_seller_handover_push_distinguishes_delivery_from_pickup(self):
        from order.notifications import notify_seller_order_issued

        order = self.place(quantity=1)
        unit_ids = list(order.fulfillment_units.values_list('pk', flat=True))
        for method, title, detail in (
            (DeliveryTypeChoices.TRANSPORT_COMPANY, 'Заказ передан в доставку', 'передан в доставку для'),
            (DeliveryTypeChoices.CITY_COURIER, 'Заказ передан в доставку', 'передан в доставку для'),
            (DeliveryTypeChoices.PICKUP_POINT, 'Заказ выдан покупателю', 'выдан'),
            (DeliveryTypeChoices.NETWORK_PICKUP_POINT, 'Заказ выдан покупателю', 'выдан'),
        ):
            with self.subTest(method=method):
                Order.objects.filter(pk=order.pk).update(delivery_method=method)
                with patch('order.notifications._send_to_user') as send:
                    notify_seller_order_issued(order.pk, unit_ids)
                send.assert_called_once()
                payload = send.call_args.args[1]
                self.assertEqual(payload['title'], title)
                self.assertIn(detail, payload['body'])
                self.assertIn(str(order.number), payload['body'])
                if method in (DeliveryTypeChoices.TRANSPORT_COMPANY, DeliveryTypeChoices.CITY_COURIER):
                    self.assertNotIn('выдан', payload['body'])

    def test_place_order_reserves_stock_and_creates_units(self):
        """Размещение заказа резервирует остаток, фиксирует цены и создаёт единицы выполнения."""

        order = self.place(quantity=2)

        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 2)
        self.assertEqual(self.stock.qty, 10)

        item = order.items.get()
        self.assertEqual(item.reserved_quantity, 2)
        self.assertEqual(item.retail_price_snapshot, 1000)
        self.assertEqual(item.wholesale_price_snapshot, 600)

        self.assertEqual(order.subtotal_snapshot, 2000)
        self.assertEqual(order.total_snapshot, 2000)
        self.assertEqual(order.fulfillment_units.count(), 2)

    def test_order_total_includes_delivery_and_assembly(self):
        order = self.place(quantity=2)

        order.delivery_price_snapshot = 300
        order.assembly_price_snapshot = 200
        order.save()

        self.assertEqual(order.total_snapshot, 2500)

    def test_order_total_applies_item_discount_per_unit(self):
        order = self.place(quantity=2)
        item = order.items.get()
        item.discount_snapshot = 150
        item.save(update_fields=['discount_snapshot', 'updated_at'])

        order.recalculate_totals()

        self.assertEqual(order.subtotal_snapshot, 2000)
        self.assertEqual(order.total_snapshot, 1700)

    def test_order_total_excludes_rejected_item(self):
        order = self.place(quantity=2)
        item = order.items.get()
        item.status = OrderItemStatusChoices.REJECTED
        item.save(update_fields=['status', 'updated_at'])

        order.recalculate_totals()

        self.assertEqual(order.subtotal_snapshot, 0)
        self.assertEqual(order.total_snapshot, 0)

    def test_place_order_insufficient_stock(self):
        """Нельзя заказать больше доступного остатка; резерв не изменяется."""

        with self.assertRaises(InsufficientStockError):
            self.place(quantity=11)

        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 0)
        self.assertFalse(Order.objects.exists())

    def test_place_order_rejects_inactive_seller(self):
        self.seller.is_active = False
        self.seller.save(update_fields=['is_active', 'updated_at'])

        with self.assertRaisesMessage(ValidationError, 'недоступен для заказа'):
            self.place(quantity=1)

        self.assertFalse(Order.objects.exists())

    def test_place_order_rejects_mixed_sellers(self):
        """Позиции разных продавцов нельзя объединить в один заказ."""

        other_seller, other_warehouse, _ = self.create_seller_stack(owner=self.owner, city=self.city, index=2)
        other_product = self.create_product(seller=other_seller, index=2)
        other_stock = self.create_stock(other_product, other_warehouse)

        with self.assertRaises(ValidationError):
            place_order(
                customer=self.customer,
                city=self.city,
                delivery_method=DeliveryTypeChoices.PICKUP_POINT,
                lines=[
                    OrderLine(stock_item_id=self.stock.pk, quantity=1),
                    OrderLine(stock_item_id=other_stock.pk, quantity=1),
                ],
                store=self.store,
            )

    def test_transport_company_order_can_ship_from_network_pickup_point(self):
        """Заказ ТК может собираться в сетевом ПВЗ отгрузки."""

        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)

        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Test address',
        )

        unit = order.fulfillment_units.get()
        self.assertEqual(order.network_pickup_point, pickup_point)
        self.assertEqual(unit.delivery_method, DeliveryTypeChoices.TRANSPORT_COMPANY)
        self.assertEqual(unit.network_pickup_point, pickup_point)

    def test_city_courier_order_can_ship_from_network_pickup_point(self):
        """Городская курьерская доставка использует ту же сборку, что и ТК."""

        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)

        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.CITY_COURIER,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='yandex_go',
            delivery_address='Courier address',
        )

        unit = order.fulfillment_units.get()
        self.assertEqual(order.transport_company_code, 'yandex_go')
        self.assertEqual(unit.delivery_method, DeliveryTypeChoices.CITY_COURIER)
        self.assertEqual(unit.network_pickup_point, pickup_point)

    def test_new_network_pickup_order_notifies_pvz_owner_and_manager(self):
        manager = self.create_user(3)
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        PickupPointMembership.objects.create(
            pickup_point=pickup_point,
            user=manager,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )

        with patch('order.notifications._send_to_user') as send:
            with self.captureOnCommitCallbacks(execute=True):
                self.connect_pickup_point(self.warehouse, pickup_point)
                order = place_order(
                    customer=self.customer,
                    city=self.city,
                    delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
                    lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
                    network_pickup_point=pickup_point,
                )

        recipients_by_title: dict[str, set] = {}
        for call in send.call_args_list:
            recipients_by_title.setdefault(call.args[1]['title'], set()).add(call.args[0])

        # Менеджерам ПВЗ — о новом заказе, покупателю — подтверждение оформления
        self.assertEqual(recipients_by_title['Новый заказ в ваш ПВЗ'], {self.owner, manager})
        self.assertEqual(recipients_by_title['Заказ оформлен'], {self.customer})
        pvz_calls = [call for call in send.call_args_list if call.args[1]['title'] == 'Новый заказ в ваш ПВЗ']
        self.assertTrue(all(str(order.pk) in call.args[1]['url'] for call in pvz_calls))

    def test_tracking_number_change_notifies_pvz_owner_and_manager(self):
        manager = self.create_user(3)
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        PickupPointMembership.objects.create(
            pickup_point=pickup_point,
            user=manager,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Recipient address',
        )

        with patch('order.notifications._send_to_user') as send:
            with self.captureOnCommitCallbacks(execute=True):
                order.tracking_number = 'TRACK-1'
                order.save(update_fields=['tracking_number', 'updated_at'])

        recipients = {call.args[0] for call in send.call_args_list}
        self.assertEqual(recipients, {self.owner, manager})
        self.assertEqual({call.args[1]['title'] for call in send.call_args_list}, {'У заказа появился трек-номер'})
        self.assertTrue(all('TRACK-1' in call.args[1]['body'] for call in send.call_args_list))

    def test_carrier_order_statuses_send_webpush_to_customer_and_seller(self):
        seller_manager = self.create_user(3)
        pickup_owner = self.create_user(4)
        pickup_point = self.create_pickup_point(owner=pickup_owner, city=self.city)
        SellerMembership.objects.create(
            seller=self.seller,
            user=seller_manager,
            role=SellerRoleChoices.ORDERS,
            status=SellerMembershipStatusChoices.ACTIVE,
        )
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Recipient address',
        )

        with patch('order.notifications._send_to_user') as send:
            with self.captureOnCommitCallbacks(execute=True):
                change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
                change_order_status(order, OrderStatusChoices.AWAITING_ASSEMBLY, user=self.owner)

            self.assertEqual(
                {(call.args[0], call.args[1]['title']) for call in send.call_args_list},
                {
                    (self.customer, 'Заказ подтверждён'),
                    (self.customer, 'Заказ собран в ПВЗ'),
                    (self.owner, 'Заказ полностью приехал в ПВЗ'),
                    (seller_manager, 'Заказ полностью приехал в ПВЗ'),
                },
            )

            send.reset_mock()
            OrderCargoPlace.objects.create(
                order=order,
                number=1,
                length_cm=40,
                width_cm=30,
                height_cm=20,
                weight_kg='5.500',
            )
            with self.captureOnCommitCallbacks(execute=True):
                change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=self.owner)

            self.assertEqual(
                {(call.args[0], call.args[1]['title']) for call in send.call_args_list},
                {
                    (self.customer, 'Заказ укомплектован'),
                    (self.owner, 'Заказ собран для доставки'),
                    (seller_manager, 'Заказ собран для доставки'),
                },
            )

            send.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                change_order_status(order, OrderStatusChoices.TRANSFERRED_TO_DELIVERY, user=self.owner)

            self.assertEqual(
                [(call.args[0], call.args[1]['title']) for call in send.call_args_list],
                [(self.customer, 'Заказ передан в доставку')],
            )

            send.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                change_order_status(order, OrderStatusChoices.CANCELED, user=self.owner)

            self.assertEqual(
                {(call.args[0], call.args[1]['title']) for call in send.call_args_list},
                {
                    (self.customer, 'Заказ отменён'),
                    (self.owner, 'Заказ отменён'),
                    (seller_manager, 'Заказ отменён'),
                },
            )

    def test_public_order_page_creates_payment_link_without_customer_data(self):
        """Публичная страница заказа показывает состав и создаёт ссылку оплаты."""

        class Provider:
            save_payment_method = None

            def create_payment(self, payment, *, return_url=None, save_payment_method=False):
                self.save_payment_method = save_payment_method
                return ProviderPaymentResult(
                    provider_payment_id=f'yk-public-{payment.pk}',
                    confirmation_url='https://pay.example.test/public',
                )

        provider = Provider()
        order = self.place(quantity=1)
        StoreWorkingHours.objects.bulk_create(
            [
                StoreWorkingHours(store=self.store, weekday=weekday, opens_at=time(9), closes_at=time(18, 30))
                for weekday in WeekdayChoices
            ]
        )
        Picture.objects.create(product=self.product, source='rossko', image='catalog/order-front.jpg', sort_order=1)
        Picture.objects.create(product=self.product, source='rossko', image='catalog/order-rear.jpg', sort_order=2)
        item = order.items.get()
        item.discount_snapshot = 100
        item.save(update_fields=['discount_snapshot', 'updated_at'])
        order.save()
        url = reverse('public_order_page', args=(order.number,))

        response = self.client.get(url, secure=True)
        self.assertContains(response, self.product.name)
        self.assertContains(response, self.product.brand.name)
        self.assertContains(response, order.get_status_display())
        barcode_url = reverse('dvig:public_order_barcode', args=(order.number,))
        self.assertContains(response, f'src="{barcode_url}?include_number=false"')
        self.assertContains(response, 'Ваш заказ')
        self.assertContains(response, 'Оплатить')
        self.assertNotContains(response, 'id="notify-btn"')
        self.assertNotContains(response, 'name="save_card"')
        self.assertContains(response, 'ООО «ДВИГ.РУ»')
        self.assertContains(response, response.context['support_phone'])
        self.assertContains(response, '/privacy')
        self.assertNotContains(response, self.customer.phone)
        self.assertEqual(response.context['receiving_address'], self.store.address)
        self.assertContains(response, 'class="info-row info-row-address"', count=1)
        self.assertContains(response, 'График работы')
        self.assertContains(response, 'Ежедневно')
        self.assertContains(response, '09:00–18:30', count=1)
        self.assertContains(response, 'Построить маршрут')
        self.assertContains(response, 'https://yandex.ru/maps/?rtext=')
        self.assertContains(response, 'https://2gis.ru/directions/points/|')
        self.assertEqual(response.context['items'][0]['price'], 900)
        self.assertEqual(response.context['items'][0]['amount'], 900)
        self.assertContains(response, 'скидка 100 ₽/шт.')
        product_url = f'/product/{self.product.slug}-{self.product.pk}'
        self.assertContains(response, f'href="{product_url}"', count=2)
        self.assertContains(response, f'class="order-item-media" href="{product_url}"')
        self.assertContains(response, 'order-front.jpg')
        self.assertNotContains(response, 'order-rear.jpg')
        self.assertNotContains(response, '<dialog')

        from unittest.mock import patch

        with patch('payment.services.get_payment_provider', return_value=provider):
            response = self.client.post(url, {'save_card': 'on'}, secure=True)

        self.assertFalse(provider.save_payment_method)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, 'https://pay.example.test/public')

    def test_canceled_public_order_has_no_payment_or_barcode(self):
        from unittest.mock import patch

        order = self.place(quantity=1)
        cancel_order(order)
        url = reverse('public_order_page', args=(order.number,))

        response = self.client.get(url, secure=True)
        self.assertContains(response, order.get_status_display())
        self.assertContains(response, 'Итого')
        self.assertNotContains(response, 'id="notify-btn"')
        self.assertNotContains(response, reverse('dvig:public_order_barcode', args=(order.number,)))
        self.assertNotContains(response, 'name="save_card"')
        self.assertNotContains(response, 'Оплатить')
        self.assertNotContains(response, 'Заказ к оплате')
        self.assertNotContains(response, 'Построить маршрут')

        with patch('order.views.payment_services.create_payment_for_order') as create_payment:
            response = self.client.post(url, secure=True)
        self.assertEqual(response.status_code, 200)
        create_payment.assert_not_called()

    def test_public_order_waits_for_delivery_quote(self):
        order = self.place(quantity=1)
        Order.objects.filter(pk=order.pk).update(delivery_quote_confirmed=False)
        url = reverse('public_order_page', args=(order.number,))

        response = self.client.get(url, secure=True)
        self.assertContains(response, 'Уточняем стоимость получения')
        self.assertNotContains(response, 'Оплатить')
        with patch('order.views.payment_services.create_payment_for_order') as create_payment:
            self.client.post(url, secure=True)
        create_payment.assert_not_called()

    def test_public_order_shows_payments_and_refunds_without_second_payment(self):
        order = self.place(quantity=1)
        OrderPayment.objects.create(
            order=order,
            amount=1000,
            paid_amount=1000,
            refunded_amount=200,
            status=PaymentStatusChoices.PARTIALLY_REFUNDED,
        )
        OrderPayment.objects.create(order=order, amount=1000, status=PaymentStatusChoices.CANCELED)
        url = reverse('public_order_page', args=(order.number,))

        response = self.client.get(url, secure=True)
        self.assertContains(response, 'Оплачено')
        self.assertContains(response, 'Возвращено')
        self.assertNotContains(response, 'Оплатить')
        with patch('order.views.payment_services.create_payment_for_order') as create_payment:
            self.client.post(url, secure=True)
        create_payment.assert_not_called()

    def test_public_order_barcode_returns_order_number_svg(self):
        order = self.place(quantity=1)

        url = reverse('dvig:public_order_barcode', args=(order.number,))
        self.assertEqual(url, f'/api/order/{order.number}/barcode.svg')
        response = self.client.get(url, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Content-Type'], 'image/svg+xml')
        self.assertIn(f'>{order.number}<', response.content.decode())
        self.assertEqual(self.client.head(url, secure=True).status_code, 200)

        compact = self.client.get(url, {'include_number': 'false'}, secure=True)
        self.assertContains(compact, f'aria-label="Штрихкод {order.number}"')
        self.assertNotContains(compact, '<text')
        self.assertEqual(compact.headers['Content-Type'], 'image/svg+xml')
        self.assertLess(len(compact.content), len(response.content))

    def test_public_order_page_shows_city_for_network_pickup_delivery(self):
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        PickupPointWorkingHours.objects.create(pickup_point=pickup_point, weekday=WeekdayChoices.SUNDAY, is_closed=True)
        PickupPointWorkingHours.objects.bulk_create(
            [
                PickupPointWorkingHours(
                    pickup_point=pickup_point, weekday=weekday, opens_at=time(10), closes_at=time(16)
                )
                for weekday in (WeekdayChoices.WEDNESDAY, WeekdayChoices.FRIDAY, WeekdayChoices.SATURDAY)
            ]
        )
        self.connect_pickup_point(self.warehouse, pickup_point)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
        )

        response = self.client.get(reverse('public_order_page', args=(order.number,)), secure=True)

        self.assertEqual(response.context['receiving_address'], pickup_point.address)
        self.assertEqual(response.context['order_city_display'], str(self.city))
        self.assertContains(response, 'Сетевой ПВЗ')
        self.assertContains(response, 'График работы')
        self.assertContains(response, '10:00–16:00', count=2)
        self.assertContains(response, 'Пт–Сб')
        self.assertContains(response, 'Выходной')
        self.assertEqual(
            response.context['pickup_working_hours'],
            [('Среда', (time(10), time(16))), ('Пт–Сб', (time(10), time(16))), ('Воскресенье', None)],
        )
        point = pickup_point.location
        self.assertContains(response, f'https://yandex.ru/maps/?rtext=~{point.y}%2C{point.x}')
        self.assertContains(response, f'https://2gis.ru/directions/points/|{point.x},{point.y}')
        self.assertNotContains(response, 'Покажите штрихкод сотруднику ПВЗ')

        Order.objects.filter(pk=order.pk).update(status=OrderStatusChoices.READY_FOR_PICKUP)
        ready = self.client.get(reverse('public_order_page', args=(order.number,)), secure=True)

        self.assertContains(ready, 'Покажите штрихкод сотруднику ПВЗ')

    def test_public_order_page_shows_recipient_city_and_transport_company_name(self):
        recipient_city = self.create_city(index=2)
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        order = place_order(
            customer=self.customer,
            city=recipient_city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Recipient address',
        )

        response = self.client.get(reverse('public_order_page', args=(order.number,)), secure=True)

        self.assertEqual(response.context['receiving_address'], 'Recipient address')
        self.assertEqual(response.context['order_city_display'], str(recipient_city))
        self.assertContains(response, str(recipient_city))
        self.assertContains(response, 'Recipient address')
        self.assertNotContains(response, '<span class="muted">Транспортная компания</span>')
        self.assertNotContains(response, 'Построить маршрут')
        self.assertNotContains(response, 'Найти на карте')
        self.assertNotContains(response, 'График работы')

    def test_public_order_page_uses_only_pickup_address_for_store_order(self):
        order = self.place(quantity=1)
        Order.objects.filter(pk=order.pk).update(delivery_address='Старый адрес доставки')

        response = self.client.get(reverse('public_order_page', args=(order.number,)), secure=True)

        self.assertContains(response, 'class="info-row info-row-address"', count=1)
        self.assertEqual(response.context['receiving_address'], self.store.address)
        self.assertNotContains(response, 'Старый адрес доставки')

    def test_public_order_links_to_carrier_pickup_directions_or_address_search(self):
        from urllib.parse import unquote, parse_qs, urlsplit

        from transport_companies.common.models import CarrierPickupPoint

        point = CarrierPickupPoint.objects.create(
            carrier_code='cdek', external_code='order-map', city=self.city, name='ПВЗ ТК', address='ул. Тестовая, 7/1'
        )
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            transport_company_code='cdek',
            carrier_pickup_point=point,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
        )
        url = reverse('public_order_page', args=(order.number,))
        response = self.client.get(url, secure=True)
        self.assertContains(response, 'Найти на карте')
        links = response.context['pickup_map_links']
        address = f'{self.city.name}, {point.address}'
        self.assertEqual(parse_qs(urlsplit(links['yandex']).query)['text'], [address])
        self.assertEqual(unquote(urlsplit(links['two_gis']).path), f'/search/{address}')
        google_search = urlsplit(links['google'])
        self.assertEqual((google_search.netloc, google_search.path), ('www.google.com', '/maps/search/'))
        self.assertEqual(parse_qs(google_search.query), {'api': ['1'], 'query': [address]})

        CarrierPickupPoint.objects.filter(pk=point.pk).update(location=Point(131.88, 43.12, srid=4326))
        response = self.client.get(url, secure=True)
        self.assertContains(response, 'https://yandex.ru/maps/?rtext=~43.12%2C131.88')
        self.assertContains(response, 'https://2gis.ru/directions/points/|131.88,43.12')
        self.assertContains(response, 'Google Maps')
        google_route = urlsplit(response.context['pickup_map_links']['google'])
        self.assertEqual((google_route.netloc, google_route.path), ('www.google.com', '/maps/dir/'))
        self.assertEqual(parse_qs(google_route.query), {'api': ['1'], 'destination': ['43.12,131.88']})

    def test_order_admin_delivery_address_uses_dadata_widget(self):
        """Админская форма заказа использует подсказки DaData для адреса доставки."""

        from common.widgets import AddressWidget

        request = RequestFactory().get('/admin/order/order/add/')
        request.user = self.owner
        formfield = OrderAdmin(Order, admin.site).formfield_for_dbfield(
            Order._meta.get_field('delivery_address'),
            request,
        )

        self.assertIsInstance(formfield.widget, AddressWidget)
        self.assertEqual(formfield.widget.attrs['data-dadata'], 'address')
        self.assertIn('/common/js/address_widget.', str(formfield.widget.media))

    def test_saved_order_identity_fields_are_readonly(self):
        order = self.place()
        request = RequestFactory().get('/admin/order/order/1/change/')
        request.user = self.owner

        admin_obj = OrderAdmin(Order, admin.site)
        fields = admin_obj.get_readonly_fields(request, order)

        self.assertIn('number', fields)
        self.assertIn('customer', fields)
        self.assertIn('seller', fields)
        self.assertIn('network_pickup_point', fields)
        for field in ('ready_at', 'transferred_to_delivery_at', 'completed_at'):
            self.assertIn(field, fields)
            self.assertIn(field, admin_obj._flatten_fieldset_field_names(admin_obj.fieldsets))

    def test_pickup_manager_delivery_conditions_use_saved_delivery_method(self):
        manager = self.create_user(3)
        manager.is_staff = True
        manager.save(update_fields=['is_staff'])
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        PickupPointMembership.objects.create(
            pickup_point=pickup_point,
            user=manager,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )
        self.client.force_login(manager)
        for delivery_method in DeliveryTypeChoices.values:
            with self.subTest(delivery_method=delivery_method):
                order = Order.objects.create(
                    customer=self.customer,
                    city=self.city,
                    seller=self.seller,
                    network_pickup_point=pickup_point,
                    delivery_method=delivery_method,
                    transport_company_code='cdek',
                    tracking_number=f'TRACK-{delivery_method}',
                    delivery_address='Recipient address',
                )
                response = self.client.get(reverse('admin:order_order_change', args=[order.pk]), secure=True)
                self.assertContains(response, f'x-data="{{delivery_method: \'{delivery_method}\'}}"')
                readonly_fields = response.context['adminform'].readonly_fields
                for field in ('delivery_method', 'transport_company_code', 'tracking_number', 'delivery_address'):
                    self.assertIn(field, readonly_fields)
                self.assertNotIn('delivery_method', response.context['adminform'].form.fields)

        manager.is_superuser = True
        manager.save(update_fields=['is_superuser'])
        response = self.client.get(reverse('admin:order_order_change', args=[order.pk]), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'x-data="{delivery_method:')
        for field in ('delivery_method', 'transport_company_code', 'tracking_number', 'delivery_address'):
            self.assertIn(field, response.context['adminform'].form.fields)

    def test_order_admin_does_not_offer_completed_status_manually(self):
        order = self.place()
        request = RequestFactory().get('/admin/order/order/1/change/')
        request.user = self.owner

        form = OrderAdmin(Order, admin.site).get_form(request, order)

        self.assertNotIn(OrderStatusChoices.COMPLETED, dict(form.base_fields['status'].choices))

    def test_order_admin_rejects_manual_completed_status(self):
        order = self.place()
        Order.objects.filter(pk=order.pk).update(status=OrderStatusChoices.READY_FOR_PICKUP)
        order.status = OrderStatusChoices.COMPLETED
        request = RequestFactory().post('/admin/order/order/1/change/')
        request.user = self.owner
        form = type('ChangedStatusForm', (), {'changed_data': ('status',)})()
        admin_obj = OrderAdmin(Order, admin.site)

        with patch.object(admin_obj, 'message_user') as message_user:
            admin_obj.save_model(request, order, form, change=True)

        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatusChoices.READY_FOR_PICKUP)
        message_user.assert_called_once()

    def test_order_admin_groups_change_form_fields(self):
        admin_obj = OrderAdmin(Order, admin.site)
        fieldsets = dict(admin_obj.fieldsets)

        self.assertEqual(
            list(fieldsets),
            ['Основное', 'Доставка', 'Стоимость и оплата', 'Хронология', 'Для клиента', 'Служебное'],
        )
        self.assertEqual(
            fieldsets['Доставка']['fields'],
            (
                ('city', 'delivery_method'),
                'store',
                'network_pickup_point',
                ('transport_company_code', 'tracking_number'),
                'delivery_address',
                ('recipient_name', 'recipient_phone'),
                ('carrier_pickup_point', 'tariff_code'),
            ),
        )
        self.assertEqual(fieldsets['Служебное']['classes'], ('tab',))

    def test_order_admin_shows_public_customer_link(self):
        order = self.place()
        admin_obj = OrderAdmin(Order, admin.site)

        self.assertIn('public_order_url_display', admin_obj.readonly_fields)
        self.assertIn(reverse('public_order_page', args=(order.number,)), admin_obj.public_order_url_display(order))

    def test_order_admin_hard_delete_action_is_superuser_only(self):
        request = RequestFactory().get('/admin/order/order/')
        request.user = self.owner
        admin_obj = OrderAdmin(Order, admin.site)

        self.assertNotIn('hard_delete_selected_orders', admin_obj.get_actions(request))
        self.assertFalse(admin_obj.has_delete_permission(request))

        self.owner.is_staff = True
        self.owner.is_superuser = True
        self.owner.save(update_fields=['is_staff', 'is_superuser'])
        request.user = self.owner
        actions = admin_obj.get_actions(request)

        self.assertIn('hard_delete_selected_orders', actions)
        self.assertNotIn('delete_selected', actions)
        self.assertTrue(admin_obj.has_delete_permission(request))

    def test_superuser_can_delete_order_from_change_page(self):
        order = self.place(quantity=1)
        self.owner.is_staff = True
        self.owner.is_superuser = True
        self.owner.save(update_fields=['is_staff', 'is_superuser'])
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse('admin:order_order_delete', args=[order.pk]),
            {'post': 'yes'},
            secure=True,
        )

        self.assertRedirects(
            response,
            reverse('admin:order_order_changelist'),
            fetch_redirect_response=False,
        )
        self.assertFalse(Order.objects.filter(pk=order.pk).exists())
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 0)

    def test_transport_company_tracking_number_is_unique_per_company(self):
        kwargs = {
            'customer': self.customer,
            'seller': self.seller,
            'city': self.city,
            'delivery_method': DeliveryTypeChoices.TRANSPORT_COMPANY,
            'transport_company_code': 'cdek',
            'tracking_number': 'TRACK-1',
            'delivery_address': 'Recipient address',
        }
        Order.objects.create(**kwargs)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.create(**kwargs)

    def test_cancel_order_releases_reservation(self):
        """Отмена заказа освобождает резерв и отменяет открытые позиции."""

        order = self.place(quantity=3)
        cancel_order(order, reason='Передумал')

        order.refresh_from_db()
        self.stock.refresh_from_db()
        item = order.items.get()

        self.assertEqual(order.status, OrderStatusChoices.CANCELED)
        self.assertIsNotNone(order.canceled_at)
        self.assertEqual(self.stock.reserved_qty, 0)
        self.assertEqual(item.reserved_quantity, 0)
        self.assertEqual(item.status, OrderItemStatusChoices.CANCELED)
        self.assertFalse(order.fulfillment_units.exclude(status=FulfillmentUnitStatusChoices.CREATED).exists())

    def test_invalid_status_transition_rejected(self):
        """Переход, отсутствующий в таблице переходов, запрещён."""

        order = self.place()

        with self.assertRaises(OrderTransitionError):
            change_order_status(order, OrderStatusChoices.COMPLETED)

        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatusChoices.NEW)

    def test_completed_order_is_terminal(self):
        """Из завершённого заказа нет переходов."""

        order = self.place()
        change_order_status(order, OrderStatusChoices.CONFIRMED)
        change_order_status(order, OrderStatusChoices.READY_FOR_PICKUP)
        change_order_status(order, OrderStatusChoices.COMPLETED)

        with self.assertRaises(OrderTransitionError):
            change_order_status(order, OrderStatusChoices.CANCELED)

    def test_unit_movement_commits_stock(self):
        """Первое движение единицы списывает резерв и физический остаток."""

        from fulfillment.models import FulfillmentUnitStatusChoices
        from fulfillment.services import set_unit_status

        order = self.place(quantity=2)
        unit = order.fulfillment_units.order_by('unit_number').first()

        set_unit_status(unit=unit, status=FulfillmentUnitStatusChoices.DELIVERED, user=self.owner)

        self.stock.refresh_from_db()
        item = order.items.get()
        self.assertEqual(self.stock.qty, 9)
        self.assertEqual(self.stock.reserved_qty, 1)
        self.assertEqual(item.reserved_quantity, 1)

    def test_cancel_after_partial_movement_releases_remaining(self):
        """Отмена после частичного движения освобождает только оставшийся резерв."""

        from fulfillment.models import FulfillmentUnitStatusChoices
        from fulfillment.services import set_unit_status

        order = self.place(quantity=3)
        unit = order.fulfillment_units.order_by('unit_number').first()
        set_unit_status(unit=unit, status=FulfillmentUnitStatusChoices.DELIVERED, user=self.owner)

        cancel_order(order)

        self.stock.refresh_from_db()
        # 1 единица списана физически (qty 10 -> 9), резерв оставшихся 2 освобождён
        self.assertEqual(self.stock.qty, 9)
        self.assertEqual(self.stock.reserved_qty, 0)

        unit.refresh_from_db()
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.RETURN_PENDING)
        self.assertEqual(unit.return_reason_type, FulfillmentReturnReasonTypeChoices.NO_SHOW)

    def test_receiving_unit_after_order_canceled_moves_it_to_supplier_return(self):
        """Принятая после отмены единица сразу уходит на возврат поставщику."""

        from fulfillment.models import FulfillmentUnitStatusChoices
        from fulfillment.services import set_unit_status

        order = self.place(quantity=1)
        unit = order.fulfillment_units.get()

        set_unit_status(unit=unit, status=FulfillmentUnitStatusChoices.IN_TRANSIT, user=self.owner)
        cancel_order(order)
        unit.refresh_from_db()
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.IN_TRANSIT)

        set_unit_status(unit=unit, status=FulfillmentUnitStatusChoices.DELIVERED, user=self.owner)

        unit.refresh_from_db()
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.RETURN_PENDING)
        self.assertEqual(unit.return_reason_type, FulfillmentReturnReasonTypeChoices.NO_SHOW)

    def test_cancel_paid_yookassa_order_refunds_full_amount_with_receipt(self):
        order = self.place(quantity=1)
        item = order.items.get()
        item.discount_snapshot = 100
        item.save(update_fields=['discount_snapshot', 'updated_at'])
        order.assembly_price_snapshot = 200
        order.recalculate_totals()
        order.save(update_fields=['assembly_price_snapshot', 'subtotal_snapshot', 'total_snapshot', 'updated_at'])
        payment = OrderPayment.objects.create(
            order=order,
            amount=order.total_snapshot,
            paid_amount=order.total_snapshot,
            paid_at=timezone.now(),
            provider=PaymentProviderChoices.YOOKASSA,
            provider_payment_id='yk-payment-1',
            status=PaymentStatusChoices.PAID,
        )

        from payment.base import ProviderRefundResult
        from payment.models import PaymentRefund
        from payment.refunds import apply_refund_result

        with patch('payment.providers.YooKassaProvider.create_refund') as create_refund:
            cancel_order(order)
        create_refund.assert_not_called()
        refund = PaymentRefund.objects.get(payment=payment)
        self.assertEqual(refund.amount, 1100)
        self.assertEqual([row['description'] for row in refund.receipt_items], [str(self.product), 'Сборка'])
        self.assertEqual(refund.receipt_items[0]['amount']['value'], '900.00')
        apply_refund_result(refund.pk, ProviderRefundResult('refund-1', 'succeeded'))
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatusChoices.REFUNDED)
        self.assertEqual(payment.refunded_amount, 1100)
        self.assertIsNotNone(payment.refunded_at)

    def test_cancel_partially_refunded_yookassa_order_refunds_remaining_amount(self):
        from payment.services import refund_units

        order = self.place(quantity=2)
        order.assembly_price_snapshot = 200
        order.recalculate_totals()
        order.save(update_fields=['assembly_price_snapshot', 'subtotal_snapshot', 'total_snapshot', 'updated_at'])
        payment = OrderPayment.objects.create(
            order=order,
            amount=order.total_snapshot,
            paid_amount=order.total_snapshot,
            paid_at=timezone.now(),
            provider=PaymentProviderChoices.YOOKASSA,
            provider_payment_id='yk-payment-2',
            status=PaymentStatusChoices.PAID,
        )
        units = list(order.fulfillment_units.order_by('unit_number'))

        from payment.base import ProviderRefundResult
        from payment.models import PaymentRefund
        from payment.refunds import apply_refund_result

        refund_units(payment, [units[0]], strict=True)
        first = PaymentRefund.objects.get(payment=payment)
        apply_refund_result(first.pk, ProviderRefundResult('refund-1', 'succeeded'))
        cancel_order(order)
        second = PaymentRefund.objects.filter(payment=payment).exclude(pk=first.pk).get()
        self.assertEqual((first.amount, second.amount), (1000, 1200))
        self.assertEqual([row['description'] for row in second.receipt_items], [str(self.product), 'Сборка'])
        apply_refund_result(second.pk, ProviderRefundResult('refund-2', 'succeeded'))
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatusChoices.REFUNDED)
        self.assertEqual(payment.refunded_amount, 2200)

    def test_hard_delete_orders_removes_related_data_and_restores_stock(self):
        from chat.models import ChatRoom, ChatMessage
        from pickup.models import (
            PickupIssueSession,
            PickupServiceCharge,
            PickupPointSellerContract,
            PickupFeeCalculationChoices,
        )
        from finance.models import (
            CashFlow,
            FinanceAccount,
            FinanceOperation,
            EmployeeLedgerEntry,
            SupplierLedgerEntry,
            CashFlowDirectionChoices,
            EmployeeLedgerKindChoices,
            FinanceAccountTypeChoices,
            SupplierLedgerKindChoices,
            FinanceOperationTypeChoices,
            FinanceOperationStatusChoices,
        )
        from fulfillment.models import SupplierReturn, FulfillmentUnit, FulfillmentEvent
        from fulfillment.services import set_unit_status
        from suppliers.common.models import SupplierOrder, SupplierOrderItem

        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        order = self.place(quantity=2)
        item = order.items.get()
        unit = order.fulfillment_units.order_by('unit_number').first()
        set_unit_status(unit=unit, status=FulfillmentUnitStatusChoices.DELIVERED, user=self.owner)

        payment = OrderPayment.objects.create(order=order, amount=order.total_snapshot)
        OrderDocument.objects.create(order=order, file='order/documents/test.txt')
        PickupIssueSession.objects.create(pickup_point=pickup_point, order=order, payment=payment, amount=1000)
        contract = PickupPointSellerContract.objects.create(pickup_point=pickup_point, seller=self.seller)
        charge = PickupServiceCharge.objects.create(
            order=order,
            contract=contract,
            pickup_point=pickup_point,
            seller=self.seller,
            calculation=PickupFeeCalculationChoices.FIXED,
            amount=100,
        )
        supplier_order = SupplierOrder.objects.create(supplier_code='test', order=order)
        SupplierOrderItem.objects.create(
            supplier_order=supplier_order,
            order_item=item,
            article='A1',
            quantity=1,
        )
        supplier_return = SupplierReturn.objects.create(pickup_point=pickup_point, warehouse=self.warehouse)
        supplier_return.units.set(order.fulfillment_units.all())
        account = FinanceAccount.objects.create(name='Cash', type=FinanceAccountTypeChoices.CASH)
        operation = FinanceOperation.objects.create(
            type=FinanceOperationTypeChoices.ORDER_INCOME,
            status=FinanceOperationStatusChoices.POSTED,
            amount=1000,
            order=order,
            payment=payment,
            supplier_order=supplier_order,
            pickup_charge=charge,
        )
        CashFlow.objects.create(
            operation=operation,
            direction=CashFlowDirectionChoices.INCOME,
            account_to=account,
            amount=1000,
        )
        EmployeeLedgerEntry.objects.create(
            operation=operation,
            employee=self.owner,
            kind=EmployeeLedgerKindChoices.ACCRUAL,
            amount=100,
            order=order,
        )
        SupplierLedgerEntry.objects.create(
            operation=operation,
            supplier_code='test',
            supplier_order=supplier_order,
            kind=SupplierLedgerKindChoices.ACCRUAL,
            amount=600,
        )
        room = order.chat_rooms.get()
        ChatMessage.objects.create(
            room=room, position=2, sender=self.customer, sender_role='customer', text='Вопрос по заказу'
        )

        self.stock.refresh_from_db()
        self.assertEqual(self.stock.qty, 9)
        self.assertEqual(self.stock.reserved_qty, 1)

        self.assertEqual(hard_delete_orders([order.pk]), 1)

        self.stock.refresh_from_db()
        self.assertEqual(self.stock.qty, 10)
        self.assertEqual(self.stock.reserved_qty, 0)
        self.assertFalse(Order.objects.filter(pk=order.pk).exists())
        self.assertFalse(OrderItem.objects.filter(pk=item.pk).exists())
        self.assertFalse(FulfillmentUnit.objects.filter(order_id=order.pk).exists())
        self.assertFalse(FulfillmentEvent.objects.filter(unit_id=unit.pk).exists())
        self.assertFalse(SupplierReturn.objects.filter(pk=supplier_return.pk).exists())
        self.assertFalse(SupplierOrder.objects.filter(pk=supplier_order.pk).exists())
        self.assertFalse(OrderPayment.objects.filter(pk=payment.pk).exists())
        self.assertFalse(PickupServiceCharge.objects.filter(pk=charge.pk).exists())
        self.assertFalse(FinanceOperation.objects.filter(pk=operation.pk).exists())
        self.assertFalse(ChatRoom.objects.filter(pk=room.pk).exists())

    def test_hard_delete_orders_blocks_partial_supplier_return_delete(self):
        from fulfillment.models import SupplierReturn

        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        first_order = self.place(quantity=1)
        second_order = self.place(quantity=1)
        supplier_return = SupplierReturn.objects.create(pickup_point=pickup_point, warehouse=self.warehouse)
        supplier_return.units.set([first_order.fulfillment_units.get(), second_order.fulfillment_units.get()])

        with self.assertRaises(OrderHardDeleteError):
            hard_delete_orders([first_order.pk])

        self.assertTrue(Order.objects.filter(pk=first_order.pk).exists())
        self.assertTrue(SupplierReturn.objects.filter(pk=supplier_return.pk).exists())
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 2)


class OrderStatisticsTests(OrderTestBase):
    def setUp(self):
        self.superuser = self.create_user(1)
        self.superuser.is_staff = True
        self.superuser.is_superuser = True
        self.superuser.save(update_fields=['is_staff', 'is_superuser'])
        self.staff = self.create_user(2)
        self.staff.is_staff = True
        self.staff.save(update_fields=['is_staff'])
        self.customer = self.create_user(3)
        self.city = self.create_city()
        self.seller, self.warehouse, _store = self.create_seller_stack(
            owner=self.superuser,
            city=self.city,
            index=1,
        )
        self.product = self.create_product(self.seller)
        self.selected_point = self.create_pickup_point(self.superuser, self.city, index=1)
        self.other_point = self.create_pickup_point(self.superuser, self.city, index=2)

    def create_statistics_order(
        self,
        *,
        pickup_point,
        index,
        quantity,
        status=OrderStatusChoices.NEW,
        delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
    ):
        milestone_at = timezone.now() if status == OrderStatusChoices.COMPLETED else None
        order = Order.objects.create(
            customer=self.customer,
            city=self.city,
            seller=self.seller,
            delivery_method=delivery_method,
            network_pickup_point=pickup_point,
            status=status,
            confirmed_at=milestone_at,
            ready_at=milestone_at,
            completed_at=milestone_at,
        )
        item = OrderItem.objects.create(
            order=order,
            seller=self.seller,
            warehouse=self.warehouse,
            product=self.product,
            quantity=quantity,
            retail_price_snapshot=1000 * index,
            wholesale_price_snapshot=600 * index,
        )
        order.save()
        return order, item

    def test_statistics_is_superuser_only(self):
        url = reverse('admin:order_order_statistics')
        self.client.force_login(self.staff)
        forbidden_response = self.client.get(url, secure=True)
        self.client.force_login(self.superuser)
        allowed_response = self.client.get(url, secure=True)

        self.assertEqual(forbidden_response.status_code, 403)
        self.assertEqual(allowed_response.status_code, 200)
        self.assertContains(allowed_response, 'Статистика заказов')

    def test_statistics_filters_all_metrics_by_pickup_point(self):
        from pickup.models import (
            PickupServiceCharge,
            PickupPointSellerContract,
            PickupFeeCalculationChoices,
            PickupServiceChargeTypeChoices,
        )
        from fulfillment.models import FulfillmentUnit

        self.create_statistics_order(
            pickup_point=self.selected_point,
            index=1,
            quantity=1,
        )
        issued_order, issued_item = self.create_statistics_order(
            pickup_point=self.selected_point,
            index=1,
            quantity=2,
            status=OrderStatusChoices.COMPLETED,
        )
        other_order, other_item = self.create_statistics_order(
            pickup_point=self.other_point,
            index=5,
            quantity=1,
            status=OrderStatusChoices.COMPLETED,
        )
        now = timezone.now()
        for unit_number in (1, 2):
            FulfillmentUnit.objects.create(
                order=issued_order,
                order_item=issued_item,
                seller=self.seller,
                product=self.product,
                warehouse=self.warehouse,
                unit_number=unit_number,
                status=FulfillmentUnitStatusChoices.ISSUED,
                delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
                network_pickup_point=self.selected_point,
                issued_by=self.superuser,
                issued_at=now,
                received_at=now,
            )
        FulfillmentUnit.objects.create(
            order=other_order,
            order_item=other_item,
            seller=self.seller,
            product=self.product,
            warehouse=self.warehouse,
            unit_number=1,
            status=FulfillmentUnitStatusChoices.ISSUED,
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            network_pickup_point=self.other_point,
            issued_by=self.superuser,
            issued_at=now,
            received_at=now,
        )
        OrderPayment.objects.create(
            order=issued_order,
            amount=2000,
            paid_amount=2000,
            refunded_amount=200,
            paid_at=now,
            refunded_at=now,
            status=PaymentStatusChoices.PARTIALLY_REFUNDED,
        )
        OrderPayment.objects.create(
            order=issued_order,
            amount=2000,
            provider=PaymentProviderChoices.YOOKASSA,
            status=PaymentStatusChoices.CREATED,
        )
        OrderPayment.objects.create(
            order=other_order,
            amount=5000,
            paid_amount=5000,
            paid_at=now,
            status=PaymentStatusChoices.PAID,
        )
        contract = PickupPointSellerContract.objects.create(
            pickup_point=self.selected_point,
            seller=self.seller,
        )
        PickupServiceCharge.objects.create(
            order=issued_order,
            contract=contract,
            pickup_point=self.selected_point,
            seller=self.seller,
            calculation=PickupFeeCalculationChoices.FIXED,
            amount=250,
            calculated_at=now,
        )
        PickupServiceCharge.objects.create(
            order=issued_order,
            contract=contract,
            pickup_point=self.selected_point,
            seller=self.seller,
            calculation=PickupFeeCalculationChoices.FIXED,
            charge_type=PickupServiceChargeTypeChoices.SUPPLIER_RETURN,
            amount=100,
            calculated_at=now,
        )

        self.client.force_login(self.superuser)
        today = timezone.localdate().isoformat()
        response = self.client.get(
            reverse('admin:order_order_statistics'),
            {'start_date': today, 'end_date': today, 'pickup_point': self.selected_point.pk},
            secure=True,
        )

        cards = {card['title']: card['value'] for card in response.context['statistics']['cards']}
        secondary_cards = {card['title']: card['value'] for card in response.context['statistics']['secondary_cards']}
        self.assertEqual(response.status_code, 200)
        for field_name in ('pickup_point', 'seller', 'city'):
            self.assertIsInstance(
                response.context['filter_form'].fields[field_name].widget,
                AutocompleteSelectMultiple,
            )
        self.assertEqual(cards['Оформлено заказов'], 2)
        self.assertEqual(cards['GMV'], 3000)
        self.assertEqual(cards['Оплачено'], 2000)
        self.assertEqual(cards['Выдано'], 2000)
        self.assertEqual(cards['Валовая прибыль'], 550)
        self.assertEqual(cards['Валовая рентабельность'], 27.5)
        self.assertEqual(cards['Отменено'], 0)
        self.assertEqual(secondary_cards['Товаров оформлено'], 3)
        self.assertEqual(secondary_cards['Средний чек'], 2000)
        self.assertEqual(secondary_cards['Возвраты денег'], 200)
        self.assertEqual(secondary_cards['Чистый денежный поток'], 1800)
        self.assertEqual(secondary_cards['Себестоимость выдач'], 1200)
        self.assertEqual(secondary_cards['Начислено ПВЗ'], 250)
        funnel = json.loads(response.context['statistics']['funnel_chart_data'])
        self.assertEqual(funnel['datasets'][0]['data'], [2, 1, 1, 1, 1])
        cash = json.loads(response.context['statistics']['cash_chart_data'])
        self.assertEqual(
            [dataset['label'] for dataset in cash['datasets']],
            ['Оплачено, руб.', 'Расходы, руб.', 'Возвращено, руб.'],
        )
        self.assertEqual(cash['datasets'][1]['data'][-1], 1450)
        self.assertContains(response, 'Воронка заказов')
        self.assertContains(response, 'Текущие просрочки')
        self.assertNotContains(response, '5000 ₽')

        provider_response = self.client.get(
            reverse('admin:order_order_statistics'),
            {
                'start_date': today,
                'end_date': today,
                'pickup_point': self.selected_point.pk,
                'payment_provider': PaymentProviderChoices.YOOKASSA,
            },
            secure=True,
        )
        provider_cards = {card['title']: card['value'] for card in provider_response.context['statistics']['cards']}
        self.assertEqual(provider_cards['Оформлено заказов'], 1)
        self.assertEqual(provider_cards['GMV'], 2000)
        self.assertEqual(provider_cards['Оплачено'], 0)

        multiple_points_response = self.client.get(
            reverse('admin:order_order_statistics'),
            {
                'start_date': today,
                'end_date': today,
                'pickup_point': [self.selected_point.pk, self.other_point.pk],
            },
            secure=True,
        )
        multiple_points_cards = {
            card['title']: card['value'] for card in multiple_points_response.context['statistics']['cards']
        }
        self.assertEqual(multiple_points_cards['Оформлено заказов'], 3)
        self.assertEqual(multiple_points_cards['GMV'], 8000)

        empty_autocomplete_response = self.client.get(
            reverse('admin:order_order_statistics'),
            {
                'start_date': today,
                'end_date': today,
                'pickup_point': '',
                'seller': '',
                'city': '',
            },
            secure=True,
        )
        self.assertEqual(empty_autocomplete_response.status_code, 200)
        self.assertFalse(empty_autocomplete_response.context['filter_form'].errors)

    def test_statistics_ranks_carrier_orders_by_destination_city(self):
        from transport_companies.common.models import CarrierPickupPoint

        second_city = self.create_city(2)
        point = CarrierPickupPoint.objects.create(
            carrier_code='cdek', external_code='test', city=self.city, name='ПВЗ ТК', address='Адрес ПВЗ'
        )
        common = {'customer': self.customer, 'seller': self.seller, 'transport_company_code': 'cdek'}
        Order.objects.create(
            **common, city=self.city, delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY, carrier_pickup_point=point
        )
        for city in (self.city, second_city):
            Order.objects.create(
                **common, city=city, delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY, delivery_address='Адрес'
            )
        Order.objects.create(
            **common, city=second_city, delivery_method=DeliveryTypeChoices.CITY_COURIER, delivery_address='Адрес'
        )
        old_order = Order.objects.create(
            **common, city=second_city, delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY, delivery_address='Адрес'
        )
        Order.objects.filter(pk=old_order.pk).update(created_at=timezone.now() - timedelta(days=1))

        self.client.force_login(self.superuser)
        today = timezone.localdate().isoformat()
        response = self.client.get(
            reverse('admin:order_order_statistics'), {'start_date': today, 'end_date': today}, secure=True
        )

        self.assertContains(response, 'Топ-10 городов доставки ТК')
        breakdowns = {section['title']: section['rows'] for section in response.context['statistics']['breakdowns']}
        self.assertEqual(
            [(row['label'], row['orders']) for row in breakdowns['Топ-10 городов доставки ТК']],
            [(self.city.name, 2), (second_city.name, 1)],
        )

    def test_statistics_shows_expected_profit_for_orders_in_delivery(self):
        from pickup.models import (
            PickupServiceCharge,
            PickupPointSellerContract,
            PickupFeeCalculationChoices,
        )
        from fulfillment.models import FulfillmentUnit

        order, item = self.create_statistics_order(
            pickup_point=self.selected_point,
            index=2,
            quantity=2,
            status=OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
        )
        order.transport_company_code = 'cdek'
        order.transferred_to_delivery_at = timezone.now() - timedelta(days=8)
        order.save(update_fields=['transport_company_code', 'transferred_to_delivery_at', 'updated_at'])
        for unit_number in (1, 2):
            FulfillmentUnit.objects.create(
                order=order,
                order_item=item,
                seller=self.seller,
                product=self.product,
                warehouse=self.warehouse,
                unit_number=unit_number,
                status=FulfillmentUnitStatusChoices.IN_DELIVERY,
                delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
                network_pickup_point=self.selected_point,
            )
        contract = PickupPointSellerContract.objects.create(
            pickup_point=self.selected_point,
            seller=self.seller,
        )
        PickupServiceCharge.objects.create(
            order=order,
            contract=contract,
            pickup_point=self.selected_point,
            seller=self.seller,
            calculation=PickupFeeCalculationChoices.FIXED,
            amount=250,
        )

        self.client.force_login(self.superuser)
        today = timezone.localdate().isoformat()
        response = self.client.get(
            reverse('admin:order_order_statistics'),
            {'start_date': today, 'end_date': today},
            secure=True,
        )

        cards = {card['title']: card for card in response.context['statistics']['cards']}
        self.assertEqual(cards['Выдано']['value'], 0)
        self.assertEqual(cards['Ожидаемая прибыль']['value'], 1350)
        self.assertEqual(cards['Ожидаемая прибыль']['description'], 'Заказов в пути: 1; ещё не выданы')

        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(days=30))
        response = self.client.get(
            reverse('admin:order_order_statistics'),
            {'start_date': today, 'end_date': today},
            secure=True,
        )
        pipeline = response.context['statistics']['delivery_pipeline']
        self.assertEqual(
            [(row['label'], row['orders'], row['amount'], row['profit'], row['overdue']) for row in pipeline],
            [('СДЭК', 1, 4000, 1350, 1)],
        )
        self.assertIn('status__exact=transferred_to_delivery', pipeline[0]['url'])
        self.assertContains(response, 'Деньги в пути по ТК')


class OrderAdminFinalizeTests(OrderTestBase):
    def setUp(self):
        self.owner = self.create_user(1)
        self.customer = self.create_user(2)
        self.city = self.create_city()
        self.seller, self.warehouse, self.store = self.create_seller_stack(owner=self.owner, city=self.city, index=1)
        self.product = self.create_product(seller=self.seller, index=1)
        self.stock = self.create_stock(self.product, self.warehouse, qty=10, price=1000, wholesale_price=600)
        self.admin_model = OrderAdmin(Order, admin.site)
        self.request = RequestFactory().post('/admin/order/order/1/change/')
        self.request.user = self.owner

    def place(self, quantity: int = 2):
        return place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=quantity)],
            store=self.store,
        )

    def create_paid_payment(self, order: Order):
        return OrderPayment.objects.create(
            order=order,
            amount=order.total_snapshot or 1000,
            paid_amount=order.total_snapshot or 1000,
            paid_at=timezone.now(),
            status=PaymentStatusChoices.PAID,
        )

    def test_order_exception_queue_requires_superuser(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=['is_staff'])
        self.client.force_login(self.owner)

        response = self.client.get(reverse('order_exception_queue'), secure=True)

        self.assertEqual(response.status_code, 403)

    def test_order_exception_queue_shows_only_open_cases(self):
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save(update_fields=['is_staff', 'is_superuser'])
        self.client.force_login(self.owner)
        order = self.place()
        payment = self.create_paid_payment(order)
        self.create_paid_payment(order)
        confirmed_order = self.place()
        self.create_paid_payment(confirmed_order)
        Order.objects.filter(pk=confirmed_order.pk).update(status=OrderStatusChoices.CONFIRMED)
        unit = order.fulfillment_units.first()
        order.fulfillment_units.filter(pk=unit.pk).update(status=FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER)
        refund = PaymentRefund.objects.create(payment=payment, request_key='review', amount=100, status='review')
        PaymentRefund.objects.create(payment=payment, request_key='done', amount=100, status='succeeded')
        url = reverse('order_exception_queue')

        for queue, viewname, pk in (
            ('paid', 'admin:order_order_change', order.pk),
            ('carrier', 'admin:fulfillment_fulfillmentunit_change', unit.pk),
            ('refund', 'admin:payment_paymentrefund_change', refund.pk),
        ):
            with self.subTest(queue=queue):
                response = self.client.get(url, {'queue': queue}, secure=True)
                self.assertContains(response, reverse(viewname, args=[pk]))
                self.assertEqual(response.context['page'].paginator.count, 1)

    def test_cargo_places_inline_is_editable_only_for_superuser(self):
        inline = OrderCargoPlaceInline(Order, admin.site)
        self.assertTrue(inline.can_delete)

        self.assertFalse(inline.has_add_permission(self.request))
        self.assertFalse(inline.has_change_permission(self.request))
        self.assertFalse(inline.has_delete_permission(self.request))
        self.assertEqual(inline.get_readonly_fields(self.request), inline.fields)

        self.owner.is_superuser = True
        self.owner.save(update_fields=['is_superuser'])

        self.assertTrue(inline.has_add_permission(self.request))
        self.assertTrue(inline.has_change_permission(self.request))
        self.assertTrue(inline.has_delete_permission(self.request))
        self.assertEqual(inline.get_readonly_fields(self.request), ())

    def test_order_document_inline_locks_existing_documents_for_manager(self):
        order = self.place(quantity=1)
        document = OrderDocument.objects.create(
            order=order,
            document_type='other',
            file='order/documents/test.pdf',
            uploaded_by=self.owner,
            comment='Existing file',
        )
        request = RequestFactory().get(reverse('admin:order_order_change', args=(order.pk,)))
        request.user = self.owner
        inline = OrderDocumentInline(Order, admin.site)

        formset_class = inline.get_formset(request, order)
        formset = formset_class(instance=order, queryset=OrderDocument.objects.filter(pk=document.pk))
        form = next(form for form in formset.forms if form.instance.pk == document.pk)

        for field_name in ('document_type', 'file', 'comment'):
            self.assertTrue(form.fields[field_name].disabled)
        self.assertFalse(inline.has_delete_permission(request, order))

    def test_order_document_inline_add_keeps_uploaded_file_for_manager(self):
        manager = self.create_user(3)
        manager.is_staff = True
        manager.save(update_fields=['is_staff'])
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        PickupPointMembership.objects.create(
            pickup_point=pickup_point,
            user=manager,
            role=PickupPointRoleChoices.MANAGER,
            status=PickupPointMembershipStatusChoices.ACTIVE,
        )
        self.connect_pickup_point(self.warehouse, pickup_point)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
        )
        request = RequestFactory().post(reverse('admin:order_order_change', args=(order.pk,)))
        request.user = manager
        inline = OrderDocumentInline(Order, admin.site)
        self.assertTrue(inline.has_add_permission(request, order))
        formset_class = inline.get_formset(request, order)
        prefix = formset_class.get_default_prefix()
        field = OrderDocument._meta.get_field('file')
        original_storage = field.storage

        with TemporaryDirectory() as tmpdir:
            field.storage = FileSystemStorage(location=tmpdir)
            try:
                formset = formset_class(
                    data={
                        f'{prefix}-TOTAL_FORMS': '1',
                        f'{prefix}-INITIAL_FORMS': '0',
                        f'{prefix}-MIN_NUM_FORMS': '0',
                        f'{prefix}-MAX_NUM_FORMS': '1000',
                        f'{prefix}-0-document_type': 'defect_act',
                        f'{prefix}-0-comment': 'Акт возврата',
                    },
                    files={
                        f'{prefix}-0-file': SimpleUploadedFile(
                            name='return-act.pdf',
                            content=b'%PDF-1.4 return act',
                            content_type='application/pdf',
                        )
                    },
                    instance=order,
                    prefix=prefix,
                )
                self.assertTrue(formset.is_valid(), formset.errors)

                self.admin_model.save_formset(request, None, formset, change=True)
                document = OrderDocument.objects.get(order=order)
            finally:
                field.storage = original_storage

            self.assertEqual(document.uploaded_by, manager)
            self.assertTrue(document.file.name)
            self.assertTrue((Path(tmpdir) / document.file.name).exists())

    def test_order_change_page_shows_issue_detail_action(self):
        self.owner.is_staff = True
        self.owner.is_superuser = True
        self.owner.save(update_fields=['is_staff', 'is_superuser'])
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        self.connect_pickup_point(self.warehouse, pickup_point)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
        )
        order.status = OrderStatusChoices.READY_FOR_PICKUP
        order.save(update_fields=['status', 'updated_at'])

        self.client.force_login(self.owner)
        response = self.client.get(reverse('admin:order_order_change', args=(order.pk,)), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Перейти к выдаче')
        self.assertContains(response, reverse('admin:order_order_open_issue_page', args=(order.pk,)))

    def test_create_payment_action_hidden_for_canceled_order(self):
        order = self.place(quantity=1)
        cancel_order(order)

        self.assertFalse(self.admin_model.has_create_payment_permission(self.request, order))

    def test_issue_order_finalize_accepts_return_pending_and_completes_order(self):
        """Выдача допускает отказные единицы и завершает заказ через статус-машину."""

        order = self.place(quantity=2)
        self.create_paid_payment(order)
        units = list(order.fulfillment_units.order_by('unit_number'))
        units[0].status = FulfillmentUnitStatusChoices.ISSUED
        units[0].save(update_fields=['status', 'updated_at'])
        units[1].status = FulfillmentUnitStatusChoices.RETURN_PENDING
        units[1].comment = 'Клиент отказался'
        units[1].save(update_fields=['status', 'comment', 'updated_at'])

        with patch.object(self.admin_model, 'message_user'):
            result = self.admin_model._finalize_order(
                self.request,
                order,
                'Выдача',
                FulfillmentUnitStatusChoices.ISSUED,
                OrderStatusChoices.COMPLETED,
            )
        order.refresh_from_db()
        self.assertFalse(result)
        self.assertEqual(order.status, OrderStatusChoices.NEW)

        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        result = self.admin_model._finalize_order(
            self.request,
            order,
            'Выдача',
            FulfillmentUnitStatusChoices.ISSUED,
            OrderStatusChoices.COMPLETED,
        )

        order.refresh_from_db()
        self.assertTrue(result)
        self.assertEqual(order.status, OrderStatusChoices.COMPLETED)

    def test_ship_order_finalize_moves_transport_company_order_to_delivery(self):
        """Отгрузка ТК переводит заказ в «Передан в доставку»."""

        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            transport_company_code='cdek',
            delivery_address='Test address',
        )
        self.create_paid_payment(order)
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=self.owner)
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.IN_DELIVERY)

        result = self.admin_model._finalize_order(
            self.request,
            order,
            'Отгрузка',
            FulfillmentUnitStatusChoices.IN_DELIVERY,
            OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
        )

        order.refresh_from_db()
        self.assertTrue(result)
        self.assertEqual(order.status, OrderStatusChoices.TRANSFERRED_TO_DELIVERY)

    def test_transport_no_show_moves_shipped_units_to_supplier_return_and_cancels_order(self):
        self.owner.is_superuser = True
        self.owner.save(update_fields=['is_superuser'])
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Test address',
        )
        self.create_paid_payment(order)
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        OrderCargoPlace.objects.create(
            order=order,
            number=1,
            length_cm=171,
            width_cm=52,
            height_cm=37,
            weight_kg=5.1,
        )
        change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=self.owner)
        change_order_status(order, OrderStatusChoices.TRANSFERRED_TO_DELIVERY, user=self.owner)
        unit = order.fulfillment_units.get()
        unit.status = FulfillmentUnitStatusChoices.IN_DELIVERY
        unit.save(update_fields=['status', 'updated_at'])
        self.request.session = {}
        from django.contrib.messages.storage.fallback import FallbackStorage

        self.request._messages = FallbackStorage(self.request)

        with CaptureQueriesContext(connection) as queries:
            self.admin_model.transport_no_show(self.request, order)

        order.refresh_from_db()
        unit.refresh_from_db()
        unit_lock_sql = next(
            query['sql']
            for query in queries
            if 'FOR UPDATE' in query['sql'] and 'fulfillment_fulfillmentunit' in query['sql']
        )
        self.assertEqual(order.status, OrderStatusChoices.CANCELED)
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER)
        self.assertEqual(unit.return_reason_type, FulfillmentReturnReasonTypeChoices.NO_SHOW)
        self.assertIn('FOR UPDATE OF "fulfillment_fulfillmentunit"', unit_lock_sql)

    def test_cdek_inspection_completes_delivery_at_actual_handover_time(self):
        self.owner.is_superuser = True
        self.owner.save(update_fields=['is_superuser'])
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            transport_company_code='cdek',
            delivery_address='Test address',
        )
        order.tracking_number = '1234567890'
        order.save(update_fields=['tracking_number'])
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=self.owner)
        change_order_status(order, OrderStatusChoices.TRANSFERRED_TO_DELIVERY, user=self.owner)
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.IN_DELIVERY)
        self.request.session = {}
        from django.contrib.messages.storage.fallback import FallbackStorage

        self.request._messages = FallbackStorage(self.request)

        self.assertTrue(self.admin_model.has_complete_delivery_permission(self.request, order))
        completed_at = timezone.now() - timedelta(days=1)
        with patch(
            'transport_companies.cdek.tasks.get_cdek_order_info',
            return_value={
                'status': 'DELIVERED',
                'status_name': 'Вручен',
                'status_datetime': completed_at.isoformat(),
            },
        ):
            from transport_companies.cdek.tasks import inspect_cdek_delivery_statuses_task

            result = inspect_cdek_delivery_statuses_task.run()
        self.assertEqual(result[0]['order_id'], order.pk)

        order.refresh_from_db()
        unit = order.fulfillment_units.get()
        self.assertEqual(order.status, OrderStatusChoices.COMPLETED)
        self.assertEqual(order.completed_at, completed_at)
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.ISSUED)
        self.assertEqual(unit.issued_at, completed_at)
        self.assertEqual(unit.events.latest('happened_at').happened_at, completed_at)

    def test_nrg_inspection_completes_delivery_at_actual_handover_time(self):
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            transport_company_code='nrg',
            delivery_address='Test address',
        )
        order.tracking_number = '600-4335988R'
        order.save(update_fields=['tracking_number'])
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=self.owner)
        change_order_status(order, OrderStatusChoices.TRANSFERRED_TO_DELIVERY, user=self.owner)
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.IN_DELIVERY)
        issue_date = 1784300182

        with patch(
            'transport_companies.nrg.tasks.get_nrg_waybill_states',
            return_value={
                'states': [
                    {
                        'title': 'Выдана',
                        'stateInfo': {'issued': {'issueDate': issue_date}},
                    }
                ]
            },
        ):
            from transport_companies.nrg.tasks import inspect_nrg_delivery_statuses_task

            result = inspect_nrg_delivery_statuses_task.run()

        completed_at = datetime.fromtimestamp(issue_date, tz=UTC)
        order.refresh_from_db()
        unit = order.fulfillment_units.get()
        self.assertEqual(result[0]['issue_date'], issue_date)
        self.assertEqual(order.status, OrderStatusChoices.COMPLETED)
        self.assertEqual(order.completed_at, completed_at)
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.ISSUED)
        self.assertEqual(unit.issued_at, completed_at)

    def test_dellin_inspection_completes_delivery_at_status_time(self):
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            transport_company_code='dellin',
            delivery_address='Test address',
        )
        order.tracking_number = '65595468'
        order.save(update_fields=['tracking_number'])
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=self.owner)
        change_order_status(order, OrderStatusChoices.TRANSFERRED_TO_DELIVERY, user=self.owner)
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.IN_DELIVERY)

        with patch(
            'transport_companies.dellin.tasks.get_dellin_order_statuses',
            return_value={
                'statuses': [
                    {
                        'code': 'COMPLETED',
                        'name': 'Заказ завершён',
                        'category': 'EXECUTIONS',
                        'setTime': '2026-09-07T12:49:51',
                    },
                    {'code': 'PAID', 'name': 'Заказ оплачен', 'category': 'PAYMENTS'},
                ]
            },
        ):
            from transport_companies.dellin.tasks import inspect_dellin_delivery_statuses_task

            result = inspect_dellin_delivery_statuses_task.run()

        completed_at = timezone.make_aware(datetime.fromisoformat('2026-09-07T12:49:51'))
        order.refresh_from_db()
        unit = order.fulfillment_units.get()
        self.assertEqual(result[0]['status'], 'COMPLETED')
        self.assertEqual(order.status, OrderStatusChoices.COMPLETED)
        self.assertEqual(order.completed_at, completed_at)
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.ISSUED)
        self.assertEqual(unit.issued_at, completed_at)

    def test_carrier_completion_is_hidden_from_regular_user(self):
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            transport_company_code='cdek',
            delivery_address='Test address',
        )
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=self.owner)
        change_order_status(order, OrderStatusChoices.TRANSFERRED_TO_DELIVERY, user=self.owner)
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.IN_DELIVERY)

        self.assertFalse(self.admin_model.has_complete_delivery_permission(self.request, order))

    def test_complete_delivery_page_uses_selected_datetime(self):
        self.owner.is_superuser = True
        self.owner.is_staff = True
        self.owner.save(update_fields=['is_superuser', 'is_staff'])
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            transport_company_code='cdek',
            delivery_address='Test address',
        )
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=self.owner)
        change_order_status(order, OrderStatusChoices.TRANSFERRED_TO_DELIVERY, user=self.owner)
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.IN_DELIVERY)
        completed_at = timezone.localtime(timezone.now() - timedelta(hours=1)).replace(second=0, microsecond=0)
        url = reverse('admin:order_order_complete_delivery', args=(order.pk,))

        self.client.force_login(self.owner)
        get_response = self.client.get(url, secure=True)
        post_response = self.client.post(
            url,
            {
                'completed_at_0': completed_at.strftime('%Y-%m-%d'),
                'completed_at_1': completed_at.strftime('%H:%M:%S'),
            },
            secure=True,
        )

        order.refresh_from_db()
        unit = order.fulfillment_units.get()
        self.assertEqual(get_response.status_code, 200)
        self.assertContains(get_response, 'Дата и время получения')
        self.assertRedirects(
            post_response,
            reverse('admin:order_order_change', args=(order.pk,)),
            fetch_redirect_response=False,
        )
        self.assertEqual(order.completed_at, completed_at)
        self.assertEqual(unit.issued_at, completed_at)

    def test_mark_ready_to_ship_opens_packing_and_submit_moves_order(self):
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Recipient city address',
        )
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        change_order_status(order, OrderStatusChoices.AWAITING_ASSEMBLY, user=self.owner)
        order.fulfillment_units.update(status=FulfillmentUnitStatusChoices.DELIVERED)
        request = RequestFactory().post(reverse('admin:order_order_change', args=(order.pk,)))
        request.user = self.owner
        request.session = {}
        from django.contrib.messages.storage.fallback import FallbackStorage

        request._messages = FallbackStorage(request)

        self.assertTrue(self.admin_model.has_mark_ready_to_ship_permission(request, order))
        self.admin_model.mark_ready_to_ship(request, order)

        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatusChoices.AWAITING_ASSEMBLY)
        response = self.admin_model.response_change(request, order)
        self.assertEqual(response.url, reverse('admin:order_order_packing', args=(order.pk,)))

        packing_get_request = RequestFactory().get(response.url)
        packing_get_request.user = self.owner
        packing_page = self.admin_model.packing_view(packing_get_request, order.pk)
        packing_page.render()
        self.assertContains(packing_page, 'Грузовое место №1')
        self.assertContains(packing_page, 'Сохранить и завершить сборку')

        packing_request = RequestFactory().post(
            reverse('admin:order_order_packing', args=(order.pk,)),
            {
                'places-TOTAL_FORMS': '2',
                'places-INITIAL_FORMS': '0',
                'places-MIN_NUM_FORMS': '1',
                'places-MAX_NUM_FORMS': '20',
                'places-0-length_cm': '40',
                'places-0-width_cm': '30',
                'places-0-height_cm': '20',
                'places-0-weight_kg': '5.500',
                'places-1-length_cm': '60',
                'places-1-width_cm': '50',
                'places-1-height_cm': '40',
                'places-1-weight_kg': '12.250',
            },
        )
        packing_request.user = self.owner
        packing_request.session = {}
        from django.contrib.messages.storage.fallback import FallbackStorage

        packing_request._messages = FallbackStorage(packing_request)
        response = self.admin_model.packing_view(packing_request, order.pk)

        order.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(order.status, OrderStatusChoices.READY_TO_SHIP)
        self.assertEqual(
            list(order.cargo_places.values_list('number', 'length_cm', 'width_cm', 'height_cm', 'weight_kg')),
            [(1, 40, 30, 20, 5.5), (2, 60, 50, 40, 12.25)],
        )

    def test_network_pickup_order_cannot_await_shipping_without_cargo_place(self):
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Recipient city address',
        )
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        change_order_status(order, OrderStatusChoices.AWAITING_ASSEMBLY, user=self.owner)

        with self.assertRaisesMessage(OrderTransitionError, 'Укажите хотя бы одно грузовое место'):
            change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=self.owner)

    def test_issue_workplace_transfers_transport_company_order_to_delivery(self):
        """Рабочее место ПВЗ для ТК передаёт оплаченный заказ в доставку."""

        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Recipient city address',
        )
        self.create_paid_payment(order)
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        OrderCargoPlace.objects.create(
            order=order, number=1, length_cm=40, width_cm=30, height_cm=20, weight_kg='5.500'
        )
        change_order_status(order, OrderStatusChoices.READY_TO_SHIP, user=self.owner)
        unit = order.fulfillment_units.get()
        unit.status = FulfillmentUnitStatusChoices.DELIVERED
        unit.save(update_fields=['status', 'updated_at'])

        issued_ids = self.admin_model._issue_atomic_step(
            self.request,
            order,
            [unit],
            [],
            order.payments.first(),
            {
                FulfillmentUnitStatusChoices.IN_DELIVERY,
                FulfillmentUnitStatusChoices.RETURN_PENDING,
                FulfillmentUnitStatusChoices.RETURN_REQUESTED,
                FulfillmentUnitStatusChoices.DAMAGED,
                FulfillmentUnitStatusChoices.LOST,
            },
        )

        order.refresh_from_db()
        unit.refresh_from_db()
        self.assertEqual(issued_ids, [unit.pk])
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.IN_DELIVERY)
        self.assertEqual(order.status, OrderStatusChoices.TRANSFERRED_TO_DELIVERY)

    def test_order_admin_shows_transport_company_column_value(self):
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            transport_company_code='cdek',
            delivery_address='Recipient city address',
        )

        self.assertEqual(self.admin_model.transport_company_badge(order), 'СДЭК')

    def test_issue_page_shows_transport_company_and_unpaid_reason(self):
        self.owner.is_superuser = True
        self.owner.is_staff = True
        self.owner.save(update_fields=['is_superuser', 'is_staff'])
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Recipient city address',
        )
        order.tracking_number = 'TRACK-1'
        order.save(update_fields=['tracking_number', 'updated_at'])
        request = RequestFactory().get(reverse('admin:order_order_issue', args=(order.pk,)))
        request.user = self.owner

        response = self.admin_model.issue_view(request, order.pk)

        self.assertTrue(response.context_data['is_transport_company'])
        self.assertEqual(
            response.context_data['cannot_issue_reason'],
            'Заказ не оплачен. Отгрузка в транспортную компанию невозможна.',
        )

    def test_issue_page_does_not_show_unpaid_reason_for_pickup_point_order(self):
        self.owner.is_superuser = True
        self.owner.is_staff = True
        self.owner.save(update_fields=['is_superuser', 'is_staff'])
        order = self.place(quantity=1)
        request = RequestFactory().get(reverse('admin:order_order_issue', args=(order.pk,)))
        request.user = self.owner

        response = self.admin_model.issue_view(request, order.pk)

        self.assertIsNone(response.context_data['cannot_issue_reason'])

    def test_issue_page_blocks_transport_company_before_ready_to_ship(self):
        self.owner.is_superuser = True
        self.owner.is_staff = True
        self.owner.save(update_fields=['is_superuser', 'is_staff'])
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
            transport_company_code='cdek',
            delivery_address='Recipient city address',
        )
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        change_order_status(order, OrderStatusChoices.AWAITING_ASSEMBLY, user=self.owner)
        self.create_paid_payment(order)
        request = RequestFactory().get(reverse('admin:order_order_issue', args=(order.pk,)))
        request.user = self.owner

        response = self.admin_model.issue_view(request, order.pk)

        self.assertFalse(response.context_data['can_issue'])
        self.assertEqual(
            response.context_data['cannot_issue_reason'],
            'Сначала соберите и упакуйте заказ, затем переведите его в статус «Ожидает отправки».',
        )

    def test_issue_workplace_all_refused_cancels_order_and_marks_return_pending(self):
        """Полный отказ на ПВЗ не требует оплаты и отправляет единицы в возврат поставщику."""

        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        self.connect_pickup_point(self.warehouse, pickup_point)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
        )
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        unit = order.fulfillment_units.get()

        refused = self.admin_model._refuse_all_issuable_units(self.request, order, [unit])

        order.refresh_from_db()
        unit.refresh_from_db()
        self.assertEqual(refused, [unit])
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.RETURN_PENDING)
        self.assertEqual(order.status, OrderStatusChoices.CANCELED)

    def test_pvz_start_session_all_refused_redirects_to_admin_index(self):
        self.owner.is_staff = True
        self.owner.is_superuser = True
        self.owner.save(update_fields=['is_staff', 'is_superuser'])
        pickup_point = self.create_pickup_point(owner=self.owner, city=self.city)
        self.connect_pickup_point(self.warehouse, pickup_point)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=pickup_point,
        )
        change_order_status(order, OrderStatusChoices.CONFIRMED, user=self.owner)
        unit = order.fulfillment_units.get()
        request = RequestFactory().post(reverse('admin:order_order_pvz_start_session', args=(order.pk,)), data={})
        request.user = self.owner
        request.session = {}
        from django.contrib.messages.storage.fallback import FallbackStorage

        request._messages = FallbackStorage(request)

        response = self.admin_model.pvz_start_session_view(request, order.pk)

        order.refresh_from_db()
        unit.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('admin:index'))
        self.assertEqual(unit.status, FulfillmentUnitStatusChoices.RETURN_PENDING)
        self.assertEqual(order.status, OrderStatusChoices.CANCELED)


class OrderApiTests(OrderTestBase):
    """API заказов для клиента: список и детали с проверкой владения и статуса оплаты"""

    def setUp(self):
        self.owner = self.create_user(1)
        self.customer = self.create_user(2)
        self.other = self.create_user(3)
        self.city = self.create_city()
        self.seller, self.warehouse, self.store = self.create_seller_stack(owner=self.owner, city=self.city, index=1)
        self.product = self.create_product(seller=self.seller, index=1)
        self.stock = self.create_stock(self.product, self.warehouse, qty=10, price=1000, wholesale_price=600)

    def _place(self):
        return place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=2)],
            store=self.store,
        )

    def test_order_detail_returns_owner_order_with_payment(self):
        """Владелец получает детали заказа со статусом оплаты и позициями."""

        order = self._place()
        Picture.objects.create(product=self.product, source='rossko', image='catalog/order-product.jpg')
        item = order.items.get()
        item.discount_snapshot = 100
        item.save(update_fields=['discount_snapshot', 'updated_at'])
        order.recalculate_totals()
        order.save(update_fields=['subtotal_snapshot', 'total_snapshot', 'updated_at'])
        OrderPayment.objects.create(order=order, amount=order.total_snapshot, status=PaymentStatusChoices.PENDING)

        self.client.force_login(self.customer)
        response = self.client.get(f'/api/orders/{order.pk}', secure=True)

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['number'], order.number)
        self.assertEqual(data['status_label'], order.get_status_display())
        self.assertEqual(data['delivery_method_label'], order.get_delivery_method_display())
        self.assertEqual(data['delivery_address'], self.store.address)
        self.assertEqual(
            data['location'],
            {'srid': self.store.location.srid, 'longitude': self.store.location.x, 'latitude': self.store.location.y},
        )
        self.assertEqual(len(data['items']), 1)
        self.assertEqual(data['discount_snapshot'], 200)
        self.assertEqual(data['items'][0]['discount_snapshot'], 100)
        self.assertEqual(data['items'][0]['line_total'], 1800)
        self.assertEqual(data['items'][0]['price'], 900)
        self.assertEqual(data['items'][0]['status_label'], item.get_status_display())
        self.assertTrue(data['items'][0]['product']['images'][0].endswith('catalog/order-product.jpg'))
        self.assertEqual(data['payment']['status'], PaymentStatusChoices.PENDING)

    def test_order_detail_hidden_from_other_user(self):
        """Чужой заказ недоступен (404)."""

        order = self._place()

        self.client.force_login(self.other)
        response = self.client.get(f'/api/orders/{order.pk}', secure=True)

        self.assertEqual(response.status_code, 404)

    def test_order_list_returns_only_own_orders(self):
        """Список возвращает заказы текущего пользователя."""

        order = self._place()
        Picture.objects.create(product=self.product, source='rossko', image='catalog/order-list-product.jpg')

        self.client.force_login(self.customer)
        response = self.client.get('/api/orders', secure=True)

        self.assertEqual(response.status_code, 200)
        results = response.json()['results']
        numbers = [row['number'] for row in results]
        self.assertIn(order.number, numbers)
        row = next(row for row in results if row['number'] == order.number)
        self.assertEqual(row['status_label'], order.get_status_display())
        self.assertEqual(row['delivery_address'], self.store.address)
        self.assertEqual(row['items'][0]['price'], 1000)
        self.assertTrue(row['items'][0]['product']['images'][0].endswith('catalog/order-list-product.jpg'))

    def test_order_list_payment_status_unpaid_without_payment(self):
        """Без платежа статус оплаты в списке — unpaid."""

        self._place()

        self.client.force_login(self.customer)
        response = self.client.get('/api/orders', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['results'][0]['payment_status'], 'unpaid')

    def test_order_api_returns_carrier_pickup_address(self):
        from transport_companies.common.models import CarrierPickupPoint

        point = CarrierPickupPoint.objects.create(
            carrier_code='cdek', external_code='order-api', city=self.city, name='ПВЗ ТК', address='Старый адрес ПВЗ'
        )
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            transport_company_code='cdek',
            carrier_pickup_point=point,
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
        )
        CarrierPickupPoint.objects.filter(pk=point.pk).update(address='Новый адрес ПВЗ')
        self.assertIsNone(order.delivery_address)
        self.client.force_login(self.customer)

        for snapshot, expected_address in (
            (order.delivery_destination_snapshot, 'Старый адрес ПВЗ'),
            ({}, 'Новый адрес ПВЗ'),
        ):
            with self.subTest(snapshot=snapshot):
                Order.objects.filter(pk=order.pk).update(delivery_destination_snapshot=snapshot)
                list_response = self.client.get('/api/orders', secure=True)
                detail_response = self.client.get(f'/api/orders/{order.pk}', secure=True)
                self.assertEqual(list_response.status_code, 200)
                self.assertEqual(detail_response.status_code, 200)
                self.assertEqual(list_response.json()['results'][0]['delivery_address'], expected_address)
                self.assertEqual(detail_response.json()['delivery_address'], expected_address)

    def test_checkout_preview_includes_product(self):
        """Предпросмотр чекаута отдаёт артикул и изображения товара"""

        Picture.objects.create(product=self.product, source='rossko', image='catalog/checkout-product.jpg')
        CartItem.objects.create(user=self.customer, stock_item=self.stock, quantity=2)
        self.client.force_login(self.customer)

        response = self.client.get('/api/orders/checkout/preview', secure=True)

        self.assertEqual(response.status_code, 200)
        product = response.json()['groups'][0]['items'][0]['product']
        self.assertEqual(product['sku'], self.product.sku)
        self.assertTrue(product['images'][0].endswith('catalog/checkout-product.jpg'))
