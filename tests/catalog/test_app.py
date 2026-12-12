import json

from io import StringIO
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from importlib import import_module
from unittest.mock import patch

from django.db import connection
from django.apps import apps
from django.test import TestCase, RequestFactory, SimpleTestCase
from django.urls import reverse
from django.contrib import admin
from django.core.cache import cache
from django.test.utils import CaptureQueriesContext
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.contrib.auth.models import Permission

from openpyxl import Workbook
from constance.test import override_config

from catalog.admin import ProductAdmin
from catalog.tasks import refresh_showcase_city_offers_task
from seller.models import Seller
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
    CategoryAttribute,
    normalize_product_sku,
    ProductAttributeValue,
    ProductVehicleFitment,
    GrammaticalFormChoices,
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
    Complectation,
    GenerationStage,
)
from catalog.schemas import (
    ProductSchema,
    ProductSuggestSchema,
    ProductSummarySchema,
    ProductListItemSchema,
    ProductStockOptionSchema,
    ProductStockPublicSchema,
    ProductStockWarehouseSchema,
)
from catalog.showcase import city_offers_subtitle, city_offers_cache_key
from catalog.controllers import (
    ProductController,
    CatalogBrandController,
    CatalogCategoryController,
    UsedPartsPartTypeController,
)
from common.autocomplete import DependentAutocompleteJsonView
from suppliers.shatem.models import SMBrand, SMProduct
from suppliers.forum_auto.models import FABrand, FAProduct
from catalog.templatetags.catalog_admin_tree import tree_context


User = get_user_model()


class PartTypeGrammaticalFormTests(SimpleTestCase):
    def test_choices_use_english_values_and_russian_labels(self):
        self.assertEqual(
            dict(GrammaticalFormChoices.choices),
            {
                'masculine': 'Мужской род',
                'feminine': 'Женский род',
                'neuter': 'Средний род',
                'plural': 'Множественное число',
            },
        )

    def test_migration_detects_common_part_type_forms(self):
        from pymorphy3 import MorphAnalyzer

        migration = import_module('catalog.migrations.0014_parttype_grammatical_form')
        morph_analyzer = MorphAnalyzer()
        expected_forms = {
            'Диск тормозной': 'masculine',
            'Опора двигателя': 'feminine',
            'Стекло двери': 'neuter',
            'Тормозные колодки': 'plural',
            'ШРУС': 'masculine',
        }

        for part_type_name, expected_form in expected_forms.items():
            with self.subTest(part_type_name=part_type_name):
                self.assertEqual(
                    migration._detect_grammatical_form(part_type_name, morph_analyzer),
                    expected_form,
                )


class ProductSchemaTests(SimpleTestCase):
    def test_products_and_stocks_expose_timestamps(self):
        for schema in (
            ProductSchema,
            ProductSummarySchema,
            ProductSuggestSchema,
            ProductListItemSchema,
            ProductStockOptionSchema,
            ProductStockPublicSchema,
        ):
            with self.subTest(schema=schema.__name__):
                self.assertIn('created_at', schema.model_fields)
                self.assertIn('updated_at', schema.model_fields)

    def test_stock_warehouse_city_and_public_image_url(self):
        from django.contrib.gis.geos import Point

        city = SimpleNamespace(
            id=1,
            name='Екатеринбург',
            name_loct='Екатеринбурге',
            name_gent='Екатеринбурга',
            slug='ekaterinburg',
            timezone=None,
            is_capital=True,
            is_city=True,
        )
        warehouse = SimpleNamespace(
            id=1,
            name='Склад',
            address='Екатеринбург',
            location=Point(x=60.6057, y=56.8389, srid=4326),
            seller_branch_id=1,
            seller_branch=SimpleNamespace(city=city),
        )
        product = SimpleNamespace(
            prefetched_pictures=[SimpleNamespace(image=SimpleNamespace(url='https://cdn.example/media/product.webp'))]
        )

        self.assertIn('stock_items', ProductListItemSchema.model_fields)
        self.assertIn('images', ProductSchema.model_fields)
        self.assertIs(ProductStockWarehouseSchema.resolve_city(warehouse), city)
        self.assertIsNone(ProductStockWarehouseSchema.resolve_city(SimpleNamespace(seller_branch_id=None)))
        self.assertEqual(
            ProductListItemSchema.resolve_images(product),
            ['https://cdn.example/media/product.webp'],
        )
        self.assertEqual(
            ProductSchema.resolve_images(product),
            ['https://cdn.example/media/product.webp'],
        )
        self.assertEqual(
            ProductStockWarehouseSchema.model_validate(warehouse).model_dump(mode='json')['location'],
            {
                'srid': 4326,
                'longitude': 60.6057,
                'latitude': 56.8389,
            },
        )


class UnitModelTests(TestCase):
    def test_str_uses_symbol_when_present(self):
        unit = Unit(name='миллиметр', symbol='мм')

        self.assertEqual(first=str(unit), second='миллиметр (мм)')

    def test_str_uses_name_without_symbol(self):
        unit = Unit(name='без единицы')

        self.assertEqual(first=str(unit), second='без единицы')


