from io import BytesIO
from time import sleep
from types import SimpleNamespace
from base64 import b64encode
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile
from datetime import date
from tempfile import TemporaryDirectory
from threading import Lock
from unittest.mock import patch, MagicMock

from django.test import TestCase, SimpleTestCase

import pandas as pd

from catalog.models import GrammaticalFormChoices
from suppliers.rossko.etl import (
    RosskoExcelETL,
    save_api_stocks,
    build_excel_item,
    extract_car_types,
    save_excel_stocks,
    save_product_card,
    parse_car_type_date,
    save_rossko_products,
    save_crosses_response,
    parse_inventory_bucket,
    extract_characteristics,
    MISSING_API_CARD_FILTER,
    RosskoCatalogPublishETL,
    update_products_from_api,
    skip_duplicate_guid_items,
    RosskoAllProductsAPIUpdateETL,
    get_existing_rossko_warehouses,
    RosskoExcelPriceStockUpdateETL,
)
from suppliers.rossko.admin import ProductImagesFilter, PublishableProductFilter
from suppliers.rossko.client import RosskoClient
from suppliers.rossko.images import ImageHTTPClient, BrowserImageClient, ImageDownloadError
from suppliers.rossko.models import RSBrand, RSStock, RSProduct, RSWarehouse, RSMarketGroup
from tests.helpers.warehouse import warehouse_test_city
from suppliers.rossko.session import RosskoBrowserSession
from suppliers.rossko.publisher import PublishStats, sync_linked_product_stocks
from suppliers.common.normalizers import normalize_product_name


class Logger:
    def info(self, *args):
        pass

    def debug(self, *args):
        pass

    def warning(self, *args):
        pass


class RosskoExcelArchiveTests(SimpleTestCase):
    def test_duplicate_guids_are_skipped_and_protected_from_stock_cleanup(self):
        valid = {'Номенклатура': 'OK', 'Бренд': 'ROSSKO', 'Артикул': 'A-1', 'Цена, руб.': 100, 'Наличие': 3}
        duplicate = {**valid, 'Номенклатура': 'DUP'}
        for etl_class in (RosskoExcelETL, RosskoExcelPriceStockUpdateETL):
            with self.subTest(etl_class=etl_class):
                wrapper = etl_class()
                wrapper.file_path = 'price.xlsx'
                wrapper.logger = MagicMock()
                with patch(
                    'suppliers.rossko.etl.read_rossko_excel',
                    return_value=pd.DataFrame([duplicate, valid, {**duplicate, 'Цена, руб.': 200}]),
                ):
                    items = wrapper.read_excel()
                self.assertEqual([item['guid'] for item in items], ['OK'])
                self.assertEqual(wrapper.skipped_excel_guids, {'DUP'})
                self.assertFalse(wrapper._partial_run)
                self.assertFalse(wrapper._partial_step)
                if etl_class is RosskoExcelETL:
                    wrapper.warehouse_id = 1
                    wrapper.current_step = None
                    with (
                        patch('suppliers.rossko.etl.save_excel_stocks', return_value={'saved': 1}),
                        patch('suppliers.rossko.etl.deactivate_missing_excel_stocks') as cleanup,
                        patch('suppliers.rossko.etl.sync_catalog_stocks_step'),
                    ):
                        wrapper.flow_save_stocks(items)
                    self.assertEqual(cleanup.call_args.kwargs['excluded_guids'], {'DUP'})

    def test_duplicate_guids_do_not_allow_empty_snapshot(self):
        wrapper = RosskoExcelETL()
        wrapper.file_path = 'price.xlsx'
        row = {'Номенклатура': 'DUP', 'Бренд': 'ROSSKO', 'Артикул': 'A-1', 'Цена, руб.': 100, 'Наличие': 3}
        with patch('suppliers.rossko.etl.read_rossko_excel', return_value=pd.DataFrame([row, row])):
            with self.assertRaisesRegex(ValueError, 'нет корректных строк'):
                wrapper.read_excel()

    def test_api_errors_report_partial_result_without_stopping(self):
        product = SimpleNamespace(guid='failed-guid', article='A-1', brand=SimpleNamespace(name='Test'))
        report = MagicMock()
        with (
            patch('suppliers.rossko.etl.get_rossko_browser_session'),
            patch('suppliers.rossko.etl.RosskoClient') as client,
        ):
            client.return_value.product_card.side_effect = TimeoutError('timeout')
            stats = update_products_from_api([product], Logger(), request_delay=0, concurrency=1, report_partial=report)
        self.assertEqual((stats['processed'], stats['cards'], stats['errors']), (1, 0, 1))
        report.assert_called_once()
        self.assertIn('ошибок 1', report.call_args.args[0])
        client.return_value.close.assert_called_once()

    def test_skips_invalid_prices_without_partial_status(self):
        wrapper = RosskoExcelETL()
        wrapper.file_path = 'price.xlsx'
        wrapper.logger = MagicMock()
        valid = {'Номенклатура': 'guid-1', 'Бренд': 'ROSSKO', 'Артикул': 'A-1', 'Цена, руб.': 100, 'Наличие': 3}
        for price in ('bad', -1, None, 'NaN', 'Infinity'):
            bad = {**valid, 'Номенклатура': 'guid-2', 'Цена, руб.': price}
            with (
                self.subTest(bad=bad),
                patch('suppliers.rossko.etl.read_rossko_excel', return_value=pd.DataFrame([valid, bad])),
            ):
                items = wrapper.read_excel()
                self.assertEqual([item['guid'] for item in items], ['guid-1'])
                self.assertEqual(wrapper.skipped_excel_guids, {'guid-2'})
                self.assertFalse(wrapper._partial_run)
                self.assertFalse(wrapper._partial_step)
                wrapper.logger.warning.assert_called_once()
                wrapper.logger.reset_mock()

    def test_invalid_prices_do_not_allow_empty_snapshot(self):
        wrapper = RosskoExcelETL()
        wrapper.file_path = 'price.xlsx'
        row = {'Номенклатура': 'guid-1', 'Бренд': 'ROSSKO', 'Артикул': 'A-1', 'Цена, руб.': -1, 'Наличие': 3}
        with patch('suppliers.rossko.etl.read_rossko_excel', return_value=pd.DataFrame([row])):
            with self.assertRaisesRegex(ValueError, 'нет корректных строк'):
                wrapper.read_excel()

    def test_skips_missing_identity_fields_without_partial_status(self):
        valid = {'Номенклатура': 'guid-1', 'Бренд': 'ROSSKO', 'Артикул': 'A-1', 'Цена, руб.': 100, 'Наличие': 3}
        for field in ('Номенклатура', 'Бренд', 'Артикул'):
            with self.subTest(field=field):
                wrapper = RosskoExcelETL()
                wrapper.file_path = 'price.xlsx'
                wrapper.logger = MagicMock()
                bad = {**valid, 'Номенклатура': 'guid-2', field: None}
                with patch('suppliers.rossko.etl.read_rossko_excel', return_value=pd.DataFrame([valid, bad])):
                    items = wrapper.read_excel()
                self.assertEqual([item['guid'] for item in items], ['guid-1'])
                self.assertFalse(wrapper._partial_run)
                self.assertFalse(wrapper._partial_step)
                wrapper.logger.warning.assert_called_once()
                self.assertEqual(wrapper.skipped_excel_guids, set() if field == 'Номенклатура' else {'guid-2'})

    def test_missing_guid_does_not_prevent_missing_stock_cleanup(self):
        wrapper = RosskoExcelETL()
        wrapper.warehouse_id = 1
        wrapper.skipped_excel_guids = set()
        wrapper.current_step = None
        wrapper.logger = MagicMock()
        items = [{'guid': 'valid'}]
        with (
            patch('suppliers.rossko.etl.save_excel_stocks', return_value={'saved': 1}) as save,
            patch('suppliers.rossko.etl.deactivate_missing_excel_stocks') as cleanup,
            patch('suppliers.rossko.etl.sync_catalog_stocks_step') as sync,
        ):
            self.assertEqual(wrapper.flow_save_stocks(items), items)
        save.assert_called_once_with(items, 1, wrapper.logger)
        cleanup.assert_called_once()
        sync.assert_called_once()

    def test_skipped_rows_do_not_allow_empty_snapshot(self):
        wrapper = RosskoExcelETL()
        wrapper.file_path = 'price.xlsx'
        row = {'Номенклатура': 'guid-1', 'Бренд': None, 'Артикул': 'A-1', 'Цена, руб.': 100, 'Наличие': 3}
        with patch('suppliers.rossko.etl.read_rossko_excel', return_value=pd.DataFrame([row])):
            with self.assertRaisesRegex(ValueError, 'нет корректных строк'):
                wrapper.read_excel()

    def test_reads_single_excel_from_zip(self):
        excel = BytesIO()
        pd.DataFrame(
            [{'Номенклатура': 'guid-1', 'Бренд': 'ROSSKO', 'Артикул': 'A-1', 'Цена, руб.': 100, 'Наличие': 3}]
        ).to_excel(
            excel,
            index=False,
        )

        with TemporaryDirectory() as directory:
            archive_path = Path(directory) / 'rossko_price.zip'
            with ZipFile(archive_path, 'w') as archive:
                archive.writestr('rossko_price.xlsx', excel.getvalue())

            wrapper = RosskoExcelETL()
            wrapper.file_path = str(archive_path)
            wrapper.logger = Logger()

            items = wrapper.read_excel()

        self.assertEqual(items[0]['guid'], 'guid-1')

    def test_rejects_zip_without_exactly_one_excel(self):
        with TemporaryDirectory() as directory:
            archive_path = Path(directory) / 'rossko_price.zip'
            with ZipFile(archive_path, 'w') as archive:
                archive.writestr('first.xlsx', b'')
                archive.writestr('second.xlsx', b'')

            wrapper = RosskoExcelETL()
            wrapper.file_path = str(archive_path)
            wrapper.logger = Logger()

            with self.assertRaisesMessage(ValueError, 'в ZIP должен быть ровно один Excel-файл, найдено: 2'):
                wrapper.read_excel()


