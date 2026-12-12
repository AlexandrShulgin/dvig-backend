from datetime import timedelta
from contextlib import contextmanager
from unittest.mock import patch

from django.conf import settings
from django.test import Client, TestCase, RequestFactory
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.contrib.gis.geos import Point
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware

from constance.test import override_config

from geo.models import City, Region, Country, District
from core.models import CartItem, SharedCart, FavoriteItem, FavoriteSeller, RecentlyViewedItem
from order.models import Order, OrderItem, OrderStatusChoices, DeliveryTypeChoices, OrderItemStatusChoices
from core.services import shopping
from seller.models import Seller, Warehouse, SellerBranch, SellerFollow, SellerReview
from catalog.models import (
    Unit,
    Brand,
    Picture,
    Product,
    Category,
    PartType,
    Attribute,
    ProductStock,
    AttributeChoice,
    DataTypeChoices,
    ProductAnalogue,
    ProductAnalogueSource,
    ProductAttributeValue,
    ProductRelationTypeChoices,
)

from ninja.errors import HttpError


User = get_user_model()


@contextmanager
def fake_redis_lock(*args, **kwargs):
    yield


class ShoppingTestMixin:
    def setUp(self):
        self.lock_patcher = patch('core.services.shopping.redis_lock', fake_redis_lock)
        self.lock_patcher.start()
        self.addCleanup(self.lock_patcher.stop)

        self.factory = RequestFactory()
        self.user = self.create_user(1)
        self.seller_user = self.create_user(2)
        self.city = self.create_city()
        self.seller = self.create_seller(self.seller_user)
        self.branch = SellerBranch.objects.create(seller=self.seller, city=self.city)
        self.warehouse = Warehouse.objects.create(
            city=self.branch.city,
            seller_branch=self.branch,
            name='Shopping Warehouse',
            address='Shopping address',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        self.brand = Brand.objects.create(name='Shopping Brand', slug='shopping-brand')
        self.category = Category.add_root(name='Shopping Category', slug='shopping-category')
        self.part_type = PartType.objects.create(
            category=self.category,
            name='Shopping Part',
            slug='shopping-part',
        )

    @staticmethod
    def create_user(index: int):
        return User.objects.create_user(
            username=f'shopping-user-{index}',
            email=f'shopping-user-{index}@example.com',
            phone=f'+79990100{index:03d}',
            first_name='Иван',
            last_name='Иванов',
        )

    @staticmethod
    def create_city():
        country = Country.objects.create(name='Россия', iso_code='RU')
        district = District.objects.create(name='Уральский')
        region = Region.objects.create(
            country=country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )
        return City.objects.create(
            region=region,
            name='Екатеринбург',
            location=Point(x=60.6057, y=56.8389, srid=settings.SRID),
        )

    @staticmethod
    def create_seller(owner):
        return Seller.objects.create(
            owner=owner,
            name='Shopping Seller',
            slug='shopping-seller',
            inn='7707083893',
            kpp='770701001',
            ogrn='1027700132195',
        )

    def create_product(self, index: int, *, sku: str | None = None):
        return Product.objects.create(
            seller=self.seller,
            brand=self.brand,
            category=self.category,
            part_type=self.part_type,
            sku=sku if sku is not None else f'SHOP-SKU-{index}',
            oem=f'OEM-{index}',
            name=f'Shopping Product {index}',
            slug=f'shopping-product-{index}',
        )

    def create_stock(self, index: int, *, qty: int | None = 10, reserved_qty: int = 0):
        return ProductStock.objects.create(
            product=self.create_product(index),
            warehouse=self.warehouse,
            qty=qty,
            reserved_qty=reserved_qty,
            price=1000,
            wholesale_price=600,
        )

    def make_request(self, user=None):
        request = self.factory.get('/api/user/cart')
        SessionMiddleware(lambda req: None).process_request(request)
        request.user = user if user is not None else AnonymousUser()
        return request


class ShoppingModelTests(ShoppingTestMixin, TestCase):
    def test_cart_item_requires_exactly_one_owner(self):
        """Проверяет, что позиция корзины принадлежит либо пользователю, либо гостю, но не обоим."""

        stock = self.create_stock(1)

        with self.assertRaises(ValidationError):
            CartItem(user=self.user, guest_key='guest', stock_item=stock, quantity=1).full_clean()

        with self.assertRaises(ValidationError):
            CartItem(stock_item=stock, quantity=1).full_clean()

    def test_cart_item_uses_timestamps_and_rejects_quantity_over_stock(self):
        """Проверяет timestamps позиции корзины и запрет количества выше остатка."""

        stock = self.create_stock(1, qty=2)
        item = CartItem.objects.create(user=self.user, stock_item=stock, quantity=2)

        self.assertIsNotNone(item.created_at)
        self.assertIsNotNone(item.updated_at)

        with self.assertRaisesMessage(ValidationError, 'Количество превышает доступный остаток'):
            CartItem(user=self.user, stock_item=stock, quantity=3).full_clean()


class ShoppingServiceTests(ShoppingTestMixin, TestCase):
    @override_config(SHOPPING_CART_ITEMS_LIMIT=2)
    def test_cart_limit_counts_distinct_rows_not_quantity(self):
        """Проверяет лимит корзины по числу разных товаров, а не по суммарному quantity."""

        request = self.make_request(user=self.user)
        shopping.add_cart_item(request, stock_item_id=self.create_stock(1, qty=100).id, quantity=64)
        shopping.add_cart_item(request, stock_item_id=self.create_stock(2).id, quantity=1)

        self.assertEqual(CartItem.objects.filter(user=self.user).count(), 2)

        with self.assertRaisesMessage(HttpError, 'В корзине может быть не больше 2 товаров'):
            shopping.add_cart_item(request, stock_item_id=self.create_stock(3).id, quantity=1)

    def test_cart_rejects_quantity_over_available_stock(self):
        """Проверяет запрет добавления в корзину больше доступного остатка с учетом резерва."""

        request = self.make_request(user=self.user)
        stock = self.create_stock(1, qty=5, reserved_qty=3)

        with self.assertRaisesMessage(HttpError, 'Количество превышает доступный остаток'):
            shopping.add_cart_item(request, stock_item_id=stock.id, quantity=3)

    @override_config(SHOPPING_FAVORITE_ITEMS_LIMIT=2)
    def test_favorites_limit_uses_runtime_setting(self):
        """Проверяет runtime-лимит избранного"""

        request = self.make_request(user=self.user)

        for index in range(1, 3):
            shopping.add_favorite_item(request, product_id=self.create_product(index).id)

        self.assertEqual(FavoriteItem.objects.filter(user=self.user).count(), 2)

        with self.assertRaisesMessage(HttpError, 'В избранном может быть не больше 2 товаров'):
            shopping.add_favorite_item(request, product_id=self.create_product(3).id)

    @override_config(SHOPPING_RECENTLY_VIEWED_LIMIT=2)
    def test_recently_viewed_keeps_configured_latest_unique_products(self):
        """Проверяет FIFO-лимит и поднятие повторно просмотренного товара"""

        request = self.make_request()
        products = [self.create_product(index) for index in range(1, 4)]

        for product in products:
            shopping.record_recently_viewed(request, product=product)

        owner = shopping.get_shopping_owner(request)
        items = list(RecentlyViewedItem.objects.filter(**owner.filters))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].product_id, products[-1].id)
        self.assertFalse(RecentlyViewedItem.objects.filter(**owner.filters, product=products[0]).exists())

        shopping.record_recently_viewed(request, product=products[1])

        items = list(RecentlyViewedItem.objects.filter(**owner.filters))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].product_id, products[1].id)

    def test_cleanup_expired_shared_carts_keeps_active_links(self):
        expired = SharedCart.objects.create(user=self.user, expires_at=timezone.now() - timedelta(seconds=1))
        active = SharedCart.objects.create(user=self.user, expires_at=timezone.now() + timedelta(days=1))

        self.assertEqual(shopping.cleanup_expired_shared_carts(), 1)
        self.assertFalse(SharedCart.objects.filter(token=expired.token).exists())
        self.assertTrue(SharedCart.objects.filter(token=active.token).exists())


