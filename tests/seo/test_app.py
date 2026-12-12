from io import BytesIO, StringIO
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from contextlib import nullcontext
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, SimpleTestCase, override_settings
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.core.management import call_command

from constance.test import override_config

from seo.tasks import publish_google_product_feed
from seo.utils import normalize_canonical_url
from seo.context import SEOContext
from seo.json_ld import product_json_ld, organization_json_ld
from seo.resolver import resolve_strategy, apply_indexing_rules
from catalog.models import Category
from seo.strategies import HomeSEOStrategy, CatalogSEOStrategy
from seo.google_feed import google_item, GOOGLE_NAMESPACE, write_google_feed
from seo.yandex_feed import yandex_offer, CONDITION_REASON, CONDITION_QUALITY, write_yandex_feed
from project.sitemaps import CategorySitemap


SEARCH_BOT_HEADERS = {'user_agent': 'Googlebot/2.1 (+https://www.google.com/bot.html)'}


class CategorySitemapTests(TestCase):
    def test_items_include_product_category_and_its_ancestors_without_correlated_subquery(self):
        root = Category.add_root(name='Root', slug='root')
        child = root.add_child(name='Child', slug='child')
        products = SimpleNamespace()
        products.values_list = lambda *_args, **_kwargs: SimpleNamespace(distinct=lambda: [child.path])

        with patch('project.sitemaps.available_products', return_value=products):
            items = list(CategorySitemap().items())

        self.assertEqual({item.id for item in items}, {root.id, child.id})


class SEOResolverTests(SimpleTestCase):
    def test_resolves_home_and_catalog_strategies(self):
        self.assertIsInstance(resolve_strategy(SEOContext()), HomeSEOStrategy)
        self.assertIsInstance(
            resolve_strategy(SEOContext(category=SimpleNamespace())),
            CatalogSEOStrategy,
        )

    def test_inferred_generation_combination_is_indexable(self):
        ctx = SEOContext(
            mark=SimpleNamespace(),
            model=SimpleNamespace(),
            generation=SimpleNamespace(),
        )
        response = {'robots': 'index, follow'}

        apply_indexing_rules(ctx, response)

        self.assertEqual(response['robots'], 'index, follow')


@override_settings(DOMAIN='example.test')
class CanonicalURLTests(SimpleTestCase):
    def test_accepts_only_current_https_site(self):
        self.assertEqual(
            normalize_canonical_url('https://www.example.test/catalog#filters'),
            'https://www.example.test/catalog',
        )
        with self.assertRaises(ValueError):
            normalize_canonical_url('https://attacker.test/catalog')