class RosskoExcelRawFieldsTests(TestCase):
    def test_saves_and_updates_raw_fields_from_new_excel_format(self):
        row = {
            'Номенклатура': 'rossko-guid',
            'Бренд': 'ROSSKO',
            'Артикул': 'A-1',
            'Описание': 'Деталь',
            'Вес/Объем': '1 кг',
            'Кратность отгрузки': 1,
            'Цена, руб.': '100,50',
            'Базовая цена, руб.': '120,00',
            'Наличие': '10+',
            'Срок поставки, дн.': 2,
            'Каталожный номер': 'CAT-1',
            'OEМ Номер': 'OEM-1',
            'Применимость': 'Toyota Camry\nVolkswagen Polo',
            'Вендор-код': 'V-1',
            'ТНВЭД': '8708999709',
            'ОКПД 2': '29.32.30.390',
            'Подключен к ЧЗ': 'Нет',
            'Номер сертификата ЕАС': 'ЕАЭС RU С-RU.АБ53.В.01234/24',
            'Ссылка ФГИС': 'https://pub.fsa.gov.ru/rss/certificate/view/123456?active=true',
        }

        item = build_excel_item(row)
        self.assertEqual(item['applicability'], 'Toyota Camry\nVolkswagen Polo')
        self.assertEqual(item['eac_certificate_number'], 'ЕАЭС RU С-RU.АБ53.В.01234/24')
        self.assertEqual(item['fgis_link'], 'https://pub.fsa.gov.ru/rss/certificate/view/123456?active=true')
        save_rossko_products([item], Logger(), update_raw_excel=True)

        product = RSProduct.objects.get(guid='rossko-guid')
        self.assertEqual(product.applicability, 'Toyota Camry\nVolkswagen Polo')
        self.assertEqual(product.eac_certificate_number, 'ЕАЭС RU С-RU.АБ53.В.01234/24')
        self.assertEqual(product.fgis_link, 'https://pub.fsa.gov.ru/rss/certificate/view/123456?active=true')

        row['Применимость'] = 'Lada Vesta; Lada Granta'
        row['Номер сертификата ЕАС'] = None
        row['Ссылка ФГИС'] = None
        save_rossko_products([build_excel_item(row)], Logger(), update_raw_excel=True)

        product.refresh_from_db()
        self.assertEqual(product.applicability, 'Lada Vesta; Lada Granta')
        self.assertIsNone(product.eac_certificate_number)
        self.assertIsNone(product.fgis_link)

        row['Применимость'] = None
        save_rossko_products([build_excel_item(row)], Logger(), update_raw_excel=True)
        product.refresh_from_db()
        self.assertEqual(product.applicability, 'Lada Vesta; Lada Granta')


class RosskoExcelCatalogPublishTests(SimpleTestCase):
    def test_publishes_unlinked_products_from_current_excel(self):
        wrapper = RosskoExcelETL()
        wrapper.product_ids = [10, 20]
        wrapper.current_step = None
        queryset = MagicMock()
        publishable = queryset.exclude.return_value.filter.return_value
        publishable.count.return_value = 2
        publish_stats = PublishStats(
            processed=2,
            published=2,
            skipped=0,
            products_created=2,
            stocks_updated=2,
            stocks_deactivated=0,
            pictures_updated=2,
            attributes_updated=0,
        )

        with (
            patch('suppliers.rossko.etl.get_publishable_products_queryset', return_value=queryset),
            patch('suppliers.rossko.etl.publish_rossko_products', return_value=publish_stats) as publish,
            patch('suppliers.rossko.etl.sync_catalog_stocks_step', return_value={}),
        ):
            result = wrapper.flow_sync_catalog_stocks({'cards': 2})

        queryset.exclude.return_value.filter.assert_called_once_with(
            id__in=[10, 20],
            product__isnull=True,
        )
        publish.assert_called_once_with(publishable, total=2)
        self.assertEqual(result['products_created'], 2)


