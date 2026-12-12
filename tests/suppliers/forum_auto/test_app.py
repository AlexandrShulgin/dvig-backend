from io import BytesIO
from base64 import b64encode
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile
from tempfile import TemporaryDirectory
from contextlib import nullcontext
from unittest.mock import Mock, patch

from django.test import TestCase, RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.contrib.admin import site
from django.core.exceptions import ValidationError, PermissionDenied
from django.contrib.gis.geos import Point
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME

from PIL import Image
from httpx import Client, Response, ReadTimeout, MockTransport
from openpyxl import Workbook

from etl.models import ETLStatus
from seller.models import Seller, Warehouse
from catalog.models import Brand, Picture, Product, Category, PartType, ProductStock
from tests.helpers.warehouse import warehouse_test_city
from suppliers.forum_auto.etl import (
    ForumAutoExcelETL,
    ForumAutoImagesETL,
    read_forum_auto_excel,
    save_forum_auto_stocks,
    save_forum_auto_products,
    ForumAutoCatalogPublishETL,
    ForumAutoAllImagesRefreshETL,
)
from suppliers.forum_auto.admin import ForumAutoProductAdmin
from suppliers.forum_auto.client import ForumAutoClient, ForumAutoAPIError
from suppliers.forum_auto.images import parse_images, ForumAutoImageError, ForumAutoImageClient, update_product_images
from suppliers.forum_auto.models import FABrand, FAStock, FAPicture, FAProduct, FAWarehouse
from suppliers.forum_auto.publisher import publish_product, publish_products, sync_catalog_stocks


class ForumAutoPublishProgressTests(SimpleTestCase):
    def test_catalog_stock_sync_prepares_and_saves_bounded_batches(self):
        rows = [
            {
                'product__product_id': index,
                'warehouse__warehouse_id': 1,
                'quantity': 3,
                'wholesale_price': Decimal(100),
            }
            for index in range(2001)
        ]
        pending = []
        sizes = []

        def make_stock(**fields):
            pending.append(fields)
            self.assertLessEqual(len(pending), 1000)
            return fields

        def save_stocks(batch):
            self.assertEqual(batch, pending)
            sizes.append(len(batch))
            pending.clear()
            return len(batch)

        with (
            patch('suppliers.forum_auto.publisher.get_catalog_warehouses'),
            patch('suppliers.forum_auto.publisher.FAStock.objects.filter') as source,
            patch('suppliers.forum_auto.publisher.ProductStock') as stock_model,
            patch('suppliers.forum_auto.publisher.transaction.atomic', return_value=nullcontext()),
            patch('suppliers.forum_auto.publisher.upsert_supplier_stocks', side_effect=save_stocks),
        ):
            source.return_value.values.return_value = rows
            stock_model.side_effect = make_stock
            stocks = stock_model.objects.filter.return_value
            candidates = stocks.exclude.return_value.order_by.return_value.filter.return_value.values_list.return_value
            candidates.__getitem__.side_effect = [
                [(index + 1, index, 1) for index in range(1000)],
                [(index + 1, index, 1) for index in range(1000, 2000)],
                [(2001, 2000, 1), (2002, 9999, 1)],
                [],
            ]
            self.assertEqual(sync_catalog_stocks.__wrapped__(logger=Mock()), 2001)
            stocks.update.assert_not_called()
            stocks.filter.assert_called_once_with(pk__in=[2002])
            stocks.filter.return_value.update.assert_called_once()
        self.assertEqual(sizes, [1000, 1000, 1])
        self.assertEqual(pending, [])

    def test_progress_is_reported_while_publisher_is_running(self):
        wrapper = ForumAutoCatalogPublishETL()
        wrapper.product_ids = None
        wrapper.current_step = Mock()

        def publish(*, product_ids, progress_callback=None, logger=None):
            self.assertIsNone(product_ids)
            self.assertTrue(callable(progress_callback))
            progress_callback(1, 4)
            wrapper.current_step.update_progress.assert_called_with(25)
            return {'published': 4}

        with patch('suppliers.forum_auto.publisher.publish_products', side_effect=publish):
            self.assertEqual(wrapper.flow_publish(None), {'published': 4})


