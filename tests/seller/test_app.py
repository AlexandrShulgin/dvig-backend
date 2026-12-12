import json

from datetime import time
from importlib import import_module

from django.apps import apps
from django.test import TestCase
from django.utils import timezone
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError, PermissionDenied
from django.contrib.gis.geos import Point

from geo.models import (
    City,
    Region as GeoRegion,
    Country as GeoCountry,
    District as GeoDistrict,
)
from order.models import Order, OrderItem, OrderStatusChoices, DeliveryTypeChoices, OrderItemStatusChoices
from seller.admin import SellerAdmin
from pickup.models import (
    PickupPoint,
    PickupPointType,
    PickupPointWorkingHours,
    PickupPointSellerContract,
    PickupContractStatusChoices,
)
from seller.models import (
    Seller,
    SellerTag,
    Warehouse,
    SellerBranch,
    SellerFollow,
    SellerInvite,
    SellerReview,
    SellerMembership,
    WarehouseTypeChoices,
    WarehouseWorkingHours,
)
from catalog.models import Product, Category, PartType
from common.widgets import AddressWidget
from seller.schemas import StoreSchema, SellerSchema
from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices
from seller.permissions import (
    get_user_sellers,
    SellerPermission,
    SellerRoleChoices,
    has_seller_permission,
    require_seller_permission,
    SellerMembershipStatusChoices,
)


User = get_user_model()


class SellerStorefrontAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        owner = User.objects.create_user(
            username='storefront-owner',
            email='storefront-owner@example.com',
            phone='+79990000123',
        )
        cls.owner = owner
        cls.seller = Seller.objects.create(
            owner=owner,
            name='Storefront seller',
            slug='storefront-seller',
            phone='+79995554433',
            email='shop@example.com',
            legal_address='г. Екатеринбург, ул. Ленина, д. 1',
            inn='7234567899',
            kpp='723456789',
            ogrn='7234567890122',
        )
        country = GeoCountry.objects.create(name='Россия', iso_code='RU')
        district = GeoDistrict.objects.create(name='УФО')
        region = GeoRegion.objects.create(
            country=country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )
        city = City.objects.create(
            region=region,
            name='Екатеринбург',
            slug='storefront-ekaterinburg',
            location=Point(x=60.5975, y=56.8389, srid=4326),
        )
        cls.city = city
        branch = SellerBranch.objects.create(seller=cls.seller, city=city)
        cls.warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='Storefront warehouse',
            address='г. Екатеринбург, ул. Складская, д. 1',
            location=Point(x=60.61, y=56.84, srid=4326),
        )
        WarehouseWorkingHours.objects.create(warehouse=cls.warehouse, weekday=1, opens_at=time(9), closes_at=time(18))

        point_type = PickupPointType.objects.create(code='storefront-network', name='Сетевой ПВЗ')
        cls.pickup_point = PickupPoint.objects.create(
            owner=owner,
            city=city,
            point_type=point_type,
            name='Storefront pickup point',
            slug='storefront-pickup-point',
            address='г. Екатеринбург, ул. Выдачи, д. 1',
            location=Point(x=60.62, y=56.85, srid=4326),
            phone='+79990000001',
        )
        PickupPointWorkingHours.objects.create(
            pickup_point=cls.pickup_point,
            weekday=1,
            opens_at=time(10),
            closes_at=time(20),
        )
        PickupPointSellerContract.objects.create(
            pickup_point=cls.pickup_point,
            seller=cls.seller,
            status=PickupContractStatusChoices.ACTIVE,
        )

        cls.unavailable_pickup_point = PickupPoint.objects.create(
            owner=owner,
            city=city,
            point_type=point_type,
            name='Unavailable pickup point',
            slug='unavailable-pickup-point',
            address='г. Екатеринбург, ул. Без договора, д. 1',
            location=Point(x=60.63, y=56.86, srid=4326),
        )
        PickupPointSellerContract.objects.create(
            pickup_point=cls.unavailable_pickup_point,
            seller=cls.seller,
            status=PickupContractStatusChoices.DRAFT,
        )

    def test_seller_card_exposes_legal_details_and_timestamps(self):
        response = self.client.get(f'/api/seller/sellers/{self.seller.id}', secure=True)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['inn'], self.seller.inn)
        self.assertEqual(payload['kpp'], self.seller.kpp)
        self.assertEqual(payload['ogrn'], self.seller.ogrn)
        self.assertEqual(payload['phone'], '+79995554433')
        self.assertEqual(payload['email'], self.seller.email)
        self.assertEqual(payload['legal_address'], self.seller.legal_address)
        self.assertEqual(payload['taxation_system_display'], self.seller.get_taxation_system_display())
        self.assertEqual(payload['vat_display'], self.seller.vat_display)
        self.assertIn('created_at', payload)
        self.assertIn('updated_at', payload)

    def test_seller_card_exposes_own_warehouses_and_contracted_pickup_points(self):
        response = self.client.get(f'/api/seller/sellers/{self.seller.id}', secure=True)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual([item['id'] for item in payload['own_warehouses']], [self.warehouse.id])
        self.assertEqual(payload['own_warehouses'][0]['warehouse_type'], WarehouseTypeChoices.OWN)
        self.assertEqual(payload['own_warehouses'][0]['working_hours'][0]['weekday'], 1)
        self.assertEqual([item['id'] for item in payload['network_pickup_points']], [self.pickup_point.id])
        self.assertEqual(payload['network_pickup_points'][0]['point_type']['name'], 'Сетевой ПВЗ')
        self.assertEqual(payload['network_pickup_points'][0]['working_hours'][0]['weekday'], 1)
        self.assertNotIn(
            self.unavailable_pickup_point.id,
            {item['id'] for item in payload['network_pickup_points']},
        )

    def test_seller_card_exposes_order_and_customer_return_statistics(self):
        category = Category.add_root(name='Статистика продавца', slug='seller-statistics')
        part_type = PartType.objects.create(category=category, name='Деталь', slug='seller-statistics-part')
        product = Product.objects.create(
            seller=self.seller,
            category=category,
            part_type=part_type,
            sku='STAT-1',
            name='Товар для статистики',
            slug='seller-statistics-product',
        )

        def make_order(status: str) -> Order:
            return Order.objects.create(
                city=self.city,
                customer=self.owner,
                seller=self.seller,
                status=status,
                delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            )

        def make_item(order: Order, *, status: str = OrderItemStatusChoices.PENDING, quantity: int = 1) -> OrderItem:
            return OrderItem.objects.create(
                order=order,
                seller=self.seller,
                warehouse=self.warehouse,
                product=product,
                status=status,
                quantity=quantity,
                retail_price_snapshot=1000,
                wholesale_price_snapshot=500,
            )

        completed_order = make_order(OrderStatusChoices.COMPLETED)
        make_item(completed_order)

        canceled_order = make_order(OrderStatusChoices.CANCELED)
        canceled_item = make_item(canceled_order, status=OrderItemStatusChoices.CANCELED)
        FulfillmentUnit.objects.create(
            order=canceled_order,
            order_item=canceled_item,
            seller=self.seller,
            product=product,
            warehouse=self.warehouse,
            unit_number=1,
            status=FulfillmentUnitStatusChoices.RETURNED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )

        failed_order = make_order(OrderStatusChoices.COMPLETED)
        failed_item = make_item(failed_order, status=OrderItemStatusChoices.REJECTED)
        FulfillmentUnit.objects.create(
            order=failed_order,
            order_item=failed_item,
            seller=self.seller,
            product=product,
            warehouse=self.warehouse,
            unit_number=1,
            status=FulfillmentUnitStatusChoices.DAMAGED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )

        returned_order = make_order(OrderStatusChoices.COMPLETED)
        returned_item = make_item(returned_order, quantity=2)
        for unit_number, status in enumerate(
            (FulfillmentUnitStatusChoices.RETURN_PENDING, FulfillmentUnitStatusChoices.RETURNED),
            start=1,
        ):
            FulfillmentUnit.objects.create(
                order=returned_order,
                order_item=returned_item,
                seller=self.seller,
                product=product,
                warehouse=self.warehouse,
                unit_number=unit_number,
                status=status,
                delivery_method=DeliveryTypeChoices.PICKUP_POINT,
                return_received_at=timezone.now(),
            )

        response = self.client.get(f'/api/seller/sellers/{self.seller.id}', secure=True)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['orders_count'], 3)
        self.assertEqual(
            payload['order_statistics'],
            {
                'completed_orders_count': 3,
                'canceled_orders_count': 1,
                'failed_fulfillment_orders_count': 1,
                'returned_orders_count': 1,
                'returned_units_count': 2,
            },
        )

    def test_follow_api_soft_deactivates_and_reactivates_one_record(self):
        path = f'/api/seller/sellers/{self.seller.id}/follow'
        self.assertEqual(self.client.post(path, secure=True).status_code, 401)

        follower = User.objects.create_user(
            username='storefront-follower',
            email='storefront-follower@example.com',
            phone='+79990000124',
        )
        SellerFollow.objects.create(user=self.owner, seller=self.seller)
        self.client.force_login(follower)

        response = self.client.post(path, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'seller_id': self.seller.id, 'is_followed': True, 'followers_count': 2})
        follow = SellerFollow.objects.get(user=follower, seller=self.seller)
        follow_id = follow.id
        created_at = follow.created_at

        response = self.client.delete(path, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'seller_id': self.seller.id, 'is_followed': False, 'followers_count': 1})
        follow.refresh_from_db()
        self.assertFalse(follow.is_active)
        self.assertEqual(follow.created_at, created_at)
        self.assertTrue(SellerFollow.objects.get(user=self.owner, seller=self.seller).is_active)

        self.assertEqual(self.client.delete(path, secure=True).status_code, 200)
        self.assertEqual(self.client.post(path, secure=True).status_code, 200)
        follow.refresh_from_db()
        self.assertEqual(follow.id, follow_id)
        self.assertTrue(follow.is_active)
        self.assertEqual(SellerFollow.objects.filter(user=follower, seller=self.seller).count(), 1)

        detail = self.client.get(f'/api/seller/sellers/{self.seller.id}', secure=True)
        self.assertEqual(detail.json()['followers_count'], 2)

    def test_seller_tags_are_exposed_and_filterable_by_slug(self):
        verified = SellerTag.objects.create(name='Проверенный', slug='verified')
        hidden = SellerTag.objects.create(name='Скрытый', slug='hidden', is_active=False)
        self.seller.tags.add(verified, hidden)

        detail = self.client.get(f'/api/seller/sellers/{self.seller.id}', secure=True)
        self.assertEqual(detail.json()['tags'], [{'id': verified.id, 'name': 'Проверенный', 'slug': 'verified'}])

        filtered = self.client.get('/api/seller/sellers?tag=verified', secure=True)
        self.assertEqual([seller['id'] for seller in filtered.json()], [self.seller.id])
        self.assertEqual(self.client.get('/api/seller/sellers?tag=hidden', secure=True).json(), [])

    def test_seller_search_is_not_shadowed_by_detail_route(self):
        response = self.client.get('/api/seller/sellers/search?q=Storefront', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([seller['id'] for seller in response.json()['items']], [self.seller.id])

    def test_review_requires_customer_completed_order_and_updates_public_rating(self):
        buyer = User.objects.create_user(
            username='review-buyer',
            email='review-buyer@example.com',
            phone='+79990000125',
            first_name='Анна',
        )
        stranger = User.objects.create_user(
            username='review-stranger',
            email='review-stranger@example.com',
            phone='+79990000126',
        )
        order = Order.objects.create(
            city=self.city,
            customer=buyer,
            seller=self.seller,
            status=OrderStatusChoices.COMPLETED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )
        path = f'/api/seller/sellers/{self.seller.id}/reviews'
        body = json.dumps({'order_id': order.id, 'rating': 5, 'text': ' Всё отлично '})

        self.assertEqual(self.client.post(path, body, content_type='application/json', secure=True).status_code, 401)
        self.client.force_login(stranger)
        self.assertEqual(self.client.post(path, body, content_type='application/json', secure=True).status_code, 404)

        self.client.force_login(buyer)
        unfinished_order = Order.objects.create(
            city=self.city,
            customer=buyer,
            seller=self.seller,
            status=OrderStatusChoices.CONFIRMED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )
        unfinished_body = json.dumps({'order_id': unfinished_order.id, 'rating': 5})
        self.assertEqual(
            self.client.post(path, unfinished_body, content_type='application/json', secure=True).status_code,
            404,
        )

        response = self.client.post(path, body, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['text'], 'Всё отлично')
        self.assertEqual(self.client.post(path, body, content_type='application/json', secure=True).status_code, 409)

        second_order = Order.objects.create(
            city=self.city,
            customer=buyer,
            seller=self.seller,
            status=OrderStatusChoices.COMPLETED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )
        SellerReview.objects.create(order=second_order, rating=3)
        hidden_order = Order.objects.create(
            city=self.city,
            customer=buyer,
            seller=self.seller,
            status=OrderStatusChoices.COMPLETED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )
        SellerReview.objects.create(order=hidden_order, rating=1, is_active=False)

        detail = self.client.get(f'/api/seller/sellers/{self.seller.id}', secure=True).json()
        self.assertEqual(detail['rating'], 4.0)
        self.assertEqual(detail['reviews_count'], 2)

        reviews = self.client.get(path, secure=True).json()
        self.assertEqual(reviews['count'], 2)
        self.assertEqual(reviews['items'][0]['author_name'], buyer.initials)

    def test_seller_admin_has_structured_fieldsets_and_dadata_legal_address(self):
        model_admin = SellerAdmin(Seller, admin.site)

        self.assertEqual(
            [fieldset[0] for fieldset in model_admin.fieldsets],
            ['Основное', 'Контакты', 'Услуги доставки за заказ', 'Юридические данные', 'Служебное'],
        )
        self.assertIsInstance(Seller._meta.get_field('legal_address').formfield().widget, AddressWidget)
        self.assertFalse(Seller._meta.get_field('phone').blank)
        self.assertTrue(Seller._meta.get_field('legal_address').blank)
        self.assertTrue(Seller._meta.get_field('email').blank)

    def test_seller_and_store_schemas_expose_timestamps(self):
        for schema in (SellerSchema, StoreSchema):
            with self.subTest(schema=schema.__name__):
                self.assertIn('created_at', schema.model_fields)
                self.assertIn('updated_at', schema.model_fields)

    def test_contact_migration_fills_existing_sellers_with_placeholders(self):
        migration = import_module('seller.migrations.0010_seller_email_seller_legal_address_seller_phone')

        migration.fill_existing_seller_contacts(apps, None)
        self.seller.refresh_from_db()

        self.assertTrue(str(self.seller.phone).startswith('+7000'))
        self.assertTrue(self.seller.email.endswith('@placeholder.invalid'))
        self.assertTrue(self.seller.legal_address.startswith('ТРЕБУЕТ УТОЧНЕНИЯ'))


class SellerPermissionTests(TestCase):
    def create_user(self, index: int):
        return User.objects.create_user(
            username=f'user{index}',
            email=f'user{index}@example.com',
            phone=f'+79990001{index:03d}',
            first_name='Иван',
            last_name='Иванов',
        )

    def create_seller(self, owner, index: int = 1):
        return Seller.objects.create(
            owner=owner,
            name=f'Seller {index}',
            slug=f'seller-{index}',
            inn=f'77070838{index:02d}',
            kpp=f'77360{index:04d}',
            ogrn=f'1027700132{index:03d}',
        )

    def test_membership_combines_role_permissions_with_overrides(self):
        """Проверяет итоговые права membership из роли, extra_permissions и denied_permissions."""

        owner = self.create_user(1)
        employee = self.create_user(2)
        seller = self.create_seller(owner=owner)
        membership = SellerMembership.objects.create(
            seller=seller,
            user=employee,
            role=SellerRoleChoices.ORDERS,
            extra_permissions=[SellerPermission.ORDERS_CANCEL],
            denied_permissions=[SellerPermission.ORDERS_REJECT],
            status=SellerMembershipStatusChoices.ACTIVE,
        )

        self.assertTrue(membership.has_permission(SellerPermission.ORDERS_VIEW))
        self.assertTrue(membership.has_permission(SellerPermission.ORDERS_CONFIRM))
        self.assertTrue(membership.has_permission(SellerPermission.ORDERS_CANCEL))
        self.assertFalse(membership.has_permission(SellerPermission.ORDERS_REJECT))
        self.assertFalse(membership.has_permission(SellerPermission.STOCK_MANAGE))

    def test_owner_shortcut_keeps_existing_seller_owner_compatible(self):
        """Проверяет обратную совместимость: owner продавца имеет права без membership."""

        owner = self.create_user(1)
        seller = self.create_seller(owner=owner)

        self.assertTrue(has_seller_permission(owner, seller, SellerPermission.FINANCE_VIEW))
        self.assertIn(seller, get_user_sellers(owner))

    def test_require_seller_permission_rejects_user_without_membership(self):
        """Проверяет PermissionDenied для пользователя без доступа к продавцу."""

        owner = self.create_user(1)
        stranger = self.create_user(2)
        seller = self.create_seller(owner=owner)

        with self.assertRaises(PermissionDenied):
            require_seller_permission(stranger, seller, SellerPermission.SELLER_VIEW)

    def test_membership_rejects_unknown_permissions(self):
        """Проверяет валидацию неизвестных permission-кодов в membership."""

        owner = self.create_user(1)
        employee = self.create_user(2)
        seller = self.create_seller(owner=owner)
        membership = SellerMembership(
            seller=seller,
            user=employee,
            role=SellerRoleChoices.VIEWER,
            extra_permissions=['unknown.permission'],
        )

        with self.assertRaises(ValidationError):
            membership.full_clean()

    def test_owner_membership_cannot_be_limited_by_denied_permissions(self):
        """Проверяет запрет ограничивать owner membership через denied_permissions."""

        owner = self.create_user(1)
        seller = self.create_seller(owner=owner)
        membership = SellerMembership(
            seller=seller,
            user=owner,
            role=SellerRoleChoices.OWNER,
            denied_permissions=[SellerPermission.FINANCE_VIEW],
        )

        with self.assertRaises(ValidationError):
            membership.full_clean()

    def test_invite_normalizes_email_and_rejects_owner_role(self):
        """Проверяет нормализацию email инвайта и запрет приглашать сразу в роль owner."""

        owner = self.create_user(1)
        seller = self.create_seller(owner=owner)
        invite = SellerInvite.objects.create(
            seller=seller,
            email=' Employee@Example.COM ',
            role=SellerRoleChoices.ORDERS,
            token_hash='token-hash',
            invited_by=owner,
            expires_at=timezone.now(),
        )

        invite.refresh_from_db()
        self.assertEqual(invite.email, 'employee@example.com')

        invite.role = SellerRoleChoices.OWNER
        with self.assertRaises(ValidationError):
            invite.full_clean()


class WarehouseSupplierCodeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='warehouse-supplier',
            email='warehouse-supplier@example.com',
            phone='+79990000117',
        )
        cls.seller = Seller.objects.create(
            owner=cls.user,
            name='Warehouse seller',
            slug='warehouse-seller',
            inn='3234567893',
            kpp='323456780',
            ogrn='3234567890126',
        )
        country = GeoCountry.objects.create(name='Россия', iso_code='RU')
        district = GeoDistrict.objects.create(name='УФО')
        region = GeoRegion.objects.create(
            country=country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )
        city = City.objects.create(
            region=region,
            name='Екатеринбург',
            slug='ekaterinburg',
            location=Point(x=60.5975, y=56.8389, srid=4326),
        )
        cls.branch = SellerBranch.objects.create(city=city, seller=cls.seller)

    def make_warehouse(self, **overrides) -> Warehouse:
        defaults = {
            'seller_branch': self.branch,
            'city': self.branch.city,
            'name': 'Warehouse',
            'organization_name': 'ООО "Тестовый поставщик"',
            'organization_inn': '6678091101',
            'warehouse_type': WarehouseTypeChoices.OWN,
            'address': 'Екатеринбург',
            'location': Point(x=60.6057, y=56.8389, srid=4326),
        }
        defaults.update(overrides)
        return Warehouse(**defaults)

    def test_virtual_warehouse_requires_supplier_code(self):
        warehouse = self.make_warehouse(
            warehouse_type=WarehouseTypeChoices.VIRTUAL,
            supplier_code='',
        )

        with self.assertRaises(ValidationError) as context:
            warehouse.full_clean()

        self.assertIn('supplier_code', context.exception.message_dict)

    def test_own_warehouse_rejects_supplier_code(self):
        warehouse = self.make_warehouse(supplier_code='autotrade')

        with self.assertRaises(ValidationError) as context:
            warehouse.full_clean()

        self.assertIn('supplier_code', context.exception.message_dict)

    def test_virtual_warehouse_accepts_supplier_code(self):
        warehouse = self.make_warehouse(
            warehouse_type=WarehouseTypeChoices.VIRTUAL,
            supplier_code='autotrade',
        )

        warehouse.full_clean()

    def test_own_warehouse_requires_seller_branch(self):
        warehouse = self.make_warehouse(
            seller_branch=None,
            warehouse_type=WarehouseTypeChoices.OWN,
        )

        with self.assertRaises(ValidationError) as context:
            warehouse.full_clean()

        self.assertIn('seller_branch', context.exception.message_dict)

    def test_virtual_warehouse_allows_null_seller_branch(self):
        warehouse = self.make_warehouse(
            seller_branch=None,
            warehouse_type=WarehouseTypeChoices.VIRTUAL,
            supplier_code='autotrade',
        )

        warehouse.full_clean()


