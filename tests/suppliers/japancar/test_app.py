from io import BytesIO
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from unittest.mock import Mock, patch

from django.conf import settings
from django.test import TestCase, RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point
from django.core.files.storage import FileSystemStorage

from PIL import Image
from openpyxl import load_workbook

from geo.models import (
    City,
    Region as GeoRegion,
    Country as GeoCountry,
    District as GeoDistrict,
)
from seller.models import Seller, Warehouse, SellerBranch
from catalog.models import (
    Unit,
    Brand,
    Product,
    Category,
    PartType,
    Attribute,
    ProductStock,
    AttributeChoice,
    ProductAttributeValue,
    ProductVehicleFitment,
)
from vehicle.models import (
    Body,
    Mark,
    Model,
    Engine,
    Region,
    BodyType,
    Generation,
    Modification,
    GenerationStage,
)
from suppliers.japancar.export import _drom_price
from suppliers.japancar.models import (
    JCBody,
    JCMark,
    JCTown,
    JCModel,
    JCEngine,
    JCRegion,
    JCSeller,
    JCPicture,
    JCProduct,
    JCPartType,
)
from suppliers.japancar.pricing import calc_price
from suppliers.japancar.importer import (
    import_japancar_seller,
    sync_japancar_fitments,
    sync_japancar_vehicle_models_by_name,
)
from suppliers.japancar.normalizers import build_product_sku, build_product_name, iter_installation_attributes


User = get_user_model()


def make_image_bytes(color='red') -> bytes:
    buffer = BytesIO()
    image = Image.new('RGB', (4, 4), color=color)
    image.save(buffer, format='JPEG')
    image.close()
    return buffer.getvalue()


def make_crawler(products: list[dict]):
    class FakeCrawler:
        def __init__(self, seller_id, api_client):
            self.seller_id = seller_id
            self.api_client = api_client

        def get_products(self):
            yield from products

    return FakeCrawler


class FakeAPIClient:
    def __init__(self, images: dict[str, bytes] | None = None):
        self.images = images or {}

    def request_bytes(self, url: str) -> bytes:
        if url not in self.images:
            raise RuntimeError(f'Image not found: {url}')
        return self.images[url]


class DromPriceTests(SimpleTestCase):
    def test_markup_thresholds_and_rounding(self):
        for price, expected in (
            (0, 0),
            (250, 500),
            (251, 1000),
            (499, 1000),
            (500, 1000),
            (10_999, 15_500),
            (11_000, 14_500),
            (19_999, 26_000),
            (20_000, 25_000),
            (29_999, 37_500),
            (30_000, 36_000),
            (30_001, 36_500),
        ):
            with self.subTest(price=price):
                self.assertEqual(_drom_price(price), expected)


@override_settings(
    SESSION_ENGINE='django.contrib.sessions.backends.db',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)