@override_settings(DOMAIN='example.test')
class SEOEndpointTests(TestCase):
    def test_assetlinks_without_signing_certificate(self):
        with override_config(TWA_ANDROID_PACKAGE_NAME='ru.example.app', TWA_SHA256_CERT_FINGERPRINTS=''):
            response = self.client.get('/.well-known/assetlinks.json', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_assetlinks_declares_android_app_and_signing_certificates(self):
        fingerprints = [':'.join([byte] * 32) for byte in ('AB', 'CD')]
        with override_config(
            TWA_ANDROID_PACKAGE_NAME='ru.example.app', TWA_SHA256_CERT_FINGERPRINTS=', '.join(fingerprints).lower()
        ):
            response = self.client.get('/.well-known/assetlinks.json', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Content-Type'], 'application/json')
        self.assertEqual(
            response.json(),
            [
                {
                    'relation': [
                        'delegate_permission/common.handle_all_urls',
                        'delegate_permission/common.get_login_creds',
                    ],
                    'target': {
                        'namespace': 'android_app',
                        'package_name': 'ru.example.app',
                        'sha256_cert_fingerprints': fingerprints,
                    },
                },
            ],
        )

    def test_web_manifest_aliases_publish_configured_android_app(self):
        with override_config(TWA_ANDROID_PACKAGE_NAME=''):
            manifest = self.client.get('/manifest.json', secure=True)
        self.assertEqual(manifest.json()['related_applications'], [])

        with override_config(TWA_ANDROID_PACKAGE_NAME='ru.example.app'):
            legacy = self.client.get('/manifest.json', secure=True)
            canonical = self.client.get('/manifest.webmanifest', secure=True)
        self.assertEqual(canonical.status_code, 200)
        self.assertEqual(canonical.headers['Content-Type'], 'application/manifest+json')
        self.assertEqual(legacy.content, canonical.content)
        self.assertEqual(canonical.json()['id'], '/')
        self.assertFalse(canonical.json()['prefer_related_applications'])
        self.assertEqual(canonical.json()['related_applications'], [{'platform': 'play', 'id': 'ru.example.app'}])

    def test_manifest_assets_are_served_locally(self):
        manifest = self.client.get('/manifest.webmanifest', secure=True).json()
        for asset in manifest['icons'] + manifest['screenshots']:
            with self.subTest(path=asset['src']):
                self.assertTrue(asset['src'].startswith('/pwa/'))
                response = self.client.get(asset['src'], secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers['Content-Type'], asset['type'])
                self.assertTrue(response.streaming)
                self.assertTrue(b''.join(response.streaming_content))

    def test_pwa_route_only_serves_files_inside_asset_directory(self):
        for path in ('/pwa/icons/', '/pwa/missing.png', '/pwa/%2E%2E/%2E%2E/project/settings.py'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path, secure=True).status_code, 404)

    def test_public_site_metadata_endpoints(self):
        response = self.client.get('/robots.txt', secure=True)
        self.assertEqual(response.status_code, 200)

        response = self.client.get('/robots.txt', secure=True, headers=SEARCH_BOT_HEADERS)
        self.assertEqual(response.status_code, 200)

        for path in ('/llms.txt', '/.well-known/llms.txt'):
            with self.subTest(path=path):
                response = self.client.get(path, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'https://example.test/catalog/dvigatel-v-sbore-293c')
                self.assertNotContains(response, '/used')

        security = self.client.get('/.well-known/security.txt', secure=True)
        self.assertContains(security, 'Contact: mailto:developer@example.test')
        self.assertContains(security, 'Canonical: https://example.test/.well-known/security.txt')
        self.assertIn('Expires: ', security.content.decode())

        change_password = self.client.get('/.well-known/change-password', secure=True)
        self.assertRedirects(change_password, reverse('account_change_password'), fetch_redirect_response=False)

        passkeys = self.client.get('/.well-known/passkey-endpoints', secure=True)
        self.assertEqual(
            passkeys.json(),
            {
                'enroll': f'https://example.test{reverse("mfa_add_webauthn")}',
                'manage': f'https://example.test{reverse("mfa_list_webauthn")}',
            },
        )

        opensearch = self.client.get('/opensearch.xml', secure=True)
        self.assertEqual(opensearch.headers['Content-Type'], 'application/opensearchdescription+xml; charset=utf-8')
        document = ET.fromstring(opensearch.content)
        namespace = {'opensearch': 'http://a9.com/-/spec/opensearch/1.1/'}
        self.assertEqual(document.findtext('opensearch:ShortName', namespaces=namespace), 'ДВИГ.РУ')
        self.assertEqual(
            document.find('opensearch:Url', namespace).attrib['template'],
            'https://example.test/catalog?query={searchTerms}',
        )

        humans = self.client.get('/humans.txt', secure=True)
        self.assertContains(humans, 'Name: ДВИГ.РУ')

    def test_returns_home_meta(self):
        response = self.client.get('/api/seo/meta', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['robots'], 'index, follow')
        self.assertEqual(response.json()['canonical_url'], 'https://example.test/')
        website, store = response.json()['json_ld']
        self.assertEqual(store['@type'], ['Organization', 'OnlineStore'])
        self.assertEqual(website['publisher'], {'@id': store['@id']})

    def test_contacts_link_to_store_and_public_support(self):
        response = self.client.get('/api/seo/meta', {'page_type': 'contact'}, secure=True)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['canonical_url'], 'https://example.test/help/contacts')
        website, store, page = data['json_ld']
        self.assertEqual(page['@type'], 'ContactPage')
        self.assertEqual(page['isPartOf'], {'@id': website['@id']})
        self.assertEqual(store['contactPoint']['url'], page['url'])
        self.assertEqual(store['contactPoint']['email'], f'help@{settings.DOMAIN}')

    def test_sitemap_index_contains_dynamic_sections(self):
        self.assertEqual(self.client.get('/sitemap.xml', secure=True).status_code, 200)

        response = self.client.get('/sitemap.xml', secure=True, headers=SEARCH_BOT_HEADERS)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '/sitemap-products.xml')
        self.assertContains(response, '/sitemap-categories.xml')
        self.assertContains(response, '/sitemap-brands.xml')
        self.assertContains(response, '/sitemap-marks.xml')

        section = self.client.get('/sitemap-static.xml', secure=True, headers=SEARCH_BOT_HEADERS)
        self.assertEqual(section.status_code, 200)
        self.assertContains(section, '<loc>https://example.test/</loc>')
        self.assertContains(section, '<loc>https://example.test/help/contacts</loc>')

    def test_vehicle_catalog_query_uses_exists_without_distinct(self):
        ctx = SEOContext(mark=SimpleNamespace(pk=1))

        sql = str(CatalogSEOStrategy(ctx)._products().query)

        self.assertIn('EXISTS', sql)
        self.assertNotIn('SELECT DISTINCT', sql)

    @override_settings(DOMAIN='dvig.su')
    def test_test_domain_hides_full_sitemap_from_anonymous_users(self):
        sitemap_index = self.client.get('/sitemap.xml', secure=True, headers=SEARCH_BOT_HEADERS)
        product_sitemap = self.client.get('/sitemap-products.xml', secure=True, headers=SEARCH_BOT_HEADERS)

        self.assertNotContains(sitemap_index, '/sitemap-products.xml')
        self.assertContains(sitemap_index, '/sitemap-static.xml')
        self.assertContains(product_sitemap, '<loc>https://dvig.su/</loc>')
        self.assertIn('private', product_sitemap.headers['Cache-Control'])
        self.assertIn('no-store', product_sitemap.headers['Cache-Control'])

    @override_settings(DOMAIN='dvig.su')
    def test_test_domain_shows_full_sitemap_to_superusers(self):
        user = get_user_model().objects.create_superuser(
            username='seo-superuser',
            email='seo-superuser@example.com',
            phone='+79990000001',
            first_name='Иван',
            last_name='Иванов',
        )
        self.client.force_login(user)

        sitemap_index = self.client.get('/sitemap.xml', secure=True, headers=SEARCH_BOT_HEADERS)
        product_sitemap = self.client.get('/sitemap-products.xml', secure=True, headers=SEARCH_BOT_HEADERS)

        self.assertContains(sitemap_index, '/sitemap-products.xml')
        self.assertNotContains(product_sitemap, '<loc>https://dvig.su/</loc>')
        self.assertIn('private', sitemap_index.headers['Cache-Control'])
        self.assertIn('no-store', sitemap_index.headers['Cache-Control'])

    def test_catalog_reference_etag_returns_not_modified(self):
        response = self.client.get('/api/catalog/categories', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('ETag', response)

        not_modified = self.client.get(
            '/api/catalog/categories',
            secure=True,
            headers={'if_none_match': response['ETag']},
        )

        self.assertEqual(not_modified.status_code, 304)
        self.assertEqual(not_modified.content, b'')


@override_settings(DOMAIN='example.test', STATIC_URL='https://cdn.example.test/static/')
class ProductJSONLDTests(SimpleTestCase):
    def test_marketplace_offer_uses_real_seller_and_condition(self):
        product = SimpleNamespace(
            name='Фара',
            description='Передняя фара',
            pictures=SimpleNamespace(all=list),
            sku='SKU-1',
            effective_oem_codes=[],
            category=SimpleNamespace(get_all_ancestors_name=lambda: ['Оптика', 'Фары']),
            is_used=True,
            brand_id=None,
            min_price=12_500,
            in_stock=True,
            is_active=True,
            seller=SimpleNamespace(name='Авторазбор', slug='seller', pk=7, is_active=True),
        )

        data = product_json_ld(SEOContext(product=product, canonical_url='https://example.test/products/fara-1'))

        self.assertEqual(data['offers']['seller']['name'], 'Авторазбор')
        self.assertEqual(data['offers']['itemCondition'], 'https://schema.org/UsedCondition')
        self.assertNotIn('mpn', data)
        self.assertNotIn('image', data)
        self.assertNotIn('aggregateRating', data)

        product.brand_id = 2
        product.brand = SimpleNamespace(name='LUZAR')
        product.effective_oem_codes = ['ORIGINAL-1', 'ORIGINAL-2']
        product.seo_barcodes = [SimpleNamespace(value_string='4006381333931')]
        product.seo_pictures = [SimpleNamespace(is_active=True, image=SimpleNamespace(url='/media/fara.webp'))]
        data = product_json_ld(SEOContext(product=product))

        self.assertEqual(data['mpn'], 'SKU-1')
        self.assertIn({'@type': 'PropertyValue', 'name': 'OEM', 'value': 'ORIGINAL-1'}, data['additionalProperty'])
        self.assertIn({'@type': 'PropertyValue', 'name': 'OEM', 'value': 'ORIGINAL-2'}, data['additionalProperty'])
        self.assertEqual(data['gtin13'], '4006381333931')
        self.assertEqual(data['image'], ['https://example.test/media/fara.webp'])

        product.offer_price = 9990
        data = product_json_ld(SEOContext(product=product))
        self.assertEqual(data['offers']['price'], 9990)
        del product.offer_price

        product.seo_barcodes = [SimpleNamespace(value_string='4006381333932')]
        product.min_price = 0
        data = product_json_ld(SEOContext(product=product))
        self.assertNotIn('gtin13', data)
        self.assertNotIn('offers', data)

    def test_organization_links_to_the_public_return_policy(self):
        data = organization_json_ld()
        self.assertEqual(data['hasMerchantReturnPolicy']['merchantReturnLink'], 'https://example.test/help/returns')

    def test_organization_describes_shipping_across_russia(self):
        data = organization_json_ld()['hasShippingService']
        self.assertEqual(data['@type'], 'ShippingService')
        self.assertEqual(data['@id'], 'https://example.test/#shipping-service')
        self.assertEqual(
            data['shippingConditions']['shippingDestination'],
            {'@type': 'DefinedRegion', 'addressCountry': 'RU'},
        )


@override_settings(DOMAIN='example.test')
class ProductFeedTests(SimpleTestCase):
    @patch('seo.tasks.call_command')
    def test_google_task_publishes_the_feed(self, call_export):
        publish_google_product_feed.run()
        call_export.assert_called_once_with('export_google_products', publish=True)

    def make_product(self):
        return SimpleNamespace(
            pk=23,
            slug='fara',
            name='Фара & отражатель',
            description='<p>Описание фары</p>',
            is_used=False,
            is_discounted=False,
            brand_id=2,
            brand=SimpleNamespace(name='LUZAR'),
            sku='SKU-1',
            min_price=5600,
            category_id=11,
            seo_pictures=[SimpleNamespace(is_active=True, image=SimpleNamespace(url='/media/fara.webp'))],
        )

    @patch('seo.yandex_feed.Product.objects.filter')
    @patch('seo.yandex_feed.Category.objects.only')
    def test_feed_is_valid_xml_with_stable_id_and_real_offer(self, categories, products):
        categories.return_value.order_by.return_value = [
            SimpleNamespace(pk=10, name='Оптика', path='0001'),
            SimpleNamespace(pk=11, name='Фары', path='00010001'),
        ]
        queryset = products.return_value.select_related.return_value.prefetch_related.return_value
        queryset.order_by.return_value.iterator.return_value = [self.make_product()]
        stream = BytesIO()
        self.assertEqual(write_yandex_feed(stream), (1, 0))
        root = ET.fromstring(stream.getvalue())
        self.assertEqual(root.tag, 'yml_catalog')
        self.assertEqual(root.find('./shop/categories/category[@id="11"]').attrib['parentId'], '10')
        offer = root.find('./shop/offers/offer')
        self.assertEqual(offer.attrib, {'id': '23', 'available': 'true'})
        self.assertEqual(offer.findtext('name'), 'Фара & отражатель')
        self.assertEqual(offer.findtext('description'), 'Описание фары')
        self.assertEqual(offer.findtext('price'), '5600')
        self.assertEqual(offer.findtext('currencyId'), 'RUR')
        self.assertEqual(offer.findtext('url'), 'https://example.test/product/fara-23')
        self.assertEqual(offer.findtext('picture'), 'https://example.test/media/fara.webp')
        self.assertEqual(offer.findtext('vendorCode'), 'SKU-1')

    def test_used_offer_requires_condition_and_real_photo(self):
        product = self.make_product()
        product.is_used = True
        product.yml_condition = []
        self.assertIsNone(yandex_offer(product))
        product.yml_condition = [
            SimpleNamespace(attribute=SimpleNamespace(name=CONDITION_QUALITY), value_string='good'),
            SimpleNamespace(attribute=SimpleNamespace(name=CONDITION_REASON), value_string='Царапины на корпусе'),
        ]
        self.assertEqual(yandex_offer(product).find('./condition').get('type'), 'preowned')
        with patch('seo.yandex_feed.INCLUDE_USED_PRODUCTS', False):
            self.assertIsNone(yandex_offer(product))
        product.seo_pictures = []
        self.assertIsNone(yandex_offer(product))

    def test_yandex_offer_limits_title_and_description_and_fills_empty_description(self):
        product = self.make_product()
        product.name = f'<b>{"Ф" * 160}</b>'
        product.description = f'<p>{"О" * 3100}</p>'
        offer = yandex_offer(product)
        self.assertEqual(offer.findtext('name'), 'Ф' * 150)
        self.assertEqual(offer.findtext('description'), 'О' * 3000)

        product.description = '<p> </p>'
        self.assertEqual(yandex_offer(product).findtext('description'), 'Ф' * 150)

    @patch('seo.google_feed.products_for_feed')
    def test_google_rss_uses_merchant_namespace_and_used_condition(self, products):
        product = self.make_product()
        product.is_used = True
        product.seo_barcodes = [SimpleNamespace(value_string='4006381333931')]
        products.return_value.iterator.return_value = [product]
        stream = BytesIO()
        self.assertEqual(write_google_feed(stream), (1, 0))
        root = ET.fromstring(stream.getvalue())
        self.assertEqual((root.tag, root.get('version')), ('rss', '2.0'))
        item = root.find('./channel/item')
        fields = {node.tag.removeprefix(f'{{{GOOGLE_NAMESPACE}}}'): node.text for node in item}
        self.assertEqual(fields['id'], '23')
        self.assertEqual(fields['title'], 'Фара & отражатель')
        self.assertEqual(fields['description'], 'Описание фары')
        self.assertEqual(fields['price'], '5600 RUB')
        self.assertEqual(fields['availability'], 'in_stock')
        self.assertEqual(fields['condition'], 'used')
        self.assertEqual(fields['gtin'], '4006381333931')
        self.assertEqual(fields['link'], 'https://example.test/product/fara-23')

        product.is_used = False
        product.is_discounted = True
        self.assertIsNone(google_item(product))
        product.is_discounted = False
        product.seo_pictures = []
        self.assertIsNone(google_item(product))

    @patch('seo.feed_export.redis_lock', return_value=nullcontext())
    @patch('seo.feed_export.PublicMediaStorage')
    def test_publish_uses_a_stable_public_filename_for_each_feed(self, storage_class, lock):
        def generate_sample(stream):
            stream.write(b'<yml_catalog/>')
            return 0, 0

        storage = storage_class.return_value
        storage.save.side_effect = lambda name, stream: name if stream.read() == b'<yml_catalog/>' else ''
        storage.url.side_effect = lambda name: f'https://cdn.example.test/media/{name}'
        for provider in ('yandex', 'google'):
            output = StringIO()
            command = f'export_{provider}_products'
            with patch(f'seo.management.commands.{command}.Command.write_feed', side_effect=generate_sample):
                call_command(command, publish=True, stdout=output)
            self.assertIn(f'https://cdn.example.test/media/feeds/{provider}-products.xml', output.getvalue())
            self.assertIn('Выгружено: 0', output.getvalue())
        self.assertEqual(lock.call_count, 2)


@override_settings(DOMAIN='example.test')
class StorefrontContractTests(TestCase):
    def test_product_meta_only_lists_pickup_points_for_the_published_offer(self):
        from datetime import time

        from pickup.models import PickupPointType, PickupPointWorkingHours
        from catalog.models import Product
        from tests.order.test_app import OrderTestBase

        factory = OrderTestBase()
        owner = factory.create_user(1)
        city = factory.create_city()
        other_city = factory.create_city(2)
        seller, warehouse, _ = factory.create_seller_stack(owner, city, 1)
        _, expensive_warehouse, _ = factory.create_seller_stack(owner, other_city, 2)
        product = factory.create_product(seller)
        factory.create_stock(product, warehouse, price=1000)
        factory.create_stock(product, expensive_warehouse, price=2000)
        Product.objects.filter(pk=product.pk).update(in_stock=True, min_price=1000)
        available = factory.create_pickup_point(owner, city)
        unconnected = factory.create_pickup_point(owner, city, 2)
        expensive = factory.create_pickup_point(owner, other_city, 3)
        factory.connect_pickup_point(warehouse, available)
        factory.connect_pickup_point(expensive_warehouse, expensive)
        available.point_type = PickupPointType.objects.create(code='test-network', name='Тестовая сеть')
        available.save(update_fields=['point_type'])
        PickupPointWorkingHours.objects.create(pickup_point=available, weekday=1, opens_at=time(9), closes_at=time(18))

        response = self.client.get('/api/seo/meta', {'product_id': product.pk}, secure=True)
        self.assertEqual(response.status_code, 200)
        offer = next(node['offers'] for node in response.json()['json_ld'] if node['@type'] == 'Product')
        self.assertEqual(offer['price'], 1000)
        self.assertEqual([point['name'] for point in offer['availableAtOrFrom']], [available.name])
        place = offer['availableAtOrFrom'][0]
        self.assertEqual(place['@type'], 'Place')
        self.assertEqual(place['address']['addressCountry'], 'RU')
        self.assertEqual(place['openingHoursSpecification'][0]['opens'], '09:00')
        self.assertEqual(place['additionalProperty']['value'], 'Тестовая сеть')
        self.assertNotContains(response, unconnected.name)

    def test_feed_and_product_api_use_the_same_price_and_picture(self):
        from catalog.models import Picture, Product
        from tests.order.test_app import OrderTestBase

        factory = OrderTestBase()
        seller, _, _ = factory.create_seller_stack(factory.create_user(1), factory.create_city(), 1)
        product = factory.create_product(seller)
        Product.objects.filter(pk=product.pk).update(in_stock=True, min_price=6480)
        Picture.objects.create(product=product, image='seo/fara.webp', source='storage')
        response = self.client.get('/api/seo/meta', {'product_id': product.pk}, secure=True)
        self.assertEqual(response.status_code, 200)
        product_meta = next(item for item in response.json()['json_ld'] if item['@type'] == 'Product')
        page_meta = next(item for item in response.json()['json_ld'] if item['@type'] == 'WebPage')
        self.assertEqual(page_meta['mainEntity'], {'@id': product_meta['@id']})
        card = self.client.get(f'/api/catalog/products/{product.pk}', secure=True)
        self.assertEqual(card.status_code, 200)
        self.assertEqual(card.json()['min_price'], product_meta['offers']['price'])
        self.assertTrue(card.json()['in_stock'])

        stream = BytesIO()
        self.assertEqual(write_yandex_feed(stream), (1, 0))
        offer = ET.fromstring(stream.getvalue()).find('./shop/offers/offer')
        self.assertEqual(int(offer.findtext('price')), product_meta['offers']['price'])
        self.assertEqual(offer.findtext('picture'), product_meta['image'][0])
        self.assertEqual(offer.findtext('url'), response.json()['canonical_url'])

        stream = BytesIO()
        self.assertEqual(write_google_feed(stream), (1, 0))
        item = ET.fromstring(stream.getvalue()).find('./channel/item')
        ns = {'g': GOOGLE_NAMESPACE}
        self.assertEqual(item.findtext('g:price', namespaces=ns), f'{product_meta["offers"]["price"]} RUB')
        self.assertEqual(item.findtext('g:image_link', namespaces=ns), product_meta['image'][0])
        self.assertEqual(item.findtext('g:link', namespaces=ns), response.json()['canonical_url'])

    def test_filter_sitemaps_include_only_available_indexable_combinations(self):
        from catalog.models import Product, ProductVehicleFitment
        from vehicle.models import Mark, Model, Generation
        from tests.order.test_app import OrderTestBase

        factory = OrderTestBase()
        seller, _, _ = factory.create_seller_stack(factory.create_user(1), factory.create_city(), 1)
        product = factory.create_product(seller)
        Product.objects.filter(pk=product.pk).update(in_stock=True, min_price=1000)
        mark = Mark.objects.create(name='Mark', slug='mark')
        model = Model.objects.create(mark=mark, name='Model', slug='model')
        generation = Generation.objects.create(model=model, name='Generation', slug='generation', number=1)
        fitment = ProductVehicleFitment.objects.create(product=product, generation=generation)
        category = f'{product.category.slug}-{product.category_id}c'
        segments = f'{mark.slug}-{mark.pk}mark/{model.slug}-{model.pk}m/{generation.slug}-{generation.pk}g'
        cases = {
            'category-part-types': (
                f'/catalog/{category}?part_type_id={product.part_type_id}',
                {'category_id': product.category_id, 'part_type_id': product.part_type_id},
            ),
            'category-brands': (
                f'/catalog/{category}?brand_id={product.brand_id}',
                {'category_id': product.category_id, 'brand_id': product.brand_id},
            ),
            'category-part-type-generations': (
                f'/catalog/{category}/{segments}?part_type_id={product.part_type_id}',
                {
                    'category_id': product.category_id,
                    'part_type_id': product.part_type_id,
                    'generation_id': generation.pk,
                },
            ),
        }
        for section, (path, params) in cases.items():
            with self.subTest(section=section):
                response = self.client.get(f'/sitemap-{section}.xml', secure=True)
                locations = [node.text for node in ET.fromstring(response.content).findall('{*}url/{*}loc')]
                self.assertEqual(locations, [f'https://example.test{path}'])
                meta = self.client.get('/api/seo/meta', params, secure=True).json()
                self.assertEqual(meta['robots'], 'index, follow')
                self.assertEqual(meta['canonical_url'], locations[0])

        fitment.is_active = False
        fitment.save(update_fields=['is_active'])
        response = self.client.get('/sitemap-category-part-type-generations.xml', secure=True)
        self.assertNotContains(response, '<loc>')
        Product.objects.filter(pk=product.pk).update(in_stock=False)
        response = self.client.get('/sitemap-category-brands.xml', secure=True)
        self.assertNotContains(response, '<loc>')

    def test_robots_excludes_private_routes_and_keeps_sitemap(self):
        response = self.client.get('/robots.txt', secure=True)
        self.assertContains(response, 'Sitemap: https://example.test/sitemap.xml')
        self.assertContains(response, 'Disallow: /chat')
        self.assertContains(response, 'Disallow: /search-history')
        self.assertNotContains(response, 'Disallow: /catalog')

    def test_brands_sitemap_contains_indexable_part_manufacturer_urls(self):
        from urllib.parse import parse_qs, urlsplit

        from catalog.models import Brand, Product
        from tests.order.test_app import OrderTestBase

        factory = OrderTestBase()
        seller, _, _ = factory.create_seller_stack(factory.create_user(1), factory.create_city(), 1)
        product = factory.create_product(seller)
        Product.objects.filter(pk=product.pk).update(in_stock=True, min_price=1000)
        Brand.objects.create(name='Без товаров', slug='empty-brand')
        response = self.client.get('/sitemap-brands.xml', secure=True)
        self.assertEqual(response.status_code, 200)
        namespace = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
        urls = [node.text for node in ET.fromstring(response.content).findall('sm:url/sm:loc', namespace)]
        self.assertEqual(urls, [f'https://example.test/catalog?brand_id={product.brand_id}'])
        meta = self.client.get('/api/seo/meta', parse_qs(urlsplit(urls[0]).query), secure=True)
        self.assertEqual(meta.status_code, 200)
        self.assertEqual(meta.json()['robots'], 'index, follow')
        self.assertEqual(meta.json()['canonical_url'], urls[0])
        seller.is_active = False
        seller.save(update_fields=['is_active'])
        response = self.client.get('/sitemap-brands.xml', secure=True)
        self.assertNotContains(response, f'brand_id={product.brand_id}')

    def test_seller_refinements_search_and_pagination_prevent_indexing(self):
        from tests.order.test_app import OrderTestBase

        factory = OrderTestBase()
        city = factory.create_city()
        seller, _, _ = factory.create_seller_stack(factory.create_user(1), city, 1)
        canonical = f'https://example.test/shop/{seller.pk}'
        base = self.client.get('/api/seo/meta', {'seller_id': seller.pk}, secure=True)
        self.assertEqual(base.json()['robots'], 'index, follow')
        for params in (
            {'page': 2},
            {'query': 'двигатель'},
            {'sort': 'price'},
            {'price_min': 100},
            {'manufacturer': ['555', '556']},
            {'condition': 'used'},
        ):
            with self.subTest(params=params):
                response = self.client.get('/api/seo/meta', {'seller_id': seller.pk, **params}, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['robots'], 'noindex, follow')
                self.assertEqual(response.json()['canonical_url'], canonical)

    def test_vehicle_paths_and_manufacturer_have_distinct_meanings(self):
        from seo.frontend_urls import mark_path, brand_path, model_path, canonical_url, category_path, generation_path

        mark = SimpleNamespace(pk=7, slug='subaru')
        model = SimpleNamespace(pk=3284, slug='alcyone')
        generation = SimpleNamespace(pk=10, slug='first')
        category = SimpleNamespace(pk=1, slug='service')
        self.assertEqual(category_path(category), '/catalog/service-1c')
        self.assertEqual(canonical_url(SEOContext(category=category)), 'https://example.test/catalog/service-1c')
        self.assertEqual(mark_path(mark), '/catalog/subaru-7mark')
        self.assertEqual(model_path(model), '/catalog/alcyone-3284m')
        self.assertEqual(generation_path(generation), '/catalog/first-10g')
        self.assertEqual(brand_path(mark), '/catalog?brand_id=7')
        for field, suffix in [('body', 'k'), ('engine', 'e'), ('modification', 'mod')]:
            with self.subTest(field=field):
                ctx = SEOContext(**{field: SimpleNamespace(pk=12, slug='selected')})
                self.assertEqual(canonical_url(ctx), f'https://example.test/catalog/selected-12{suffix}')

    def test_all_storefront_refinements_prevent_indexing(self):
        filters = {
            'in_stock': 'true',
            'delivery': 'today',
            'price_min': '1',
            'price_max': '20',
            'min-price': '1',
            'max-price': '20',
            'manufacturer': ['555', '556'],
            'condition': 'new',
            'is_used': 'false',
            'origin': 'analog',
            'is_original': 'false',
            'has_photos': 'true',
            'top_shops': 'true',
            'rating_min': '4.5',
            'has_return': 'true',
        }
        for name, value in filters.items():
            with self.subTest(name=name):
                response = self.client.get('/api/seo/meta', {'page_type': 'catalog', name: value}, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['robots'], 'noindex, follow')
                self.assertEqual(response.json()['canonical_url'], 'https://example.test/catalog')

    def test_vehicle_mark_and_part_brand_have_independent_filters(self):
        from catalog.models import Brand
        from vehicle.models import Mark

        mark = Mark.objects.create(name='Subaru', slug='subaru')
        brand = Brand.objects.create(name='Manufacturer', slug='manufacturer')
        response = self.client.get('/api/seo/meta', {'mark_id': mark.pk}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Subaru', response.json()['title'])
        self.assertEqual(response.json()['canonical_url'], f'https://example.test/catalog/subaru-{mark.pk}mark')
        manufacturer = self.client.get('/api/seo/meta', {'brand_id': brand.pk}, secure=True)
        self.assertEqual(manufacturer.status_code, 200)
        self.assertIn('Manufacturer', manufacturer.json()['title'])
        combined = self.client.get('/api/seo/meta', {'mark_id': mark.pk, 'brand_id': brand.pk}, secure=True)
        self.assertEqual(combined.status_code, 200)
        self.assertIn('Subaru', combined.json()['title'])
        self.assertIn('Manufacturer', combined.json()['title'])
        self.assertEqual(
            combined.json()['canonical_url'],
            f'https://example.test/catalog/subaru-{mark.pk}mark?brand_id={brand.pk}',
        )
        self.assertEqual(Mark.objects.get(pk=mark.pk).name, 'Subaru')
        self.assertEqual(Brand.objects.get(pk=brand.pk).name, 'Manufacturer')

    def test_empty_catalog_is_explicit_and_separate_from_home(self):
        response = self.client.get('/api/seo/meta', {'page_type': 'catalog'}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['canonical_url'], 'https://example.test/catalog')
        website, _, collection, breadcrumbs = response.json()['json_ld']
        self.assertEqual(collection['@type'], 'CollectionPage')
        self.assertEqual(collection['isPartOf'], {'@id': website['@id']})
        self.assertEqual(collection['breadcrumb'], {'@id': breadcrumbs['@id']})
        home = self.client.get('/api/seo/meta', secure=True)
        self.assertEqual(home.json()['canonical_url'], 'https://example.test/')

    def test_search_keeps_catalog_canonical_without_sharing_its_graph_id(self):
        response = self.client.get('/api/seo/meta', {'page_type': 'catalog', 'query': 'oil & air'}, secure=True)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['robots'], 'noindex, follow')
        self.assertEqual(data['canonical_url'], 'https://example.test/catalog')
        *_, page = data['json_ld']
        self.assertEqual(page['@type'], 'SearchResultsPage')
        self.assertEqual(page['@id'], 'https://example.test/catalog?query=oil+%26+air#webpage')

    def test_openapi_has_one_vehicle_mark_parameter(self):
        user = get_user_model().objects.create_user(
            username='mark-contract-admin',
            email='mark-contract@example.test',
            phone='+79990000301',
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_login(user)
        response = self.client.get('/api/openapi.json', secure=True)
        self.assertEqual(response.status_code, 200)
        operation = response.json()['paths']['/api/seo/meta']['get']
        names = [item['name'] for item in operation['parameters']]
        self.assertEqual(names.count('mark_id'), 1)
        self.assertIn('brand_id', names)
        self.assertNotIn('filter_contract', names)