class WarehouseDeliveryScheduleTests(TestCase):
    """Тесты валидации графика доставки"""

    @classmethod
    def setUpTestData(cls):
        from django.contrib.gis.geos import Point

        from geo.models import City, Region, Country, District
        from pickup.models import PickupPoint

        cls.user = User.objects.create_user(
            username='wds-user',
            email='wds-user@example.com',
            phone='+79990000999',
        )
        cls.seller = Seller.objects.create(
            owner=cls.user,
            name='WDS Seller',
            slug='wds-seller',
            inn='4434567894',
            kpp='443456780',
            ogrn='4434567890127',
        )
        country = Country.objects.create(name='Россия', iso_code='RU')
        district = District.objects.create(name='ЦФО')
        region = Region.objects.create(
            country=country,
            district=district,
            name='Московская область',
            iso_code='RU-MOS',
        )
        city = City.objects.create(
            region=region,
            name='Москва',
            slug='moscow',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        cls.branch = SellerBranch.objects.create(city=city, seller=cls.seller)
        cls.warehouse = Warehouse.objects.create(
            city=cls.branch.city,
            seller_branch=cls.branch,
            name='WDS Склад',
            address='Москва, Ленина 1',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        cls.pickup_point = PickupPoint.objects.create(
            owner=cls.user,
            city=city,
            name='WDS ПВЗ',
            slug='wds-pvz',
            address='Москва, Тверская 1',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )

    def _make_schedule(self, **overrides):
        from datetime import time

        from seller.models import WarehouseDeliverySchedule

        defaults = {
            'warehouse': self.warehouse,
            'pickup_point': self.pickup_point,
            'weekday': 1,
            'delivery_window_start': time(9, 0),
            'delivery_window_end': time(12, 0),
            'order_cutoff_time': time(11, 0),
            'order_cutoff_day_offset': 0,
        }
        defaults.update(overrides)
        return WarehouseDeliverySchedule(**defaults)

    def test_copy_schedules_preserves_existing_and_copies_to_multiple_targets(self):
        from django.urls import reverse

        from seller.models import WarehouseDeliverySchedule

        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        source = self._make_schedule()
        source.save()
        other = Warehouse.objects.create(
            city=self.branch.city,
            seller_branch=self.branch,
            name='Другой склад',
            address='Адрес',
            location=self.warehouse.location,
        )
        url = reverse('admin:seller_warehousedeliveryschedule_changelist')
        data = {
            'action': 'copy_schedules',
            '_selected_action': [source.pk],
            'apply': '1',
            'warehouses': [self.warehouse.pk, other.pk],
            'pickup_points': [self.pickup_point.pk],
        }
        self.assertEqual(self.client.post(url, data, secure=True).status_code, 302)
        copied = WarehouseDeliverySchedule.objects.get(warehouse=other, pickup_point=self.pickup_point)
        self.assertEqual(copied.order_cutoff_time, source.order_cutoff_time)
        self.assertEqual(self.client.post(url, data, secure=True).status_code, 302)
        self.assertEqual(WarehouseDeliverySchedule.objects.count(), 2)

    def test_copy_action_is_hidden_from_non_superuser(self):
        from django.test import RequestFactory
        from django.contrib import admin

        from seller.admin import WarehouseDeliveryScheduleAdmin
        from seller.models import WarehouseDeliverySchedule

        request = RequestFactory().get('/')
        request.user = self.user
        model_admin = WarehouseDeliveryScheduleAdmin(WarehouseDeliverySchedule, admin.site)
        self.assertNotIn('copy_schedules', model_admin.get_actions(request))

    def test_create_many_skips_existing_days_and_fills_multiple_destinations(self):
        from datetime import time

        from django.urls import reverse

        from pickup.models import PickupPoint
        from seller.models import WarehouseDeliverySchedule

        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        existing = self._make_schedule(is_active=False, delivery_window_start=time(8))
        existing.save()
        warehouse = Warehouse.objects.create(
            city=self.branch.city,
            seller_branch=self.branch,
            name='Второй склад',
            address='Адрес',
            location=self.warehouse.location,
        )
        point = PickupPoint.objects.create(
            owner=self.user,
            city=self.pickup_point.city,
            name='Второй ПВЗ',
            slug='second-wds',
            address='Адрес',
            location=self.pickup_point.location,
        )
        url = reverse('admin:seller_delivery_schedule_create_many')
        response = self.client.get(url, {'pickup_point': self.pickup_point.pk}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['form'].initial['pickup_points'], [str(self.pickup_point.pk)])
        self.assertEqual(response.context['form'].fields['weekdays'].initial, [str(day) for day in range(1, 8)])
        self.assertEqual(response.context['form'].fields['delivery_window_start'].initial, time(10))
        self.assertEqual(response.context['form'].fields['delivery_window_end'].initial, time(18))
        self.assertEqual(response.context['form'].fields['order_cutoff_time'].initial, time(16))
        data = {
            'warehouses': [self.warehouse.pk, warehouse.pk],
            'pickup_points': [self.pickup_point.pk, point.pk],
            'weekdays': ['1', '2'],
            'delivery_window_start': '10:00',
            'delivery_window_end': '18:00',
            'order_cutoff_time': '16:00',
        }
        self.assertEqual(self.client.post(url, data, secure=True).status_code, 302)
        self.assertEqual(WarehouseDeliverySchedule.objects.count(), 8)
        existing.refresh_from_db()
        self.assertFalse(existing.is_active)
        self.assertEqual(existing.delivery_window_start, time(8))
        created = WarehouseDeliverySchedule.objects.get(warehouse=warehouse, pickup_point=point, weekday=2)
        self.assertEqual(
            (created.delivery_window_start, created.delivery_window_end, created.order_cutoff_time),
            (time(10), time(18), time(16)),
        )
        self.assertEqual(self.client.post(url, data, secure=True).status_code, 302)
        self.assertEqual(WarehouseDeliverySchedule.objects.count(), 8)

    def test_create_many_rejects_invalid_window_and_non_superuser(self):
        from django.urls import reverse

        from seller.models import WarehouseDeliverySchedule

        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        url = reverse('admin:seller_delivery_schedule_create_many')
        data = {
            'warehouses': [self.warehouse.pk],
            'pickup_points': [self.pickup_point.pk],
            'weekdays': ['1'],
            'delivery_window_start': '18:00',
            'delivery_window_end': '10:00',
            'order_cutoff_time': '16:00',
        }
        response = self.client.post(url, data, secure=True)
        self.assertContains(response, 'Конец окна доставки должен быть позже начала')
        self.assertFalse(WarehouseDeliverySchedule.objects.exists())
        self.user.is_superuser = False
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(url, data, secure=True).status_code, 403)

    def test_changelist_edit_validates_windows_and_duplicate_keys(self):
        from django.urls import reverse

        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        first = self._make_schedule(weekday=1)
        first.save()
        second = self._make_schedule(weekday=2)
        second.save()
        url = reverse('admin:seller_warehousedeliveryschedule_changelist')
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        forms = response.context['cl'].formset.forms
        data = {
            '_save': 'Сохранить',
            'form-TOTAL_FORMS': len(forms),
            'form-INITIAL_FORMS': len(forms),
            'form-MIN_NUM_FORMS': 0,
            'form-MAX_NUM_FORMS': 1000,
        }
        for index, form in enumerate(forms):
            item = form.instance
            prefix = f'form-{index}'
            data.update(
                {
                    f'{prefix}-id': item.pk,
                    f'{prefix}-weekday': item.weekday,
                    f'{prefix}-delivery_window_start': '09:00',
                    f'{prefix}-delivery_window_end': '12:00',
                    f'{prefix}-order_cutoff_time': '11:00',
                    f'{prefix}-order_cutoff_day_offset': '0',
                }
            )
        first_index = next(index for index, form in enumerate(forms) if form.instance.pk == first.pk)
        data[f'form-{first_index}-delivery_window_end'] = '08:00'
        response = self.client.post(url, data, secure=True)
        self.assertContains(response, 'Конец окна доставки должен быть позже начала')
        first.refresh_from_db()
        self.assertEqual(first.delivery_window_end, time(12))
        data[f'form-{first_index}-delivery_window_end'] = '12:00'
        data[f'form-{first_index}-weekday'] = '2'
        response = self.client.post(url, data, secure=True)
        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        self.assertEqual(first.weekday, 1)
        data[f'form-{first_index}-weekday'] = '3'
        second_index = next(index for index, form in enumerate(forms) if form.instance.pk == second.pk)
        data[f'form-{second_index}-weekday'] = '3'
        response = self.client.post(url, data, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            (type(first).objects.get(pk=first.pk).weekday, type(second).objects.get(pk=second.pk).weekday), (1, 2)
        )
        data[f'form-{second_index}-weekday'] = '2'
        self.assertEqual(self.client.post(url, data, secure=True).status_code, 302)
        first.refresh_from_db()
        self.assertEqual(first.weekday, 3)

    def test_schedule_city_filters_are_independent_and_use_warehouse_city(self):
        from django.urls import reverse

        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        city_b = City.objects.create(
            region=self.branch.city.region,
            name='Другой город',
            slug='wds-other-city',
            location=self.branch.city.location,
        )
        warehouse = Warehouse.objects.create(
            seller_branch=self.branch,
            city=city_b,
            name='Склад другого города',
            address='Адрес',
            location=self.warehouse.location,
        )
        virtual = Warehouse.objects.create(
            city=city_b,
            name='Виртуальный склад',
            address='Адрес',
            location=self.warehouse.location,
            warehouse_type='virtual',
            supplier_code='rossko',
        )
        local = self._make_schedule()
        local.save()
        remote = self._make_schedule(warehouse=warehouse)
        remote.save()
        virtual_schedule = self._make_schedule(warehouse=virtual)
        virtual_schedule.save()
        url = reverse('admin:seller_warehousedeliveryschedule_changelist')
        response = self.client.get(
            url, {'warehouse_city': city_b.pk, 'pickup_point__city__id__exact': self.branch.city_id}, secure=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertSetEqual(
            set(response.context['cl'].queryset.values_list('pk', flat=True)), {remote.pk, virtual_schedule.pk}
        )
        response = self.client.get(url, {'warehouse_city': self.branch.city_id}, secure=True)
        self.assertEqual(list(response.context['cl'].queryset.values_list('pk', flat=True)), [local.pk])

    def test_window_end_must_be_after_start(self):
        schedule = self._make_schedule(
            delivery_window_start=time(14, 0),
            delivery_window_end=time(10, 0),
        )

        with self.assertRaises(ValidationError) as context:
            schedule.full_clean()

        self.assertIn('delivery_window_end', context.exception.message_dict)

    def test_supports_urgent_requires_cutoff_time(self):
        schedule = self._make_schedule(
            supports_urgent=True,
            urgent_delivery_minutes=60,
        )

        with self.assertRaises(ValidationError) as context:
            schedule.full_clean()

        self.assertIn('urgent_cutoff_time', context.exception.message_dict)

    def test_supports_urgent_requires_delivery_minutes(self):
        schedule = self._make_schedule(
            supports_urgent=True,
            urgent_cutoff_time=time(17, 0),
            urgent_delivery_minutes=None,
        )

        with self.assertRaises(ValidationError) as context:
            schedule.full_clean()

        self.assertIn('urgent_delivery_minutes', context.exception.message_dict)

    def test_urgent_fields_cleared_when_not_supported(self):
        schedule = self._make_schedule(
            supports_urgent=False,
            urgent_cutoff_time=time(17, 0),
            urgent_delivery_minutes=90,
        )
        schedule.full_clean()

        self.assertIsNone(schedule.urgent_cutoff_time)
        self.assertIsNone(schedule.urgent_delivery_minutes)

    def test_valid_schedule_without_urgent(self):
        schedule = self._make_schedule()
        schedule.full_clean()

    def test_valid_schedule_with_urgent(self):
        schedule = self._make_schedule(
            supports_urgent=True,
            urgent_cutoff_time=time(17, 0),
            urgent_delivery_minutes=120,
        )
        schedule.full_clean()