class JapanCarImportTestCase(TestCase):
    def test_part_type_admin_counts_active_japancar_products_regardless_of_catalog_link(self):
        self.user.is_staff = self.user.is_superuser = True
        self.user.save(update_fields=['is_staff', 'is_superuser'])
        self.client.force_login(self.user)
        self.run_import(
            [self.product_data(id=str(product_id), photos_count=0, image_urls=[]) for product_id in range(101, 105)]
        )
        JCProduct.objects.filter(pk=102).update(product=None)
        JCProduct.objects.filter(pk=103).update(is_active=False)
        Product.objects.filter(pk=JCProduct.objects.get(pk=104).product_id).update(is_active=False)
        empty_type = JCPartType.objects.create(name='Тип без товаров')

        response = self.client.get(reverse('admin:japancar_jcparttype_changelist'), secure=True)

        self.assertContains(response, 'Товаров JapanCar')
        counts = {item.name: item.supplier_product_total for item in response.context['cl'].result_list}
        self.assertEqual(counts, {'ступица': 3, empty_type.name: 0})

    def test_product_admin_displays_unicode_json_and_escapes_html(self):
        self.user.is_staff = self.user.is_superuser = True
        self.user.save(update_fields=['is_staff', 'is_superuser'])
        self.client.force_login(self.user)
        data = self.product_data(note='<b>Кириллица в JSON</b>', photos_count=0, image_urls=[])
        self.run_import([data])

        url = reverse('admin:japancar_jcproduct_change', args=(data['id'],))
        response = self.client.get(url, secure=True)

        self.assertContains(response, '&lt;b&gt;Кириллица в JSON&lt;/b&gt;')
        self.assertNotContains(response, '<b>Кириллица в JSON</b>')

    def test_seller_admin_queues_existing_etl_in_export_mode(self):
        self.user.is_staff = self.user.is_superuser = True
        self.user.save(update_fields=['is_staff', 'is_superuser'])
        self.client.force_login(self.user)
        url = reverse('admin:japancar_jcseller_refresh_drom_products', args=(self.jc_seller.pk,))
        with patch('suppliers.japancar.admin.enqueue_registered_etl', return_value=Mock(pk=42)) as enqueue:
            self.assertContains(self.client.get(url, secure=True), 'Обновить товары продавца для Дрома?')
            enqueue.assert_not_called()
            response = self.client.post(url, {'_form_submitted': '1'}, secure=True)

        self.assertEqual(response.headers['HX-Redirect'], reverse('admin:etl_etl_change', args=(42,)))
        enqueue.assert_called_once_with(
            slug='JapanCarProductsETL',
            parameters={'jc_seller_id': self.jc_seller.pk, 'export_only': True},
            queued_by=self.user,
        )

    def test_drom_export_uses_saved_products_and_keeps_catalog_untouched(self):
        source_url = 'https://data.jc9.ru/1.jpg'
        storage = FileSystemStorage(location=self.media_dir.name, base_url='https://media.example.com/')
        image_field = JCPicture._meta.get_field('image')
        with patch.object(image_field, 'storage', storage):
            stats = import_japancar_seller(
                self.jc_seller.pk,
                api_client=FakeAPIClient(images={source_url: make_image_bytes()}),
                crawler_cls=make_crawler(
                    [
                        self.product_data(model='', note='=1+1'),
                        self.product_data(id='636372284', photos_count=0, image_urls=[]),
                    ]
                ),
                export_only=True,
            )
            self.assertEqual(stats.raw_saved, 2)
            self.assertEqual(stats.photo_errors, 0)
            first = JCProduct.objects.get(pk=636372283)
            self.assertIsNone(first.model_id)
            photo = first.pictures.get().image.name
            self.assertTrue(photo.startswith('japancar/jcpicture/image/'))
            self.assertTrue(photo.endswith('.webp'))
            self.assertTrue(storage.exists(photo))

            stats = import_japancar_seller(
                self.jc_seller.pk,
                api_client=FakeAPIClient(),
                crawler_cls=make_crawler([self.product_data(model='', note='=1+1')]),
                export_only=True,
            )
            self.assertEqual(stats.photo_errors, 1)
            self.assertEqual(stats.deactivated, 1)
        self.assertFalse(Product.objects.exists())
        self.assertFalse(ProductStock.objects.exists())

        self.user.is_staff = self.user.is_superuser = True
        self.user.save(update_fields=['is_staff', 'is_superuser'])
        self.client.force_login(self.user)
        with patch.object(image_field, 'storage', storage):
            response = self.client.get(
                reverse('admin:japancar_jcseller_download_drom_workbook', args=(self.jc_seller.pk,)), secure=True
            )
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(b''.join(response.streaming_content)))
        sheet = workbook.active
        self.assertEqual(sheet.max_row, 2)
        self.assertEqual(sheet['E2'].value, None)
        self.assertEqual(sheet['F2'].value, 'T31')
        photo_url = urlsplit(sheet['H2'].value)
        self.assertEqual(photo_url.netloc, urlsplit(settings.AWS_S3_PUBLIC_ENDPOINT_URL).netloc)
        self.assertEqual(photo_url.path, f'/{settings.AWS_STORAGE_BUCKET_NAME}/media/{photo}')
        self.assertFalse(photo_url.query)
        self.assertEqual(sheet['I2'].value, '=1+1 Складской артикул: 636372283')
        self.assertEqual(sheet['I2'].data_type, 's')
        self.assertEqual(sheet['J2'].value, 1500)
        first.refresh_from_db()
        self.assertEqual(first.price, 1000)

    def test_oem_brand_mapping_is_applied_and_updated_without_changing_vehicle_mark(self):
        vehicle_mark = Mark.objects.create(name='Nissan', slug='nissan')
        brand = self.brand
        self.jc_mark.vehicle_mark = vehicle_mark
        self.jc_mark.brand = brand
        self.jc_mark.save(update_fields=['vehicle_mark', 'brand'])
        self.run_import([self.product_data()])
        product = JCProduct.objects.get().product
        self.assertEqual(product.brand_id, brand.pk)
        self.assertTrue(product.brand.is_oem)

        corrected = Brand.objects.create(name='NISSAN OEM', slug='nissan-oem', is_oem=True)
        self.jc_mark.brand = corrected
        self.jc_mark.save(update_fields=['brand'])
        self.run_import([self.product_data()])
        product.refresh_from_db()
        self.jc_mark.refresh_from_db()
        self.assertEqual(product.brand_id, corrected.pk)
        self.assertEqual(self.jc_mark.vehicle_mark_id, vehicle_mark.pk)

    def test_missing_mapping_blocks_new_publication_even_if_matching_brand_exists(self):
        self.jc_mark.brand = None
        self.jc_mark.save(update_fields=['brand'])
        stats = self.run_import([self.product_data()])
        self.assertEqual(stats.raw_saved, 1)
        self.assertEqual(stats.published, 0)
        self.assertEqual(stats.skipped, 1)
        self.assertIsNone(JCProduct.objects.get().product_id)
        self.assertFalse(Product.objects.exists())
        self.assertFalse(ProductStock.objects.exists())

    def test_missing_mapping_blocks_update_even_if_product_has_manual_brand(self):
        self.run_import([self.product_data()])
        product = JCProduct.objects.get().product
        brand = Brand.objects.create(name='Manual OEM', slug='manual-oem')
        product.brand = brand
        product.save(update_fields=['brand'])
        self.jc_mark.brand = None
        self.jc_mark.save(update_fields=['brand'])
        stats = self.run_import([self.product_data(price=2000)])
        self.assertEqual(stats.published, 0)
        product.refresh_from_db()
        self.assertEqual(product.brand_id, brand.pk)
        self.assertEqual(product.stock_items.get().price, calc_price(1000))

    def test_admin_allows_both_mappings_to_be_edited(self):
        self.user.is_staff = self.user.is_superuser = True
        self.user.save(update_fields=['is_staff', 'is_superuser'])
        request = RequestFactory().get('/admin/')
        request.user = self.user
        model_admin = admin.site._registry[JCMark]
        form = model_admin.get_form(request, self.jc_mark)
        self.assertTrue({'brand', 'vehicle_mark'} <= set(form.base_fields))
        self.assertNotIn('name', form.base_fields)
        self.user.is_superuser = False
        self.assertFalse(model_admin.has_change_permission(request, self.jc_mark))

    def test_import_normalizes_condition_flags_for_new_and_existing_products(self):
        self.run_import([self.product_data()])
        product = JCProduct.objects.get().product
        self.assertEqual((product.is_original, product.is_used, product.is_discounted), (True, True, False))
        product.is_original = False
        product.is_used = False
        product.is_discounted = True
        product.save(update_fields=['is_original', 'is_used', 'is_discounted'])
        self.run_import([self.product_data()])
        product.refresh_from_db()
        self.assertEqual((product.is_original, product.is_used, product.is_discounted), (True, True, False))

    def test_preview_does_not_deactivate_unseen_products(self):
        self.run_import([self.product_data(id='111'), self.product_data(id='222')])
        stats = import_japancar_seller(
            self.jc_seller.pk,
            api_client=FakeAPIClient(),
            crawler_cls=make_crawler([self.product_data(id='111'), self.product_data(id='333')]),
            max_products=1,
        )
        self.assertEqual(stats.seen, 1)
        self.assertEqual(stats.deactivated, 0)
        self.assertTrue(JCProduct.objects.get(pk=222).is_active)
        self.assertFalse(JCProduct.objects.filter(pk=333).exists())

    def test_rebinding_cannot_modify_another_sellers_product(self):
        self.run_import([self.product_data()])
        other = Seller.objects.create(owner=self.user, name='Другой', slug='other', inn='123')
        product = JCProduct.objects.get().product
        product.seller = other
        product.save(update_fields=['seller'])
        from django.core.exceptions import ValidationError

        for products in ([self.product_data(price=2000)], []):
            with self.subTest(products=products), self.assertRaises(ValidationError):
                self.run_import(products)
        self.assertEqual(product.stock_items.get().price, calc_price(1000))
        product.refresh_from_db()
        self.assertTrue(product.is_active)

    def setUp(self):
        self.media_dir = TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_dir.name)
        self.settings_override.enable()

        self.user = User.objects.create_user(
            username='jc-import',
            email='jc-import@example.com',
            phone='+79990000115',
        )
        self.seller = Seller.objects.create(
            owner=self.user,
            name='JapanCar Seller',
            slug='japancar-seller',
            inn='3234567891',
            kpp='323456788',
            ogrn='3234567890124',
        )

        country = GeoCountry.objects.create(name='Россия', iso_code='RU')
        district = GeoDistrict.objects.create(name='ДФО')
        geo_region = GeoRegion.objects.create(
            country=country,
            district=district,
            name='Приморский край',
            iso_code='RU-PRI',
        )
        city = City.objects.create(
            region=geo_region,
            name='Владивосток',
            slug='vladivostok',
            location=Point(x=131.8855, y=43.1155, srid=4326),
        )
        branch = SellerBranch.objects.create(city=city, seller=self.seller)
        self.warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='JapanCar Warehouse',
            address='Владивосток',
            location=Point(x=131.8855, y=43.1155, srid=4326),
        )

        jc_region = JCRegion.objects.create(name='Приморский край')
        jc_town = JCTown.objects.create(
            region=jc_region,
            name='Владивосток',
            location=Point(x=131.8855, y=43.1155, srid=4326),
        )
        self.jc_seller = JCSeller.objects.create(
            id=684287,
            region=jc_region,
            town=jc_town,
            warehouse=self.warehouse,
            name='JC Seller',
        )

        self.category = Category.add_root(name='Подвеска', slug='suspension')
        self.part_type = PartType.objects.create(category=self.category, name='Ступица', slug='hub')
        JCPartType.objects.create(name='ступица', part_type=self.part_type)
        self.brand = Brand.objects.create(name='NISSAN', slug='nissan', is_oem=True)
        self.jc_mark = JCMark.objects.create(name='NISSAN', name_format='Nissan', brand=self.brand)
        JCModel.objects.create(mark=self.jc_mark, name='X-TRAIL')

        unit = Unit.objects.create(name='без ед.')
        front_rear = Attribute.objects.create(
            unit=unit,
            name='Место установки (перед/зад)',
            data_type='enum',
            is_global=True,
        )
        left_right = Attribute.objects.create(
            unit=unit,
            name='Место установки (слева/справа)',
            data_type='enum',
            is_global=True,
        )
        up_down = Attribute.objects.create(
            unit=unit,
            name='Место установки (верх/низ)',
            data_type='enum',
            is_global=True,
        )
        AttributeChoice.objects.create(attribute=front_rear, value='Перед')
        AttributeChoice.objects.create(attribute=front_rear, value='Зад')
        AttributeChoice.objects.create(attribute=left_right, value='Слева')
        AttributeChoice.objects.create(attribute=left_right, value='Справа')
        AttributeChoice.objects.create(attribute=up_down, value='Верх')
        AttributeChoice.objects.create(attribute=up_down, value='Низ')

    def tearDown(self):
        self.settings_override.disable()
        self.media_dir.cleanup()

    def product_data(self, **overrides) -> dict:
        data = {
            'id': '636372283',
            'producer_code': 'YD-22',
            'name_part': 'ступица',
            'mark': 'NISSAN',
            'model': 'X-TRAIL',
            'price': 1000,
            'bodyN': 'T31',
            'engineN': 'MR20',
            'R_L': 'L',
            'note': 'Склад ул.Снеговая 18а стр.4',
            'photos_count': 1,
            'image_urls': ['https://data.jc9.ru/1.jpg'],
        }
        data.update(overrides)
        return data

    def run_import(self, products: list[dict], images: dict[str, bytes] | None = None):
        return import_japancar_seller(
            jc_seller_id=self.jc_seller.id,
            api_client=FakeAPIClient(images=images),
            crawler_cls=make_crawler(products),
        )

    def test_import_creates_catalog_product_stock_picture_and_attributes(self):
        stats = self.run_import(
            [self.product_data()],
            images={'https://data.jc9.ru/1.jpg': make_image_bytes()},
        )

        self.assertEqual(first=stats.published, second=1)
        product = Product.objects.get(sku='JC_684287_636372283')
        product.full_clean()
        self.assertEqual(product.brand_id, self.brand.pk)
        self.assertEqual(first=product.oem, second='')
        self.assertEqual(first=product.name, second='Ступица левая Nissan X-TRAIL T31 MR20')
        self.assertTrue(product.is_original)

        stock = ProductStock.objects.get(product=product, warehouse=self.warehouse)
        self.assertEqual(first=stock.qty, second=1)
        self.assertEqual(first=stock.wholesale_price, second=1000)
        self.assertEqual(first=stock.price, second=1400)
        self.assertEqual(first=product.pictures.count(), second=1)

        value = ProductAttributeValue.objects.get(product=product, attribute__name='Место установки (слева/справа)')
        self.assertEqual(first=value.value_choice.value, second='Слева')

    def test_import_uses_vehicle_catalog_names_for_product_name(self):
        vehicle_mark = Mark.objects.create(name='Toyota', slug='toyota')
        vehicle_model = Model.objects.create(mark=vehicle_mark, name='Corolla Axio', slug='corolla-axio')
        brand = Brand.objects.create(name='TOYOTA', slug='toyota', is_oem=True)
        jc_mark = JCMark.objects.create(name='TOYOTA', name_format='TOYOTA', vehicle_mark=vehicle_mark, brand=brand)
        JCModel.objects.create(mark=jc_mark, name='COROLLA AXIO', vehicle_model=vehicle_model)

        stats = self.run_import(
            [
                self.product_data(
                    id='636372284',
                    mark='TOYOTA',
                    model='COROLLA AXIO',
                    bodyN='NZE141',
                    engineN='1NZ',
                ),
            ],
            images={'https://data.jc9.ru/1.jpg': make_image_bytes()},
        )

        self.assertEqual(first=stats.published, second=1)
        product = Product.objects.get(sku='JC_684287_636372284')
        self.assertEqual(first=product.name, second='Ступица левая Toyota Corolla Axio NZE141 1NZ')

    def test_import_updates_existing_product_name_when_vehicle_links_appear(self):
        self.run_import(
            [self.product_data()],
            images={'https://data.jc9.ru/1.jpg': make_image_bytes('red')},
        )
        product = Product.objects.get(sku='JC_684287_636372283')
        self.assertEqual(first=product.name, second='Ступица левая Nissan X-TRAIL T31 MR20')

        vehicle_mark = Mark.objects.create(name='Nissan', slug='nissan')
        vehicle_model = Model.objects.create(mark=vehicle_mark, name='X-Trail', slug='x-trail')
        self.jc_mark.vehicle_mark = vehicle_mark
        self.jc_mark.save(update_fields=['vehicle_mark'])
        jc_model = JCModel.objects.get(mark=self.jc_mark, name='X-TRAIL')
        jc_model.vehicle_model = vehicle_model
        jc_model.save(update_fields=['vehicle_model'])

        stats = self.run_import([self.product_data()])

        self.assertEqual(first=stats.published, second=1)
        product.refresh_from_db()
        self.assertEqual(first=product.name, second='Ступица левая Nissan X-Trail T31 MR20')

    def test_service_mapping_preserves_supplier_part_type_in_catalog_name(self):
        JCPartType.objects.filter(name='ступица').update(part_type_id=1)

        stats = self.run_import(
            [self.product_data()],
            images={'https://data.jc9.ru/1.jpg': make_image_bytes()},
        )

        self.assertEqual(stats.published, 1)
        product = Product.objects.get(sku='JC_684287_636372283')
        self.assertEqual(product.part_type_id, 1)
        self.assertEqual(product.name, 'Ступица левая Nissan X-TRAIL T31 MR20')

    def test_import_publishes_without_watermark_free_photos(self):
        stats = self.run_import([self.product_data(image_urls=[], photos_count=0)])

        self.assertEqual(stats.raw_saved, 1)
        self.assertEqual(stats.published, 1)
        product = Product.objects.get(sku='JC_684287_636372283')
        self.assertFalse(product.pictures.exists())

        self.run_import(
            [self.product_data()],
            images={'https://data.jc9.ru/1.jpg': make_image_bytes()},
        )
        self.assertTrue(product.pictures.exists())

    def test_import_reloads_pictures_when_photo_count_changes(self):
        self.run_import(
            [self.product_data()],
            images={'https://data.jc9.ru/1.jpg': make_image_bytes('red')},
        )
        product = Product.objects.get(sku='JC_684287_636372283')
        old_picture_ids = set(product.pictures.values_list('id', flat=True))

        stats = self.run_import(
            [
                self.product_data(
                    photos_count=2,
                    image_urls=['https://data.jc9.ru/1.jpg', 'https://data.jc9.ru/2.jpg'],
                ),
            ],
            images={
                'https://data.jc9.ru/1.jpg': make_image_bytes('red'),
                'https://data.jc9.ru/2.jpg': make_image_bytes('blue'),
            },
        )

        self.assertEqual(first=stats.published, second=1)
        product.refresh_from_db()
        new_picture_ids = set(product.pictures.values_list('id', flat=True))
        self.assertEqual(first=product.pictures.count(), second=2)
        self.assertFalse(old_picture_ids & new_picture_ids)

    def test_import_keeps_old_pictures_when_new_download_fails(self):
        self.run_import(
            [self.product_data()],
            images={'https://data.jc9.ru/1.jpg': make_image_bytes('red')},
        )
        product = Product.objects.get(sku='JC_684287_636372283')
        old_picture_ids = set(product.pictures.values_list('id', flat=True))

        stats = self.run_import(
            [
                self.product_data(
                    F_R='F',
                    photos_count=2,
                    image_urls=['https://data.jc9.ru/1.jpg', 'https://data.jc9.ru/missing.jpg'],
                ),
            ],
            images={'https://data.jc9.ru/1.jpg': make_image_bytes('red')},
        )

        self.assertEqual(first=stats.published, second=1)
        product.refresh_from_db()
        self.assertEqual(first=product.name, second='Ступица передняя левая Nissan X-TRAIL T31 MR20')
        self.assertEqual(set(product.pictures.values_list('id', flat=True)), old_picture_ids)

    def test_import_deactivates_missing_products_after_successful_pass(self):
        self.run_import(
            [self.product_data()],
            images={'https://data.jc9.ru/1.jpg': make_image_bytes('red')},
        )

        stats = self.run_import([])

        product = Product.objects.get(sku='JC_684287_636372283')
        stock = ProductStock.objects.get(product=product, warehouse=self.warehouse)
        jc_product = JCProduct.objects.get(id=636372283)
        self.assertEqual(first=stats.deactivated, second=1)
        self.assertFalse(product.is_active)
        self.assertFalse(stock.is_active)
        self.assertFalse(jc_product.is_active)

    def test_sync_japancar_fitments_uses_manual_vehicle_links(self):
        self.run_import(
            [self.product_data()],
            images={'https://data.jc9.ru/1.jpg': make_image_bytes('red')},
        )
        jc_product = JCProduct.objects.get(id=636372283)

        vehicle_region = Region.objects.create(code='jp', name='Japan')
        body_type = BodyType.objects.create(name='SUV')
        vehicle_mark = Mark.objects.create(name='Nissan', slug='nissan')
        vehicle_model = Model.objects.create(mark=vehicle_mark, name='X-Trail', slug='x-trail')
        generation = Generation.objects.create(model=vehicle_model, name='T31', slug='t31', number=2)
        stage = GenerationStage.objects.create(
            generation=generation,
            region=vehicle_region,
            from_year=2007,
            to_year=2013,
        )
        vehicle_body = Body.objects.create(generation=generation, body_type=body_type, code='T31', slug='t31-body')
        vehicle_engine = Engine.objects.create(code='MR20', slug='mr20')
        Modification.objects.create(stage=stage, body=vehicle_body, engine=vehicle_engine)

        jc_body = JCBody.objects.get(code='T31')
        jc_body.vehicle_body = vehicle_body
        jc_body.save(update_fields=['vehicle_body'])
        jc_engine = JCEngine.objects.get(code='MR20')
        jc_engine.vehicle_engine = vehicle_engine
        jc_engine.save(update_fields=['vehicle_engine'])

        stats = sync_japancar_fitments(jc_seller_id=self.jc_seller.id)

        self.assertEqual(first=stats.created_or_updated, second=1)
        fitment = ProductVehicleFitment.objects.get(product=jc_product.product)
        self.assertEqual(fitment.body, vehicle_body)
        self.assertEqual(fitment.engine, vehicle_engine)