class ShoppingAPITests(ShoppingTestMixin, TestCase):
    def test_product_detail_exposes_seller_stats_and_logos(self):
        stock = self.create_stock(1)
        self.seller.logo = 'seller/logo.webp'
        self.seller.phone = '+79990001122'
        self.seller.save()
        self.brand.image = 'brand/logo.webp'
        self.brand.save()
        order = Order.objects.create(
            city=self.city,
            customer=self.user,
            seller=self.seller,
            status=OrderStatusChoices.COMPLETED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )
        Order.objects.create(
            city=self.city,
            customer=self.user,
            seller=self.seller,
            status=OrderStatusChoices.CANCELED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
        )
        SellerReview.objects.create(order=order, rating=5)
        SellerFollow.objects.create(user=self.user, seller=self.seller)
        response = self.client.get(f'/api/catalog/products/{stock.product_id}', secure=True)
        self.assertEqual(response.status_code, 200)
        product = response.json()
        self.assertTrue(product['brand']['logo'].endswith('brand/logo.webp'))
        seller = product['seller']
        self.assertTrue(seller['logo'].endswith('seller/logo.webp'))
        self.assertEqual(
            (seller['rating'], seller['reviews_count'], seller['orders_count'], seller['followers_count']), (5, 1, 1, 1)
        )
        self.assertEqual(seller['phone'], '+79990001122')
        self.assertEqual(seller['inn'], self.seller.inn)
        self.assertIn('legal_address', seller)
        self.assertIn('created_at', seller)
        self.assertTrue(seller['on_site_display'])

    def test_product_and_cart_logos_are_null_when_missing(self):
        stock = self.create_stock(1)
        product = self.client.get(f'/api/catalog/products/{stock.product_id}', secure=True).json()
        self.assertIsNone(product['brand']['logo'])
        self.assertIsNone(product['seller']['logo'])
        self.assertIsNone(product['seller']['rating'])
        self.assertEqual(product['seller']['reviews_count'], 0)
        response = self.client.post(
            '/api/user/cart/items',
            {'stock_item_id': stock.id, 'quantity': 1},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['groups'][0]['seller']['logo'])

    def setUp(self):
        super().setUp()
        self.client = Client()

    def test_guest_cart_mutation_requires_csrf(self):
        stock = self.create_stock(99, qty=5)
        client = Client(enforce_csrf_checks=True)

        response = client.post(
            '/api/user/cart/items',
            {'stock_item_id': stock.id, 'quantity': 1},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 403)

        csrf_response = client.get('/api/system/csrf', secure=True)
        response = client.post(
            '/api/user/cart/items',
            {'stock_item_id': stock.id, 'quantity': 1},
            content_type='application/json',
            secure=True,
            HTTP_X_CSRFTOKEN=csrf_response.json()['csrfToken'],
            HTTP_REFERER='https://testserver/api/user/cart/items',
        )
        self.assertEqual(response.status_code, 200)

    def test_cart_order_stays_by_creation_date_after_quantity_update(self):
        first_stock = self.create_stock(1)
        second_stock = self.create_stock(2)
        first_item = CartItem.objects.create(user=self.user, stock_item=first_stock, quantity=1)
        second_item = CartItem.objects.create(user=self.user, stock_item=second_stock, quantity=1)
        CartItem.objects.filter(pk=first_item.pk).update(created_at=second_item.created_at - timedelta(days=1))
        self.client.force_login(self.user)

        response = self.client.patch(
            f'/api/user/cart/items/{first_stock.id}',
            {'quantity': 2},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        expected = [second_item.id, first_item.id]
        self.assertEqual([item['id'] for item in response.json()['items']], expected)
        self.assertEqual([item['id'] for item in response.json()['groups'][0]['items']], expected)

        response = self.client.get('/api/user/cart', secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()['items']], expected)

    def test_guest_cart_api_adds_updates_and_deletes_items(self):
        """Проверяет полный API-flow гостевой корзины: add, update, delete."""

        stock = self.create_stock(1, qty=5)
        self.seller.logo = 'seller/cart-logo.webp'
        self.seller.save()
        Picture.objects.create(product=stock.product, source='rossko', image='catalog/cart-product.jpg')

        response = self.client.post(
            '/api/user/cart/items',
            {'stock_item_id': stock.id, 'quantity': 2},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items_count'], 1)
        self.assertEqual(response.json()['items'][0]['quantity'], 2)
        self.assertTrue(response.json()['groups'][0]['seller']['logo'].endswith('seller/cart-logo.webp'))
        self.assertTrue(
            response.json()['items'][0]['stock_item']['product']['seller']['logo'].endswith('seller/cart-logo.webp')
        )
        self.assertIn('created_at', response.json()['items'][0]['stock_item'])
        self.assertIn('updated_at', response.json()['items'][0]['stock_item'])
        self.assertIn('created_at', response.json()['items'][0]['stock_item']['product'])
        self.assertIn('updated_at', response.json()['items'][0]['stock_item']['product'])
        self.assertTrue(
            response.json()['items'][0]['stock_item']['product']['images'][0].endswith('catalog/cart-product.jpg')
        )

        response = self.client.patch(
            f'/api/user/cart/items/{stock.id}',
            {'quantity': 3},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items'][0]['quantity'], 3)

        response = self.client.delete(f'/api/user/cart/items/{stock.id}', secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items_count'], 0)

    @override_config(CART_SHARE_TTL_DAYS=14)
    def test_cart_share_is_public_snapshot_and_expires(self):
        stock = self.create_stock(10, qty=10)
        CartItem.objects.create(user=self.user, stock_item=stock, quantity=2)
        self.client.force_login(self.user)

        before = timezone.now()
        response = self.client.post('/api/user/cart/shares', secure=True)
        payload = response.json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['cart']['items'][0]['quantity'], 2)
        shared_cart = SharedCart.objects.get(token=payload['token'])
        self.assertLess(abs(shared_cart.expires_at - before - timedelta(days=14)), timedelta(seconds=2))

        CartItem.objects.filter(user=self.user, stock_item=stock).update(quantity=1)
        public_payload = Client().get(f'/api/user/cart/shares/{payload["token"]}', secure=True).json()
        self.assertEqual(public_payload['cart']['items'][0]['quantity'], 2)

        SharedCart.objects.filter(token=payload['token']).update(expires_at=timezone.now())
        expired = Client().get(f'/api/user/cart/shares/{payload["token"]}', secure=True)
        self.assertEqual(expired.status_code, 404)

    def test_shared_cart_items_are_added_atomically(self):
        stock = self.create_stock(20, qty=10)
        other_stock = self.create_stock(21, qty=10)
        CartItem.objects.create(user=self.user, stock_item=stock, quantity=2)
        CartItem.objects.create(user=self.user, stock_item=other_stock, quantity=1)
        self.client.force_login(self.user)
        token = self.client.post('/api/user/cart/shares', secure=True).json()['token']

        recipient = self.create_user(3)
        CartItem.objects.create(user=recipient, stock_item=stock, quantity=1)
        self.client.force_login(recipient)
        response = self.client.post(f'/api/user/cart/shares/{token}/items', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(CartItem.objects.get(user=recipient, stock_item=stock).quantity, 3)
        self.assertEqual(CartItem.objects.get(user=recipient, stock_item=other_stock).quantity, 1)

        CartItem.objects.filter(user=recipient, stock_item=stock).update(quantity=9)
        failed = self.client.post(f'/api/user/cart/shares/{token}/items', secure=True)
        self.assertEqual(failed.status_code, 400)
        self.assertEqual(CartItem.objects.get(user=recipient, stock_item=other_stock).quantity, 1)

    @override_config(CART_SHARE_ACTIVE_LIMIT=2)
    def test_cart_share_limit_counts_only_active_owner_links(self):
        CartItem.objects.create(user=self.user, stock_item=self.create_stock(30), quantity=1)
        self.client.force_login(self.user)

        first_token = self.client.post('/api/user/cart/shares', secure=True).json()['token']
        self.assertEqual(self.client.post('/api/user/cart/shares', secure=True).status_code, 200)
        self.assertEqual(self.client.post('/api/user/cart/shares', secure=True).status_code, 400)

        SharedCart.objects.filter(token=first_token).update(expires_at=timezone.now())
        self.assertEqual(self.client.post('/api/user/cart/shares', secure=True).status_code, 200)

    def test_cart_calculates_discounts_availability_and_seller_groups(self):
        self.client.force_login(self.user)
        discounted_stock = ProductStock.objects.create(
            product=self.create_product(10),
            warehouse=self.warehouse,
            qty=5,
            price=1000,
            old_price=1300,
            wholesale_price=600,
        )
        CartItem.objects.create(user=self.user, stock_item=discounted_stock, quantity=2)

        other_owner = self.create_user(3)
        other_seller = Seller.objects.create(
            owner=other_owner,
            name='Other Shopping Seller',
            slug='other-shopping-seller',
            inn='7715964180',
            kpp='771501001',
            ogrn='1027700132196',
        )
        other_branch = SellerBranch.objects.create(seller=other_seller, city=self.city)
        other_warehouse = Warehouse.objects.create(
            city=other_branch.city,
            seller_branch=other_branch,
            name='Other Warehouse',
            address='Other address',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        other_product = Product.objects.create(
            seller=other_seller,
            brand=self.brand,
            category=self.category,
            part_type=self.part_type,
            sku='OTHER-SKU',
            oem='OTHER-OEM',
            name='Unavailable Product',
            slug='unavailable-product',
        )
        unavailable_stock = ProductStock.objects.create(
            product=other_product,
            warehouse=other_warehouse,
            qty=2,
            price=500,
            wholesale_price=300,
        )
        CartItem.objects.create(user=self.user, stock_item=unavailable_stock, quantity=2)
        ProductStock.objects.filter(pk=unavailable_stock.pk).update(qty=1)

        response = self.client.get('/api/user/cart', secure=True)
        payload = response.json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['subtotal'], 2600)
        self.assertEqual(payload['discount'], 600)
        self.assertEqual(payload['total'], 2000)
        self.assertEqual(payload['unavailable_items_count'], 1)
        self.assertFalse(payload['can_checkout'])
        self.assertEqual(len(payload['groups']), 2)
        discounted_item = next(item for item in payload['items'] if item['stock_item']['id'] == discounted_stock.id)
        self.assertEqual(discounted_item['unit_discount'], 300)
        self.assertEqual(discounted_item['line_discount'], 600)
        self.assertTrue(discounted_item['is_available'])
        self.assertFalse(
            next(group for group in payload['groups'] if group['seller']['id'] == other_seller.id)['is_available']
        )

        preview = self.client.get('/api/orders/checkout/preview', secure=True).json()
        self.assertEqual((preview['subtotal'], preview['discount'], preview['total']), (2600, 600, 2000))
        self.assertEqual(len(preview['groups']), 2)

    def test_authenticated_favorites_api_adds_and_deletes_items(self):
        """Проверяет API-flow избранного авторизованного пользователя: add и delete."""

        self.client.force_login(self.user)
        product = self.create_product(1)
        Picture.objects.create(product=product, source='rossko', image='catalog/favorite-product.jpg')

        response = self.client.post(
            '/api/user/favorites/items',
            {'product_id': product.id},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items_count'], 1)
        self.assertEqual(response.json()['items'][0]['product']['id'], product.id)
        self.assertIsNone(response.json()['items'][0]['product']['min_price'])
        self.assertTrue(response.json()['items'][0]['product']['images'][0].endswith('catalog/favorite-product.jpg'))

        response = self.client.delete(f'/api/user/favorites/items/{product.id}', secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items_count'], 0)

    def test_favorites_support_search_sort_availability_and_pagination(self):
        self.client.force_login(self.user)
        alpha = self.create_product(10)
        zulu = self.create_product(11)
        gone = self.create_product(12)
        Product.objects.filter(pk=alpha.pk).update(name='Favorite Alpha', in_stock=True, min_price=100)
        Product.objects.filter(pk=zulu.pk).update(name='Favorite Zulu', in_stock=True, min_price=300)
        Product.objects.filter(pk=gone.pk).update(name='Favorite Gone', is_active=False)
        FavoriteItem.objects.bulk_create(
            [
                FavoriteItem(user=self.user, product=alpha),
                FavoriteItem(user=self.user, product=zulu),
                FavoriteItem(user=self.user, product=gone),
            ]
        )
        FavoriteItem.objects.create(user=self.seller_user, product=self.create_product(13))

        response = self.client.get(
            '/api/user/favorites?q=Favorite&sort=name&page=1&page_size=2',
            secure=True,
        )
        payload = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['items_count'], 3)
        self.assertEqual(payload['pages_count'], 2)
        self.assertEqual([item['product']['name'] for item in payload['items']], ['Favorite Alpha', 'Favorite Gone'])
        self.assertEqual([item['is_available'] for item in payload['items']], [True, False])
        self.assertEqual([item['product']['min_price'] for item in payload['items']], [100, None])

        available = self.client.get('/api/user/favorites?available=true&sort=price', secure=True).json()
        self.assertEqual([item['product']['name'] for item in available['items']], ['Favorite Alpha', 'Favorite Zulu'])
        self.assertEqual([item['product']['min_price'] for item in available['items']], [100, 300])

    def test_favorite_sellers_are_separate_searchable_and_keep_inactive_entries(self):
        self.client.force_login(self.user)
        inactive_seller = Seller.objects.create(
            owner=self.seller_user,
            name='Unavailable Seller',
            slug='unavailable-seller',
            inn='7715964180',
            kpp='771501001',
            ogrn='1027700132196',
            is_active=False,
        )
        FavoriteSeller.objects.create(user=self.user, seller=inactive_seller)
        FavoriteSeller.objects.create(user=self.seller_user, seller=self.seller)

        response = self.client.post(
            '/api/user/favorites/sellers',
            {'seller_id': self.seller.id},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)

        payload = self.client.get('/api/user/favorites/sellers?sort=name', secure=True).json()
        self.assertEqual(payload['items_count'], 2)
        self.assertEqual(
            [item['seller']['name'] for item in payload['items']], ['Shopping Seller', 'Unavailable Seller']
        )
        self.assertEqual([item['is_available'] for item in payload['items']], [True, False])
        self.assertEqual(
            self.client.get('/api/user/favorites/sellers?q=Shopping', secure=True).json()['items_count'],
            1,
        )
        self.assertEqual(
            self.client.get('/api/user/favorites/sellers?available=false', secure=True).json()['items_count'],
            1,
        )
        self.assertEqual(
            self.client.post(
                '/api/user/favorites/sellers',
                {'seller_id': inactive_seller.id},
                content_type='application/json',
                secure=True,
            ).status_code,
            404,
        )

        deleted = self.client.delete(f'/api/user/favorites/sellers/{self.seller.id}', secure=True).json()
        self.assertEqual(deleted['items_count'], 1)

    def test_guest_product_detail_adds_product_to_recently_viewed(self):
        """Проверяет запись гостевого просмотра и выдачу лёгкой схемы товара"""

        product = self.create_product(1)

        response = self.client.get(f'/api/catalog/products/{product.id}', secure=True)
        self.assertEqual(response.status_code, 200)

        response = self.client.get('/api/user/recently-viewed', secure=True)
        payload = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['items_count'], 1)
        self.assertEqual(payload['items'][0]['id'], product.id)
        self.assertIn('min_price', payload['items'][0])
        self.assertIn('stock_items', payload['items'][0])
        self.assertIn('images', payload['items'][0])

    def test_dashboard_returns_only_current_user_data(self):
        self.client.force_login(self.user)
        active_product = self.create_product(20)
        bought_product = self.create_product(21)
        rejected_product = self.create_product(22)
        stock = ProductStock.objects.create(
            product=active_product,
            warehouse=self.warehouse,
            qty=10,
            price=1000,
            wholesale_price=600,
        )
        CartItem.objects.create(user=self.user, stock_item=stock, quantity=2)
        FavoriteItem.objects.create(user=self.user, product=bought_product)
        FavoriteSeller.objects.create(user=self.user, seller=self.seller)

        active_order = Order.objects.create(
            city=self.city,
            customer=self.user,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            status=OrderStatusChoices.CONFIRMED,
        )
        completed_order = Order.objects.create(
            city=self.city,
            customer=self.user,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            status=OrderStatusChoices.COMPLETED,
            completed_at=timezone.now(),
        )
        canceled_order = Order.objects.create(
            city=self.city,
            customer=self.user,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            status=OrderStatusChoices.CANCELED,
        )
        OrderItem.objects.create(
            order=completed_order,
            seller=self.seller,
            warehouse=self.warehouse,
            product=bought_product,
            status=OrderItemStatusChoices.CONFIRMED,
            retail_price_snapshot=1000,
        )
        OrderItem.objects.create(
            order=completed_order,
            seller=self.seller,
            warehouse=self.warehouse,
            product=rejected_product,
            status=OrderItemStatusChoices.REJECTED,
            retail_price_snapshot=1000,
        )
        Order.objects.create(
            city=self.city,
            customer=self.seller_user,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            status=OrderStatusChoices.CONFIRMED,
        )

        response = self.client.get('/api/user/dashboard', secure=True)
        payload = response.json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            payload['counters'],
            {
                'cart_items': 1,
                'favorite_products': 1,
                'favorite_sellers': 1,
                'orders': 3,
                'active_orders': 1,
                'purchased_products': 1,
            },
        )
        self.assertEqual(payload['active_order']['id'], active_order.id)
        self.assertEqual([product['id'] for product in payload['purchased_products']], [bought_product.id])
        self.assertNotEqual(payload['active_order']['id'], canceled_order.id)

    def test_product_detail_returns_paired_products_separately(self):
        product = self.create_product(35)
        left = self.create_product(36, sku='ZX02411R')
        alternative = self.create_product(37)
        unknown = self.create_product(38, sku='AL')
        right = self.create_product(39, sku='AA0241L')
        top = self.create_product(40)
        bottom = self.create_product(41)
        front = self.create_product(42)
        rear = self.create_product(43)
        unit = Unit.objects.create(name='Без единицы')
        for axis, values in (
            ('слева/справа', ((left, 'Слева'), (right, 'Справа'))),
            ('верх/низ', ((top, 'Верх'), (bottom, 'Низ'), (product, 'Любая'))),
            ('перед/зад', ((front, 'Перед'), (rear, 'Зад'), (left, 'Перед'), (product, 'Зад'))),
        ):
            attribute = Attribute.objects.create(
                name=f'Место установки ({axis})', unit=unit, data_type=DataTypeChoices.ENUM
            )
            for part, value in values:
                choice, _ = AttributeChoice.objects.get_or_create(attribute=attribute, value=value)
                ProductAttributeValue.objects.create(product=part, attribute=attribute, value_choice=choice)

        for partner in (rear, front, bottom, top, left, right, unknown):
            ProductAnalogue.objects.create(
                product=product,
                analogue=partner,
                source=ProductAnalogueSource.ROSSKO,
                relation_type=ProductRelationTypeChoices.PAIR,
            )
        ProductAnalogue.objects.create(
            product=product,
            analogue=left,
            source=ProductAnalogueSource.MANUAL,
            relation_type=ProductRelationTypeChoices.PAIR,
        )
        ProductAnalogue.objects.create(
            product=product,
            analogue=alternative,
            source=ProductAnalogueSource.MANUAL,
            relation_type=ProductRelationTypeChoices.CROSS,
        )

        response = self.client.get(f'/api/catalog/products/{product.id}', secure=True)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['installation_positions'], ['top', 'bottom', 'rear'])
        self.assertEqual(
            [(item['sku'], item['installation_positions']) for item in payload['paired_products']],
            [
                (left.sku, ['left', 'front']),
                (right.sku, ['right']),
                (top.sku, ['top']),
                (bottom.sku, ['bottom']),
                (front.sku, ['front']),
                (rear.sku, ['rear']),
            ],
        )
        self.assertEqual(payload['paired_products'][0]['id'], left.id)
        self.assertEqual(payload['paired_products'][0]['brand']['name'], self.brand.name)
        self.assertEqual([item['analogue']['id'] for item in payload['analogues']], [alternative.id])

    def test_product_collections_use_relations_and_current_user_purchases(self):
        product = self.create_product(30)
        related = self.create_product(31)
        alternative = self.create_product(32)
        bought = self.create_product(33)
        other_user_bought = self.create_product(34)
        Product.objects.filter(id__in=(related.id, alternative.id, bought.id, other_user_bought.id)).update(
            in_stock=True,
            min_price=1000,
        )
        ProductAnalogue.objects.create(
            product=product,
            analogue=related,
            source=ProductAnalogueSource.MANUAL,
            relation_type=ProductRelationTypeChoices.RELATED,
        )
        ProductAnalogue.objects.create(
            product=product,
            analogue=alternative,
            source=ProductAnalogueSource.MANUAL,
            relation_type=ProductRelationTypeChoices.CROSS,
        )

        completed_order = Order.objects.create(
            city=self.city,
            customer=self.user,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            status=OrderStatusChoices.COMPLETED,
            completed_at=timezone.now(),
        )
        OrderItem.objects.create(
            order=completed_order,
            seller=self.seller,
            warehouse=self.warehouse,
            product=bought,
            status=OrderItemStatusChoices.CONFIRMED,
            retail_price_snapshot=1000,
        )
        other_order = Order.objects.create(
            city=self.city,
            customer=self.seller_user,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            status=OrderStatusChoices.COMPLETED,
            completed_at=timezone.now(),
        )
        OrderItem.objects.create(
            order=other_order,
            seller=self.seller,
            warehouse=self.warehouse,
            product=other_user_bought,
            status=OrderItemStatusChoices.CONFIRMED,
            retail_price_snapshot=1000,
        )

        guest_payload = self.client.get(f'/api/catalog/products/{product.id}/collections', secure=True).json()
        self.assertEqual(guest_payload['you_bought'], [])
        self.assertEqual([item['id'] for item in guest_payload['may_need']], [related.id])
        self.assertEqual([item['id'] for item in guest_payload['more_options']], [alternative.id])

        self.client.force_login(self.user)
        payload = self.client.get(f'/api/catalog/products/{product.id}/collections', secure=True).json()
        self.assertEqual([item['id'] for item in payload['you_bought']], [bought.id])


class ShoppingMergeTests(ShoppingTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client = Client()

    def test_guest_state_is_merged_on_login(self):
        """Проверяет перенос гостевой корзины, избранного и просмотров после логина"""

        stock = self.create_stock(1, qty=5)
        product = self.create_product(2)
        CartItem.objects.create(user=self.user, stock_item=stock, quantity=2)
        CartItem.objects.create(guest_key='guest-merge', stock_item=stock, quantity=4)
        FavoriteItem.objects.create(guest_key='guest-merge', product=product)
        FavoriteSeller.objects.create(guest_key='guest-merge', seller=self.seller)
        RecentlyViewedItem.objects.create(guest_key='guest-merge', product=product)

        session = self.client.session
        session[shopping.SHOPPING_GUEST_SESSION_KEY] = 'guest-merge'
        session.save()

        self.client.force_login(self.user)

        self.assertFalse(CartItem.objects.filter(guest_key='guest-merge').exists())
        self.assertFalse(FavoriteItem.objects.filter(guest_key='guest-merge').exists())
        self.assertFalse(FavoriteSeller.objects.filter(guest_key='guest-merge').exists())
        self.assertFalse(RecentlyViewedItem.objects.filter(guest_key='guest-merge').exists())
        self.assertEqual(CartItem.objects.get(user=self.user, stock_item=stock).quantity, 5)
        self.assertTrue(FavoriteItem.objects.filter(user=self.user, product=product).exists())
        self.assertTrue(FavoriteSeller.objects.filter(user=self.user, seller=self.seller).exists())
        self.assertTrue(RecentlyViewedItem.objects.filter(user=self.user, product=product).exists())

    def test_guest_merge_keeps_newest_items_when_user_cart_is_near_limit(self):
        """Проверяет, что merge гостевой корзины около лимита сохраняет самые свежие позиции."""

        for index in range(1, 64):
            CartItem.objects.create(user=self.user, stock_item=self.create_stock(index), quantity=1)

        old_stock = self.create_stock(100)
        new_stock = self.create_stock(101)
        old_guest_item = CartItem.objects.create(guest_key='guest-limit', stock_item=old_stock, quantity=1)
        new_guest_item = CartItem.objects.create(guest_key='guest-limit', stock_item=new_stock, quantity=1)
        CartItem.objects.filter(pk=old_guest_item.pk).update(updated_at=timezone.now() - timedelta(days=1))
        CartItem.objects.filter(pk=new_guest_item.pk).update(updated_at=timezone.now())

        session = self.client.session
        session[shopping.SHOPPING_GUEST_SESSION_KEY] = 'guest-limit'
        session.save()

        self.client.force_login(self.user)

        self.assertEqual(CartItem.objects.filter(user=self.user).count(), 64)
        self.assertTrue(CartItem.objects.filter(user=self.user, stock_item=new_stock).exists())
        self.assertFalse(CartItem.objects.filter(user=self.user, stock_item=old_stock).exists())
        self.assertFalse(CartItem.objects.filter(guest_key='guest-limit').exists())