class NormalizeRosskoProductNameTests(SimpleTestCase):
    def test_normalizes_front_left(self):
        self.assertEqual(
            normalize_product_name(
                'Рычаг подвески | перед лев |',
                grammatical_form=GrammaticalFormChoices.MASCULINE,
            ),
            'Рычаг подвески (передний / левый)',
        )

    def test_drops_both_sides(self):
        self.assertEqual(
            normalize_product_name(
                'Опора шаровая | перед прав/лев |',
                grammatical_form=GrammaticalFormChoices.FEMININE,
            ),
            'Опора шаровая (передняя)',
        )

    def test_normalizes_rear(self):
        self.assertEqual(
            normalize_product_name(
                'Диск тормозной UV Coated | зад |',
                grammatical_form=GrammaticalFormChoices.MASCULINE,
            ),
            'Диск тормозной UV Coated (задний)',
        )

    def test_removes_leading_slash_before_position_normalization(self):
        self.assertEqual(
            normalize_product_name(
                '/ CVKH-20 Сайлентблок рычага подвески | перед лев |',
                grammatical_form=GrammaticalFormChoices.MASCULINE,
            ),
            'CVKH-20 Сайлентблок рычага подвески (передний / левый)',
        )

    def test_removes_leading_slashes_without_position(self):
        self.assertEqual(
            normalize_product_name(
                ' // CVKH-20 Сайлентблок',
                grammatical_form=GrammaticalFormChoices.MASCULINE,
            ),
            'CVKH-20 Сайлентблок',
        )

    def test_slashes_only_are_empty_name(self):
        self.assertIsNone(
            normalize_product_name(
                ' // ',
                grammatical_form=GrammaticalFormChoices.MASCULINE,
            )
        )

    def test_uses_selected_grammatical_form(self):
        expected_names = {
            GrammaticalFormChoices.MASCULINE: 'Опора двигателя (задний)',
            GrammaticalFormChoices.FEMININE: 'Опора двигателя (задняя)',
            GrammaticalFormChoices.NEUTER: 'Опора двигателя (заднее)',
            GrammaticalFormChoices.PLURAL: 'Опора двигателя (задние)',
        }

        for grammatical_form, expected_name in expected_names.items():
            with self.subTest(grammatical_form=grammatical_form):
                self.assertEqual(
                    normalize_product_name(
                        'Опора двигателя | зад |',
                        grammatical_form=grammatical_form,
                    ),
                    expected_name,
                )

    def test_reinflects_existing_position_form(self):
        self.assertEqual(
            normalize_product_name(
                'Опора двигателя | задний |',
                grammatical_form=GrammaticalFormChoices.FEMININE,
            ),
            'Опора двигателя (задняя)',
        )


class PublishableProductFilterTests(SimpleTestCase):
    def test_filters_products_with_publish_queryset(self):
        product_filter = PublishableProductFilter(
            request=None,
            params={'publishable': ['yes']},
            model=RSProduct,
            model_admin=MagicMock(),
        )
        queryset = MagicMock()
        publishable_queryset = MagicMock()
        product_ids = publishable_queryset.exclude.return_value.order_by.return_value.values.return_value

        with patch(
            'suppliers.rossko.publisher.get_publishable_products_queryset',
            return_value=publishable_queryset,
        ):
            result = product_filter.queryset(None, queryset)

        publishable_queryset.exclude.assert_called_once_with(MISSING_API_CARD_FILTER)
        queryset.filter.assert_called_once_with(pk__in=product_ids)
        self.assertIs(result, queryset.filter.return_value)

    def test_excludes_publishable_products_for_no_choice(self):
        product_filter = PublishableProductFilter(
            request=None,
            params={'publishable': ['no']},
            model=RSProduct,
            model_admin=MagicMock(),
        )
        queryset = MagicMock()
        publishable_queryset = MagicMock()
        product_ids = publishable_queryset.exclude.return_value.order_by.return_value.values.return_value

        with patch(
            'suppliers.rossko.publisher.get_publishable_products_queryset',
            return_value=publishable_queryset,
        ):
            result = product_filter.queryset(None, queryset)

        queryset.exclude.assert_called_once_with(pk__in=product_ids)
        self.assertIs(result, queryset.exclude.return_value)


class ProductImagesFilterTests(SimpleTestCase):
    def test_filters_products_with_loaded_image_urls(self):
        product_filter = ProductImagesFilter(
            request=None,
            params={'has_image_urls': ['yes']},
            model=RSProduct,
            model_admin=MagicMock(),
        )
        queryset = MagicMock()

        result = product_filter.queryset(None, queryset)

        queryset.exclude.assert_called_once_with(image_urls=[])
        self.assertIs(result, queryset.exclude.return_value)


class RosskoPublishableProductsQuerysetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth import get_user_model
        from django.contrib.gis.geos import Point

        from seller.models import Seller, Warehouse, WarehouseTypeChoices
        from catalog.models import Brand, Product, Category, PartType
        from suppliers.rossko.publisher import get_publishable_products_queryset

        owner = get_user_model().objects.create_user(
            username='rossko-publish-queryset',
            email='rossko-publish-queryset@example.com',
            phone='+79990004001',
        )
        seller = Seller.objects.create(
            owner=owner,
            name='Rossko queryset seller',
            slug='rossko-queryset-seller',
            inn='7707083902',
            kpp='770701001',
            ogrn='1027700142902',
        )
        catalog_brand = Brand.objects.create(name='Rossko query brand', slug='rossko-query-brand')
        category = Category.add_root(name='Rossko query category', slug='rossko-query-category')
        part_type = PartType.objects.create(category=category, name='Rossko query part', slug='rossko-query-part')
        rs_brand = RSBrand.objects.create(name='Rossko query brand', brand=catalog_brand)
        market_group = RSMarketGroup.objects.create(
            name='Rossko query group',
            external_id='rossko-query-group',
            part_type=part_type,
        )
        mapped_warehouse = RSWarehouse.objects.create(
            code='ROSSKO-MAPPED',
            name='Замапленный склад',
            warehouse=Warehouse.objects.create(
                city=warehouse_test_city(),
                warehouse_type=WarehouseTypeChoices.VIRTUAL,
                supplier_code='rossko',
                name='Rossko mapped virtual warehouse',
                address='Rossko mapped warehouse address',
                location=Point(x=60.6057, y=56.8389, srid=4326),
            ),
        )
        unmapped_warehouse = RSWarehouse.objects.create(code='ROSSKO-UNMAPPED', name='Незамапленный склад')

        def create_rs_product(guid: str, article: str, *, product=None) -> RSProduct:
            return RSProduct.objects.create(
                guid=guid,
                brand=rs_brand,
                market_group=market_group,
                article=article,
                name=f'Rossko product {article}',
                product=product,
            )

        linked_catalog_product = Product.objects.create(
            seller=seller,
            brand=catalog_brand,
            category=category,
            part_type=part_type,
            sku='LINKED',
            name='Linked Rossko product',
            slug='linked-rossko-product',
        )
        linked_without_stock = create_rs_product('QUERY-LINKED', 'LINKED', product=linked_catalog_product)
        new_with_stock = create_rs_product('QUERY-STOCK', 'STOCK')
        new_with_stock.image_urls = ['https://imgs.rossko.ru/stock.jpg']
        new_with_stock.save(update_fields=['image_urls', 'updated_at'])
        new_without_images = create_rs_product('QUERY-NO-IMAGES', 'NO-IMAGES')
        new_without_stock = create_rs_product('QUERY-EMPTY', 'EMPTY')
        new_with_zero_stock = create_rs_product('QUERY-ZERO', 'ZERO')
        new_with_unmapped_stock = create_rs_product('QUERY-UNMAPPED', 'UNMAPPED')

        RSStock.objects.create(
            product=new_with_stock,
            warehouse=mapped_warehouse,
            base_price=100,
            inventory=5,
        )
        RSStock.objects.create(
            product=new_without_images,
            warehouse=mapped_warehouse,
            base_price=100,
            inventory=5,
        )
        RSStock.objects.create(
            product=new_with_zero_stock,
            warehouse=mapped_warehouse,
            base_price=100,
            inventory=0,
        )
        RSStock.objects.create(
            product=new_with_unmapped_stock,
            warehouse=unmapped_warehouse,
            base_price=100,
            inventory=5,
        )

        cls.linked_without_stock_id = linked_without_stock.id
        cls.new_with_stock_id = new_with_stock.id
        cls.new_without_images_id = new_without_images.id
        cls.new_without_stock_id = new_without_stock.id
        cls.new_with_zero_stock_id = new_with_zero_stock.id
        cls.new_with_unmapped_stock_id = new_with_unmapped_stock.id
        cls.publishable_product_ids = set(get_publishable_products_queryset().values_list('id', flat=True))

    def test_linked_stock_repricing_clears_invalid_discount_without_changing_reserve(self):
        from catalog.models import ProductStock

        source = RSProduct.objects.get(pk=self.linked_without_stock_id)
        warehouse = RSWarehouse.objects.get(code='ROSSKO-MAPPED')
        stock = ProductStock.objects.create(
            product=source.product,
            warehouse=warehouse.warehouse,
            qty=5,
            reserved_qty=1,
            price=1000,
            old_price=1200,
            wholesale_price=800,
        )
        RSStock.objects.create(product=source, warehouse=warehouse, base_price=1000, inventory=2)
        sync_linked_product_stocks(rs_product_ids=[source.pk])
        stock.refresh_from_db()
        self.assertGreater(stock.price, 1200)
        self.assertIsNone(stock.old_price)
        self.assertEqual((stock.qty, stock.reserved_qty), (2, 1))

    def test_excel_stock_is_published_before_failed_api_enrichment(self):
        from catalog.models import ProductStock
        from suppliers.rossko.etl import RosskoExcelETL

        source = RSProduct.objects.get(pk=self.linked_without_stock_id)
        warehouse = RSWarehouse.objects.get(code='ROSSKO-MAPPED')
        stock = ProductStock.objects.create(
            product=source.product,
            warehouse=warehouse.warehouse,
            qty=5,
            reserved_qty=1,
            price=200,
            wholesale_price=100,
        )
        RSStock.objects.create(product=source, warehouse=warehouse, base_price=100, inventory=5)
        wrapper = RosskoExcelETL()
        wrapper.warehouse_id = warehouse.pk
        wrapper.current_step = None
        wrapper.load_api_details = True
        items = [{'guid': source.guid, 'price': 200, 'inventory': 0, 'shipment_multiplicity': 1}]
        with patch('suppliers.rossko.etl.update_products_from_api', side_effect=RuntimeError('API failed')):
            wrapper.flow_save_stocks(items)
            with self.assertRaisesRegex(RuntimeError, 'API failed'):
                wrapper.flow_load_api_details(items)
        stock.refresh_from_db()
        self.assertEqual(stock.qty, 0)
        self.assertFalse(stock.is_active)
        self.assertEqual(stock.reserved_qty, 1)

    def test_includes_new_products_with_positive_stock_on_mapped_warehouse(self):
        self.assertIn(self.new_with_stock_id, self.publishable_product_ids)

    def test_includes_linked_products_without_stock(self):
        self.assertIn(self.linked_without_stock_id, self.publishable_product_ids)

    def test_includes_new_products_without_images(self):
        self.assertIn(self.new_without_images_id, self.publishable_product_ids)

    def test_excludes_new_products_without_stock(self):
        self.assertNotIn(self.new_without_stock_id, self.publishable_product_ids)

    def test_excludes_new_products_with_zero_stock(self):
        self.assertNotIn(self.new_with_zero_stock_id, self.publishable_product_ids)

    def test_excludes_new_products_with_stock_only_on_unmapped_warehouse(self):
        self.assertNotIn(self.new_with_unmapped_stock_id, self.publishable_product_ids)

    def test_defers_large_json_fields(self):
        from suppliers.rossko.publisher import get_publishable_products_queryset

        deferred_fields, is_deferred = get_publishable_products_queryset().query.deferred_loading

        self.assertTrue(is_deferred)
        self.assertTrue({'raw_crosses', 'characteristics', 'facts', 'synthetic_groups'} <= deferred_fields)


