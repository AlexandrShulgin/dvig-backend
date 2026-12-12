from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point

from geo.models import City, Region, Country, District
from seller.models import Seller, Warehouse, SellerBranch
from catalog.models import Brand, Picture, Product, Category, PartType, ProductStock
from suppliers.rossko.models import RSBrand, RSProduct
from suppliers.forum_auto.models import FABrand, FAPicture, FAProduct
from suppliers.common.admin_statistics import supplier_source_counts


class SupplierStatisticsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username='supplier-stats',
            email='supplier-stats@example.com',
            phone='+79990007001',
            is_staff=True,
            is_superuser=True,
        )
        country = Country.objects.create(name='Россия', iso_code='RU')
        district = District.objects.create(name='Уральский')
        region = Region.objects.create(country=country, district=district, name='Свердловская', iso_code='RU-SVE')
        cls.city = City.objects.create(region=region, name='Екатеринбург', location=Point(60, 56, srid=settings.SRID))
        cls.seller = Seller.objects.create(
            owner=cls.user,
            name='Statistics',
            slug='statistics',
            inn='7707083902',
            kpp='773601001',
            ogrn='1027700142195',
        )
        cls.branch = SellerBranch.objects.create(seller=cls.seller, city=cls.city)
        cls.brand = Brand.objects.create(name='Statistics', slug='statistics')
        cls.category = Category.add_root(name='Statistics', slug='statistics')
        cls.part_type = PartType.objects.create(category=cls.category, name='Statistics', slug='statistics')

    def product(self, index, **kwargs):
        return Product.objects.create(
            seller=self.seller,
            brand=self.brand,
            category=self.category,
            part_type=self.part_type,
            name=f'Product {index}',
            sku=f'SKU-{index}',
            slug=f'product-{index}',
            **kwargs,
        )

    def warehouse(self, name, supplier='rossko', **kwargs):
        return Warehouse.objects.create(
            city=self.city,
            name=name,
            supplier_code=supplier,
            warehouse_type='virtual',
            address=name,
            location=Point(60, 56, srid=settings.SRID),
            **kwargs,
        )

    def stock(self, product, warehouse, **kwargs):
        return ProductStock.objects.create(
            product=product,
            warehouse=warehouse,
            qty=kwargs.pop('qty', 5),
            price=100,
            wholesale_price=80,
            **kwargs,
        )

    def response(self, params=None):
        self.client.force_login(self.user)
        return self.client.get(reverse('admin:suppliers_statistics'), params or {}, secure=True)

    def test_empty_database_renders_and_handles_zero_photo_coverage(self):
        response = self.response()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(card['value'] == 0 for card in response.context['cards']))
        self.assertEqual(response.context['cities'], [])
        self.assertEqual(len(response.context['suppliers']), 5)
        self.assertContains(response, 'Нет товаров в наличии')

    def test_superuser_only(self):
        self.user.is_superuser = False
        self.user.save(update_fields=['is_superuser'])
        self.assertEqual(self.response().status_code, 403)

    def test_distinct_products_photos_availability_and_unknown_city(self):
        with_photo = self.product(1)
        without_photo = self.product(2)
        inactive = self.product(3, is_active=False)
        reserved = self.product(4)
        first = self.warehouse('First', seller_branch=self.branch)
        second = self.warehouse('Second', supplier='autotrade', seller_branch=self.branch)
        unknown = self.warehouse('Unknown')
        disabled = self.warehouse('Disabled', is_active=False)
        for warehouse in (first, second):
            self.stock(with_photo, warehouse)
            self.stock(without_photo, warehouse)
        self.stock(without_photo, unknown)
        self.stock(inactive, first)
        self.stock(reserved, first, qty=5, reserved_qty=5)
        self.stock(reserved, disabled)
        Picture.objects.create(product=with_photo, source='rossko', image='stats/a.jpg')
        Picture.objects.create(product=with_photo, source='autotrade', image='stats/b.jpg')
        Picture.objects.create(product=without_photo, source='rossko', image='stats/inactive.jpg', is_active=False)
        Picture.objects.create(product=without_photo, source='rossko', image='')

        response = self.response()
        self.assertEqual(response.status_code, 200)
        cards = {card['title']: card['value'] for card in response.context['cards']}
        self.assertEqual(cards['Карточек во всём каталоге'], 4)
        self.assertEqual(cards['Без единого фото'], 3)
        self.assertEqual(cards['Активных без фото'], 2)
        self.assertEqual(cards['В наличии у выбранных поставщиков'], 2)
        self.assertEqual(cards['В наличии без фото'], 1)
        cities = {row['city']: row for row in response.context['cities']}
        self.assertEqual(cities[self.city.name]['products'], 2)
        self.assertEqual(cities[self.city.name]['without_photo'], 1)
        self.assertEqual(cities[self.city.name]['photo_percent'], 50)
        self.assertEqual(cities['Город не указан']['products'], 1)
        self.assertEqual(cities['Город не указан']['photo_percent'], 0)
        self.assertEqual(len(response.context['city_suppliers']), 3)

        filtered = self.response({'supplier': 'autotrade'})
        self.assertEqual(len(filtered.context['suppliers']), 1)
        self.assertEqual(len(filtered.context['cities']), 1)
        self.assertEqual(filtered.context['suppliers'][0]['products'], 2)
        self.assertContains(self.response({'supplier': 'invalid'}), 'Выберите корректный вариант')

    def test_source_photo_information_differs_from_published_photo(self):
        brand = RSBrand.objects.create(name='RS')
        RSProduct.objects.create(guid='NO', name='No photo', article='NO', brand=brand)
        RSProduct.objects.create(
            guid='YES', name='Photo URL', article='YES', brand=brand, image_urls=['https://example.com/a.jpg']
        )
        counts = supplier_source_counts('rossko', RSProduct)
        self.assertEqual(counts['total'], 2)
        self.assertEqual(counts['source_without_photo'], 1)
        self.assertEqual(counts['published'], 0)
        self.assertEqual(counts['published_without_photo'], 0)
        product = self.product(1)
        RSProduct.objects.update(product=product)
        counts = supplier_source_counts('rossko', RSProduct)
        self.assertEqual(counts['linked'], 2)
        self.assertEqual(counts['published'], 1)
        self.assertEqual(counts['published_without_photo'], 1)
        Picture.objects.create(product=product, source='autotrade', image='stats/another-supplier.jpg')
        self.assertEqual(supplier_source_counts('rossko', RSProduct)['published_without_photo'], 0)
        fa_brand = FABrand.objects.create(name='FA')
        fa = FAProduct.objects.create(external_id=1, name='FA photo', article='FA', brand=fa_brand)
        FAPicture.objects.create(product=fa, image='stats/fa.jpg', is_active=False)
        self.assertEqual(supplier_source_counts('forum_auto', FAProduct)['source_without_photo'], 1)
        FAPicture.objects.create(product=fa, image='stats/fa-active.jpg')
        self.assertEqual(supplier_source_counts('forum_auto', FAProduct)['source_without_photo'], 0)