class ForumAutoClientTests(SimpleTestCase):
    @patch('suppliers.forum_auto.client.supplier_rate_limit', return_value=nullcontext())
    def test_list_goods_sends_search_parameters_and_returns_offers(self, _rate_limit):
        def handler(request):
            self.assertEqual(request.url.path, '/v2/listgoods')
            self.assertEqual(
                dict(request.url.params),
                {
                    'login': 'login',
                    'pass': 'password',
                    'art': 'OC 47',
                    'cross': '1',
                    'br': 'KNECHT',
                    'gid': '143431W20',
                },
            )
            return Response(200, json=[{'gid': '143431W20', 'brand': 'KNECHT', 'art': 'OC47'}])

        client = ForumAutoClient(
            login='login',
            password='password',
            client=Client(transport=MockTransport(handler)),
        )

        self.assertEqual(
            client.list_goods('OC 47', cross=True, brand='KNECHT', goods_id='143431W20'),
            [{'gid': '143431W20', 'brand': 'KNECHT', 'art': 'OC47'}],
        )

    @patch('suppliers.forum_auto.client.supplier_rate_limit', return_value=nullcontext())
    def test_list_goods_raises_documented_api_fault(self, _rate_limit):
        client = ForumAutoClient(
            login='login',
            password='password',
            client=Client(
                transport=MockTransport(
                    lambda _request: Response(
                        200,
                        json={'FaultCode': 5, 'FaultString': 'Превышен лимит', 'Detail': 'Повторите позже'},
                    )
                )
            ),
        )

        with self.assertRaisesMessage(ForumAutoAPIError, 'ForumAuto API error 5: Превышен лимит: Повторите позже'):
            client.list_goods('OC47')


def make_excel(rows: list[list]) -> BytesIO:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'PRICE'
    sheet.append(['Прайс-лист ForumAuto'])
    sheet.append(['Служебная строка'])
    sheet.append(
        [
            'ГРУППА',
            '№ ПРОИЗВ.',
            'НАИМЕНОВАНИЕ',
            'МОДЕЛЬ',
            'ЦЕНА, РУБ',
            'НАЛичие',
            'КРАТНОСТЬ',
            'КОД',
            'Возможность возврата',
        ]
    )
    for row in rows:
        sheet.append(row)
    result = BytesIO()
    workbook.save(result)
    result.seek(0)
    return result


class ForumAutoExcelArchiveTests(SimpleTestCase):
    def test_reads_zip_from_path_and_private_storage(self):
        excel = make_excel([['JIKIU', 'A1', 'Опора', '', 100, 2, 1, 123, 'ДА']])
        with TemporaryDirectory() as directory:
            archive_path = Path(directory) / 'FORUM_AUTO_PRICE_EKT.ZIP'
            with ZipFile(archive_path, 'w') as archive:
                archive.writestr('prices/price.XLSX', excel.getvalue())
                archive.writestr('readme.txt', 'price')
            expected = read_forum_auto_excel(excel)
            self.assertEqual(read_forum_auto_excel(str(archive_path)), expected)
            wrapper = ForumAutoExcelETL()
            wrapper.file_storage_name = 'etl/mail-imports/price.zip'
            with archive_path.open('rb') as file, patch('suppliers.forum_auto.etl.storages') as storages:
                storages['private'].open.return_value = file
                self.assertEqual(wrapper.flow_load_excel(None), expected)

    def test_rejects_ambiguous_empty_and_corrupt_zip(self):
        for filenames in ([], ['one.xlsx', 'two.xlsx']):
            with self.subTest(filenames=filenames):
                source = BytesIO()
                with ZipFile(source, 'w') as archive:
                    for filename in filenames:
                        archive.writestr(filename, b'')
                source.seek(0)
                with self.assertRaisesMessage(ValueError, 'в ZIP должен быть ровно один Excel-файл'):
                    read_forum_auto_excel(source, filename='price.zip')
        with self.assertRaisesMessage(ValueError, 'повреждённый ZIP-файл'):
            read_forum_auto_excel(BytesIO(b'broken'), filename='price.zip')


