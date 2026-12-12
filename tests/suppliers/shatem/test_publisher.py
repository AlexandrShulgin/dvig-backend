from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.test import TestCase, RequestFactory, override_settings
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.contrib.admin import site
from django.core.exceptions import ValidationError, PermissionDenied
from django.contrib.gis.geos import Point

from PIL import Image
from httpx import Client, Response, MockTransport

from seller.models import Seller, Warehouse
from catalog.models import Brand, Picture, Product, PartType, ProductStock
from suppliers.shatem.etl import ShateMPriceETL, ShateMCatalogPublishETL
from suppliers.shatem.admin import SMProductAdmin
from suppliers.shatem.images import copy_catalog_pictures
from suppliers.shatem.models import SMBrand, SMPrice, SMProduct, SMWarehouse
from tests.helpers.warehouse import warehouse_test_city
from suppliers.shatem.publisher import publish_products, sync_catalog_stocks


class ShateMPublicationTests(TestCase):
    def test_existing_catalog_link_is_not_written_again(self):
        publish_products()
        with patch('suppliers.shatem.publisher.publish_product') as publish:
            self.assertEqual(publish_products()['published'], 1)
        publish.assert_not_called()

    def test_admin_pages_render_with_publication_action(self):
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save()
        self.client.force_login(self.owner)
        for name, args in [
            ('admin:shatem_smproduct_changelist', ()),
            ('admin:shatem_smproduct_change', (self.source.pk,)),
        ]:
            response = self.client.get(reverse(name, args=args), secure=True)
            self.assertEqual(response.status_code, 200)
        self.assertContains(
            self.client.get(reverse('admin:shatem_smproduct_changelist'), secure=True),
            'Опубликовать выбранные в каталог',
        )

    def test_relink_deactivates_previous_offer_and_preserves_its_reservation(self):
        publish_products()
        self.source.refresh_from_db()
        previous_id = self.source.product_id
        previous_stock = ProductStock.objects.get()
        previous_stock.reserved_qty = 1
        previous_stock.save()
        self.source.article = 'NEW-ARTICLE'
        self.source.save()
        self.assertEqual(publish_products()['created'], 1)
        self.source.refresh_from_db()
        self.assertNotEqual(previous_id, self.source.product_id)
        previous_stock.refresh_from_db()
        self.assertEqual((previous_stock.qty, previous_stock.is_active, previous_stock.reserved_qty), (0, False, 1))
        self.assertEqual(ProductStock.objects.get(product_id=self.source.product_id).qty, 3)

    def test_invalid_second_image_rolls_back_picture_rows_and_removes_first_file(self):
        publish_products()
        self.source.refresh_from_db()
        self.source.image_urls.append('https://cdn.shate-m.ru/pictures/12/123456_2.jpg')
        payload = BytesIO()
        Image.new('RGB', (8, 8), 'red').save(payload, format='JPEG')

        def response(request):
            return Response(200, content=payload.getvalue() if request.url.path.endswith('_1.jpg') else b'corrupt')

        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            with Client(transport=MockTransport(response)) as client:
                with self.assertRaises(ValidationError):
                    copy_catalog_pictures(self.source, client=client)
            self.assertFalse(Picture.objects.exists())
            self.assertFalse(any(path.is_file() for path in Path(media).rglob('*')))

    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(username='sm-publisher', phone='+79990004901')
        cls.seller = Seller.objects.create(
            pk=1, owner=cls.owner, name='DVIG', slug='dvig', inn='7707083902', kpp='770701001', ogrn='1027700142902'
        )
        cls.brand = Brand.objects.create(name='KYB', slug='kyb')
        cls.source = SMProduct.objects.create(
            brand=SMBrand.objects.create(name='KYB', brand=cls.brand),
            article='001-A',
            code='001-A',
            name='Амортизатор',
            description='Описание',
            image_urls=['https://cdn.shate-m.ru/pictures/12/123456_1.jpg'],
        )
        cls.warehouse = Warehouse.objects.create(
            city=warehouse_test_city(),
            name='Шате-М',
            warehouse_type='virtual',
            supplier_code='shatem',
            address='Екатеринбург',
            location=Point(60.6, 56.8, srid=4326),
        )
        cls.source_warehouse = SMWarehouse.objects.create(name='EKB', code='EKB', warehouse=cls.warehouse)
        cls.price = SMPrice.objects.create(
            product=cls.source,
            warehouse=cls.source_warehouse,
            price_value=100,
            currency_code='RUB',
            quantity_available=3,
        )

    def test_idempotence_preserves_content_classification_activation_and_reservations(self):
        self.assertEqual(publish_products()['created'], 1)
        product = Product.objects.get()
        self.assertEqual(product.part_type_id, 1)
        part_type = PartType.objects.create(category=product.category, name='Опора', slug='mount')
        product.name = 'Ручное название'
        product.description = 'Ручное описание'
        product.is_active = False
        product.classification_locked = True
        product.part_type = part_type
        product.save()
        stock = ProductStock.objects.get()
        stock.reserved_qty = 2
        stock.old_price = 1000
        stock.save()
        self.price.quantity_available = 5
        self.price.save()
        self.assertEqual(publish_products()['created'], 0)
        product.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual((product.name, product.description), ('Ручное название', 'Ручное описание'))
        self.assertFalse(product.is_active)
        self.assertEqual(product.part_type_id, part_type.pk)
        self.assertEqual((stock.qty, stock.reserved_qty, stock.old_price), (5, 2, 1000))
        self.assertEqual(Product.objects.count(), 1)

    def test_empty_selection_changes_nothing(self):
        publish_products()
        self.price.quantity_available = 0
        self.price.save()
        self.assertEqual(publish_products(product_ids=[])['stocks_updated'], 0)
        self.assertEqual(ProductStock.objects.get().qty, 3)

    def test_invalid_offers_are_not_published(self):
        for field, value in [
            ('currency_code', 'USD'),
            ('minimum', 2),
            ('multiplicity', 2),
            ('maximum', 1),
            ('price_value', 0),
            ('is_active', False),
        ]:
            with self.subTest(field=field):
                original = getattr(self.price, field)
                setattr(self.price, field, value)
                self.price.save()
                self.assertEqual(publish_products()['published'], 0)
                setattr(self.price, field, original)
                self.price.save()
        self.source.minimum_order_quantity = 2
        self.source.save()
        self.assertEqual(publish_products()['published'], 0)
        self.assertFalse(Product.objects.exists())

    def test_disabled_mapping_deactivates_only_shatem_stock(self):
        publish_products()
        stock = ProductStock.objects.get()
        stock.reserved_qty = 1
        stock.save()
        self.source_warehouse.is_active = False
        self.source_warehouse.save()
        sync_catalog_stocks()
        stock.refresh_from_db()
        self.assertEqual((stock.qty, stock.reserved_qty, stock.is_active), (0, 1, False))

    def test_duplicate_catalog_offer_rolls_back_without_zeroing_existing_stock(self):
        publish_products()
        self.source.refresh_from_db()
        duplicate = SMProduct.objects.create(
            brand=self.source.brand, article='OTHER', code='OTHER', name='Другой', product=self.source.product
        )
        SMPrice.objects.create(
            product=duplicate,
            warehouse=self.source_warehouse,
            price_value=200,
            currency_code='RUB',
            quantity_available=1,
        )
        with self.assertRaisesMessage(ValueError, 'Несколько предложений'):
            sync_catalog_stocks()
        self.assertEqual(ProductStock.objects.get().qty, 3)

    def test_snapshot_synchronizes_linked_stock_without_republishing(self):
        publish_products()
        from suppliers.shatem.importer import read_shatem_price
        from tests.suppliers.shatem.test_app import price_csv

        wrapper = ShateMPriceETL()
        wrapper.warehouse_id = self.source_warehouse.pk
        wrapper.flow_save_snapshot(
            read_shatem_price(BytesIO(price_csv(quantity='0', multiplicity='1')), filename='p.csv')
        )
        self.assertEqual(ProductStock.objects.get().qty, 0)

    def test_selection_leaves_other_product_stock_untouched(self):
        publish_products()
        second = SMProduct.objects.create(brand=self.source.brand, article='SECOND', code='SECOND', name='Второй')
        SMPrice.objects.create(
            product=second, warehouse=self.source_warehouse, price_value=200, currency_code='RUB', quantity_available=2
        )
        publish_products()
        self.price.quantity_available = 0
        self.price.save()
        progress = []
        publish_products(product_ids=[self.source.pk], progress_callback=lambda n, total: progress.append((n, total)))
        self.source.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(ProductStock.objects.get(product=self.source.product).qty, 0)
        self.assertEqual(ProductStock.objects.get(product=second.product).qty, 2)
        self.assertEqual(progress, [(1, 1)])

    def test_admin_action_checks_permission_and_queues_json_ids(self):
        model_admin = SMProductAdmin(SMProduct, site)
        request = RequestFactory().post('/')
        request.user = self.owner
        with self.assertRaises(PermissionDenied):
            model_admin.publish_selected_to_catalog(request, SMProduct.objects.all())
        self.assertNotIn('publish_selected_to_catalog', model_admin.get_actions(request))
        request.user.is_superuser = True
        with patch('etl.services.enqueue_registered_etl', return_value=Mock(pk=123)) as enqueue:
            response = model_admin.publish_selected_to_catalog(request, SMProduct.objects.all())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(enqueue.call_args.kwargs['parameters'], {'product_ids': [self.source.pk]})
        self.assertEqual(enqueue.call_args.kwargs['slug'], ShateMCatalogPublishETL.__name__)

    def test_images_are_converted_once_and_existing_disabled_pictures_are_preserved(self):
        publish_products()
        self.source.refresh_from_db()
        payload = BytesIO()
        Image.new('RGB', (8, 8), 'red').save(payload, format='JPEG')
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            with Client(transport=MockTransport(lambda request: Response(200, content=payload.getvalue()))) as client:
                self.assertEqual(copy_catalog_pictures(self.source, client=client), 1)
                picture = Picture.objects.get()
                with picture.image.open('rb') as image:
                    self.assertEqual(Image.open(image).format, 'WEBP')
                picture.is_active = False
                picture.save()
                self.assertEqual(copy_catalog_pictures(self.source, client=client), 0)
                self.assertEqual(Picture.objects.get().pk, picture.pk)
                self.assertFalse(Picture.objects.get().is_active)

    def test_unsafe_or_oversized_images_are_rejected_before_storage(self):
        publish_products()
        self.source.refresh_from_db()
        with override_settings(MAX_UPLOAD_IMAGE_BYTES=4):
            with Client(transport=MockTransport(lambda request: Response(200, content=b'12345'))) as client:
                with self.assertRaisesMessage(ValueError, 'Слишком большое'):
                    copy_catalog_pictures(self.source, client=client)
                self.source.image_urls = ['http://localhost/pictures/1.jpg']
                with self.assertRaisesMessage(ValueError, 'Неожиданный адрес'):
                    copy_catalog_pictures(self.source, client=client)
        self.assertFalse(Picture.objects.exists())

    def test_failed_image_download_does_not_remove_published_stock(self):
        publish_products()
        wrapper = ShateMCatalogPublishETL()
        wrapper.product_ids = [self.source.pk]
        with patch('suppliers.shatem.images.copy_catalog_pictures', side_effect=ValueError('bad image')):
            with self.assertLogs('ShateMCatalogPublishETL', level='WARNING'):
                self.assertEqual(wrapper.flow_images(None)['errors'], 1)
        self.assertEqual(ProductStock.objects.get().qty, 3)
