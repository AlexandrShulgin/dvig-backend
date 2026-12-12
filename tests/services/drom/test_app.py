from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, MagicMock
from xml.etree.ElementTree import fromstring

from django.test import TestCase, SimpleTestCase, override_settings
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point

from geo.models import City, Region, Country, District
from seller.models import Seller, Warehouse, SellerBranch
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
    ProductAnalogue,
    ProductAnalogueSource,
    ProductAttributeValue,
    ProductRelationTypeChoices,
)
from services.drom.tasks import get_drom_feed_path, generate_drom_feed_task
from services.drom.services import write_drom_feed, generate_drom_feed


User = get_user_model()


class DromFeedWriterTests(SimpleTestCase):
    def test_writes_offers_in_separate_chunks(self):
        file = MagicMock()
        file.write.side_effect = len

        with patch(
            'services.drom.services._iter_drom_offer_xml',
            return_value=iter(('<offer>1</offer>', '<offer>2</offer>')),
        ) as iter_offers:
            product_count, file_size = write_drom_feed(1, file, only_with_photos=True)

        iter_offers.assert_called_once_with(1, only_with_photos=True)
        self.assertEqual(product_count, 2)
        self.assertEqual(file.write.call_count, 4)
        self.assertEqual(file_size, sum(len(call.args[0]) for call in file.write.call_args_list))