class JapanCarNormalizerTests(TestCase):
    def test_calc_price(self):
        self.assertEqual(first=calc_price(1000), second=1400)

    def test_build_product_sku_uses_jc_seller_and_product_ids(self):
        self.assertEqual(build_product_sku(jc_seller_id=684287, product_id=636372283), second='JC_684287_636372283')

    def test_build_product_name_uses_readable_installation_and_codes(self):
        name = build_product_name(
            part_type_name='ступица',
            mark_name='Nissan',
            model_name='X-Trail',
            data={
                'mark': 'NISSAN',
                'model': 'X-TRAIL',
                'bodyN': 'T31, T31',
                'engineN': 'mr20; mr20',
                'F_R': 'F',
                'R_L': 'L',
                'modelN': 'abc, def',
            },
        )

        self.assertEqual(first=name, second='Ступица передняя левая Nissan X-Trail T31 MR20 ABC DEF')

    def test_iter_installation_attributes_maps_sides(self):
        values = list(iter_installation_attributes({'F_R': 'F', 'R_L': 'R', 'U_D': 'D'}))

        self.assertEqual(
            first=[(item.attribute_name, item.choice_value) for item in values],
            second=[
                ('Место установки (перед/зад)', 'Перед'),
                ('Место установки (слева/справа)', 'Справа'),
                ('Место установки (верх/низ)', 'Низ'),
            ],
        )