class RosskoPublisherStreamingTests(TestCase):
    def test_queryset_is_consumed_in_bounded_chunks_without_result_cache(self):
        from suppliers.rossko import publisher

        brand = RSBrand.objects.create(name='Streaming')
        RSProduct.objects.bulk_create(
            [RSProduct(guid=f'STREAM-{index}', brand=brand, article=str(index), name=str(index)) for index in range(5)]
        )
        products = RSProduct.objects.order_by('id')
        http_client = SimpleNamespace(close=lambda: None)

        with (
            patch.object(publisher, 'get_publish_seller'),
            patch.object(publisher, '_publish_chunk') as publish_chunk,
        ):
            stats = publisher.publish_rossko_products(
                products,
                http_client=http_client,
                chunk_size=2,
                total=5,
            )

        self.assertEqual(stats.processed, 5)
        self.assertEqual([len(call.args[0]) for call in publish_chunk.call_args_list], [2, 2, 1])
        self.assertIsNone(products._result_cache)


class RosskoStockSyncBatchTests(SimpleTestCase):
    def test_writes_independent_batches_of_one_thousand(self):
        from suppliers.rossko import publisher

        linked = MagicMock()
        linked.values_list.return_value = [(1, 100), (2, 200)]
        existing = SimpleNamespace(
            product_id=200,
            warehouse_id=10,
            qty=1,
            price=100,
            old_price=None,
            wholesale_price=90,
            is_active=True,
        )
        stocks = {
            1: [SimpleNamespace(base_price=100, inventory=2, warehouse=SimpleNamespace(warehouse_id=10))],
            2: [SimpleNamespace(base_price=200, inventory=3, warehouse=SimpleNamespace(warehouse_id=10))],
        }

        with (
            patch.object(publisher.RSWarehouse.objects, 'filter') as warehouse_filter,
            patch.object(publisher.RSProduct.objects, 'filter', return_value=linked),
            patch.object(publisher, '_group_stocks_by_product', return_value=stocks),
            patch.object(publisher, 'calc_price', side_effect=lambda value: SimpleNamespace(price=value * 2)),
            patch.object(publisher, 'wholesale_rubles', side_effect=lambda value: value),
            patch.object(publisher.ProductStock.objects, 'filter', return_value=[existing]),
            patch.object(publisher, 'upsert_supplier_stocks') as bulk_create,
            patch.object(publisher.ProductStock.objects, 'bulk_update') as bulk_update,
            patch.object(publisher.transaction, 'atomic') as atomic,
        ):
            warehouse_filter.return_value.values_list.return_value = [10]
            sync_linked_product_stocks()

        atomic.assert_not_called()
        self.assertEqual(bulk_create.call_args.kwargs['batch_size'], 1000)
        self.assertEqual(bulk_update.call_args.kwargs['batch_size'], 1000)


class FakeImageResponse:
    status_code = 200
    headers = {'content-type': 'text/html; charset=utf-8'}
    content = b'<html></html>'

    def raise_for_status(self):
        pass


class FakeImageClient:
    def get(self, url):
        return FakeImageResponse()

    def close(self):
        pass


class FakeBrowserResponse:
    ok = True
    status = 200

    def __init__(self, content_type: str, content: bytes):
        self.headers = {'content-type': content_type}
        self.content = content

    def body(self):
        return self.content


class FakeBrowserContext:
    def __init__(self, cookie_names=None):
        self.cookie_names = cookie_names or ['__js_p_']

    def cookies(self):
        return [{'name': name, 'value': '1'} for name in self.cookie_names]