class ForumAutoExcelTests(TestCase):
    def setUp(self):
        self.warehouse = FAWarehouse.objects.create(name='Екатеринбург')

    def test_reads_source_format_and_decimal_price(self):
        items = read_forum_auto_excel(make_excel([['JIKIU', 'ME28073', '', None, 0.9, '2', 1, 26556383, 'НЕТ']]))

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['price'].as_tuple().exponent, -2)
        self.assertEqual(items[0]['name'], '')
        self.assertEqual(items[0]['applicability'], '')
        self.assertFalse(items[0]['is_returnable'])

    def test_reimport_updates_product_and_stock_without_losing_mapping_fields(self):
        first = [
            {
                'external_id': 26556383,
                'brand': 'JIKIU',
                'article': 'ME28073',
                'name': 'Опора двигателя',
                'applicability': 'HONDA CIVIC',
                'price': 100,
                'quantity': 2,
                'minimum_order_quantity': 1,
                'is_returnable': True,
            }
        ]
        save_forum_auto_products(first)
        save_forum_auto_stocks(first, self.warehouse.id)

        product = FAProduct.objects.get(external_id=26556383)
        category = Category.add_root(name='Запчасти', slug='parts')
        part_type = PartType.objects.create(category=category, name='Опора', slug='mount')
        product.part_type = part_type
        product.save(update_fields=['part_type'])

        second = [
            {
                **first[0],
                'name': 'Новая опора',
                'applicability': 'HONDA CIVIC FD',
                'price': 120.5,
                'quantity': 5,
                'minimum_order_quantity': 2,
                'is_returnable': False,
            }
        ]
        save_forum_auto_products(second)
        save_forum_auto_stocks(second, self.warehouse.id)

        product.refresh_from_db()
        stock = FAStock.objects.get(product=product, warehouse=self.warehouse)
        self.assertEqual(FAProduct.objects.count(), 1)
        self.assertEqual(product.name, 'Новая опора')
        self.assertEqual(product.applicability, 'HONDA CIVIC FD')
        self.assertEqual(product.minimum_order_quantity, 2)
        self.assertFalse(product.is_returnable)
        self.assertEqual(product.part_type, part_type)
        self.assertEqual(stock.wholesale_price, Decimal('120.50'))
        self.assertEqual(stock.quantity, 5)

    def test_zeroes_stock_missing_from_complete_file_for_selected_warehouse(self):
        items = [
            {
                'external_id': 1,
                'brand': 'BRAND',
                'article': 'A1',
                'name': 'Первый',
                'applicability': '',
                'price': 100,
                'quantity': 3,
                'minimum_order_quantity': 1,
                'is_returnable': True,
            },
            {
                'external_id': 2,
                'brand': 'BRAND',
                'article': 'A2',
                'name': 'Второй',
                'applicability': '',
                'price': 200,
                'quantity': 4,
                'minimum_order_quantity': 1,
                'is_returnable': True,
            },
        ]
        save_forum_auto_products(items)
        save_forum_auto_stocks(items, self.warehouse.id)
        other_warehouse = FAWarehouse.objects.create(name='Другой склад')
        save_forum_auto_stocks(items, other_warehouse.id)

        save_forum_auto_products(items[:1])
        stats = save_forum_auto_stocks(items[:1], self.warehouse.id)

        missing_stock = FAStock.objects.get(product__external_id=2, warehouse=self.warehouse)
        other_stock = FAStock.objects.get(product__external_id=2, warehouse=other_warehouse)
        self.assertEqual(stats['zeroed'], 1)
        self.assertEqual(missing_stock.quantity, 0)
        self.assertEqual(other_stock.quantity, 4)

    def test_rejects_duplicate_codes_before_saving(self):
        row = ['JIKIU', 'ME28073', 'Опора', 'HONDA', 100, '1', 1, 26556383, 'ДА']

        with self.assertRaisesRegex(ValueError, 'повторяется'):
            read_forum_auto_excel(make_excel([row, row]))

    def test_rejects_empty_complete_file(self):
        with self.assertRaisesRegex(ValueError, 'не содержит товаров'):
            read_forum_auto_excel(make_excel([]))

    def test_preserves_numeric_articles_and_na_strings(self):
        for article in ('00123', 'NA', 'NULL'):
            with self.subTest(article=article):
                items = read_forum_auto_excel(make_excel([['NA', article, 'Опора', '', 1, 1, 1, 1, 'ДА']]))
                self.assertEqual(items[0]['article'], article)
                self.assertEqual(items[0]['brand'], 'NA')

    def test_empty_snapshot_does_not_zero_stocks(self):
        with self.assertRaisesRegex(ValueError, 'Пустой снимок'):
            save_forum_auto_stocks([], self.warehouse.pk)

    def test_invalid_values_fail_before_database_writes(self):
        row = ['JIKIU', 'ME28073', 'Опора', '', 100, 1, 1, 26556383, 'ДА']
        for index, value in ((1, 'A' * 65), (4, 100000000), (5, -1), (6, 0), (7, 2**63)):
            bad_row = row.copy()
            bad_row[index] = value
            with self.subTest(index=index), self.assertRaises(ValueError):
                read_forum_auto_excel(make_excel([bad_row]))

    def test_snapshot_rolls_back_products_when_stock_save_fails(self):
        items = read_forum_auto_excel(make_excel([['JIKIU', 'A1', 'Опора', '', 100, 1, 1, 1, 'ДА']]))
        wrapper = ForumAutoExcelETL()
        wrapper.warehouse_id = self.warehouse.pk
        with patch('suppliers.forum_auto.etl.save_forum_auto_stocks', side_effect=ValueError('Failure')):
            with self.assertRaises(ValueError):
                wrapper.flow_save_snapshot(items)
        self.assertFalse(FAProduct.objects.exists())
        self.assertFalse(FABrand.objects.exists())

    def test_excel_etl_publishes_products_from_current_file(self):
        items = read_forum_auto_excel(make_excel([['JIKIU', 'A1', 'Опора', '', 100, 1, 1, 1, 'ДА']]))
        wrapper = ForumAutoExcelETL()
        wrapper.warehouse_id = self.warehouse.pk
        stats = wrapper.flow_save_snapshot(items)

        with patch('suppliers.forum_auto.publisher.publish_products', return_value={'published': 1}) as publish:
            result = wrapper.flow_sync_catalog(stats)

        publish.assert_called_once()
        self.assertEqual(publish.call_args.kwargs['product_ids'], wrapper.product_ids)
        self.assertTrue(callable(publish.call_args.kwargs['progress_callback']))
        self.assertEqual(result['catalog_published'], 1)

    def test_excel_etl_tracks_new_products_for_images_before_publication(self):
        existing = read_forum_auto_excel(make_excel([['JIKIU', 'A1', 'Опора', '', 100, 1, 1, 1, 'ДА']]))
        save_forum_auto_products(existing)
        items = read_forum_auto_excel(
            make_excel(
                [
                    ['JIKIU', 'A1', 'Опора', '', 100, 1, 1, 1, 'ДА'],
                    ['JIKIU', 'A2', 'Шарнир', '', 200, 1, 1, 2, 'ДА'],
                ]
            )
        )
        wrapper = ForumAutoExcelETL()
        wrapper.warehouse_id = self.warehouse.pk

        wrapper.flow_save_snapshot(items)

        new_product = FAProduct.objects.get(external_id=2)
        self.assertEqual(wrapper.new_product_ids, [new_product.id])
        self.assertEqual([flow._flow_step for flow in wrapper.flows], [1, 2, 3, 4])

        loaded_product_ids = []

        def load_images(instance, items):
            loaded_product_ids.extend(instance.product_ids)
            return {'checked': 1, 'pictures': 1, 'errors': 0}

        with patch('suppliers.forum_auto.etl.ForumAutoImagesETL.flow_images', side_effect=load_images):
            result = wrapper.flow_load_new_product_images({})

        self.assertEqual(loaded_product_ids, [new_product.id])
        self.assertEqual(result['images_pictures'], 1)
        self.assertEqual(set(wrapper.product_ids), set(FAProduct.objects.values_list('id', flat=True)))

    def test_excel_etl_keeps_lock_for_large_import(self):
        self.assertEqual(ForumAutoExcelETL.concurrency_timeout, 60 * 60 * 48)