class JapanCarVehicleModelLinkTests(TestCase):
    def test_sync_japancar_vehicle_models_by_name_links_only_exact_names_under_linked_marks(self):
        vehicle_mark = Mark.objects.create(name='Toyota', slug='toyota')
        corolla_axio = Model.objects.create(mark=vehicle_mark, name='Corolla Axio', slug='corolla-axio')
        Model.objects.create(mark=vehicle_mark, name='Aqua', slug='aqua')

        jc_mark = JCMark.objects.create(name='TOYOTA', name_format='Toyota', vehicle_mark=vehicle_mark)
        linked_jc_model = JCModel.objects.create(mark=jc_mark, name='COROLLA AXIO')
        missing_jc_model = JCModel.objects.create(mark=jc_mark, name='PRIUS')

        unlinked_jc_mark = JCMark.objects.create(name='NISSAN', name_format='Nissan')
        unlinked_jc_model = JCModel.objects.create(mark=unlinked_jc_mark, name='AQUA')

        stats = sync_japancar_vehicle_models_by_name()

        self.assertEqual(first=stats.processed, second=2)
        self.assertEqual(first=stats.linked, second=1)
        self.assertEqual(first=stats.not_found, second=1)
        self.assertEqual(first=stats.ambiguous, second=0)

        linked_jc_model.refresh_from_db()
        missing_jc_model.refresh_from_db()
        unlinked_jc_model.refresh_from_db()
        self.assertEqual(first=linked_jc_model.vehicle_model, second=corolla_axio)
        self.assertIsNone(missing_jc_model.vehicle_model_id)
        self.assertIsNone(unlinked_jc_model.vehicle_model_id)