class FakeBrowserPage:
    def __init__(self, responses, fetch_content: bytes = b''):
        self.context = FakeBrowserContext()
        self.responses = list(responses)
        self.fetch_content = fetch_content
        self.goto_urls = []
        self.reload_count = 0

    def goto(self, url, *args, **kwargs):
        self.goto_urls.append(url)
        return self.responses.pop(0)

    def reload(self, *args, **kwargs):
        self.reload_count += 1

    def wait_for_timeout(self, *args):
        pass

    def evaluate(self, *args):
        return {
            'ok': True,
            'status': 200,
            'contentType': 'image/jpeg',
            'body': b64encode(self.fetch_content).decode(),
        }


class RosskoImageHTTPClientTests(SimpleTestCase):
    def test_rejects_html_response_before_pillow_validation(self):
        client = ImageHTTPClient()
        client.client = FakeImageClient()

        with self.assertRaisesRegex(ImageDownloadError, 'изображение'):
            client.request_bytes('https://imgs.rossko.ru/image.jpg')

    def test_browser_retries_navigation_when_first_response_is_html(self):
        content = b'image-bytes'
        client = BrowserImageClient()
        client._page = FakeBrowserPage(
            [
                FakeBrowserResponse('text/html; charset=utf-8', b'<html></html>'),
                FakeBrowserResponse('image/jpeg', content),
            ]
        )
        client._warmed_origins.add('https://imgs.rossko.ru')

        result = client.request_bytes('https://imgs.rossko.ru/image.jpg')

        self.assertEqual(result, content)

    def test_browser_fetches_bytes_when_navigation_still_returns_html(self):
        content = b'image-bytes'
        client = BrowserImageClient()
        client._page = FakeBrowserPage(
            [
                FakeBrowserResponse('text/html; charset=utf-8', b'<html></html>'),
                FakeBrowserResponse('text/html; charset=utf-8', b'<html></html>'),
            ],
            fetch_content=content,
        )
        client._warmed_origins.add('https://imgs.rossko.ru')

        result = client.request_bytes('https://imgs.rossko.ru/image.jpg')

        self.assertEqual(result, content)

    def test_browser_warms_up_site_before_image_url(self):
        page = FakeBrowserPage(
            [
                FakeBrowserResponse('text/html; charset=utf-8', b'<html></html>'),
                FakeBrowserResponse('image/jpeg', b'image'),
            ]
        )
        client = BrowserImageClient()

        client._warm_up(page, 'https://imgs.rossko.ru/image.jpg')

        self.assertEqual(page.goto_urls, ['https://ekb.rossko.ru/', 'https://imgs.rossko.ru/image.jpg'])
        self.assertEqual(page.reload_count, 0)


class RosskoPublisherImageDownloadTests(SimpleTestCase):
    def test_browser_fallback_closes_client_before_return(self):
        from suppliers.rossko import publisher

        class FakeBrowserClient:
            instances = []
            available = True

            def __init__(self):
                self.closed = False
                self.instances.append(self)

            def close(self):
                self.closed = True

        product = SimpleNamespace(id=1, image_urls=['https://imgs.rossko.ru/part.jpg'])
        http_client = SimpleNamespace(warmed=True, apply_browser_session=lambda session: None)
        image = publisher.DownloadedImage(url=product.image_urls[0], filename='part.jpg', content=b'image')

        with (
            patch.object(publisher, 'download_images', side_effect=publisher.AntiBotBlockedError('blocked')),
            patch.object(publisher, 'download_images_via_browser', return_value=[image]),
            patch.object(publisher, 'BrowserImageClient', FakeBrowserClient),
            patch.object(publisher, 'get_rossko_browser_session', return_value=RosskoBrowserSession([], 'test')),
        ):
            result = publisher._download_images_parallel([product], {}, {}, http_client)

        self.assertEqual(result, {1: [image]})
        self.assertTrue(FakeBrowserClient.instances[0].closed)


class ParseInventoryBucketTests(SimpleTestCase):
    """«Наличие» Rossko приходит бакетом — проверяем разбор в число."""

    def test_exact_number(self):
        self.assertEqual(parse_inventory_bucket('5'), 5)

    def test_range_returns_lower_bound(self):
        self.assertEqual(parse_inventory_bucket('10-100'), 10)

    def test_threshold_returns_number(self):
        self.assertEqual(parse_inventory_bucket('>100'), 100)

    def test_empty_values(self):
        self.assertEqual(parse_inventory_bucket(None), 0)
        self.assertEqual(parse_inventory_bucket(''), 0)
        self.assertEqual(parse_inventory_bucket('нет'), 0)

    def test_spaces_and_nbsp(self):
        self.assertEqual(parse_inventory_bucket('10 - 100'), 10)
        self.assertEqual(parse_inventory_bucket('\xa0>\xa0100'), 100)


class ExtractCharacteristicsTests(SimpleTestCase):
    """Разбор characteristics[] карточки в пары (название, значение)."""

    def test_name_value_variants(self):
        raw = [
            {'name': 'Ширина', 'value': '100'},
            {'title': 'Высота', 'val': '50'},
            {'paramName': 'Материал', 'paramValue': 'сталь'},
        ]
        self.assertEqual(
            extract_characteristics(raw),
            [('Ширина', '100'), ('Высота', '50'), ('Материал', 'сталь')],
        )

    def test_skips_incomplete_and_non_dict(self):
        raw = [{'name': 'X'}, {'value': 'Y'}, 'junk', None, {'name': 'Z', 'value': '1'}]
        self.assertEqual(extract_characteristics(raw), [('Z', '1')])

    def test_non_list_input(self):
        self.assertEqual(extract_characteristics(None), [])
        self.assertEqual(extract_characteristics({'name': 'X', 'value': 'Y'}), [])

    def test_truncates_long_names_but_preserves_long_values(self):
        raw = [{'name': 'N' * 200, 'value': 'V' * 200}]
        name, value = extract_characteristics(raw)[0]
        self.assertEqual(len(name), 128)
        self.assertEqual(value, 'V' * 200)


class ExtractCarTypesTests(SimpleTestCase):
    """Разбор Product/CarTypes в (марка, модель, дата, [двигатели])."""

    def test_full_entry(self):
        raw = [
            {
                'name': 'TOYOTA',
                'carModels': [
                    {'name': 'RAV4', 'beginDate': '2018-12-01T00:00:00Z', 'engines': ['A25A-FKS', 'A25A-FXS']},
                ],
            }
        ]
        self.assertEqual(
            extract_car_types(raw),
            [('TOYOTA', 'RAV4', date(2018, 12, 1), ['A25A-FKS', 'A25A-FXS'])],
        )

    def test_skips_incomplete(self):
        raw = [
            {'name': '', 'carModels': [{'name': 'X'}]},  # нет марки
            {'name': 'BMW', 'carModels': [{'engines': ['N20']}]},  # нет модели
            {'name': 'KIA', 'carModels': [{'name': 'Rio', 'beginDate': None, 'engines': []}]},
        ]
        self.assertEqual(extract_car_types(raw), [('KIA', 'Rio', None, [])])

    def test_non_list_input(self):
        self.assertEqual(extract_car_types(None), [])
        self.assertEqual(extract_car_types({'name': 'X'}), [])

    def test_parse_date_variants(self):
        self.assertEqual(parse_car_type_date('2018-12-01T00:00:00Z'), date(2018, 12, 1))
        self.assertEqual(parse_car_type_date('2020-05-10'), date(2020, 5, 10))
        self.assertIsNone(parse_car_type_date(None))
        self.assertIsNone(parse_car_type_date('не дата'))