def image_bytes():
    file = BytesIO()
    Image.new('RGB', (20, 20), 'white').save(file, format='JPEG')
    return file.getvalue()


class ForumAutoImageTests(SimpleTestCase):
    def test_forced_refresh_etl_enables_refresh_without_parameters(self):
        wrapper = ForumAutoAllImagesRefreshETL()

        with patch.object(wrapper, 'run', return_value={}) as run:
            wrapper.start()

        run.assert_called_once_with()
        self.assertTrue(wrapper.refresh)
        self.assertIsNone(wrapper.product_ids)
        self.assertEqual(wrapper.input_parameters, ())

    def test_constance_does_not_log_credentials(self):
        from core.signals import constance_updated

        with patch('core.signals.logger') as logger, patch('core.signals.send_to_log') as send:
            constance_updated('config', 'FORUM_AUTO_PASSWORD', 'old-secret', 'new-secret')
        for text in (logger.info.call_args.args[0], send.call_args.args[0]):
            self.assertIn('FORUM_AUTO_PASSWORD', text)
            self.assertNotIn('old-secret', text)
            self.assertNotIn('new-secret', text)

    def test_reads_original_not_thumbnail_and_deduplicates(self):
        content = image_bytes()
        url = 'data:image/jpg;base64,' + b64encode(content).decode()
        html = f'<a href="{url}"><img src="invalid-thumbnail"></a>' * 2
        self.assertEqual(parse_images(html), [content])

    def test_only_explicit_no_photo_response_is_empty(self):
        self.assertEqual(parse_images('Дополнительная информация по данному товару пока отсутствует.'), [])
        for html in ('', '<html>Error 500</html>', '<input name=password>', '<a href="data:image/jpg;base64,bad">'):
            with self.subTest(html=html), self.assertRaises(ForumAutoImageError):
                parse_images(html)


