from django.test import TestCase
from django.urls import reverse
from django.contrib.auth import get_user_model

from catalog.models import Brand
from catalog.schemas import BrandSchema
from tests.core.test_shopping import ShoppingTestMixin


class BrandOEMTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.regular = Brand.objects.create(name='Aftermarket', slug='aftermarket')
        cls.oem = Brand.objects.create(name='OEM', slug='oem', is_oem=True)
        cls.user = get_user_model().objects.create_superuser(username='brand-admin', phone='+79990000992')

    def test_oem_defaults_to_false_and_is_serialized(self):
        self.regular.refresh_from_db()
        self.assertFalse(self.regular.is_oem)
        self.assertIs(BrandSchema.model_validate(self.regular).model_dump()['is_oem'], False)
        self.assertIs(BrandSchema.model_validate(self.oem).model_dump()['is_oem'], True)

    def test_admin_edits_and_filters_oem_manufacturers(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('admin:catalog_brand_change', args=[self.regular.pk]), secure=True)
        self.assertContains(response, 'name="is_oem"')
        self.assertContains(response, 'OEM производитель')
        response = self.client.get(reverse('admin:catalog_brand_changelist'), {'is_oem__exact': '1'}, secure=True)
        self.assertEqual(list(response.context['cl'].queryset.values_list('pk', flat=True)), [self.oem.pk])
        response = self.client.get(reverse('admin:catalog_brand_changelist'), {'is_oem__exact': '0'}, secure=True)
        self.assertEqual(list(response.context['cl'].queryset.values_list('pk', flat=True)), [self.regular.pk])


class BrandOEMAPITests(ShoppingTestMixin, TestCase):
    def test_brand_api_exposes_oem_flag(self):
        self.create_product(1)
        for is_oem in (False, True):
            self.brand.is_oem = is_oem
            self.brand.save()
            response = self.client.get(f'/api/catalog/brands/{self.brand.pk}?refresh=1', secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertIs(response.json()['is_oem'], is_oem)