class RosskoClientSessionTests(SimpleTestCase):
    def test_uses_camoufox_session(self):
        session = RosskoBrowserSession(
            [
                {'name': 'auth', 'value': 'session-token', 'domain': 'ekb.rossko.ru', 'path': '/'},
                {'name': 'antibot', 'value': 'cookie', 'domain': 'ekb.rossko.ru', 'path': '/'},
            ],
            'Camoufox UA',
        )
        with (
            patch('suppliers.rossko.client.get_rossko_browser_session', return_value=session),
            patch.object(RosskoClient, 'get_proxy', return_value=None),
        ):
            client = RosskoClient(use_proxy=False)

        self.assertEqual(client.authorization_session, 'session-token')
        self.assertEqual(client._client.headers['Authorization-Session'], 'session-token')
        self.assertEqual(client._client.headers['User-Agent'], 'Camoufox UA')
        self.assertEqual(client._client.cookies.get('antibot'), 'cookie')
        client.close()

    def test_can_disable_proxy(self):
        with patch.object(RosskoClient, 'get_proxy') as get_proxy:
            client = RosskoClient(initialize_session=False, use_proxy=False)

        self.assertIsNone(client.proxy)
        get_proxy.assert_not_called()
        client.close()


class RosskoAPIConcurrencyTests(SimpleTestCase):
    def test_all_products_etl_does_not_materialize_queryset(self):
        class ProductsQueryset:
            def count(self):
                return 501

            def __iter__(self):
                raise AssertionError('Queryset was materialized')

        wrapper = RosskoAllProductsAPIUpdateETL()
        wrapper.logger = Logger()
        wrapper.get_products_queryset = ProductsQueryset

        result = wrapper.flow_load(None)

        self.assertEqual(result, {'total': 501})

    def test_updates_up_to_five_products_in_parallel(self):
        active = 0
        max_active = 0
        lock = Lock()

        class FakeClient:
            def product_card(self, guid):
                nonlocal active, max_active
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                sleep(0.02)
                with lock:
                    active -= 1
                return {}

            def product_crosses(self, guid):
                return {}

            def close(self):
                pass

        products = [
            SimpleNamespace(
                guid=str(index),
                article=str(index),
                brand=SimpleNamespace(name='Test'),
                has_cars_applicability=False,
            )
            for index in range(10)
        ]
        with (
            patch('suppliers.rossko.etl.get_rossko_browser_session'),
            patch('suppliers.rossko.etl.RosskoClient', FakeClient),
            patch(
                'suppliers.rossko.etl.save_product_card',
                side_effect=lambda card, logger: SimpleNamespace(has_cars_applicability=False),
            ),
            patch('suppliers.rossko.etl.save_crosses_response', return_value={'saved': 0}),
        ):
            stats = update_products_from_api(products, Logger(), request_delay=0, concurrency=5)

        self.assertEqual(stats['processed'], 10)
        self.assertEqual(stats['errors'], 0)
        self.assertEqual(max_active, 5)

    def test_consumes_product_iterator_in_bounded_batches(self):
        processed = 0

        class FakeClient:
            def product_card(self, guid):
                nonlocal processed
                processed += 1
                return {}

            def product_crosses(self, guid):
                return {}

            def close(self):
                pass

        def products():
            for index in range(7):
                if index == 3:
                    self.assertEqual(processed, 3)
                yield SimpleNamespace(
                    guid=str(index),
                    article=str(index),
                    brand=SimpleNamespace(name='Test'),
                    has_cars_applicability=False,
                )

        with (
            patch('suppliers.rossko.etl.get_rossko_browser_session'),
            patch('suppliers.rossko.etl.RosskoClient', FakeClient),
            patch(
                'suppliers.rossko.etl.save_product_card',
                side_effect=lambda card, logger: SimpleNamespace(has_cars_applicability=False),
            ),
            patch('suppliers.rossko.etl.save_crosses_response', return_value={'saved': 0}),
        ):
            stats = update_products_from_api(
                products(),
                Logger(),
                request_delay=0,
                concurrency=2,
                batch_size=3,
                total=7,
            )

        self.assertEqual(stats['processed'], 7)
        self.assertEqual(stats['errors'], 0)


class RosskoCatalogPublishETLTests(SimpleTestCase):
    def test_excludes_products_without_api_card(self):
        queryset = MagicMock()
        filtered_queryset = queryset.exclude.return_value
        filtered_queryset.count.return_value = 7

        with patch('suppliers.rossko.etl.get_publishable_products_queryset', return_value=queryset):
            plan = RosskoCatalogPublishETL().flow_load(None)

        queryset.exclude.assert_called_once_with(MISSING_API_CARD_FILTER)
        filtered_queryset.count.assert_called_once_with()
        self.assertEqual(plan, {'total': 7})


class RosskoWarehouseStockTests(TestCase):
    def test_api_stocks_use_only_existing_active_warehouses(self):
        brand = RSBrand.objects.create(name='4U')
        product = RSProduct.objects.create(guid='NSI1', brand=brand, article='A1', name='Part')
        warehouse = RSWarehouse.objects.create(code='ОТ0000114', name='Основной')
        stock_items = [
            {'code': 'ОТ0000114', 'basePrice': 100, 'inventory': 2},
            {'code': 'NSI00082', 'basePrice': 200, 'inventory': 5},
        ]

        self.assertEqual(set(get_existing_rossko_warehouses(stock_items)), {'ОТ0000114'})
        result = save_api_stocks(product, stock_items, logger=Logger())

        self.assertEqual(result, {'saved': 1, 'skipped': 1})
        self.assertEqual(RSWarehouse.objects.count(), 1)
        self.assertEqual(RSStock.objects.get().warehouse, warehouse)

    def test_api_stock_does_not_overwrite_excel_price(self):
        brand = RSBrand.objects.create(name='4U')
        product = RSProduct.objects.create(guid='NSII0026757089', brand=brand, article='4UTRE1019', name='Part')
        warehouse = RSWarehouse.objects.create(code='ОТ0000114', name='Основной')
        stock = RSStock.objects.create(product=product, warehouse=warehouse, base_price='297.83', inventory=1)

        save_api_stocks(
            product,
            [{'code': warehouse.code, 'basePrice': '745.20', 'inventory': 2}],
            logger=Logger(),
        )

        stock.refresh_from_db()
        self.assertEqual(stock.base_price, Decimal('297.83'))
        self.assertEqual(stock.inventory, 2)

    def test_excel_stocks_are_upserted_in_bounded_batches(self):
        brand = RSBrand.objects.create(name='4U')
        warehouse = RSWarehouse.objects.create(code='WH1', name='Основной')
        RSProduct.objects.bulk_create(
            [RSProduct(guid=f'NSI{i}', brand=brand, article=f'A{i}', name=f'Part {i}') for i in range(3)]
        )
        items = [{'guid': f'NSI{i}', 'price': 100 + i, 'inventory': i, 'shipment_multiplicity': 1} for i in range(3)]

        with (
            patch('suppliers.rossko.etl.ROSSKO_BULK_BATCH_SIZE', 2),
            patch.object(RSStock.objects, 'bulk_create', wraps=RSStock.objects.bulk_create) as bulk_create,
        ):
            result = save_excel_stocks(items, warehouse.id, Logger())

        self.assertEqual(result, {'saved': 3, 'skipped': 0})
        self.assertEqual([len(call.args[0]) for call in bulk_create.call_args_list], [2, 1])
        self.assertEqual(RSStock.objects.count(), 3)

    def test_excel_duplicate_guid_items_are_skipped_before_product_save(self):
        items = [
            {'guid': 'DUP', 'brand_name': '4U', 'article': 'A1', 'name': 'Duplicate 1'},
            {'guid': 'DUP', 'brand_name': '4U', 'article': 'A1', 'name': 'Duplicate 2'},
            {'guid': 'OK', 'brand_name': '4U', 'article': 'A2', 'name': 'Unique'},
        ]

        filtered = skip_duplicate_guid_items(items, Logger())
        result = save_rossko_products(filtered, Logger(), update_raw_excel=True)

        self.assertIsNone(result)
        self.assertEqual([item['guid'] for item in filtered], ['OK'])
        self.assertFalse(RSProduct.objects.filter(guid='DUP').exists())
        self.assertTrue(RSProduct.objects.filter(guid='OK').exists())

    def test_product_card_returns_saved_product(self):
        product = save_product_card(
            {'mainPart': {'guid': 'CARD', 'brandName': '4U', 'partNumber': 'A1', 'goodsName': 'Card'}},
            Logger(),
        )

        self.assertEqual(product, RSProduct.objects.get(guid='CARD'))

    def test_crosses_do_not_create_unknown_products(self):
        brand = RSBrand.objects.create(name='4U')
        source = RSProduct.objects.create(guid='SRC', brand=brand, article='A1', name='Source')
        known_cross = RSProduct.objects.create(guid='KNOWN', brand=brand, article='A2', name='Known')
        response = {
            'crosses': [
                {
                    'guid': 'KNOWN',
                    'brandName': '4U',
                    'partNumber': 'A2',
                    'goodsName': 'Known',
                    'crossType': 'Replacement',
                },
                {
                    'guid': 'UNKNOWN',
                    'brandName': '4U',
                    'partNumber': 'A3',
                    'goodsName': 'Unknown',
                    'crossType': 'Replacement',
                },
            ]
        }

        result = save_crosses_response(source, response, logger=Logger())

        source.refresh_from_db()
        self.assertEqual(result, {'saved': 1, 'skipped': 1})
        self.assertEqual(source.raw_crosses, response)
        self.assertFalse(RSProduct.objects.filter(guid='UNKNOWN').exists())
        self.assertEqual(source.source_crosses.get().product, known_cross)