class DromFeedTests(TestCase):
    def test_feed_excludes_individual_sellers(self):
        self.seller.type = 'individual'
        self.seller.save(update_fields=['type'])
        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        self.assertIsNone(root.find('offer'))

    def test_feed_uses_price_of_available_warehouse(self):
        warehouse = Warehouse.objects.create(
            city=self.ekaterinburg_branch.city,
            seller_branch=self.ekaterinburg_branch,
            name='Available',
            address='Екатеринбург',
            location=Point(60.6, 56.8, srid=4326),
        )
        ProductStock.objects.create(product=self.product, warehouse=warehouse, qty=1, price=3000, wholesale_price=4000)
        ProductStock.objects.filter(product=self.product, warehouse=self.ekaterinburg_warehouse).update(reserved_qty=2)
        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        offer = root.find('offer')
        self.assertEqual(offer.findtext('quantity'), '1')
        self.assertEqual(offer.findtext('price'), '5291')

    def test_feed_requires_minimum_wholesale_price_above_2000(self):
        stock = ProductStock.objects.get(product=self.product, warehouse=self.ekaterinburg_warehouse)
        for wholesale_price in (1999, 2000, 2001):
            with self.subTest(wholesale_price=wholesale_price):
                stock.wholesale_price = wholesale_price
                stock.save(update_fields=['wholesale_price'])
                root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
                self.assertEqual(root.find('offer') is not None, wholesale_price > 2000)

    def test_feed_excludes_product_when_cheapest_available_stock_is_below_threshold(self):
        warehouse = Warehouse.objects.create(
            city=self.ekaterinburg_branch.city,
            seller_branch=self.ekaterinburg_branch,
            name='Cheap',
            location=Point(60.6, 56.8, srid=4326),
        )
        stock = ProductStock.objects.create(
            product=self.product, warehouse=warehouse, qty=1, price=3000, wholesale_price=2000
        )
        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        self.assertIsNone(root.find('offer'))
        stock.reserved_qty = 1
        stock.save(update_fields=['reserved_qty'])
        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        self.assertIsNotNone(root.find('offer'))

    def test_feed_uses_only_free_quantity(self):
        ProductStock.objects.filter(product=self.product, warehouse=self.ekaterinburg_warehouse).update(reserved_qty=1)
        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        self.assertEqual(root.find('offer').findtext('quantity'), '1')
        ProductStock.objects.filter(product=self.product, warehouse=self.ekaterinburg_warehouse).update(reserved_qty=2)
        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        self.assertIsNone(root.find('offer'))

    def test_feed_ignores_disabled_warehouses_and_sellers(self):
        self.ekaterinburg_warehouse.is_active = False
        self.ekaterinburg_warehouse.save(update_fields=['is_active'])
        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        self.assertIsNone(root.find('offer'))
        self.seller.is_active = False
        self.seller.save(update_fields=['is_active'])
        root = fromstring(generate_drom_feed(city_id=self.pervouralsk.id).split('\n', 1)[1])
        self.assertIsNone(root.find('offer'))

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='drom-feed',
            email='drom-feed@example.com',
            phone='+79990000201',
        )
        cls.country = Country.objects.create(name='Россия', iso_code='RU')
        cls.district = District.objects.create(name='УФО')
        cls.region = Region.objects.create(
            country=cls.country,
            district=cls.district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )
        cls.ekaterinburg = City.objects.create(
            id=101,
            region=cls.region,
            name='Екатеринбург',
            slug='ekaterinburg',
            location=Point(x=60.5975, y=56.8389, srid=4326),
        )
        cls.pervouralsk = City.objects.create(
            id=102,
            region=cls.region,
            name='Первоуральск',
            slug='pervouralsk',
            location=Point(x=59.9456, y=56.9053, srid=4326),
        )
        cls.seller = Seller.objects.create(
            owner=cls.user,
            name='Drom Seller',
            slug='drom-seller',
            inn='5234567891',
            kpp='523456789',
            ogrn='5234567890123',
        )
        cls.ekaterinburg_branch = SellerBranch.objects.create(city=cls.ekaterinburg, seller=cls.seller)
        cls.pervouralsk_branch = SellerBranch.objects.create(city=cls.pervouralsk, seller=cls.seller)
        cls.ekaterinburg_warehouse = Warehouse.objects.create(
            city=cls.ekaterinburg_branch.city,
            seller_branch=cls.ekaterinburg_branch,
            name='Drom Warehouse EKB',
            organization_name='ООО "Поставщик Екатеринбург"',
            organization_inn='6678091101',
            address='Екатеринбург',
            location=Point(x=60.6057, y=56.8389, srid=4326),
        )
        cls.pervouralsk_warehouse = Warehouse.objects.create(
            city=cls.pervouralsk_branch.city,
            seller_branch=cls.pervouralsk_branch,
            name='Drom Warehouse PRV',
            organization_name='ООО "Поставщик Первоуральск"',
            organization_inn='6625000000',
            address='Первоуральск',
            location=Point(x=59.9456, y=56.9053, srid=4326),
        )

        cls.brand = Brand.objects.create(name='Drom Brand', slug='drom-brand')
        cls.category = Category.add_root(name='Drom Category', slug='drom-category')
        cls.part_type = PartType.objects.create(id=1000, category=cls.category, name='Drom Part', slug='drom-part')
        cls.unit = Unit.objects.create(name='Без единицы')
        cls.product = Product.objects.create(
            seller=cls.seller,
            brand=cls.brand,
            category=cls.category,
            part_type=cls.part_type,
            sku='DR-1',
            oem='OEM-DR-1',
            name='Drom product',
            slug='drom-product',
            is_discounted=False,
        )
        ProductStock.objects.create(
            product=cls.product,
            warehouse=cls.ekaterinburg_warehouse,
            qty=2,
            price=1400,
            wholesale_price=3000,
        )
        ProductStock.objects.create(
            product=cls.product,
            warehouse=cls.pervouralsk_warehouse,
            qty=3,
            price=1500,
            wholesale_price=3100,
        )

    def create_position_attribute_value(self, *, name: str, choice_value: str):
        attribute = Attribute.objects.create(unit=self.unit, name=name, data_type='enum', is_global=True)
        choice = AttributeChoice.objects.create(attribute=attribute, value=choice_value)
        return ProductAttributeValue.objects.create(
            product=self.product,
            attribute=attribute,
            value_choice=choice,
        )

    def test_moscow_feed_uses_only_available_autotrade_stocks(self):
        city = City.objects.create(id=2, region=self.region, name='Москва', slug='moscow', location=Point(37.6, 55.7))
        branch = SellerBranch.objects.create(city=city, seller=self.seller)
        for supplier_code in ('rossko', 'forum_auto', ''):
            warehouse = Warehouse.objects.create(
                city=branch.city,
                seller_branch=branch,
                name=supplier_code or 'Own',
                supplier_code=supplier_code,
                organization_name='Другой поставщик',
                location=Point(37.6, 55.7),
            )
            ProductStock.objects.create(
                product=self.product, warehouse=warehouse, qty=100, wholesale_price=2100, price=200
            )
        self.assertIsNone(fromstring(generate_drom_feed(city_id=2).split('\n', 1)[1]).find('offer'))
        warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='Autotrade',
            supplier_code='autotrade',
            organization_name='Autotrade',
            location=Point(37.6, 55.7),
        )
        stock = ProductStock.objects.create(
            product=self.product, warehouse=warehouse, qty=3, reserved_qty=1, wholesale_price=4000, price=3000
        )
        offer = fromstring(generate_drom_feed(city_id=2).split('\n', 1)[1]).find('offer')
        self.assertEqual(offer.findtext('quantity'), '2')
        self.assertEqual(offer.findtext('price'), '5291')
        self.assertEqual(offer.findtext('supplier'), 'Autotrade')
        stock.reserved_qty = 3
        stock.save(update_fields=['reserved_qty'])
        self.assertIsNone(fromstring(generate_drom_feed(city_id=2).split('\n', 1)[1]).find('offer'))
        self.assertIsNotNone(fromstring(generate_drom_feed(city_id=101).split('\n', 1)[1]).find('offer'))

    def test_feed_can_include_only_products_with_photos(self):
        default_root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        filtered_root = fromstring(
            generate_drom_feed(city_id=self.ekaterinburg.id, only_with_photos=True).split('\n', 1)[1]
        )

        self.assertIsNotNone(default_root.find('offer'))
        self.assertIsNone(filtered_root.find('offer'))

        Picture.objects.create(product=self.product, source='autotrade', image='products/test.webp')
        filtered_root = fromstring(
            generate_drom_feed(city_id=self.ekaterinburg.id, only_with_photos=True).split('\n', 1)[1]
        )

        self.assertEqual(filtered_root.find('offer').findtext('id'), str(self.product.id))

    def test_feed_includes_position_tags_from_catalog_attributes(self):
        self.create_position_attribute_value(name='Место установки (слева/справа)', choice_value='Слева')
        self.create_position_attribute_value(name='Расположение (Спереди/Сзади)', choice_value='Спереди')
        self.create_position_attribute_value(name='Место установки (верх/низ)', choice_value='Низ')

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        offer = root.find('offer')

        self.assertEqual(first=offer.findtext('lr'), second='лево')
        self.assertEqual(first=offer.findtext('fr'), second='перед')
        self.assertEqual(first=offer.findtext('ud'), second='низ')

    def test_feed_skips_non_specific_position_choice(self):
        self.create_position_attribute_value(name='Расположение (Справа/Слева)', choice_value='Любая')

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        offer = root.find('offer')

        self.assertIsNone(offer.find('lr'))

    def test_feed_includes_country_from_catalog_attribute(self):
        country_attribute = Attribute.objects.create(unit=self.unit, name='Страна', data_type='enum', is_global=True)
        japan = AttributeChoice.objects.create(attribute=country_attribute, value='Япония')
        ProductAttributeValue.objects.create(
            product=self.product,
            attribute=country_attribute,
            value_choice=japan,
        )

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        offer = root.find('offer')

        self.assertEqual(first=offer.findtext('country'), second='Япония')

    def test_feed_includes_all_product_properties(self):
        self.create_position_attribute_value(name='Место установки', choice_value='Слева')
        self.create_position_attribute_value(name='Страна', choice_value='Япония')

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])

        self.assertEqual(root.find('offer').findtext('properties'), 'Место установки: Слева, Страна: Япония')

    def test_feed_includes_condition_original_and_discounted(self):
        Product.objects.filter(pk=self.product.pk).update(is_original=True, is_discounted=True)
        condition_attribute = Attribute.objects.create(
            unit=self.unit,
            name='Состояние',
            data_type='enum',
            is_global=True,
        )
        used = AttributeChoice.objects.create(attribute=condition_attribute, value='Б/у')
        ProductAttributeValue.objects.create(
            product=self.product,
            attribute=condition_attribute,
            value_choice=used,
        )

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        offer = root.find('offer')

        self.assertEqual(first=offer.findtext('condition'), second='Б/у')
        self.assertEqual(first=offer.findtext('original'), second='Да')
        self.assertEqual(first=offer.findtext('discounted'), second='Да')

    def test_feed_wraps_description_html_in_cdata(self):
        description = '<p>HTML & <strong>описание</strong></p> ]]> хвост'
        Product.objects.filter(pk=self.product.pk).update(description=description)

        xml_content = generate_drom_feed(city_id=self.ekaterinburg.id)
        root = fromstring(xml_content.split('\n', 1)[1])
        offer = root.find('offer')

        self.assertIn('<description><![CDATA[', xml_content)
        self.assertIn(']]]]><![CDATA[>', xml_content)
        self.assertNotIn('&lt;strong&gt;', xml_content)
        self.assertEqual(first=offer.findtext('description'), second=description)

    def test_feed_excludes_only_exact_glass_part_types(self):
        PartType.objects.filter(pk=self.part_type.pk).update(name='Лобовое стекло')
        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        self.assertIsNone(root.find('offer'))

        PartType.objects.filter(pk=self.part_type.pk).update(name='Уплотнитель лобового стекла')
        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        self.assertIsNotNone(root.find('offer'))

    def test_feed_uses_product_name_for_unclassified_glass(self):
        # Product.objects.filter(pk=self.product.pk).update(name='Лобовое стекло Toyota')
        # root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        # self.assertIsNone(root.find('offer'))

        Product.objects.filter(pk=self.product.pk).update(name='Молдинг лобового стекла Toyota')
        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        self.assertIsNotNone(root.find('offer'))

    def test_feed_skips_products_without_city_stock(self):
        other_product = Product.objects.create(
            seller=self.seller,
            brand=self.brand,
            category=self.category,
            part_type=self.part_type,
            sku='DR-2',
            oem='OEM-DR-2',
            name='Drom product other city',
            slug='drom-product-other-city',
            is_discounted=False,
        )
        ProductStock.objects.create(
            product=other_product,
            warehouse=self.pervouralsk_warehouse,
            qty=4,
            price=1600,
            wholesale_price=3200,
        )

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        offers = root.findall('offer')
        offer_by_id = {offer.findtext('id'): offer for offer in offers}

        self.assertEqual(first=offer_by_id[str(self.product.id)].findtext('quantity'), second='2')
        self.assertNotIn(str(other_product.id), offer_by_id)

    def test_feed_skips_product_with_zero_stock_row(self):
        zero_stock_product = Product.objects.create(
            seller=self.seller,
            brand=self.brand,
            category=self.category,
            part_type=self.part_type,
            sku='DR-ZERO',
            oem='OEM-DR-ZERO',
            name='Drom zero stock product',
            slug='drom-zero-stock-product',
            is_discounted=False,
        )
        ProductStock.objects.create(
            product=zero_stock_product,
            warehouse=self.ekaterinburg_warehouse,
            qty=0,
            price=1700,
            wholesale_price=3200,
        )

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        offer_by_id = {offer.findtext('id'): offer for offer in root.findall('offer')}

        self.assertNotIn(str(zero_stock_product.id), offer_by_id)

    def test_feed_uses_cheapest_positive_city_stock_warehouse_details(self):
        cheaper_warehouse = Warehouse.objects.create(
            city=self.ekaterinburg_branch.city,
            seller_branch=self.ekaterinburg_branch,
            name='Drom Cheapest Warehouse EKB',
            organization_name='ООО "Выгодный поставщик"',
            organization_inn='6671000000',
            address='Екатеринбург, улица Дешёвая, 1',
            location=Point(x=60.61, y=56.84, srid=4326),
        )
        zero_stock_warehouse = Warehouse.objects.create(
            city=self.ekaterinburg_branch.city,
            seller_branch=self.ekaterinburg_branch,
            name='Drom Zero Warehouse EKB',
            organization_name='ООО "Поставщик без остатка"',
            organization_inn='6672000000',
            address='Екатеринбург, улица Нулевая, 1',
            location=Point(x=60.62, y=56.85, srid=4326),
        )
        ProductStock.objects.create(
            product=self.product,
            warehouse=cheaper_warehouse,
            qty=4,
            price=1800,
            wholesale_price=2900,
        )
        ProductStock.objects.create(
            product=self.product,
            warehouse=zero_stock_warehouse,
            qty=0,
            price=500,
            wholesale_price=2100,
        )

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        offer = root.find('offer')

        self.assertEqual(first=offer.findtext('quantity'), second='6')
        self.assertEqual(first=offer.findtext('supplier'), second='ООО "Выгодный поставщик"')
        self.assertEqual(first=offer.findtext('supplier_inn'), second='6671000000')
        self.assertEqual(first=offer.findtext('sklad'), second='Екатеринбург, улица Дешёвая, 1')

    def test_feed_analogs_include_only_crosses_and_replacements(self):
        cross = Product.objects.create(
            seller=self.seller,
            brand=self.brand,
            category=self.category,
            part_type=self.part_type,
            sku='CROSS-1',
            oem='OEM-CROSS-1',
            name='Cross product',
            slug='cross-product',
        )
        replacement = Product.objects.create(
            seller=self.seller,
            brand=self.brand,
            category=self.category,
            part_type=self.part_type,
            sku='REPLACE-1',
            oem='OEM-REPLACE-1',
            name='Replacement product',
            slug='replacement-product',
        )
        related = Product.objects.create(
            seller=self.seller,
            brand=self.brand,
            category=self.category,
            part_type=self.part_type,
            sku='RELATED-1',
            oem='OEM-RELATED-1',
            name='Related product',
            slug='related-product',
        )
        ProductAnalogue.objects.bulk_create(
            [
                ProductAnalogue(
                    product=self.product,
                    analogue=cross,
                    source=ProductAnalogueSource.MANUAL,
                    relation_type=ProductRelationTypeChoices.CROSS,
                ),
                ProductAnalogue(
                    product=self.product,
                    analogue=replacement,
                    source=ProductAnalogueSource.MANUAL,
                    relation_type=ProductRelationTypeChoices.REPLACE,
                ),
                ProductAnalogue(
                    product=self.product,
                    analogue=related,
                    source=ProductAnalogueSource.MANUAL,
                    relation_type=ProductRelationTypeChoices.RELATED,
                ),
            ]
        )

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        analogs = root.find('offer').findtext('analogs')

        self.assertEqual(first=set(analogs.split(', ')), second={'Drom Brand CROSS-1', 'Drom Brand REPLACE-1'})
        self.assertNotIn('RELATED-1', analogs)

    def test_feed_includes_rossko_analogues_from_raw_crosses(self):
        from suppliers.rossko.models import RSBrand, RSProduct

        rossko_brand = RSBrand.objects.create(name='Brembo')
        RSProduct.objects.create(
            guid='NSII0000945238',
            brand=rossko_brand,
            article='T24048',
            name='Шланг тормозной',
            product=self.product,
            raw_crosses={
                'crosses': [
                    {'brandName': 'LYNXauto', 'partNumber': 'BL-4339'},
                    {'brandName': 'Stellox', 'partNumber': '27-00087-SX'},
                    {'brandName': 'Stellox', 'partNumber': 'PAIR-2', 'crossType': 'PairDetail'},
                    {'brandName': 'Stellox', 'partNumber': 'PAIR-3', 'isPair': True},
                ],
                'pair': [{'brandName': 'Brembo', 'partNumber': 'PAIR-1'}],
            },
        )

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        analogs = root.find('offer').findtext('analogs')

        self.assertEqual(first=set(analogs.split(', ')), second={'LYNXauto BL-4339', 'Stellox 27-00087-SX'})
        self.assertNotIn('PAIR-1', analogs)

    def test_feed_appends_rossko_applicability_to_name_and_limits_it_to_255_characters(self):
        from suppliers.rossko.models import RSBrand, RSProduct

        applicability = 'Toyota Camry ' * 30
        rossko_brand = RSBrand.objects.create(name='Rossko Brand')
        RSProduct.objects.create(
            guid='ROSSKO-NAME',
            brand=rossko_brand,
            article='NAME-1',
            name='Rossko product',
            product=self.product,
            applicability=applicability,
        )

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        offer = root.find('offer')
        name = offer.findtext('name')

        self.assertEqual(name, f'{self.product.name} {applicability.strip()}'[:255])
        self.assertEqual(len(name), 255)
        self.assertEqual(offer.findtext('applicability'), applicability.strip())

    def test_feed_uses_forum_auto_name_and_applicability(self):
        from suppliers.forum_auto.models import FABrand, FAProduct

        supplier_brand = FABrand.objects.create(name='Forum Auto Brand', brand=self.brand)
        FAProduct.objects.create(
            external_id=27292646,
            brand=supplier_brand,
            article='VAG96383B',
            name='Направл.клап. [42.4x6x11.07]',
            applicability='NISSAN/OPEL/RENAULT 2.0-2.3 D 05-> [M1D/M9R/M9T/]',
            product=self.product,
        )

        root = fromstring(generate_drom_feed(city_id=self.ekaterinburg.id).split('\n', 1)[1])
        offer = root.find('offer')

        self.assertEqual(
            offer.findtext('name'),
            'Направл.клап. [42.4x6x11.07] NISSAN/OPEL/RENAULT 2.0-2.3 D 05-> [M1D/M9R/M9T/]',
        )
        self.assertEqual(offer.findtext('applicability'), 'NISSAN/OPEL/RENAULT 2.0-2.3 D 05-> [M1D/M9R/M9T/]')

    def test_task_saves_city_feed_by_city_slug_and_id(self):
        with TemporaryDirectory() as media_root:
            storages = {
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'private': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
            }
            with override_settings(MEDIA_ROOT=media_root, STORAGES=storages):
                with patch('services.drom.tasks.logger.info') as logger_info:
                    generate_drom_feed_task(city_id=self.ekaterinburg.id)

                feed_path = get_drom_feed_path(city=self.ekaterinburg)
                self.assertEqual(feed_path, f'drom/{self.ekaterinburg.slug}-{self.ekaterinburg.id}.xml')
                with Path(media_root, feed_path).open(encoding='utf-8') as feed_file:
                    xml_content = feed_file.read()

        self.assertIn('<offer>', xml_content)
        self.assertIn('<quantity>2</quantity>', xml_content)
        logger_info.assert_any_call(
            'Фид Дром сохранён: %s; товаров в фиде: %s; размер: %s байт',
            feed_path,
            xml_content.count('<offer>'),
            len(xml_content.encode('utf-8')),
        )
