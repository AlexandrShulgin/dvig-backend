from unittest.mock import patch

from django.test import TestCase, RequestFactory
from django.urls import reverse
from django.contrib import admin
from django.db.models import QuerySet
from django.core.exceptions import PermissionDenied

from core.models import User
from catalog.models import Brand
from suppliers.rossko.models import RSBrand, RSWarehouse
from suppliers.shatem.models import SMBrand, SMWarehouse
from suppliers.autotrade.models import ATBrand, ATWarehouse
from suppliers.forum_auto.models import FABrand, FAStock, FAProduct, FAWarehouse
from suppliers.common.brand_matching import match_supplier_brands


class SupplierReferenceAdminTests(TestCase):
    brand_models = (ATBrand, RSBrand, FABrand, SMBrand)
    warehouse_models = (ATWarehouse, RSWarehouse, FAWarehouse, SMWarehouse)

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser(
            username='supplier-admin', email='supplier-admin@example.com', phone='+79990000201', password='test'
        )

    def test_exact_matching_preserves_existing_links_and_ignores_similar_names(self):
        target = Brand.objects.create(name='Bosch', slug='bosch')
        other = Brand.objects.create(name='Other', slug='other')
        Brand.objects.create(name='Inactive', slug='inactive', is_active=False)
        for model in self.brand_models:
            with self.subTest(model=model):
                exact = model.objects.create(name='Bosch')
                existing = model.objects.create(name='Existing', brand=other)
                uppercase = model.objects.create(name='BOSCH')
                spaced = model.objects.create(name=' Bosch ')
                model.objects.create(name='Inactive')
                excluded = model.objects.create(name='Other')

                result = match_supplier_brands(model.objects.exclude(pk=excluded.pk))

                exact.refresh_from_db()
                uppercase.refresh_from_db()
                spaced.refresh_from_db()
                existing.refresh_from_db()
                excluded.refresh_from_db()
                self.assertEqual(exact.brand_id, target.pk)
                self.assertEqual(uppercase.brand_id, target.pk)
                self.assertEqual(spaced.brand_id, target.pk)
                self.assertEqual(existing.brand_id, other.pk)
                self.assertIsNone(excluded.brand_id)
                self.assertEqual((result.matched, result.unmatched, result.preserved), (3, 1, 1))
                self.assertEqual(match_supplier_brands(model.objects.exclude(pk=excluded.pk)).matched, 0)

    def test_case_insensitive_matching_rejects_ambiguous_catalog_names(self):
        Brand.objects.create(name='Bosch', slug='bosch')
        Brand.objects.create(name='BOSCH', slug='bosch-uppercase')
        for model in self.brand_models:
            with self.subTest(model=model):
                source = model.objects.create(name='bOsCh')
                result = match_supplier_brands(model.objects.filter(pk=source.pk))
                source.refresh_from_db()
                self.assertIsNone(source.brand_id)
                self.assertEqual((result.matched, result.ambiguous), (0, 1))

    def test_case_insensitive_matching_supports_cyrillic(self):
        target = Brand.objects.create(name='Бренд', slug='cyrillic-brand')
        for model in self.brand_models:
            with self.subTest(model=model):
                source = model.objects.create(name='бРЕНД')
                result = match_supplier_brands(model.objects.filter(pk=source.pk))
                source.refresh_from_db()
                self.assertEqual(source.brand_id, target.pk)
                self.assertEqual(result.matched, 1)

    def test_matching_ignores_internal_spaces_on_both_sides(self):
        target = Brand.objects.create(name=' Test Brand ', slug='spaced-brand')
        for model in self.brand_models:
            with self.subTest(model=model):
                for name in ('testbrand', 'TEST  BRAND', 'test\tbrand', 'test\u00a0brand', 'test\u202fbrand'):
                    source = model.objects.create(name=name)
                    result = match_supplier_brands(model.objects.filter(pk=source.pk))
                    source.refresh_from_db()
                    self.assertEqual(source.brand_id, target.pk)
                    self.assertEqual(result.matched, 1)

    def test_space_normalization_preserves_ambiguity_and_empty_names(self):
        Brand.objects.create(name='Test Brand', slug='test-brand')
        Brand.objects.create(name='testbrand', slug='test-brand-duplicate')
        Brand.objects.create(name=' ', slug='blank-brand')
        for model in self.brand_models:
            with self.subTest(model=model):
                source = model.objects.create(name='TEST  BRAND')
                empty = model.objects.create(name=' \t\u00a0')
                punctuation = model.objects.create(name='test-brand')
                result = match_supplier_brands(model.objects.filter(pk__in=[source.pk, empty.pk, punctuation.pk]))
                for obj in (source, empty, punctuation):
                    obj.refresh_from_db()
                    self.assertIsNone(obj.brand_id)
                self.assertEqual((result.matched, result.ambiguous, result.unmatched), (0, 1, 2))

    def test_reference_lists_and_change_forms_render(self):
        self.client.force_login(self.user)
        for model in (*self.brand_models, *self.warehouse_models):
            with self.subTest(model=model):
                obj = model.objects.create(name='Admin render')
                prefix = f'admin:{model._meta.app_label}_{model._meta.model_name}'
                response = self.client.get(reverse(f'{prefix}_changelist'), secure=True)
                self.assertEqual(response.status_code, 200)
                response = self.client.get(reverse(f'{prefix}_change', args=[obj.pk]), secure=True)
                self.assertEqual(response.status_code, 200)

    def test_action_is_hidden_and_rejected_without_change_permission(self):
        user = User.objects.create_user(
            username='supplier-reader', email='supplier-reader@example.com', phone='+79990000202', is_staff=True
        )
        request = RequestFactory().post('/admin/')
        request.user = user
        for model in self.brand_models:
            with self.subTest(model=model):
                model_admin = admin.site._registry[model]
                self.assertNotIn('match_catalog_brands', model_admin.get_actions(request))
                with self.assertRaises(PermissionDenied):
                    model_admin.match_catalog_brands(request, model.objects.all())

    def test_action_matches_only_selected_brands(self):
        target = Brand.objects.create(name='Action brand', slug='action-brand')
        self.client.force_login(self.user)
        for model in self.brand_models:
            with self.subTest(model=model):
                source = model.objects.create(name=target.name)
                url = reverse(f'admin:{model._meta.app_label}_{model._meta.model_name}_changelist')
                response = self.client.post(
                    url, {'action': 'match_catalog_brands', '_selected_action': [source.pk]}, secure=True
                )
                self.assertEqual(response.status_code, 302)
                source.refresh_from_db()
                self.assertEqual(source.brand_id, target.pk)

    def test_counts_are_independent_of_multiple_warehouse_offers(self):
        brand = FABrand.objects.create(name='Count brand')
        empty_brand = FABrand.objects.create(name='Empty brand')
        first = FAWarehouse.objects.create(name='First')
        second = FAWarehouse.objects.create(name='Second')
        product = FAProduct.objects.create(brand=brand, article='A1', external_id=1, part_type=None)
        FAStock.objects.create(product=product, warehouse=first, quantity=1, wholesale_price=100)
        FAStock.objects.create(product=product, warehouse=second, quantity=2, wholesale_price=200)
        request = RequestFactory().get('/admin/')
        request.user = self.user

        brand_admin = admin.site._registry[FABrand]
        rows = brand_admin.get_queryset(request)
        self.assertEqual(brand_admin.product_count(rows.get(pk=brand.pk)), 1)
        self.assertEqual(brand_admin.product_count(rows.get(pk=empty_brand.pk)), 0)
        warehouse_admin = admin.site._registry[FAWarehouse]
        row = warehouse_admin.get_queryset(request).get(pk=first.pk)
        self.assertEqual(warehouse_admin.stock_count(row), 1)

    def test_matching_preserves_link_changed_after_reading(self):
        Brand.objects.create(name='Race brand', slug='race-brand')
        manual = Brand.objects.create(name='Manual brand', slug='manual-brand')
        source = FABrand.objects.create(name='Race brand')
        original = QuerySet.bulk_update

        def concurrent_update(queryset, objects, fields, **kwargs):
            FABrand.objects.filter(pk=source.pk).update(brand=manual)
            return original(queryset, objects, fields, **kwargs)

        with patch.object(QuerySet, 'bulk_update', concurrent_update):
            result = match_supplier_brands(FABrand.objects.filter(pk=source.pk))

        source.refresh_from_db()
        self.assertEqual(source.brand_id, manual.pk)
        self.assertEqual((result.matched, result.preserved), (0, 1))