class WholesaleRublesTests(SimpleTestCase):
    """Оптовая цена в целых рублях: округление половины вверх, не floor."""

    def test_rounds_half_up(self):
        from decimal import Decimal

        from suppliers.rossko.publisher import wholesale_rubles

        self.assertEqual(wholesale_rubles(Decimal('99.49')), 99)
        self.assertEqual(wholesale_rubles(Decimal('99.50')), 100)
        self.assertEqual(wholesale_rubles(Decimal('100.00')), 100)


class AnalogueSectionMappingTests(SimpleTestCase):
    """Все известные секции кроссов Rossko замаплены явно."""

    def test_known_sections(self):
        from catalog.models import ProductRelationTypeChoices
        from suppliers.rossko.analogues import SECTION_TO_RELATION

        self.assertEqual(SECTION_TO_RELATION['crosses'], ProductRelationTypeChoices.CROSS)
        self.assertEqual(SECTION_TO_RELATION['originals'], ProductRelationTypeChoices.CROSS)
        self.assertEqual(SECTION_TO_RELATION['analogues'], ProductRelationTypeChoices.REPLACE)
        self.assertEqual(SECTION_TO_RELATION['kits'], ProductRelationTypeChoices.RELATED)


class RosskoAnalogueSyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth import get_user_model

        from seller.models import Seller
        from catalog.models import Brand, Category, PartType

        owner = get_user_model().objects.create_user(
            username='rossko-analogue-sync',
            email='rossko-analogue-sync@example.com',
            phone='+79990004002',
        )
        cls.seller = Seller.objects.create(
            owner=owner,
            name='Rossko analogue seller',
            slug='rossko-analogue-seller',
            inn='7707083903',
            kpp='770701002',
            ogrn='1027700142903',
        )
        cls.catalog_brand = Brand.objects.create(name='Rossko analogue brand', slug='rossko-analogue-brand')
        cls.category = Category.add_root(name='Rossko analogue category', slug='rossko-analogue-category')
        cls.part_type = PartType.objects.create(
            category=cls.category,
            name='Rossko analogue part',
            slug='rossko-analogue-part',
        )
        cls.rs_brand = RSBrand.objects.create(name='Rossko analogue brand', brand=cls.catalog_brand)

    def _make_linked_product(self, suffix):
        from catalog.models import Product

        catalog_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.part_type,
            sku=f'ROSSKO-{suffix}',
            name=f'Rossko product {suffix}',
            slug=f'rossko-product-{suffix.lower()}',
        )
        rs_product = RSProduct.objects.create(
            guid=f'ROSSKO-{suffix}',
            brand=self.rs_brand,
            article=suffix,
            name=f'Rossko product {suffix}',
            product=catalog_product,
        )
        return rs_product, catalog_product

    def test_full_sync_rebuilds_relations_in_small_batches(self):
        from catalog.models import ProductAnalogue, ProductAnalogueSource, ProductRelationTypeChoices
        from suppliers.rossko.models import RSCross
        from suppliers.rossko.analogues import sync_rossko_product_analogues

        source, source_product = self._make_linked_product('SOURCE')
        cross, cross_product = self._make_linked_product('CROSS')
        replacement, replacement_product = self._make_linked_product('REPLACE')
        related, related_product = self._make_linked_product('RELATED')
        _, stale_product = self._make_linked_product('STALE')

        RSCross.objects.create(source_product=source, product=cross, section='crosses')
        RSCross.objects.create(source_product=source, product=replacement, section='analogues')
        RSCross.objects.create(source_product=source, product=related, section='kits')
        ProductAnalogue.objects.create(
            product=source_product,
            analogue=stale_product,
            source=ProductAnalogueSource.ROSSKO,
            relation_type=ProductRelationTypeChoices.CROSS,
        )
        ProductAnalogue.objects.create(
            product=source_product,
            analogue=stale_product,
            source=ProductAnalogueSource.MANUAL,
            relation_type=ProductRelationTypeChoices.RELATED,
        )

        processed = sync_rossko_product_analogues(batch_size=2)

        self.assertEqual(processed, 5)
        self.assertCountEqual(
            ProductAnalogue.objects.filter(source=ProductAnalogueSource.ROSSKO).values_list(
                'product_id',
                'analogue_id',
                'relation_type',
            ),
            [
                (source_product.id, cross_product.id, ProductRelationTypeChoices.CROSS),
                (cross_product.id, source_product.id, ProductRelationTypeChoices.CROSS),
                (source_product.id, replacement_product.id, ProductRelationTypeChoices.REPLACE),
                (replacement_product.id, source_product.id, ProductRelationTypeChoices.REPLACE),
                (source_product.id, related_product.id, ProductRelationTypeChoices.RELATED),
            ],
        )
        self.assertTrue(ProductAnalogue.objects.filter(source=ProductAnalogueSource.MANUAL).exists())

    def test_partial_sync_restores_incoming_bidirectional_relations(self):
        from catalog.models import ProductAnalogue, ProductAnalogueSource, ProductRelationTypeChoices
        from suppliers.rossko.models import RSCross
        from suppliers.rossko.analogues import sync_rossko_product_analogues

        selected, selected_product = self._make_linked_product('SELECTED')
        related, related_product = self._make_linked_product('PARTIAL-RELATED')
        incoming, incoming_product = self._make_linked_product('INCOMING')
        _, untouched_product = self._make_linked_product('UNTOUCHED')
        _, untouched_related_product = self._make_linked_product('UNTOUCHED-RELATED')

        selected.raw_crosses = {'pair': [{'guid': related.guid, 'pairGuid': selected.guid}]}
        selected.save(update_fields=['raw_crosses'])
        RSCross.objects.create(source_product=incoming, product=selected, section='crosses')
        ProductAnalogue.objects.create(
            product=untouched_product,
            analogue=untouched_related_product,
            source=ProductAnalogueSource.ROSSKO,
            relation_type=ProductRelationTypeChoices.RELATED,
        )

        processed = sync_rossko_product_analogues(rs_product_ids=[selected.id], batch_size=2)

        self.assertEqual(processed, 4)
        self.assertCountEqual(
            ProductAnalogue.objects.filter(source=ProductAnalogueSource.ROSSKO).values_list(
                'product_id',
                'analogue_id',
                'relation_type',
            ),
            [
                (selected_product.id, related_product.id, ProductRelationTypeChoices.PAIR),
                (related_product.id, selected_product.id, ProductRelationTypeChoices.PAIR),
                (incoming_product.id, selected_product.id, ProductRelationTypeChoices.CROSS),
                (selected_product.id, incoming_product.id, ProductRelationTypeChoices.CROSS),
                (untouched_product.id, untouched_related_product.id, ProductRelationTypeChoices.RELATED),
            ],
        )

    def test_nested_pair_uses_pair_guid_and_tracks_latest_snapshot(self):
        from catalog.models import ProductAnalogue, ProductAnalogueSource, ProductRelationTypeChoices
        from suppliers.rossko.models import RSCross
        from suppliers.rossko.analogues import sync_rossko_product_analogues

        source, source_product = self._make_linked_product('SOURCE')
        replacement, replacement_product = self._make_linked_product('REPLACEMENT')
        source.raw_crosses = {
            'crosses': [
                {'guid': replacement.guid, 'crossType': 'Replacement', 'pairGuid': 'ROSSKO-PARTNER'},
                {'guid': 'ROSSKO-PARTNER', 'crossType': 'PairDetail', 'pairGuid': replacement.guid},
            ],
        }
        source.save(update_fields=['raw_crosses'])
        RSCross.objects.create(source_product=source, product=replacement, section='crosses', cross_type='Replacement')
        relations = ProductAnalogue.objects.filter(source=ProductAnalogueSource.ROSSKO)
        pair_relations = relations.filter(relation_type=ProductRelationTypeChoices.PAIR)
        sync_rossko_product_analogues(batch_size=2)
        self.assertFalse(pair_relations.exists())

        partner, partner_product = self._make_linked_product('PARTNER')
        RSCross.objects.create(source_product=source, product=partner, section='crosses', cross_type='PairDetail')
        ProductAnalogue.objects.create(
            product=source_product,
            analogue=partner_product,
            source=ProductAnalogueSource.ROSSKO,
            relation_type=ProductRelationTypeChoices.CROSS,
        )
        for _ in range(2):
            sync_rossko_product_analogues(rs_product_ids=[partner.id], batch_size=2)
        self.assertCountEqual(
            relations.values_list('product_id', 'analogue_id', 'relation_type'),
            [
                (source_product.id, replacement_product.id, ProductRelationTypeChoices.CROSS),
                (replacement_product.id, source_product.id, ProductRelationTypeChoices.CROSS),
                (replacement_product.id, partner_product.id, ProductRelationTypeChoices.PAIR),
                (partner_product.id, replacement_product.id, ProductRelationTypeChoices.PAIR),
            ],
        )

        source.raw_crosses = {'crosses': []}
        source.save(update_fields=['raw_crosses'])
        sync_rossko_product_analogues(rs_product_ids=[source.id], batch_size=2)
        self.assertFalse(pair_relations.exists())