@override_settings(
    STORAGES={
        'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    }
)
class ForumAutoPublicationTests(TestCase):
    def test_repricing_retains_only_valid_discounts_without_changing_reservations(self):
        from suppliers.pricing import calc_price

        publish_products()
        stock = ProductStock.objects.get()
        for cost in [100, 800, 900]:
            with self.subTest(cost=cost):
                stock.old_price = 1000
                stock.reserved_qty = 2
                stock.save()
                self.stock.wholesale_price = Decimal(cost)
                self.stock.save()
                sync_catalog_stocks()
                stock.refresh_from_db()
                retail = calc_price(cost).price
                self.assertEqual(stock.old_price, 1000 if retail < 1000 else None)
                self.assertEqual((stock.qty, stock.reserved_qty), (3, 2))

    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(username='fa-publisher', phone='+79990004009')
        cls.seller = Seller.objects.create(
            pk=1, owner=cls.owner, name='DVIG', slug='dvig', inn='7707083902', kpp='770701001', ogrn='1027700142902'
        )
        cls.category = Category.add_root(name='Запчасти', slug='parts')
        cls.part_type = PartType.objects.create(category=cls.category, name='Опора', slug='mount')
        cls.brand = Brand.objects.create(name='JIKIU', slug='jikiu')
        cls.source = FAProduct.objects.create(
            brand=FABrand.objects.create(name='JIKIU', brand=cls.brand),
            external_id=26556383,
            name='Опора двигателя',
            article='ME-28073',
            part_type=cls.part_type,
            images_checked_at=timezone.now(),
        )
        cls.warehouse = Warehouse.objects.create(
            city=warehouse_test_city(),
            name='ForumAuto EKB',
            warehouse_type='virtual',
            supplier_code='forum_auto',
            address='Екатеринбург',
            location=Point(60.6, 56.8, srid=4326),
        )
        cls.source_warehouse = FAWarehouse.objects.create(name='EKB', warehouse=cls.warehouse)
        cls.stock = FAStock.objects.create(
            product=cls.source, warehouse=cls.source_warehouse, quantity=3, wholesale_price=Decimal('120.50')
        )

    def test_publication_is_idempotent_and_stock_sync_preserves_reservations(self):
        self.assertEqual(publish_products()['created'], 1)
        self.assertEqual(publish_products()['created'], 0)
        self.assertEqual(Product.objects.count(), 1)
        stock = ProductStock.objects.get()
        stock.reserved_qty = 1
        stock.save(update_fields=['reserved_qty'])
        self.stock.quantity = 5
        self.stock.wholesale_price = Decimal(100)
        self.stock.save()
        sync_catalog_stocks(warehouse_ids=[self.warehouse.pk])
        stock.refresh_from_db()
        self.assertEqual((stock.qty, stock.reserved_qty, stock.wholesale_price), (5, 1, 100))
        self.assertGreater(stock.price, stock.wholesale_price)
        self.stock.quantity = 0
        self.stock.save()
        sync_catalog_stocks()
        stock.refresh_from_db()
        self.assertEqual(stock.qty, 0)
        self.assertFalse(stock.is_active)

    def test_reimport_skips_unchanged_catalog_link_and_reports_progress(self):
        publish_products()
        progress = []

        with patch('suppliers.forum_auto.publisher.publish_product', wraps=publish_product) as publish:
            stats = publish_products(progress_callback=lambda processed, total: progress.append((processed, total)))

        publish.assert_not_called()
        self.assertEqual(progress[-1], (1, 1))
        self.assertEqual(stats['published'], 1)

    def test_snapshot_updates_catalog_before_publication_including_missing_products(self):
        publish_products()
        catalog_stock = ProductStock.objects.get()
        catalog_stock.reserved_qty = 1
        catalog_stock.save(update_fields=['reserved_qty'])
        wrapper = ForumAutoExcelETL()
        wrapper.warehouse_id = self.source_warehouse.pk
        for article, external_id, quantity in (
            (self.source.article, self.source.external_id, 5),
            (self.source.article, self.source.external_id, 0),
            ('OTHER', 2, 1),
        ):
            with self.subTest(quantity=quantity, external_id=external_id):
                items = read_forum_auto_excel(
                    make_excel([['JIKIU', article, 'Опора', '', 714.40, quantity, 1, external_id, 'ДА']])
                )
                wrapper.flow_save_snapshot(items)
                catalog_stock.refresh_from_db()
                expected_qty = quantity if external_id == self.source.external_id else 0
                self.assertEqual(catalog_stock.qty, expected_qty)
                self.assertEqual(catalog_stock.is_active, expected_qty > 0)
                self.assertEqual(catalog_stock.reserved_qty, 1)
                if expected_qty:
                    self.assertEqual(catalog_stock.wholesale_price, 714)

    def test_unmapped_and_explicit_empty_selection_are_not_published(self):
        self.assertEqual(publish_products(product_ids=[])['published'], 0)
        self.source.part_type = None
        self.source.save()
        self.assertEqual(publish_products()['published'], 0)
        self.assertFalse(Product.objects.exists())

    def test_publication_does_not_wait_for_photo_check(self):
        self.source.images_checked_at = None
        self.source.save()
        publish_products()
        self.assertEqual(Product.objects.count(), 1)

    def test_universal_applicability_is_not_added_to_catalog_name(self):
        self.source.applicability = 'Universal'
        self.source.save(update_fields=['applicability'])

        publish_products()

        product = Product.objects.get()
        self.assertEqual((product.name, product.description), ('Опора двигателя', 'Universal'))

    def test_ambiguous_warehouse_mapping_disables_stock_and_logs_warning(self):
        publish_products()
        another = FAWarehouse.objects.create(name='Duplicate mapping', warehouse=self.warehouse)
        duplicate = FAStock.objects.create(product=self.source, warehouse=another, quantity=4, wholesale_price=100)
        wrapper = ForumAutoCatalogPublishETL(raise_errors=False)
        wrapper.start()
        wrapper.current_step.refresh_from_db()
        log = wrapper.current_step.log
        self.assertIn('WARNING | Несколько предложений', log)
        self.assertIn('Конфликтующих пар: 1', log)
        self.assertIn(f'Warehouse #{self.warehouse.pk}', log)
        self.assertIn(f'FAStock #{duplicate.pk}', log)
        self.assertIn(f'FAProduct #{self.source.pk}', log)
        self.assertIn(f'external_id={self.source.external_id}', log)
        self.assertIn(f'FAWarehouse #{another.pk}', log)
        self.assertIn('количество=4, опт=100.00', log)
        self.assertEqual(wrapper.current_step.status, ETLStatus.SUCCESS)
        stock = ProductStock.objects.get()
        self.assertEqual(stock.qty, 0)
        self.assertFalse(stock.is_active)
        duplicate.is_active = False
        duplicate.save(update_fields=['is_active'])
        sync_catalog_stocks()
        stock.refresh_from_db()
        self.assertEqual(stock.qty, 3)
        self.assertTrue(stock.is_active)

    def test_article_conflict_only_disables_affected_supplier_warehouse(self):
        publish_products()
        self.source.refresh_from_db()
        product = self.source.product
        catalog_stock = ProductStock.objects.get()
        catalog_stock.reserved_qty = 1
        catalog_stock.save(update_fields=['reserved_qty'])
        duplicate = FAProduct.objects.create(
            external_id=999,
            name=self.source.name,
            article='ME28073',
            brand=self.source.brand,
            part_type=self.part_type,
            product=product,
        )
        FAStock.objects.create(product=duplicate, warehouse=self.source_warehouse, quantity=36, wholesale_price=678)
        other = Warehouse.objects.create(
            city=warehouse_test_city(),
            name='ForumAuto other',
            warehouse_type='virtual',
            supplier_code='forum_auto',
            address='Другой склад',
            location=Point(60.6, 56.8),
        )
        source_warehouse = FAWarehouse.objects.create(name='Other', warehouse=other)
        FAStock.objects.create(product=self.source, warehouse=source_warehouse, quantity=9, wholesale_price=200)
        rossko = Warehouse.objects.create(
            city=warehouse_test_city(),
            name='Rossko',
            warehouse_type='virtual',
            supplier_code='rossko',
            address='Rossko',
            location=Point(60.6, 56.8),
        )
        other_supplier_stock = ProductStock.objects.create(
            product=product,
            warehouse=rossko,
            qty=11,
            price=150,
            wholesale_price=100,
        )
        wrapper = ForumAutoExcelETL()
        wrapper.product_ids = [self.source.pk, duplicate.pk]
        wrapper.logger = Mock()
        wrapper.flow_sync_catalog({})
        wrapper.logger.warning.assert_called_once()
        catalog_stock.refresh_from_db()
        self.assertEqual((catalog_stock.qty, catalog_stock.reserved_qty, catalog_stock.is_active), (0, 1, False))
        self.assertFalse(ProductStock.objects.available().filter(pk=catalog_stock.pk).exists())
        self.assertEqual(ProductStock.objects.get(product=product, warehouse=other).qty, 9)
        other_supplier_stock.refresh_from_db()
        self.assertEqual(other_supplier_stock.qty, 11)

    def test_warehouse_mapping_rejects_another_supplier(self):
        self.warehouse.supplier_code = 'rossko'
        self.warehouse.save()
        with self.assertRaises(ValidationError):
            self.source_warehouse.clean()

    def test_does_not_touch_other_suppliers_stocks_or_manual_product_data(self):
        publish_products()
        product = Product.objects.get()
        product.name = 'Ручное название'
        product.save()
        other = Warehouse.objects.create(
            city=warehouse_test_city(),
            name='Rossko',
            warehouse_type='virtual',
            supplier_code='rossko',
            address='Екатеринбург',
            location=Point(60.6, 56.8, srid=4326),
        )
        stock = ProductStock.objects.create(product=product, warehouse=other, qty=12, price=150, wholesale_price=100)
        publish_products()
        product.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual(product.name, 'Ручное название')
        self.assertEqual(stock.qty, 12)

    def test_photos_are_cached_and_preserved_on_failure_or_no_photo(self):
        publish_products()
        self.source.refresh_from_db()
        manual = Picture(product=self.source.product, source='rossko')
        manual.image.save('manual.jpg', BytesIO(image_bytes()))
        client = Mock()
        client.download.return_value = [image_bytes()]
        update_product_images(self.source, client)
        self.assertEqual(self.source.pictures.count(), 1)
        with self.source.pictures.get().image.open('rb') as file, Image.open(file) as image:
            self.assertEqual(image.format, 'WEBP')
        self.assertEqual(self.source.product.pictures.count(), 2)
        update_product_images(self.source, client)
        self.assertEqual(self.source.product.pictures.count(), 2)
        client.download.return_value = []
        update_product_images(self.source, client)
        self.assertEqual(self.source.pictures.count(), 1)
        client.download.side_effect = ForumAutoImageError('Login failed')
        with self.assertRaises(ForumAutoImageError):
            update_product_images(self.source, client)
        self.assertEqual(self.source.product.pictures.count(), 2)

    def test_image_etl_silently_skips_timed_out_product(self):
        wrapper = ForumAutoImagesETL()
        wrapper.product_ids = [self.source.pk]
        wrapper.refresh = True
        wrapper.logger = Mock()

        with (
            patch('suppliers.forum_auto.images.ForumAutoImageClient'),
            patch('suppliers.forum_auto.images.update_product_images', side_effect=ReadTimeout('timed out')),
            patch('suppliers.forum_auto.etl.sleep'),
        ):
            stats = wrapper.flow_images(None)

        self.assertEqual(stats, {'checked': 1, 'pictures': 0, 'errors': 0, 'timeouts': 1})
        wrapper.logger.warning.assert_not_called()

    @patch('suppliers.forum_auto.images.config', Mock(FORUM_AUTO_LOGIN='user', FORUM_AUTO_PASSWORD='secret'))
    def test_login_and_expired_session_retry_without_external_redirect(self):
        cards = 0
        logins = 0

        def handle(request):
            nonlocal cards, logins
            if request.url.path == '/':
                return Response(200, text='<input name="csrf_token" value="token">')
            if request.method == 'POST':
                logins += 1
                self.assertIn(b'csrf_token=token', request.content)
                self.assertIn(b'check=stopSpam', request.content)
                return Response(200, text='Logged in')
            cards += 1
            text = '' if cards == 1 else 'Дополнительная информация по данному товару пока отсутствует.'
            return Response(200, content=text.encode('windows-1251'))

        with patch('suppliers.forum_auto.images.Client', return_value=Client(transport=MockTransport(handle))):
            with ForumAutoImageClient() as client:
                self.assertEqual(client.download(26556383), [])
        self.assertEqual(logins, 2)

    def test_redirect_cannot_leak_credentials(self):
        def handle(request):
            return Response(302, headers={'location': 'https://evil.example/login'})

        with patch('suppliers.forum_auto.images.Client', return_value=Client(transport=MockTransport(handle))):
            with ForumAutoImageClient() as client, self.assertRaises(ForumAutoImageError):
                client.request('POST', '/shop/index.html', data={'password': 'secret'})

    def test_admin_checks_permissions_on_server(self):
        request = RequestFactory().post('/')
        request.user = self.owner
        model_admin = ForumAutoProductAdmin(FAProduct, site)
        self.assertFalse(model_admin.has_change_permission(request))
        with self.assertRaises(PermissionDenied):
            model_admin.assign_part_type(request, FAProduct.objects.all())
        with self.assertRaises(PermissionDenied):
            model_admin.publish_selected_to_catalog(request, FAProduct.objects.all())

    def test_admin_renders_forum_auto_and_photo_inline(self):
        from django.urls import reverse

        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save()
        self.client.force_login(self.owner)
        for name, args in (
            ('admin:index', ()),
            ('admin:forum_auto_faproduct_changelist', ()),
            ('admin:forum_auto_faproduct_change', (self.source.pk,)),
            ('admin:constance_config_changelist', ()),
        ):
            with self.subTest(page=name):
                response = self.client.get(reverse(name, args=args), secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'ForumAuto')

    def test_admin_shows_and_filters_sortable_photo_count(self):
        product_without_photos = FAProduct.objects.create(
            brand=self.source.brand,
            external_id=26556384,
            name='Товар без фото',
            article='NO-PHOTO',
            part_type=self.part_type,
        )
        FAPicture.objects.create(product=self.source, image='forum_auto/one.webp')
        FAPicture.objects.create(product=self.source, image='forum_auto/two.webp')
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save()
        self.client.force_login(self.owner)
        url = reverse('admin:forum_auto_faproduct_changelist')

        with_photos = self.client.get(url, {'has_photos': 'yes'}, secure=True)
        without_photos = self.client.get(url, {'has_photos': 'no'}, secure=True)
        model_admin = ForumAutoProductAdmin(FAProduct, site)
        request = RequestFactory().get(url)
        request.user = self.owner
        products = model_admin.get_queryset(request).order_by('-photo_total')

        self.assertEqual(list(with_photos.context['cl'].result_list), [self.source])
        self.assertEqual(list(without_photos.context['cl'].result_list), [product_without_photos])
        self.assertEqual(products.first().photo_total, 2)
        self.assertEqual(model_admin.photo_count.admin_order_field, 'photo_total')

    def test_invalid_part_type_does_not_update_products(self):
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save()
        self.client.force_login(self.owner)

        response = self.client.post(
            '/admin/forum_auto/faproduct/',
            {
                'action': 'assign_part_type',
                ACTION_CHECKBOX_NAME: self.source.pk,
                'select_across': '0',
                'apply': '1',
                'part_type': 'invalid-id',
            },
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'admin/forum_auto/faproduct/assign_part_type.html')
        self.source.refresh_from_db()
        self.assertEqual(self.source.part_type, self.part_type)

    def test_part_type_action_uses_intermediate_page_and_updates_selection(self):
        from django.urls import reverse

        another_type = PartType.objects.create(category=self.category, name='Сайлентблок', slug='silentblock')
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save()
        self.client.force_login(self.owner)
        url = reverse('admin:forum_auto_faproduct_changelist')
        action_data = {
            'action': 'assign_part_type',
            ACTION_CHECKBOX_NAME: self.source.pk,
            'select_across': '0',
        }

        response = self.client.post(url, action_data, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'admin/forum_auto/faproduct/assign_part_type.html')
        self.assertContains(response, 'Выбрано товаров: 1')

        response = self.client.post(url, {**action_data, 'apply': '1', 'part_type': another_type.pk}, secure=True)

        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.source.refresh_from_db()
        self.assertEqual(self.source.part_type, another_type)

    def test_selected_publication_is_queued_without_credentials(self):
        request = RequestFactory().post('/')
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save()
        request.user = self.owner
        model_admin = ForumAutoProductAdmin(FAProduct, site)
        with patch('etl.tasks.run_registered_etl.delay', return_value=Mock(id='task-id')) as enqueue:
            response = model_admin.publish_selected_to_catalog(request, FAProduct.objects.all())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(enqueue.call_args.kwargs['parameters'], {'product_ids': [self.source.pk]})

    def test_failed_task_dispatch_marks_admin_etl_as_error(self):
        from etl.models import ETL, ETLStatus

        request = RequestFactory().post('/')
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save()
        request.user = self.owner
        model_admin = ForumAutoProductAdmin(FAProduct, site)
        with patch('etl.tasks.run_registered_etl.delay', side_effect=RuntimeError('broker unavailable')):
            with self.assertRaisesMessage(RuntimeError, 'broker unavailable'):
                model_admin.publish_selected_to_catalog(request, FAProduct.objects.all())
        run = ETL.objects.get()
        self.assertEqual(run.status, ETLStatus.ERROR)
        self.assertEqual(run.run_parameters['parameters'], {'product_ids': [self.source.pk]})