class CategoryShowcaseTests(TestCase):
    @patch('catalog.showcase.cache')
    def test_showcase_localizes_count_and_russian_plural_forms(self, cache_mock):
        city = SimpleNamespace(pk=41, name_loct='в Москве')
        cache_mock.add.return_value = False
        for count, expected in (
            (None, 'Предложения в Москве'),
            (0, 'Предложения в Москве'),
            (11, '11 предложений в Москве'),
            (22, '22 предложения в Москве'),
            (101, '101 предложение в Москве'),
            (1920209, '1\xa0920\xa0209 предложений в Москве'),
        ):
            with self.subTest(count=count):
                cache_mock.get.return_value = count
                self.assertEqual(city_offers_subtitle(city), (expected, False))

        city = SimpleNamespace(pk=41, name='Москва', name_loct='', name_gent='из Москвы')
        cache_mock.get.return_value = 0
        self.assertEqual(city_offers_subtitle(city), ('Предложения в Москве', False))

    def test_showcase_defaults_hide_subtitle_and_skip_product_queries(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get('/api/catalog/category-showcase', secure=True)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIsNone(payload['subtitle'])
        self.assertFalse(payload['offers_count_pending'])
        rows = payload['categories']['rows']
        self.assertEqual([len(row) for row in rows], [6, 6])
        self.assertEqual(rows[-1][-1]['type'], 'all_categories')
        self.assertFalse(rows[0][0]['show_title'])
        self.assertFalse(any('catalog_product' in query['sql'] for query in queries))


class CategoryAdminTreeContextTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = Category.add_root(name='Root', slug='root')
        cls.child = cls.root.add_child(name='Child', slug='child')
        cls.user = User.objects.create_superuser(
            username='category-admin',
            email='category-admin@example.com',
            phone='+79990000115',
            password='password',
        )

    def test_category_admin_loads_treebeard_controls(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse('admin:catalog_category_changelist'), secure=True)
        model_admin = admin.site._registry[Category]

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'treebeard/treebeard-admin.')
        self.assertContains(response, 'id="tree-context"')
        self.assertContains(response, 'id="has-change-permission" value="1"')
        self.assertContains(response, 'height: 45px')
        self.assertContains(response, 'text-align: left')
        self.assertEqual(model_admin.list_display[:2], ('name_display', 'id'))
        self.assertNotIn('code', model_admin.list_display)
        self.assertNotIn('slug', model_admin.list_display)

    def test_category_autocomplete_limits_queries_and_preserves_tree_labels(self):
        for index in range(23):
            self.root.add_child(name=f'Option {index:02}', slug=f'option-{index}')

        def check_query(execute, sql, params, many, context):
            if sql.startswith('SELECT') and 'FROM "catalog_category"' in sql:
                self.assertNotIn('"catalog_product"', sql)
                self.assertNotIn('"catalog_categoryattribute"', sql)
                if 'COUNT(*)' not in sql:
                    self.assertRegex(sql, r'\bLIMIT (?:[1-9]|1[0-9]|20)\b')
            return execute(sql, params, many, context)

        cases = (('Option', 1, 20, True), ('Option', 2, 3, False), ('', 1, 20, True), ('Missing', 1, 0, False))
        for term, page, expected_size, more in cases:
            request = RequestFactory().get(
                '/admin/autocomplete/',
                {'app_label': 'catalog', 'model_name': 'product', 'field_name': 'category', 'term': term, 'page': page},
            )
            request.user = self.user
            with connection.execute_wrapper(check_query):
                response = DependentAutocompleteJsonView.as_view(admin_site=admin.site)(request)
            payload = json.loads(response.content)
            self.assertEqual(len(payload['results']), expected_size)
            self.assertEqual(payload['pagination']['more'], more)
            if term == 'Option':
                self.assertTrue(all(item['text'].startswith('- Option ') for item in payload['results']))
            elif not term:
                self.assertIn(' Root', [item['text'] for item in payload['results']])

    def test_category_admin_ajax_children_use_unfold_boolean_icons(self):
        self.client.force_login(self.user)

        url = f'{reverse("admin:catalog_category_changelist")}children/{self.root.pk}/'
        response = self.client.get(url, secure=True)

        self.assertEqual(response.status_code, 200)
        result_html = response.json()['result_html']
        self.assertIn('material-symbols-outlined', result_html)
        self.assertIn('check_small', result_html)

    def test_category_move_form_places_product_category_last_at_root(self):
        last_root = Category.add_root(name='Last root', slug='last-root')
        form_class = admin.site._registry[Category].form
        form = form_class(
            data={
                'name': self.child.name,
                'slug': self.child.slug,
                'node_type': 'product',
                'treebeard_position': 'right',
                'treebeard_ref_node': last_root.pk,
            },
            instance=self.child,
        )

        self.assertTrue(form.is_valid(), form.errors)
        child = form.save()
        self.assertTrue(child.is_root())
        self.assertEqual(child.node_type, 'product')
        self.assertEqual(Category.get_last_root_node().pk, child.pk)
        self.assertNotIn(child.pk, form.fields['treebeard_ref_node'].queryset.values_list('pk', flat=True))

    def test_product_categories_follow_sections_at_each_level(self):
        product_root = Category.add_root(name='Product root', slug='product-root', node_type='product')
        nested_section = product_root.add_child(name='Nested section', slug='nested-section', node_type='section')
        product_root.move(self.root, pos='left')
        self.root.refresh_from_db()
        self.child.refresh_from_db()
        product_child = self.root.add_child(name='Product child', slug='product-child', node_type='product')
        product_child.move(self.child, pos='left')
        section = self.root.add_child(name='Last section', slug='last-section', node_type='section')
        last_product = self.root.add_child(name='Last product', slug='last-product', node_type='product')
        expected_children = [self.child.pk, section.pk, product_child.pk, last_product.pk]

        self.client.force_login(self.user)
        url = reverse('admin:catalog_category_changelist')
        response = self.client.get(url, secure=True)
        root_ids = [item.pk for item in response.context['cl'].result_list]
        self.assertLess(root_ids.index(self.root.pk), root_ids.index(product_root.pk))
        response = self.client.get(f'{url}children/{self.root.pk}/', secure=True)
        self.assertEqual([int(item['node-id']) for item in response.json()['tree_context']], expected_children)

        tree = CatalogCategoryController()._get_json_categories()
        root_ids = [item['id'] for item in tree]
        self.assertLess(root_ids.index(self.root.pk), root_ids.index(product_root.pk))
        root = next(item for item in tree if item['id'] == self.root.pk)
        self.assertEqual([item['id'] for item in root['children']], expected_children)
        product = next(item for item in tree if item['id'] == product_root.pk)
        self.assertEqual([item['id'] for item in product['children']], [nested_section.pk])

    def test_category_admin_drag_preserves_manual_sibling_order(self):
        self.client.force_login(self.user)
        sibling = self.root.add_child(name='Zulu', slug='zulu')
        url = f'{reverse("admin:catalog_category_changelist")}move/'

        response = self.client.post(
            url, {'node': sibling.pk, 'target': self.child.pk, 'relation': 'sibling'}, secure=True
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(self.root.get_children().values_list('pk', flat=True)), [sibling.pk, self.child.pk])
        sibling.refresh_from_db()
        sibling.name = 'ZZZ renamed'
        sibling.save()
        self.assertEqual(list(self.root.get_children().values_list('pk', flat=True)), [sibling.pk, self.child.pk])

        tree = CatalogCategoryController()._get_json_categories(category=self.root)
        self.assertEqual([node['id'] for node in tree[0]['children']], [sibling.pk, self.child.pk])

    def test_category_admin_drag_preserves_root_order(self):
        self.client.force_login(self.user)
        expected_order = list(Category.get_root_nodes().values_list('pk', flat=True))
        sibling = Category.add_root(name='Zulu', slug='zulu')
        expected_order.insert(expected_order.index(self.root.pk), sibling.pk)
        url = f'{reverse("admin:catalog_category_changelist")}move/'

        response = self.client.post(
            url, {'node': sibling.pk, 'target': self.root.pk, 'relation': 'sibling'}, secure=True
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(Category.get_root_nodes().values_list('pk', flat=True)), expected_order)

    def test_category_admin_drag_requires_change_permission(self):
        from django.contrib.auth.models import Permission

        user = User.objects.create_user(username='category-viewer', phone='+79990000116', is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename='view_category', content_type__app_label='catalog'))
        self.client.force_login(user)
        response = self.client.get(reverse('admin:catalog_category_changelist'), secure=True)
        self.assertContains(response, 'id="has-change-permission" value="0"')
        url = f'{reverse("admin:catalog_category_changelist")}move/'
        original_paths = list(Category.objects.values_list('pk', 'path'))

        response = self.client.post(
            url, {'node': self.child.pk, 'target': self.root.pk, 'relation': 'sibling'}, secure=True
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(list(Category.objects.values_list('pk', 'path')), original_paths)

    def test_category_admin_drag_moves_subtree_and_rejects_cycles(self):
        self.client.force_login(self.user)
        target = Category.add_root(name='Target', slug='target')
        url = f'{reverse("admin:catalog_category_changelist")}move/'

        response = self.client.post(url, {'node': self.root.pk, 'target': target.pk, 'relation': 'child'}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.root.refresh_from_db()
        self.child.refresh_from_db()
        self.assertEqual(self.root.get_parent().pk, target.pk)
        self.assertEqual(self.child.get_parent().pk, self.root.pk)
        response = self.client.post(url, {'node': target.pk, 'target': self.child.pk, 'relation': 'child'}, secure=True)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Category.find_problems(), ([], [], [], [], []))

    def test_tree_context_uses_loaded_paths_without_parent_queries(self):
        """Проверяет построение контекста дерева админки без дополнительных запросов к БД."""

        nodes = list(Category.objects.filter(path__startswith=self.root.path).order_by('path'))
        cl = SimpleNamespace(result_list=nodes, model=Category, model_admin=admin.site._registry[Category])

        with self.assertNumQueries(0):
            context = tree_context(cl, SimpleNamespace(user=self.user))

        self.assertEqual(
            first=context,
            second=[
                {'node-id': str(self.root.pk), 'parent-id': 0, 'level': 1, 'has-children': 1, 'can-change': 1},
                {
                    'node-id': str(self.child.pk),
                    'parent-id': self.root.pk,
                    'level': 2,
                    'has-children': 0,
                    'can-change': 1,
                },
            ],
        )


class PartTypeAdminFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        category = Category.add_root(name='Filters', slug='filters')
        cls.empty = PartType.objects.create(category=category, name='Empty', slug='empty')
        PartType.objects.create(
            category=category,
            name='Masculine',
            slug='masculine',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        cls.user = User.objects.create_superuser(
            username='part-type-admin',
            email='part-type-admin@example.com',
            phone='+79990000116',
            password='password',
        )

    def test_part_type_autocomplete_skips_product_counts_and_preserves_pagination(self):
        for index in range(24):
            PartType.objects.create(category=self.empty.category, name=f'ГБО {index:02}', slug=f'gbo-{index}')

        def check_query(execute, sql, params, many, context):
            if sql.startswith('SELECT') and 'FROM "catalog_parttype"' in sql:
                self.assertNotIn('"catalog_product"', sql)
            return execute(sql, params, many, context)

        cases = (('гбо', 1, 20, True), ('гбо', 2, 4, False), ('', 1, 20, True), ('Missing', 1, 0, False))
        for term, page, expected_size, more in cases:
            with self.subTest(term=term, page=page):
                request = RequestFactory().get(
                    '/admin/autocomplete/',
                    {
                        'app_label': 'japancar',
                        'model_name': 'jcparttype',
                        'field_name': 'part_type',
                        'term': term,
                        'page': page,
                    },
                )
                request.user = self.user
                with connection.execute_wrapper(check_query):
                    response = DependentAutocompleteJsonView.as_view(admin_site=admin.site)(request)
                self.assertEqual(response.status_code, 200)
                payload = json.loads(response.content)
                self.assertEqual(len(payload['results']), expected_size)
                self.assertEqual(payload['pagination']['more'], more)
                if term == 'гбо':
                    self.assertTrue(all(item['text'].startswith('ГБО ') for item in payload['results']))

    def test_can_filter_part_types_with_empty_grammatical_form(self):
        self.client.force_login(self.user)

        response = self.client.get(
            reverse('admin:catalog_parttype_changelist'),
            {'grammatical_form__isempty': '1'},
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertQuerySetEqual(
            response.context['cl'].queryset,
            PartType.objects.filter(grammatical_form=''),
            ordered=False,
        )
        self.assertEqual(response.context['cl'].queryset.get(pk=self.empty.pk).product_total, 0)


class CategoryAttributeHierarchyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = Category.add_root(name='Parts', slug='parts')
        cls.child = cls.root.add_child(name='Suspension', slug='suspension')
        cls.leaf_a = cls.child.add_child(name='Front suspension', slug='front-suspension')
        cls.leaf_b = cls.child.add_child(name='Rear suspension', slug='rear-suspension')
        cls.unit = Unit.objects.create(name='без ед.')
        cls.attribute = Attribute.objects.create(unit=cls.unit, name='Место установки', data_type='string')
        cls.other_attribute = Attribute.objects.create(unit=cls.unit, name='Материал', data_type='string')
        cls.global_attribute = Attribute.objects.create(
            unit=cls.unit,
            name='Вес',
            data_type='float',
            is_filterable=False,
            is_global=True,
        )

    def test_leaf_category_attribute_syncs_to_ancestors(self):
        """Проверяет синхронизацию атрибута листовой категории вверх по дереву (явный вызов, без сигналов)."""

        CategoryAttribute.objects.create(
            category=self.leaf_a,
            attribute=self.attribute,
            is_required_in_category=True,
            sort_order=30,
        )
        CategoryAttribute.sync_category_and_ancestors(self.leaf_a)

        child_attribute = CategoryAttribute.objects.get(category=self.child, attribute=self.attribute)
        root_attribute = CategoryAttribute.objects.get(category=self.root, attribute=self.attribute)
        self.assertFalse(child_attribute.is_required_in_category)
        self.assertFalse(root_attribute.is_required_in_category)
        self.assertEqual(child_attribute.sort_order, 30)

        CategoryAttribute.objects.create(
            category=self.leaf_b,
            attribute=self.attribute,
            is_required_in_category=True,
            sort_order=10,
        )
        CategoryAttribute.sync_category_and_ancestors(self.leaf_b)

        child_attribute.refresh_from_db()
        root_attribute.refresh_from_db()
        self.assertTrue(child_attribute.is_required_in_category)
        self.assertTrue(root_attribute.is_required_in_category)
        self.assertEqual(child_attribute.sort_order, 10)

    def test_removing_last_leaf_category_attribute_removes_it_from_ancestors(self):
        """Проверяет удаление атрибута с родителей после удаления последней листовой привязки."""

        leaf_a_attribute = CategoryAttribute.objects.create(category=self.leaf_a, attribute=self.attribute)
        leaf_b_attribute = CategoryAttribute.objects.create(category=self.leaf_b, attribute=self.attribute)
        CategoryAttribute.sync_category_and_ancestors(self.leaf_a)
        CategoryAttribute.sync_category_and_ancestors(self.leaf_b)

        leaf_a_attribute.delete()
        CategoryAttribute.sync_category_and_ancestors(self.leaf_a)
        self.assertTrue(CategoryAttribute.objects.filter(category=self.child, attribute=self.attribute).exists())

        leaf_b_attribute.delete()
        CategoryAttribute.sync_category_and_ancestors(self.leaf_b)
        self.assertFalse(CategoryAttribute.objects.filter(category=self.child, attribute=self.attribute).exists())
        self.assertFalse(CategoryAttribute.objects.filter(category=self.root, attribute=self.attribute).exists())

    def test_parent_category_cannot_have_attribute_missing_from_leaf_categories(self):
        """Проверяет запрет ручной привязки атрибута к родителю без листовых категорий."""

        category_attribute = CategoryAttribute(category=self.child, attribute=self.other_attribute)

        with self.assertRaisesMessage(ValidationError, 'конечной подкатегории'):
            category_attribute.full_clean()

    def test_global_attribute_cannot_be_bound_to_category(self):
        """Проверяет, что глобальный атрибут нельзя явно привязать к категории."""

        category_attribute = CategoryAttribute(category=self.leaf_a, attribute=self.global_attribute)

        with self.assertRaisesMessage(ValidationError, 'без явной привязки'):
            category_attribute.full_clean()


class CategoryAttributePayloadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.category = Category.add_root(name='Payload category', slug='payload-category')
        cls.unit = Unit.objects.create(name='без ед.')
        cls.global_attribute = Attribute.objects.create(
            unit=cls.unit,
            name='Вес',
            data_type='float',
            is_filterable=False,
            is_global=True,
            sort_order=10,
        )
        cls.category_attribute = Attribute.objects.create(
            unit=cls.unit,
            name='Место установки',
            data_type='string',
            is_filterable=True,
            sort_order=20,
        )
        CategoryAttribute.objects.create(category=cls.category, attribute=cls.category_attribute, sort_order=20)

    def test_payload_includes_global_and_category_attributes(self):
        """Проверяет payload категории: глобальные атрибуты плюс локальные привязки."""

        payload = CatalogCategoryController._category_attribute_payload(self.category)
        payload_by_attribute_id = {item['attribute'].id: item for item in payload}

        self.assertIsNone(payload_by_attribute_id[self.global_attribute.id]['id'])
        self.assertFalse(payload_by_attribute_id[self.global_attribute.id]['attribute'].is_filterable)
        self.assertEqual(payload_by_attribute_id[self.category_attribute.id]['category'], self.category)


class ProductSkuNormalizationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='sku-normalization',
            email='sku-normalization@example.com',
            phone='+79990000115',
        )
        cls.seller = Seller.objects.create(
            owner=cls.user,
            name='SKU seller',
            slug='sku-seller',
            inn='3234567891',
            kpp='323456788',
            ogrn='3234567890124',
        )
        cls.other_seller = Seller.objects.create(
            owner=cls.user,
            name='Other SKU seller',
            slug='other-sku-seller',
            inn='4234567891',
            kpp='423456788',
            ogrn='4234567890124',
        )
        cls.brand = Brand.objects.create(name='SKU brand', slug='sku-brand')
        cls.other_brand = Brand.objects.create(name='Other SKU brand', slug='other-sku-brand')
        cls.category = Category.add_root(name='SKU category', slug='sku-category')
        cls.part_type = PartType.objects.create(name='SKU part', slug='sku-part', category=cls.category)

    def make_product(
        self,
        *,
        sku: str,
        seller: Seller | None = None,
        brand: Brand | None = None,
        slug: str = 'sku-product',
    ) -> Product:
        return Product(
            seller=seller or self.seller,
            brand=brand or self.brand,
            category=self.category,
            part_type=self.part_type,
            sku=sku,
            name=f'Product {sku}',
            slug=slug,
        )

    def test_normalize_product_sku_removes_known_special_chars(self):
        self.assertEqual(
            first=normalize_product_sku(' ab 12-3.4/xy '),
            second='AB1234XY',
        )

    def test_save_fills_normalized_sku_without_changing_original_sku(self):
        product = self.make_product(sku='AB 12-3.4/xy')
        product.save()

        self.assertEqual(first=product.sku, second='AB 12-3.4/xy')
        self.assertEqual(first=product.sku_normalized, second='AB1234XY')

    def test_seller_brand_and_normalized_sku_must_be_unique(self):
        self.make_product(sku='AB-123', slug='sku-product-1').save()
        duplicate = self.make_product(sku='AB 123', slug='sku-product-2')

        with self.assertRaises(ValidationError):
            duplicate.full_clean()

    def test_same_normalized_sku_is_allowed_for_different_brands(self):
        self.make_product(sku='AB-123', slug='sku-product-1').save()
        product = self.make_product(sku='AB 123', brand=self.other_brand, slug='sku-product-2')

        product.full_clean()

    def test_same_normalized_sku_is_allowed_for_different_sellers(self):
        self.make_product(sku='AB-123', slug='sku-product-1').save()
        product = self.make_product(sku='AB 123', seller=self.other_seller, slug='sku-product-2')

        product.full_clean()

    def test_locked_classification_survives_supplier_update(self):
        other_category = Category.add_root(name='Other category', slug='other-category')
        other_part_type = PartType.objects.create(name='Other part', slug='other-part', category=other_category)
        product = self.make_product(sku='LOCKED')
        product.classification_locked = True
        product.save()

        product.update_if_changed(
            data={
                'name': 'Updated by supplier',
                'category': other_category,
                'part_type': other_part_type,
            }
        )
        product.refresh_from_db()

        self.assertEqual(product.name, 'Updated by supplier')
        self.assertEqual(product.category, self.category)
        self.assertEqual(product.part_type, self.part_type)

    def test_admin_classification_change_locks_product(self):
        other_category = Category.add_root(name='Admin category', slug='admin-category')
        other_part_type = PartType.objects.create(name='Admin part', slug='admin-part', category=other_category)
        product = self.make_product(sku='ADMIN')
        product.save()
        model_admin = ProductAdmin(Product, admin.site)
        request = RequestFactory().post('/')
        request.user = User(is_staff=True, is_superuser=True)
        form_class = model_admin.get_form(request, product)
        form = form_class(
            data={'name': product.name, 'slug': product.slug, 'part_type': other_part_type.pk},
            instance=product,
        )
        self.assertNotIn('category', form.fields)
        self.assertTrue(form.is_valid(), form.errors)
        model_admin.save_model(request, form.save(commit=False), form, change=True)
        product.refresh_from_db()

        self.assertTrue(product.classification_locked)
        self.assertEqual(product.category, other_category)
        self.assertEqual(product.part_type, other_part_type)


class CatalogTaxonomyImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        service = Category.objects.filter(pk=1).first() or Category.add_root(pk=1, name='Служебная', slug='service')
        PartType.objects.get_or_create(pk=1, defaults={'category': service, 'name': 'Служебный', 'slug': 'service'})

    def build_workbook(self, path: Path):
        workbook = Workbook()
        categories = workbook.active
        categories.title = 'Дерево категорий'
        for _ in range(4):
            categories.append([])
        categories.append(
            [
                'Иерархия',
                'Вид',
                'ID категории',
                'ID родителя',
                'Уровень',
                'Название категории',
                'Полный путь',
                'Основная категория',
                'Порядок',
            ]
        )
        long_name = 'Защитная накладка крепления дополнительного буксировочного зеркала'
        categories.append(['Root', 'Раздел', 'RT-0000', None, 1, 'Root', 'Root', 'Root', 1])
        categories.append(['A', 'Товарная', 'RT-0010', 'RT-0000', 2, long_name, '', 'Root', 2])
        categories.append(['B', 'Товарная', 'RT-0020', 'RT-0000', 2, 'Вторая категория', '', 'Root', 3])

        part_types = workbook.create_sheet('Типы товаров')
        for _ in range(4):
            part_types.append([])
        part_types.append(
            [
                'Нормализованный тип',
                'ID категории',
                'Основная категория',
                'Синонимы и входящие названия',
                'Правило назначения',
                'Статус',
                'Комментарий при согласовании',
                'Полный путь категории',
                'Порядок',
            ]
        )
        part_types.append(['Датчик', 'RT-0010', 'Root', 'Сенсор; Sensor', 'Первое правило', 'Предложено', None, '', 1])
        part_types.append(['Датчик', 'RT-0020', 'Root', None, 'Второе правило', 'Одобрено', None, '', 2])
        workbook.save(path)

    def test_dry_run_does_not_change_database(self):
        category_count = Category.objects.count()
        part_type_count = PartType.objects.count()
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'taxonomy.xlsx'
            self.build_workbook(path)
            output = StringIO()

            call_command('catalog_import_taxonomy', path, stdout=output)

        self.assertEqual(Category.objects.count(), category_count)
        self.assertEqual(PartType.objects.count(), part_type_count)
        self.assertIn('Dry-run', output.getvalue())

    def test_import_reuses_categories_and_allows_duplicate_type_names(self):
        root = Category.add_root(name='Root', slug='root')
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'taxonomy.xlsx'
            self.build_workbook(path)

            call_command('catalog_import_taxonomy', path, apply=True, stdout=StringIO())

        root.refresh_from_db()
        self.assertEqual(root.code, 'RT-0000')
        self.assertTrue(root.is_active)
        self.assertEqual(Category.objects.count(), 4)
        self.assertEqual(PartType.objects.filter(name='Датчик').count(), 2)
        self.assertFalse(Category.objects.get(code='RT-0010').is_active)
        self.assertFalse(PartType.objects.get(category__code='RT-0010').is_active)
        self.assertEqual(
            PartType.objects.get(category__code='RT-0010').aliases,
            ['Сенсор', 'Sensor'],
        )
        self.assertEqual(PartType.objects.get(category__code='RT-0020').assignment_rule, 'Второе правило')

    def test_incremental_import_preserves_ids_and_updates_names(self):
        from dataclasses import replace

        from catalog.management.commands.catalog_import_taxonomy import read_taxonomy, import_taxonomy

        with TemporaryDirectory() as directory:
            path = Path(directory) / 'taxonomy.xlsx'
            self.build_workbook(path)
            categories, part_types = read_taxonomy(path)
            import_taxonomy(categories, part_types, activate=True)

        category = Category.objects.get(code='RT-0010')
        part_type = PartType.objects.get(category=category)
        changed_categories = [
            replace(row, name='Новое название') if row.code == 'RT-0010' else row for row in categories
        ]
        changed_types = [
            replace(row, name='Новый тип', assignment_rule='Новое правило') if row.category_code == 'RT-0010' else row
            for row in part_types
        ]
        import_taxonomy(changed_categories, changed_types, activate=True)

        category.refresh_from_db()
        part_type.refresh_from_db()
        self.assertEqual(category.name, 'Новое название')
        self.assertEqual(part_type.name, 'Новый тип')
        self.assertEqual(part_type.assignment_rule, 'Новое правило')
        self.assertEqual(PartType.objects.filter(category=category).count(), 1)

    def test_incremental_import_does_not_modify_service_category(self):
        from dataclasses import replace

        from django.core.management.base import CommandError

        from catalog.management.commands.catalog_import_taxonomy import read_taxonomy, import_taxonomy

        with TemporaryDirectory() as directory:
            path = Path(directory) / 'taxonomy.xlsx'
            self.build_workbook(path)
            categories, part_types = read_taxonomy(path)

        with self.assertRaisesMessage(CommandError, 'SERVICE зарезервирован'):
            import_taxonomy([replace(categories[0], code='SERVICE'), *categories[1:]], part_types, activate=True)

    def test_activate_taxonomy_is_dry_run_by_default(self):
        category = Category.add_root(name='Inactive', slug='inactive', code='RT-0090', is_active=False)
        part_type = PartType.objects.create(
            category=category,
            name='Inactive type',
            slug='inactive-type',
            is_active=False,
        )

        call_command('catalog_activate_taxonomy', stdout=StringIO())

        category.refresh_from_db()
        part_type.refresh_from_db()
        self.assertFalse(category.is_active)
        self.assertFalse(part_type.is_active)

    def test_activate_taxonomy_only_activates_imported_tree(self):
        imported = Category.add_root(name='Imported', slug='imported', code='RT-0100', is_active=False)
        imported_type = PartType.objects.create(
            category=imported,
            name='Imported type',
            slug='imported-type',
            is_active=False,
        )
        legacy = Category.add_root(name='Legacy inactive', slug='legacy-inactive', is_active=False)

        call_command('catalog_activate_taxonomy', apply=True, stdout=StringIO())

        imported.refresh_from_db()
        imported_type.refresh_from_db()
        legacy.refresh_from_db()
        self.assertTrue(imported.is_active)
        self.assertTrue(imported_type.is_active)
        self.assertFalse(legacy.is_active)

    def test_replace_taxonomy_remaps_supplier_links_and_activates_excel(self):
        from suppliers.autotrade.models import ATPartType

        legacy_category = Category.add_root(name='Legacy', slug='legacy')
        legacy_type = PartType.objects.create(category=legacy_category, name='Legacy', slug='legacy')
        supplier_type = ATPartType.objects.create(name='Supplier legacy', part_type=legacy_type)

        with TemporaryDirectory() as directory:
            path = Path(directory) / 'taxonomy.xlsx'
            self.build_workbook(path)
            call_command('catalog_replace_taxonomy', path, apply=True, stdout=StringIO())

        supplier_type.refresh_from_db()
        self.assertEqual(supplier_type.part_type_id, 1)
        self.assertEqual(Category.objects.get(pk=1).name, 'Служебное')
        self.assertEqual(PartType.objects.get(pk=1).name, 'Служебное')
        self.assertEqual(Category.objects.count(), 4)
        self.assertEqual(PartType.objects.count(), 3)
        self.assertFalse(Category.objects.filter(name='Legacy').exists())
        self.assertFalse(Category.objects.filter(code__isnull=False, is_active=False).exists())
        self.assertFalse(PartType.objects.filter(category__code__isnull=False, is_active=False).exists())

    def test_replace_taxonomy_rejects_existing_classification_batch(self):
        from django.core.management.base import CommandError

        from catalog.models import CatalogPartTypeBatch

        CatalogPartTypeBatch.objects.create(
            openai_batch_id='old-batch',
            input_file_id='old-input',
            status='completed',
            taxonomy_fingerprint='old',
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'taxonomy.xlsx'
            self.build_workbook(path)
            with self.assertRaisesMessage(CommandError, 'Справочник уже используется'):
                call_command('catalog_replace_taxonomy', path, apply=True, stdout=StringIO())


class ProductAttributeValueCleanTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user(
            username='attribute-clean',
            email='attribute-clean@example.com',
            phone='+79990000114',
        )
        seller = Seller.objects.create(
            owner=user,
            name='Attribute seller',
            slug='attribute-seller',
            inn='2234567891',
            kpp='223456788',
            ogrn='2234567890124',
        )
        brand = Brand.objects.create(name='Attribute brand', slug='attribute-brand')
        cls.category = Category.add_root(name='Attribute category', slug='attribute-category')
        part_type = PartType.objects.create(name='Attribute part', slug='attribute-part', category=cls.category)
        cls.product = Product.objects.create(
            seller=seller,
            brand=brand,
            category=cls.category,
            part_type=part_type,
            sku='SKU-3',
            oem='OEM-3',
            name='Attribute product',
            slug='attribute-product',
        )
        unit = Unit.objects.create(name='без ед.')
        cls.attribute = Attribute.objects.create(unit=unit, name='Цвет', data_type='string')
        cls.global_attribute = Attribute.objects.create(
            unit=unit,
            name='Вес',
            data_type='float',
            is_filterable=False,
            is_global=True,
        )

    def test_clean_rejects_attribute_unavailable_for_product_category(self):
        """Проверяет запрет значения атрибута, недоступного категории товара."""

        value = ProductAttributeValue(product=self.product, attribute=self.attribute, value_string='Черный')

        with self.assertRaisesMessage(ValidationError, 'Атрибут недоступен для категории товара'):
            value.full_clean()

    def test_clean_accepts_attribute_available_for_product_category(self):
        """Проверяет прием значения атрибута, явно доступного категории товара."""

        CategoryAttribute.objects.create(category=self.category, attribute=self.attribute)
        value = ProductAttributeValue(product=self.product, attribute=self.attribute, value_string='Черный')

        value.full_clean()

    def test_clean_accepts_global_attribute_without_category_binding(self):
        """Проверяет прием значения глобального атрибута без CategoryAttribute."""

        value = ProductAttributeValue(product=self.product, attribute=self.global_attribute, value_float=1.5)

        value.full_clean()

    def test_non_filterable_attribute_is_not_used_for_product_filters(self):
        """Проверяет, что нефильтруемый атрибут не влияет на фильтр товаров."""

        ProductAttributeValue.objects.create(product=self.product, attribute=self.global_attribute, value_float=1.5)

        queryset = ProductController._apply_attribute_filter(
            queryset=Product.objects.all(),
            raw_filter=f'{self.global_attribute.id}:1.5',
        )

        self.assertFalse(queryset.exists())

    def test_enum_attribute_filter_matches_by_choice_id(self):
        """Проверяет, что enum-фильтр находит товар по id варианта значения."""

        unit = Unit.objects.create(name='размерность')
        enum_attribute = Attribute.objects.create(unit=unit, name='Размер', data_type='enum', is_filterable=True)
        choice = AttributeChoice.objects.create(attribute=enum_attribute, value='M')
        CategoryAttribute.objects.create(category=self.category, attribute=enum_attribute)
        ProductAttributeValue.objects.create(product=self.product, attribute=enum_attribute, value_choice=choice)

        queryset = ProductController._apply_attribute_filter(
            queryset=Product.objects.all(),
            raw_filter=f'{enum_attribute.id}:{choice.id}',
        )

        self.assertIn(self.product, list(queryset))

    def test_enum_attribute_filter_with_non_numeric_value_returns_empty(self):
        """Проверяет, что нечисловое значение enum-фильтра не вызывает ошибку и даёт пустую выборку."""

        unit = Unit.objects.create(name='размерность-2')
        enum_attribute = Attribute.objects.create(unit=unit, name='Размер2', data_type='enum', is_filterable=True)
        choice = AttributeChoice.objects.create(attribute=enum_attribute, value='L')
        CategoryAttribute.objects.create(category=self.category, attribute=enum_attribute)
        ProductAttributeValue.objects.create(product=self.product, attribute=enum_attribute, value_choice=choice)

        queryset = ProductController._apply_attribute_filter(
            queryset=Product.objects.all(),
            raw_filter=f'{enum_attribute.id}:не-число',
        )

        self.assertFalse(queryset.exists())

    def test_integer_attribute_filter_with_non_numeric_value_returns_empty(self):
        """Проверяет, что нечисловое значение integer-фильтра не вызывает ошибку и даёт пустую выборку."""

        unit = Unit.objects.create(name='штук')
        int_attribute = Attribute.objects.create(unit=unit, name='Количество', data_type='integer', is_filterable=True)
        CategoryAttribute.objects.create(category=self.category, attribute=int_attribute)
        ProductAttributeValue.objects.create(product=self.product, attribute=int_attribute, value_integer=4)

        queryset = ProductController._apply_attribute_filter(
            queryset=Product.objects.all(),
            raw_filter=f'{int_attribute.id}:abc',
        )

        self.assertFalse(queryset.exists())

    def test_brands_queryset_returns_only_brands_with_active_products(self):
        """Проверяет, что список брендов включает бренды активных товаров и исключает пустые."""

        empty_brand = Brand.objects.create(name='Brand without products', slug='brand-without-products')

        brands = list(CatalogBrandController._brands_queryset())

        self.assertIn(self.product.brand, brands)
        self.assertNotIn(empty_brand, brands)

    def test_brands_api_searches_by_name(self):
        response = self.client.get('/api/catalog/brands', {'query': '  ATTRIBUTE  '}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [
                {
                    'id': self.product.brand_id,
                    'name': 'Attribute brand',
                    'slug': 'attribute-brand',
                    'is_oem': False,
                    'logo': None,
                }
            ],
        )

    def test_brand_api_returns_brand_by_id(self):
        response = self.client.get(f'/api/catalog/brands/{self.product.brand_id}', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['id'], self.product.brand_id)

    def test_brand_api_hides_brand_without_active_products(self):
        empty_brand = Brand.objects.create(name='Empty brand', slug='empty-brand')

        response = self.client.get(f'/api/catalog/brands/{empty_brand.pk}', secure=True)

        self.assertEqual(response.status_code, 404)


class ProductVehicleFitmentCleanTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user(
            username='fitment-clean',
            email='fitment-clean@example.com',
            phone='+79990000113',
        )
        seller = Seller.objects.create(
            owner=user,
            name='Fitment seller',
            slug='fitment-seller',
            inn='1234567891',
            kpp='123456788',
            ogrn='1234567890124',
        )
        brand = Brand.objects.create(name='Fitment brand', slug='fitment-brand')
        category = Category.add_root(name='Filters', slug='filters')
        part_type = PartType.objects.create(name='Air filter', slug='air-filter', category=category)
        cls.product = Product.objects.create(
            seller=seller,
            brand=brand,
            category=category,
            part_type=part_type,
            sku='SKU-2',
            oem='OEM-2',
            name='Air filter',
            slug='air-filter-product',
        )

        region = Region.objects.create(code='jp', name='Japan')
        body_type = BodyType.objects.create(name='SUV')
        mark = Mark.objects.create(name='Acura', slug='acura')
        model = Model.objects.create(mark=mark, name='MDX', slug='mdx')
        cls.generation = Generation.objects.create(model=model, name='I', slug='i', number=1)
        stage = GenerationStage.objects.create(generation=cls.generation, region=region, from_year=2001, to_year=2006)
        cls.body = Body.objects.create(generation=cls.generation, body_type=body_type, code='YD1', slug='yd1')
        cls.engine = Engine.objects.create(code='J35A', slug='j35a')
        cls.modification = Modification.objects.create(stage=stage, body=cls.body, engine=cls.engine)
        cls.complectation = Complectation.objects.create(
            modification=cls.modification,
            drom_id=3001,
            name='3.5 AT',
        )

        other_model = Model.objects.create(mark=mark, name='TL', slug='tl')
        other_generation = Generation.objects.create(model=other_model, name='II', slug='ii', number=2)
        other_stage = GenerationStage.objects.create(
            generation=other_generation,
            region=region,
            from_year=2004,
            to_year=2008,
        )
        other_body = Body.objects.create(generation=other_generation, body_type=body_type, code='UA6', slug='ua6')
        cls.other_engine = Engine.objects.create(code='J32A', slug='j32a')
        Modification.objects.create(stage=other_stage, body=other_body, engine=cls.other_engine)

    def test_vehicle_make_and_model_filter_list_and_facets_consistently(self):
        ProductVehicleFitment.objects.create(product=self.product, generation=self.generation)
        model = self.generation.model
        for filters in ({'mark_id': model.mark_id}, {'model_id': model.pk}):
            with self.subTest(filters=filters):
                response = self.client.get('/api/catalog/products', filters, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual([item['id'] for item in response.json()['results']], [self.product.pk])
                facets = self.client.get('/api/catalog/facets', filters, secure=True)
                self.assertEqual(facets.status_code, 200)
                self.assertEqual(facets.json()['brands'][0]['id'], self.product.brand_id)
        for name in ('mark_id', 'model_id'):
            response = self.client.get('/api/catalog/products', {name: 999999}, secure=True)
            self.assertEqual(response.json()['results'], [])
            facets = self.client.get('/api/catalog/facets', {name: 999999}, secure=True)
            self.assertEqual(facets.json()['brands'], [])

    def test_generation_fitment_requires_check_for_selected_body(self):
        ProductVehicleFitment.objects.create(product=self.product, generation=self.generation)
        response = self.client.get('/api/catalog/products', {'body_id': self.body.id}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['results'][0]['vehicle_fitment_requires_check'])
        facets = self.client.get('/api/catalog/facets', {'body_id': self.body.id}, secure=True)
        self.assertEqual(facets.json()['brands'][0]['id'], self.product.brand_id)

    def test_generation_fitment_does_not_match_other_generations_engine(self):
        ProductVehicleFitment.objects.create(product=self.product, generation=self.generation)
        response = self.client.get('/api/catalog/products', {'engine_id': self.other_engine.id}, secure=True)
        self.assertEqual(response.json()['results'], [])

    def test_precise_fitment_takes_precedence_over_generation_only(self):
        ProductVehicleFitment.objects.create(product=self.product, generation=self.generation)
        ProductVehicleFitment.objects.create(product=self.product, generation=self.generation, body=self.body)
        response = self.client.get('/api/catalog/products', {'body_id': self.body.id}, secure=True)
        self.assertFalse(response.json()['results'][0]['vehicle_fitment_requires_check'])

    def test_fitment_sources_do_not_replace_manual_links(self):
        from catalog.fitments import publish_supplier_fitments

        fitment = ProductVehicleFitment.objects.create(product=self.product, generation=self.generation)
        for source in ('autotrade', 'japancar'):
            publish_supplier_fitments(
                product=self.product, source=source, source_id='123', candidates=[{'generation': self.generation}]
            )
        fitment.refresh_from_db()
        self.assertFalse(fitment.managed_by_supplier)
        self.assertCountEqual(fitment.sources.values_list('source', flat=True), ['autotrade', 'japancar'])
        self.assertEqual(ProductVehicleFitment.objects.count(), 1)

    def test_clean_fills_parent_fields_from_complectation(self):
        """Проверяет автозаполнение modification, body и engine из выбранной комплектации."""

        fitment = ProductVehicleFitment(
            product=self.product,
            generation=self.generation,
            complectation=self.complectation,
        )

        fitment.clean()

        self.assertEqual(fitment.modification, self.modification)
        self.assertEqual(fitment.body, self.body)
        self.assertEqual(fitment.engine, self.engine)

    def test_clean_rejects_engine_from_another_generation(self):
        """Проверяет запрет двигателя, который не встречается в выбранном поколении."""

        fitment = ProductVehicleFitment(
            product=self.product,
            generation=self.generation,
            body=self.body,
            engine=self.other_engine,
        )

        with self.assertRaisesMessage(ValidationError, 'Двигатель должен встречаться'):
            fitment.clean()

    def test_clean_rejects_complectation_with_wrong_body(self):
        """Проверяет запрет комплектации, не относящейся к выбранному кузову."""

        wrong_body = Body.objects.create(
            generation=self.generation,
            body_type=BodyType.objects.get(name='SUV'),
            code='YD2',
            slug='yd2',
        )
        fitment = ProductVehicleFitment(
            product=self.product,
            generation=self.generation,
            body=wrong_body,
            complectation=self.complectation,
        )

        with self.assertRaisesMessage(ValidationError, 'Комплектация должна относиться к выбранному кузову'):
            fitment.clean()


class NearestStockSelectionTests(TestCase):
    """Тесты выбора ближайшего к точке назначения остатка"""

    @patch('catalog.tasks.refresh_showcase_city_offers_task.apply_async')
    def test_showcase_city_precedence_distinct_stock_and_cache(self, enqueue):
        url = '/api/catalog/category-showcase'
        other_city = type(self.city).objects.create(
            region=self.city.region, name='Полевской', location=self.city.location, name_loct='в Полевском'
        )
        self.owner.city = self.city
        self.owner.save(update_fields=['city'])
        self.client.force_login(self.owner)
        keys = [city_offers_cache_key(city.pk) for city in (self.city, other_city)]
        keys.extend(f'{key}:refresh' for key in tuple(keys))
        cache.delete_many(keys)
        self.addCleanup(cache.delete_many, keys)

        with CaptureQueriesContext(connection) as cold_queries:
            pending = self.client.get(url, secure=True).json()
        self.assertFalse(pending['offers_count_pending'])
        self.assertEqual(pending['subtitle'], 'Предложения в Екатеринбурге')
        self.assertFalse(any('catalog_productstock' in query['sql'] for query in cold_queries))
        self.client.get(url, secure=True)
        enqueue.assert_called_once()

        refresh_showcase_city_offers_task.run(self.city.pk)
        profile = self.client.get(url, secure=True)
        self.assertEqual(profile.json()['subtitle'], '1 предложение в Екатеринбурге')
        session = self.client.session
        session['city_id'] = other_city.pk
        session.save()
        pending = self.client.get(url, secure=True).json()
        self.assertFalse(pending['offers_count_pending'])
        self.assertEqual(pending['subtitle'], 'Предложения в Полевском')
        refresh_showcase_city_offers_task.run(other_city.pk)
        self.assertEqual(self.client.get(url, secure=True).json()['subtitle'], 'Предложения в Полевском')

        with CaptureQueriesContext(connection) as queries:
            explicit = self.client.get(url, {'city_id': self.city.pk}, secure=True)
        self.assertEqual(explicit.json()['subtitle'], '1 предложение в Екатеринбурге')
        self.assertFalse(explicit.json()['offers_count_pending'])
        self.assertFalse(any('catalog_productstock' in query['sql'] for query in queries))

    @classmethod
    def setUpTestData(cls):
        from django.conf import settings
        from django.contrib.gis.geos import Point

        from geo.models import (
            City,
            Region as GeoRegion,
            Country,
            District,
        )
        from seller.models import Warehouse, SellerBranch
        from catalog.models import ProductStock

        cls.owner = User.objects.create_user(
            username='stock-owner',
            email='stock-owner@example.com',
            phone='+79990004001',
        )
        country, _ = Country.objects.get_or_create(name='Россия', iso_code='RU')
        district, _ = District.objects.get_or_create(name='Уральский')
        region, _ = GeoRegion.objects.get_or_create(
            country=country, district=district, name='Свердловская область', iso_code='RU-SVE'
        )
        # Екатеринбург ~ (60.6, 56.8)
        cls.city = City.objects.create(
            region=region, name='Екатеринбург', location=Point(x=60.6057, y=56.8389, srid=settings.SRID)
        )

        cls.seller = Seller.objects.create(
            owner=cls.owner,
            name='Stock Seller',
            slug='stock-seller',
            inn='7707083999',
            ogrn='1027700142999',
        )
        branch = SellerBranch.objects.create(seller=cls.seller, city=cls.city)

        # Ближний склад - в Екатеринбурге, дальний - в Москве (37.6, 55.7)
        cls.near_warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='Near warehouse',
            address='Near address',
            location=Point(x=60.61, y=56.84, srid=settings.SRID),
        )
        cls.far_warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='Far warehouse',
            address='Far address',
            location=Point(x=37.6173, y=55.7558, srid=settings.SRID),
        )

        brand = Brand.objects.create(name='Stock Brand', slug='stock-brand')
        category = Category.add_root(name='Stock Category', slug='stock-category')
        part_type = PartType.objects.create(category=category, name='Stock Part', slug='stock-part')
        cls.product = Product.objects.create(
            seller=cls.seller,
            brand=brand,
            category=category,
            part_type=part_type,
            sku='STOCK-1',
            name='Stock product',
            slug='stock-product',
        )

        cls.near_stock = ProductStock.objects.create(
            product=cls.product, warehouse=cls.near_warehouse, qty=5, price=1200, wholesale_price=800
        )
        cls.far_stock = ProductStock.objects.create(
            product=cls.product, warehouse=cls.far_warehouse, qty=5, price=1000, wholesale_price=700
        )

    def test_nearest_stock_wins_with_destination(self):
        """С точкой назначения первым возвращается ближайший склад, даже если он дороже."""

        from catalog.services import pick_nearest_stock

        stock = pick_nearest_stock(self.product, destination=self.city.location)

        self.assertEqual(stock.pk, self.near_stock.pk)

    def test_cheapest_stock_wins_without_destination(self):
        """Без точки назначения остатки сортируются по цене."""

        from catalog.services import pick_nearest_stock

        stock = pick_nearest_stock(self.product)

        self.assertEqual(stock.pk, self.far_stock.pk)

    def test_min_price_annotation_uses_cheapest_available_stock(self):
        """min_price хранит цену самого дешёвого доступного остатка."""

        self.product.refresh_from_db()

        self.assertEqual(self.product.min_price, 1000)
        self.assertTrue(self.product.in_stock)

    def test_stock_queryset_preloads_city_region(self):
        """Сериализация полного имени города не создаёт N+1 к geo_region."""

        stock = ProductController._stock_item_queryset().get(pk=self.near_stock.pk)

        with self.assertNumQueries(0):
            full_name = str(stock.warehouse.seller_branch.city)

        self.assertIn('Екатеринбург', full_name)

    def test_facets_price_uses_materialized_product_price(self):
        """Диапазон фасета совпадает с материализованными ценами товаров."""

        payload = ProductController._facets_payload(category_id=self.product.category_id)

        self.assertEqual(payload['price'], {'min': 1000, 'max': 1000})

    def test_price_max_filter_excludes_more_expensive_products(self):
        """Фильтр price_max исключает товары дороже порога."""

        queryset = Product.objects.filter(min_price__lte=900)

        self.assertNotIn(self.product, list(queryset))

    def test_stock_bulk_update_refreshes_catalog_price(self):
        """Bulk update остатка обновляет материализованную цену товара."""

        ProductStock.objects.filter(pk=self.far_stock.pk).update(price=1500)
        self.product.refresh_from_db()

        self.assertEqual(self.product.min_price, 1200)

    def test_disabling_warehouse_refreshes_catalog_availability(self):
        """Отключение складов обновляет доступность товара."""

        self.near_warehouse.is_active = False
        self.near_warehouse.save(update_fields=['is_active'])
        self.far_warehouse.is_active = False
        self.far_warehouse.save(update_fields=['is_active'])
        self.product.refresh_from_db()

        self.assertIsNone(self.product.min_price)
        self.assertFalse(self.product.in_stock)

    def test_insufficient_quantity_excludes_stock(self):
        """Остаток с нехваткой количества не предлагается."""

        from catalog.models import ProductStock
        from catalog.services import pick_nearest_stock

        ProductStock.objects.filter(pk=self.near_stock.pk).update(qty=1)

        stock = pick_nearest_stock(self.product, destination=self.city.location, quantity=3)

        self.assertEqual(stock.pk, self.far_stock.pk)

    def test_unknown_quantity_is_unavailable(self):
        """Остаток с qty=NULL считается недоступным."""

        from catalog.models import ProductStock
        from catalog.services import get_available_stocks_for_product

        ProductStock.objects.filter(pk__in=[self.near_stock.pk, self.far_stock.pk]).update(qty=None)

        stocks = get_available_stocks_for_product(self.product)

        self.assertEqual(list(stocks), [])


class CategoryTreeNameTests(TestCase):
    """Тесты уникальности названий в дереве категорий"""

    def test_same_name_allowed_in_different_branches(self):
        """Одинаковое название допустимо в разных ветках дерева."""

        root_a = Category.add_root(name='Двигатель', slug='dvigatel')
        root_b = Category.add_root(name='Трансмиссия', slug='transmissiya')
        root_a.add_child(name='Фильтры', slug='filtry-dvigatel')
        child_b = root_b.add_child(name='Фильтры', slug='filtry-transmissiya')

        child_b.full_clean()  # не должно бросать ValidationError

    def test_duplicate_name_among_siblings_rejected(self):
        """Дубликат названия среди соседей по дереву запрещён."""

        root = Category.add_root(name='Кузов', slug='kuzov')
        root.add_child(name='Бамперы', slug='bampery-1')
        duplicate = root.add_child(name='Бамперы', slug='bampery-2')

        with self.assertRaises(ValidationError) as error:
            duplicate.full_clean()

        self.assertIn('name', error.exception.error_dict)


class CatalogQueryShapeTests(TestCase):
    """Регрессии формы SQL для дорогих запросов справочников"""

    def test_category_search_with_one_character_returns_empty_list(self):
        response = self.client.get('/api/catalog/categories', {'query': 'f'}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_part_type_search_with_one_character_returns_empty_list(self):
        response = self.client.get('/api/catalog/part_types', {'query': 'f'}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    @override_config(CATALOG_PART_TYPE_SEARCH_LIMIT=3)
    def test_part_type_search_does_not_count_all_products(self):
        """Поиск типов не сортирует результаты через глобальный COUNT товаров."""

        queryset = UsedPartsPartTypeController().get_part_types(query='колодки')

        self.assertNotIn('COUNT(', str(queryset.query))
        self.assertEqual(queryset.query.high_mark, 3)


class CatalogFacetsTests(TestCase):
    """Тесты подсчёта фасетов (доступных фильтров) для выборки товаров"""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='facets-user',
            email='facets-user@example.com',
            phone='+79990000222',
        )
        cls.seller = Seller.objects.create(
            owner=cls.user,
            name='Facets seller',
            slug='facets-seller',
            inn='5234567891',
            kpp='523456788',
            ogrn='5234567890124',
        )
        cls.brand = Brand.objects.create(name='Facets brand', slug='facets-brand')
        cls.category = Category.add_root(name='Facets category', slug='facets-category')
        cls.part_type = PartType.objects.create(name='Facets part', slug='facets-part', category=cls.category)
        cls.product = Product.objects.create(
            seller=cls.seller,
            brand=cls.brand,
            category=cls.category,
            part_type=cls.part_type,
            sku='FCT-1',
            oem='OEM-FCT',
            name='Facets product',
            slug='facets-product',
        )
        unit = Unit.objects.create(name='facet-unit')
        cls.enum_attribute = Attribute.objects.create(
            unit=unit, name='Facet color', data_type='enum', is_filterable=True
        )
        cls.choice = AttributeChoice.objects.create(attribute=cls.enum_attribute, value='Red')
        CategoryAttribute.objects.create(category=cls.category, attribute=cls.enum_attribute)
        ProductAttributeValue.objects.create(product=cls.product, attribute=cls.enum_attribute, value_choice=cls.choice)

        cls.other_seller = Seller.objects.create(
            owner=cls.user,
            name='Other facets seller',
            slug='other-facets-seller',
            inn='6234567890',
            kpp='623456789',
            ogrn='6234567890123',
        )
        cls.other_brand = Brand.objects.create(name='Other facets brand', slug='other-facets-brand')
        cls.other_product = Product.objects.create(
            seller=cls.other_seller,
            brand=cls.other_brand,
            category=cls.category,
            part_type=cls.part_type,
            sku='FCT-2',
            oem='OEM-FCT-2',
            name='Facets product from another shop',
            slug='facets-product-other-shop',
        )

    def test_search_finds_codes_between_slashes_and_ranks_exact_word_first(self):
        Product.objects.filter(pk=self.product.pk).update(name='Вкладыши Toyota Y/2Y/3Y/4Y')
        response = self.client.get('/api/catalog/products/search', {'query': 'вкладыш 2y'}, secure=True)
        self.assertIn(self.product.pk, {item['id'] for item in response.json()['results']})
        response = self.client.get('/api/catalog/products/search', {'query': 'вкладыш 9z'}, secure=True)
        self.assertEqual(response.json()['results'], [])

        Product.objects.filter(pk=self.product.pk).update(name='Бампер передний')
        Product.objects.filter(pk=self.other_product.pk).update(name='Накладка бампера')
        response = self.client.get('/api/catalog/products/search', {'query': 'бампер'}, secure=True)
        ids = [item['id'] for item in response.json()['results']]
        self.assertLess(ids.index(self.product.pk), ids.index(self.other_product.pk))

    def test_search_by_brand_and_article(self):
        self.brand.name = 'TYG'
        self.brand.save()
        Product.objects.filter(pk=self.product.pk).update(sku='TY46271A', sku_normalized='TY46271A')
        for query in ('TYG', 'TYG TY46271A', 'TY46271A TYG'):
            with self.subTest(query=query):
                response = self.client.get('/api/catalog/products/search', {'query': query}, secure=True)
                self.assertIn(self.product.pk, {item['id'] for item in response.json()['results']})
        response = self.client.get('/api/catalog/products/search', {'query': 'OTHER TY46271A'}, secure=True)
        self.assertNotIn(self.product.pk, {item['id'] for item in response.json()['results']})

    def test_oem_codes_are_exposed_and_searchable_by_any_code(self):
        self.brand.name = 'TYG'
        self.brand.save(update_fields=['name'])
        self.product.oem_codes = [' oem-fct ', ' 001-ab/2 ', '001-AB/2', '']
        self.product.save(update_fields=['oem_codes'])

        for query in ('001-ab/2', 'TYG 001-ab/2'):
            with self.subTest(query=query):
                response = self.client.get('/api/catalog/products/search', {'query': query}, secure=True)
                self.assertEqual(response.status_code, 200)
                result = next(item for item in response.json()['results'] if item['id'] == self.product.pk)
                self.assertEqual(result['oem_codes'], ['OEM-FCT', '001-AB/2'])
                self.assertEqual(result['oem'], 'OEM-FCT')

        response = self.client.get(f'/api/catalog/products/{self.product.pk}', secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['oem_codes'], ['OEM-FCT', '001-AB/2'])

        response = self.client.get('/api/catalog/products/suggest', {'query': '01-ab'}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.product.pk, {item['id'] for item in response.json()['products']})

        response = self.client.get('/api/catalog/products/suggest', {'query': '01-%'}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.product.pk, {item['id'] for item in response.json()['products']})
        self.assertFalse(Product.objects.filter(pk=self.product.pk, oem_codes__element_icontains='FCT 001').exists())

    def test_oem_codes_are_empty_for_a_product_without_oem(self):
        Product.objects.filter(pk=self.product.pk).update(oem='')
        response = self.client.get(f'/api/catalog/products/{self.product.pk}', secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['oem_codes'], [])

    def test_oem_backfill_preserves_legacy_value_and_existing_codes(self):
        legacy = ' 001-a/2,001-A/2; x-3 '
        Product.objects.filter(pk=self.product.pk).update(oem=legacy)
        Product.objects.filter(pk=self.other_product.pk).update(oem_codes=['KEPT-1'])
        migration = import_module('catalog.migrations.0032_backfill_product_oem_codes')
        schema_editor = SimpleNamespace(connection=connection)

        migration.backfill_oem_codes(apps, schema_editor)
        migration.backfill_oem_codes(apps, schema_editor)

        self.product.refresh_from_db()
        self.other_product.refresh_from_db()
        self.assertEqual(self.product.oem, legacy)
        self.assertEqual(self.product.oem_codes, ['001-A/2', 'X-3'])
        self.assertEqual(self.other_product.oem_codes, ['KEPT-1'])

    def test_search_combines_brand_and_product_text(self):
        self.brand.name = 'BARDAHL'
        self.brand.save()
        Product.objects.filter(pk=self.product.pk).update(name='XTM MOTO 10W40 моторное масло', description='')
        Product.objects.filter(pk=self.other_product.pk).update(name='Моторное масло другого производителя')

        for query in (
            'Моторное масло bardahl',
            'BARDAHL масло моторное',
            'масло bardahl 10w40',
            'масло bardahl 10w-40',
            'моторное масло для bardahl',
        ):
            with self.subTest(query=query):
                response = self.client.get('/api/catalog/products/search', {'query': query}, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual({item['id'] for item in response.json()['results']}, {self.product.pk})

        response = self.client.get('/api/catalog/products/search', {'query': 'тормозная bardahl'}, secure=True)
        self.assertNotIn(self.product.pk, {item['id'] for item in response.json()['results']})

    def test_vehicle_name_in_product_title_is_found_alongside_part_brand(self):
        self.other_brand.name = 'Nissan'
        self.other_brand.save()
        Product.objects.filter(pk=self.product.pk).update(name='Амортизатор Nissan Leaf 09-17 задний')
        Product.objects.filter(pk=self.other_product.pk).update(name='Опора амортизатора Leaf', in_stock=True)

        for endpoint, field in (('search', 'results'), ('suggest', 'products')):
            for query in ('Nissan leaf', 'Амортизатор Nissan leaf'):
                with self.subTest(endpoint=endpoint, query=query):
                    response = self.client.get(f'/api/catalog/products/{endpoint}', {'query': query}, secure=True)
                    self.assertEqual(response.status_code, 200)
                    ids = [item['id'] for item in response.json()[field]]
                    self.assertEqual(set(ids), {self.product.pk, self.other_product.pk})
                    if query.startswith('Амортизатор'):
                        self.assertEqual(ids[0], self.product.pk)

        response = self.client.get('/api/catalog/products/suggest', {'query': 'Nissan lea'}, secure=True)
        self.assertIn(self.product.pk, {item['id'] for item in response.json()['products']})

        for endpoint, field in (('search', 'results'), ('suggest', 'products')):
            response = self.client.get(
                f'/api/catalog/products/{endpoint}',
                {'query': 'Nissan leaf', 'seller_id': self.other_seller.pk},
                secure=True,
            )
            self.assertEqual([item['id'] for item in response.json()[field]], [self.other_product.pk])

    def test_search_keeps_brand_in_typo_fallback(self):
        self.brand.name = 'BARDAHL'
        self.brand.save()
        Product.objects.filter(pk=self.product.pk).update(name='Масло моторное')
        Product.objects.filter(pk=self.other_product.pk).update(name='Масло моторное')
        response = self.client.get('/api/catalog/products/search', {'query': 'масло моторнае bardahl'}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual({item['id'] for item in response.json()['results']}, {self.product.pk})

    def test_search_multiword_brand_description_and_missing_code(self):
        self.brand.name = 'LIQUI MOLY'
        self.brand.save()
        Product.objects.filter(pk=self.product.pk).update(name='Special Tec', description='Масло для двигателя')
        response = self.client.get(
            '/api/catalog/products/search', {'query': 'масло для двигателя liqui moly'}, secure=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual({item['id'] for item in response.json()['results']}, {self.product.pk})
        response = self.client.get('/api/catalog/products/search', {'query': 'масло liqui moly 99z'}, secure=True)
        self.assertEqual(response.json()['results'], [])

    def test_search_preserves_websearch_operators(self):
        Product.objects.filter(pk=self.product.pk).update(name='Масло моторное')
        Product.objects.filter(pk=self.other_product.pk).update(name='Масло трансмиссионное')
        for query in ('масло -трансмиссионное', '"масло моторное"'):
            with self.subTest(query=query):
                response = self.client.get('/api/catalog/products/search', {'query': query}, secure=True)
                self.assertEqual({item['id'] for item in response.json()['results']}, {self.product.pk})

    def test_facets_include_brands_and_part_types_with_counts(self):
        """Фасеты содержат бренды и типы запчастей выборки с количеством товаров."""

        payload = ProductController._facets_payload(category_id=self.category.id)

        brand = next(item for item in payload['brands'] if item['id'] == self.brand.id)
        self.assertEqual(brand['count'], 1)
        self.assertIn(self.part_type.id, {item['id'] for item in payload['part_types']})

    def test_facets_include_enum_attribute_values_with_counts(self):
        """Фасеты содержат значения фильтруемого enum-атрибута категории с количеством."""

        payload = ProductController._facets_payload(category_id=self.category.id)

        attribute_facets = {facet['attribute'].id: facet for facet in payload['attributes']}
        self.assertIn(self.enum_attribute.id, attribute_facets)
        value = attribute_facets[self.enum_attribute.id]['values'][0]
        self.assertEqual(value['choice_id'], self.choice.id)
        self.assertEqual(value['count'], 1)

    def test_facets_price_range_empty_without_stock(self):
        """Без остатков диапазон цен пустой."""

        payload = ProductController._facets_payload(category_id=self.category.id)

        self.assertIsNone(payload['price']['min'])
        self.assertIsNone(payload['price']['max'])

    def test_facets_are_limited_to_seller(self):
        payload = ProductController._facets_payload(category_id=self.category.id, seller_id=self.seller.id)

        self.assertEqual({item['id'] for item in payload['brands']}, {self.brand.id})

    def test_catalog_list_search_and_suggest_are_limited_to_seller(self):
        list_response = self.client.get('/api/catalog/products', {'seller_id': self.seller.id}, secure=True)
        search_response = self.client.get(
            '/api/catalog/products/search',
            {'query': 'Facets', 'seller_id': self.seller.id},
            secure=True,
        )
        suggest_response = self.client.get(
            '/api/catalog/products/suggest',
            {'query': 'Facets', 'seller_id': self.seller.id},
            secure=True,
        )

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual({item['id'] for item in list_response.json()['results']}, {self.product.id})
        self.assertEqual(search_response.status_code, 200)
        self.assertEqual({item['id'] for item in search_response.json()['results']}, {self.product.id})
        self.assertEqual(suggest_response.status_code, 200)
        self.assertEqual({item['id'] for item in suggest_response.json()['products']}, {self.product.id})

    def test_catalog_list_search_and_facets_filter_by_photo_presence(self):
        Picture.objects.create(product=self.product, source='forum_auto', image='catalog/product.webp')

        for path, params in (
            ('/api/catalog/products', {}),
            ('/api/catalog/products/search', {'query': 'Facets'}),
        ):
            with self.subTest(path=path, has_photos=True):
                response = self.client.get(path, {**params, 'has_photos': 'true'}, secure=True)
                self.assertEqual({item['id'] for item in response.json()['results']}, {self.product.id})
            with self.subTest(path=path, has_photos=False):
                response = self.client.get(path, {**params, 'has_photos': 'false'}, secure=True)
                self.assertEqual({item['id'] for item in response.json()['results']}, {self.other_product.id})

        with_photos = self.client.get('/api/catalog/facets', {'has_photos': 'true'}, secure=True)
        without_photos = self.client.get('/api/catalog/facets', {'has_photos': 'false'}, secure=True)
        self.assertEqual({item['id'] for item in with_photos.json()['brands']}, {self.brand.id})
        self.assertEqual({item['id'] for item in without_photos.json()['brands']}, {self.other_brand.id})

    def test_product_admin_filters_by_photo_presence(self):
        Picture.objects.create(product=self.product, source='forum_auto', image='catalog/product.webp')
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        url = reverse('admin:catalog_product_changelist')

        with_photos = self.client.get(url, {'has_photos': 'yes'}, secure=True)
        without_photos = self.client.get(url, {'has_photos': 'no'}, secure=True)

        self.assertEqual(list(with_photos.context['cl'].result_list), [self.product])
        self.assertEqual(list(without_photos.context['cl'].result_list), [self.other_product])

    def test_product_admin_links_only_to_visible_supplier_products(self):
        supplier_brand = SMBrand.objects.create(name='Supplier brand')
        linked = SMProduct.objects.create(
            brand=supplier_brand, article='LINKED', code='LINKED', name='Linked supplier product', product=self.product
        )
        forum_product = FAProduct.objects.create(
            brand=FABrand.objects.create(name='Forum brand'),
            article='FORUM-LINKED',
            name='Forum supplier product',
            product=self.product,
            external_id=123,
            part_type=None,
        )
        unrelated = SMProduct.objects.create(
            brand=supplier_brand,
            article='OTHER',
            code='OTHER',
            name='Other supplier product',
            product=self.other_product,
        )
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.user.user_permissions.add(
            Permission.objects.get(content_type__app_label='catalog', codename='view_product')
        )
        self.client.force_login(self.user)
        url = reverse('admin:catalog_product_change', args=(self.product.pk,))
        linked_url = reverse('admin:shatem_smproduct_change', args=(linked.pk,))
        unrelated_url = reverse('admin:shatem_smproduct_change', args=(unrelated.pk,))
        forum_url = reverse('admin:forum_auto_faproduct_change', args=(forum_product.pk,))

        self.assertNotContains(self.client.get(url, secure=True), linked_url)

        self.user.user_permissions.add(
            Permission.objects.get(content_type__app_label='shatem', codename='view_smproduct'),
            Permission.objects.get(content_type__app_label='forum_auto', codename='view_faproduct'),
        )
        response = self.client.get(url, secure=True)
        self.assertContains(response, 'id="supplier-products-title"', count=1)
        self.assertContains(response, f'href="{linked_url}"')
        self.assertContains(response, f'href="{forum_url}"')
        self.assertContains(response, 'LINKED')
        self.assertNotContains(response, unrelated_url)

    def test_suggest_matches_query_tokens_across_product_fields(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get('/api/catalog/products/suggest', {'query': 'Facets brand'}, secure=True)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual({item['id'] for item in payload['products']}, {self.product.id, self.other_product.id})
        self.assertIn(self.category.id, {item['id'] for item in payload['categories']})
        self.assertIn(self.part_type.id, {item['id'] for item in payload['part_types']})
        self.assertEqual(
            {self.brand.id, self.other_brand.id},
            {item['id'] for item in payload['brands']},
        )
        self.assertIn('Facets brand', payload['suggestions'])
        entity_queries = [query for query in queries if 'FROM "catalog_product"' not in query['sql']]
        self.assertEqual(len(entity_queries), 4)
        for query in entity_queries:
            self.assertNotIn('SELECT U0.', query['sql'])

    def test_search_uses_cursor_pagination(self):
        first_response = self.client.get(
            '/api/catalog/products/search',
            {'query': 'Facets', 'page_size': 1},
            secure=True,
        )

        self.assertEqual(first_response.status_code, 200)
        first_page = first_response.json()
        self.assertEqual(len(first_page['results']), 1)
        self.assertIsNotNone(first_page['next'])
        self.assertEqual(first_page['count'], 2)

        second_response = self.client.get(first_page['next'], secure=True)

        self.assertEqual(second_response.status_code, 200)
        second_page = second_response.json()
        self.assertEqual(len(second_page['results']), 1)
        self.assertNotEqual(first_page['results'][0]['id'], second_page['results'][0]['id'])
        self.assertIsNotNone(second_page['previous'])
        self.assertEqual(second_page['count'], 2)

    def test_search_pages_past_one_hundred_products_with_the_same_rank(self):
        products = Product.objects.bulk_create(
            Product(
                seller=self.seller,
                brand=self.brand,
                category=self.category,
                part_type=self.part_type,
                sku=f'ARRESTER-{i}',
                sku_normalized=f'ARRESTER{i}',
                name='Пламегаситель',
                slug=f'arrester-{i}',
            )
            for i in range(125)
        )
        path = '/api/catalog/products/search'
        params = {'query': 'Пламегаситель', 'page_size': 24}
        expected_ids = sorted((product.pk for product in products), reverse=True)
        ids = []
        for offset in range(0, len(products), 24):
            response = self.client.get(path, params if offset == 0 else None, secure=True)
            self.assertEqual(response.status_code, 200)
            page = response.json()
            self.assertEqual(page['count'], len(products))
            ids.extend(item['id'] for item in page['results'])
            path = page['next']
        self.assertIsNone(path)
        self.assertEqual(ids, expected_ids)

        previous = self.client.get(page['previous'], secure=True)
        self.assertEqual(previous.status_code, 200)
        self.assertEqual([item['id'] for item in previous.json()['results']], expected_ids[96:120])

        legacy = self.client.get('/api/catalog/products/search', {**params, 'cursor': 'cD0xLjAmbz05Ng=='}, secure=True)
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual([item['id'] for item in legacy.json()['results']], expected_ids[96:120])

    def test_condition_and_origin_filters_apply_to_list_search_and_facets(self):
        """Проверяет сочетания фильтров, false и неизвестное происхождение"""
        Product.objects.filter(pk=self.product.pk).update(is_original=True)
        Product.objects.filter(pk=self.other_product.pk).update(is_original=False, is_used=True)
        unknown = Product.objects.create(
            seller=self.seller,
            brand=self.brand,
            category=self.category,
            part_type=self.part_type,
            sku='UNKNOWN',
            name='Facets unknown origin',
            slug='facets-unknown',
        )
        cases = (
            ({}, {self.product.id, self.other_product.id, unknown.id}),
            ({'is_used': 'false'}, {self.product.id, unknown.id}),
            ({'is_used': 'true'}, {self.other_product.id}),
            ({'is_original': 'true'}, {self.product.id}),
            ({'is_original': 'false'}, {self.other_product.id}),
            ({'is_used': 'false', 'is_original': 'false'}, set()),
        )
        for filters, expected in cases:
            for path, params in (('/api/catalog/products', {}), ('/api/catalog/products/search', {'query': 'Facets'})):
                with self.subTest(path=path, filters=filters):
                    response = self.client.get(path, {**params, **filters}, secure=True)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual({item['id'] for item in response.json()['results']}, expected)
                    self.assertEqual(response.json()['count'], len(expected))
            response = self.client.get('/api/catalog/facets', filters, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(sum(item['count'] for item in response.json()['brands']), len(expected))

    def test_list_count_is_independent_of_cursor_and_combines_filters(self):
        Picture.objects.create(product=self.product, source='forum_auto', image='catalog/product.webp')
        first = self.client.get('/api/catalog/products', {'page_size': 1}, secure=True).json()
        second = self.client.get(first['next'], secure=True).json()
        self.assertEqual((first['count'], second['count']), (2, 2))
        filtered = self.client.get(
            '/api/catalog/products',
            {'seller_id': self.seller.id, 'has_photos': 'true', 'is_used': 'false'},
            secure=True,
        ).json()
        self.assertEqual(filtered['count'], 1)
        self.assertEqual(filtered['results'][0]['id'], self.product.id)
        empty = self.client.get('/api/catalog/products/search', {'query': 'x'}, secure=True).json()
        self.assertEqual(empty['count'], 0)

    def test_search_and_suggest_are_not_response_cached(self):
        search_response = self.client.get('/api/catalog/products/search', {'query': 'Facets'}, secure=True)
        suggest_response = self.client.get('/api/catalog/products/suggest', {'query': 'Facets'}, secure=True)

        self.assertNotIn('X-Cache', search_response)
        self.assertNotIn('X-Cache', suggest_response)

    def test_search_reuses_count_without_exists_scan(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get('/api/catalog/products/search', {'query': self.product.sku}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 1)
        self.assertEqual(response.json()['results'][0]['id'], self.product.id)
        product_counts = [
            query for query in queries if 'COUNT(*)' in query['sql'] and 'catalog_product' in query['sql']
        ]
        self.assertEqual(len(product_counts), 1)
        self.assertFalse(any('SELECT 1 AS "a" FROM "catalog_product"' in query['sql'] for query in queries))

    def test_price_search_does_not_fallback_when_exact_match_has_no_price(self):
        Product.objects.filter(pk=self.product.pk).update(sku='MATCH123456', sku_normalized='MATCH123456')
        Product.objects.filter(pk=self.other_product.pk).update(name='MATCH123457', min_price=100, in_stock=True)
        response = self.client.get(
            '/api/catalog/products/search', {'query': 'MATCH123456', 'sort': 'price'}, secure=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 0)
        self.assertEqual(response.json()['results'], [])

        filtered = self.client.get(
            '/api/catalog/products/search',
            {'query': 'MATCH123456', 'seller_id': self.other_seller.id, 'sort': 'price'},
            secure=True,
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()['count'], 1)
        self.assertEqual(filtered.json()['results'][0]['id'], self.other_product.id)

    def test_suggest_brand_spellings_and_codes(self):
        self.brand.name = 'BARDAHL'
        self.brand.save()
        self.other_brand.name = 'LIQUI MOLY'
        self.other_brand.save()
        Product.objects.filter(pk=self.product.pk).update(
            name='Моторное масло 10W40', description='Масло для двигателя'
        )
        Product.objects.filter(pk=self.other_product.pk).update(name='Моторное масло 10W40')

        for query, product, brand in (
            ('масло для двигателя бардаль', self.product, self.brand),
            ('масло барда', self.product, self.brand),
            ('масло бардаль 10w-40', self.product, self.brand),
            ('liqui-moly масло', self.other_product, self.other_brand),
        ):
            with self.subTest(query=query):
                response = self.client.get('/api/catalog/products/suggest', {'query': query}, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual([item['id'] for item in response.json()['products']], [product.pk])
                self.assertEqual([item['id'] for item in response.json()['brands']], [brand.pk])

        response = self.client.get(
            '/api/catalog/products/suggest', {'query': 'масло бардаль', 'seller_id': self.other_seller.pk}, secure=True
        )
        self.assertEqual(response.json()['products'], [])
        self.assertEqual(response.json()['brands'], [])

    def test_suggest_part_type_alias_and_category_morphology(self):
        self.part_type.aliases = ['пламегаситель']
        self.part_type.save()
        self.category.name = 'Тормозные диски'
        self.category.save()

        alias = self.client.get('/api/catalog/products/suggest', {'query': 'пламегасители'}, secure=True).json()
        self.assertEqual([item['id'] for item in alias['part_types']], [self.part_type.pk])
        self.assertEqual({item['id'] for item in alias['products']}, {self.product.pk, self.other_product.pk})
        category = self.client.get('/api/catalog/products/suggest', {'query': 'тормозного диска'}, secure=True).json()
        self.assertEqual([item['id'] for item in category['categories']], [self.category.pk])

    def test_suggest_completes_names_with_words_in_any_order(self):
        self.category.name = 'Моторное масло'
        self.category.save()
        self.part_type.name = 'Передние тормозные колодки'
        self.part_type.save()

        for query, expected in (
            ('Моторно', self.category.name),
            ('Масло мот', self.category.name),
            ('мас мот', self.category.name),
            ('колодки пер торм', self.part_type.name),
        ):
            with self.subTest(query=query):
                response = self.client.get('/api/catalog/products/suggest', {'query': query}, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertIn(expected, response.json()['suggestions'])

    def test_suggest_deduplicates_branches_and_combines_tokens(self):
        Product.objects.filter(pk=self.product.pk).update(name='Facets brand oil', oem='Facets')
        response = self.client.get(
            '/api/catalog/products/suggest', {'query': 'Facets brand oil', 'seller_id': self.seller.id}, secure=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()['products']], [self.product.id])

        missing = self.client.get('/api/catalog/products/suggest', {'query': 'Facets absenttoken'}, secure=True)
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.json()['products'], [])

    def test_product_feed_can_skip_total_count(self):
        url = '/api/catalog/products'
        params = {'page_size': 1, 'sort': 'new'}
        regular = self.client.get(url, params, secure=True).json()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, {**params, 'include_count': 'false'}, secure=True)

        self.assertEqual(response.status_code, 200)
        page = response.json()
        self.assertGreater(regular['count'], 1)
        self.assertIsNone(page['count'])
        self.assertEqual(page['results'], regular['results'])
        self.assertIn('include_count=false', page['next'])
        self.assertFalse(any('COUNT(' in query['sql'] and '"catalog_product"' in query['sql'] for query in queries))

    @override_config(CATALOG_SUGGEST_LIMIT=1)
    def test_suggest_prefix_keeps_rank_priority_and_remaining_tokens(self):
        Product.objects.filter(pk=self.product.pk).update(name='Needle valve')
        Product.objects.filter(pk=self.other_product.pk).update(name='Other Needle', in_stock=True, min_price=100)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get('/api/catalog/products/suggest', {'query': 'Needle Facets'}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()['products']], [self.product.id])
        product_queries = [query for query in queries if 'FROM "catalog_product"' in query['sql']]
        self.assertEqual(len(product_queries), 1)

        missing = self.client.get('/api/catalog/products/suggest', {'query': 'Needle absenttoken'}, secure=True)
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.json()['products'], [])

    def test_attribute_facets_batch_unselected_and_preserve_self_exclusion(self):
        blue = AttributeChoice.objects.create(attribute=self.enum_attribute, value='Blue')
        ProductAttributeValue.objects.create(
            product=self.other_product, attribute=self.enum_attribute, value_choice=blue
        )
        size = Attribute.objects.create(
            unit=self.enum_attribute.unit, name='Size', data_type='enum', is_filterable=True, is_global=True
        )
        small = AttributeChoice.objects.create(attribute=size, value='Small')
        large = AttributeChoice.objects.create(attribute=size, value='Large')
        ProductAttributeValue.objects.create(product=self.product, attribute=size, value_choice=small)
        ProductAttributeValue.objects.create(product=self.other_product, attribute=size, value_choice=large)

        with CaptureQueriesContext(connection) as queries:
            payload = ProductController._facets_payload(category_id=self.category.id)
        attribute_queries = [
            query
            for query in queries
            if 'FROM "catalog_productattributevalue"' in query['sql'] and 'GROUP BY' in query['sql']
        ]
        self.assertEqual(len(attribute_queries), 1)
        facets = {facet['attribute'].id: facet['values'] for facet in payload['attributes']}
        self.assertEqual({value['choice_id'] for value in facets[self.enum_attribute.id]}, {self.choice.id, blue.id})
        self.assertTrue(all(value['count'] == 1 for values in facets.values() for value in values))

        payload = ProductController._facets_payload(
            category_id=self.category.id,
            attribute_filters=[f'{self.enum_attribute.id}:{self.choice.id}', f'{size.id}:{large.id}'],
        )
        facets = {facet['attribute'].id: facet['values'] for facet in payload['attributes']}
        self.assertEqual([value['choice_id'] for value in facets[self.enum_attribute.id]], [blue.id])
        self.assertEqual([value['choice_id'] for value in facets[size.id]], [small.id])