class SaveRosskoCharacteristicsTests(TestCase):
    """Синк характеристик карточки: создание, обновление, удаление пропавших."""

    def _make_product(self) -> RSProduct:
        brand = RSBrand.objects.create(name='4U')
        return RSProduct.objects.create(guid='CHAR1', brand=brand, article='A1', name='Part')

    def test_creates_updates_and_deletes(self):
        from suppliers.rossko.etl import save_rossko_characteristics
        from suppliers.rossko.models import RSCharacteristic

        product = self._make_product()

        save_rossko_characteristics(
            product,
            [{'name': 'Ширина', 'value': '100'}, {'name': 'Цвет', 'value': 'красный'}],
            Logger(),
        )
        self.assertEqual(RSCharacteristic.objects.filter(product=product).count(), 2)

        changed = save_rossko_characteristics(product, [{'name': 'Ширина', 'value': '120'}], Logger())

        rows = {row.key.name: row.value for row in RSCharacteristic.objects.filter(product=product)}
        self.assertEqual(rows, {'Ширина': '120'})
        self.assertEqual(changed, 1)

    def test_unchanged_rows_not_touched(self):
        from suppliers.rossko.etl import save_rossko_characteristics
        from suppliers.rossko.models import RSCharacteristic

        product = self._make_product()
        raw = [{'name': 'Ширина', 'value': '100'}]
        save_rossko_characteristics(product, raw, Logger())
        updated_at = RSCharacteristic.objects.get(product=product).updated_at

        self.assertEqual(save_rossko_characteristics(product, raw, Logger()), 0)
        self.assertEqual(RSCharacteristic.objects.get(product=product).updated_at, updated_at)

    def test_saves_long_value_without_truncation(self):
        from suppliers.rossko.etl import save_rossko_characteristics
        from suppliers.rossko.models import RSCharacteristic

        product = self._make_product()
        long_value = 'Toyota 16100-09440 ' * 20

        save_rossko_characteristics(product, [{'name': 'OEM', 'value': long_value}], Logger())

        self.assertEqual(RSCharacteristic.objects.get(product=product).value, long_value.strip())


class DeactivateMissingExcelStocksTests(TestCase):
    """Позиции, пропавшие из полного фида, обнуляются по updated_at < cutoff."""

    def test_zeroes_untouched_rows_only(self):
        from datetime import timedelta

        from django.utils import timezone

        from suppliers.rossko.etl import deactivate_missing_excel_stocks

        brand = RSBrand.objects.create(name='4U')
        warehouse = RSWarehouse.objects.create(code='WH1', name='Основной')
        stale_product = RSProduct.objects.create(guid='OLD', brand=brand, article='A1', name='Old')
        protected_product = RSProduct.objects.create(guid='SKIPPED', brand=brand, article='A3', name='Skipped')
        protected = RSStock.objects.create(product=protected_product, warehouse=warehouse, base_price=100, inventory=9)
        fresh_product = RSProduct.objects.create(guid='NEW', brand=brand, article='A2', name='New')
        stale = RSStock.objects.create(product=stale_product, warehouse=warehouse, base_price=100, inventory=5)
        fresh = RSStock.objects.create(product=fresh_product, warehouse=warehouse, base_price=100, inventory=7)

        cutoff = timezone.now()
        RSStock.objects.filter(pk=stale.pk).update(updated_at=cutoff - timedelta(days=1))
        RSStock.objects.filter(pk=fresh.pk).update(updated_at=cutoff + timedelta(seconds=1))

        deactivated = deactivate_missing_excel_stocks(warehouse.id, cutoff, Logger(), excluded_guids={'SKIPPED'})

        self.assertEqual(deactivated, 1)
        stale.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual(stale.inventory, 0)
        self.assertEqual(fresh.inventory, 7)
        protected.refresh_from_db()
        self.assertEqual(protected.inventory, 9)
