import json

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse
from django.contrib.auth import get_user_model

from core.forms import MailImportRouteAdminForm
from core.models import MailImportRoute
from suppliers.rossko.models import RSWarehouse
from suppliers.shatem.models import SMWarehouse

from django_mailbox.models import Mailbox


@override_settings(
    SESSION_ENGINE='django.contrib.sessions.backends.db',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    STORAGES={**settings.STORAGES, 'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}},
)
class MailRouteFormTests(TestCase):
    def setUp(self):
        self.mailbox = Mailbox.objects.create(name='Prices')
        self.warehouse = RSWarehouse.objects.create(name='Екатеринбург', code='ОТ0000114')
        self.route = MailImportRoute.objects.create(
            name='Rossko',
            mailbox=self.mailbox,
            processor='rossko_excel',
            config={'warehouse_id': self.warehouse.pk, 'load_api_details': True, 'custom': 'keep'},
        )

    def route_form(self, **overrides):
        data = {
            'name': self.route.name,
            'mailbox': self.mailbox.pk,
            'processor': self.route.processor,
            'supplier_warehouse': str(self.warehouse.pk),
            'config': json.dumps(self.route.config),
            'attachment_pattern': r'.*\.xlsx$',
            'retention_days': 14,
            'max_attachment_size_mb': 50,
            **overrides,
        }
        return MailImportRouteAdminForm(data=data, instance=self.route)

    def test_selection_updates_warehouse_and_preserves_other_config(self):
        warehouse = RSWarehouse.objects.create(name='Москва', code='MOS')
        form = self.route_form(supplier_warehouse=str(warehouse.pk))
        self.assertTrue(form.is_valid(), form.errors)
        route = form.save()
        self.assertEqual(route.config, {'warehouse_id': warehouse.pk, 'load_api_details': True, 'custom': 'keep'})
        self.assertEqual(MailImportRouteAdminForm(instance=route).initial['supplier_warehouse'], warehouse.pk)

    def test_inactive_or_other_suppliers_warehouse_is_rejected(self):
        inactive = RSWarehouse.objects.create(name='Закрыт', code='OLD', is_active=False)
        foreign = SMWarehouse.objects.create(pk=999999, name='Тюмень', code='RS73450')
        for warehouse in (inactive, foreign):
            with self.subTest(warehouse=warehouse):
                form = self.route_form(supplier_warehouse=str(warehouse.pk))
                self.assertFalse(form.is_valid())
                self.assertIn('supplier_warehouse', form.errors)

    def test_legacy_config_still_validates_without_new_field(self):
        form = self.route_form()
        del form.data['supplier_warehouse']
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().config['warehouse_id'], self.warehouse.pk)

    def test_empty_selection_and_non_object_config_are_rejected(self):
        for overrides, field in (
            ({'supplier_warehouse': ''}, 'supplier_warehouse'),
            ({'config': '["bad"]'}, 'config'),
            ({'config': '[]'}, 'config'),
        ):
            with self.subTest(overrides=overrides):
                form = self.route_form(**overrides)
                self.assertFalse(form.is_valid())
                self.assertIn(field, form.errors)

    def test_admin_renders_selector_and_filters_options(self):
        user = get_user_model().objects.create_superuser(
            username='route-admin', email='route@example.com', phone='+79990002301', password='password'
        )
        self.client.force_login(user)
        response = self.client.get(reverse('admin:core_mailimportroute_change', args=(self.route.pk,)), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id_supplier_warehouse')
        response = self.client.get(
            reverse('admin:core_mailimportroute_warehouse_choices'),
            {'processor': 'rossko_excel'},
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()['choices'], [{'id': str(self.warehouse.pk), 'text': 'Екатеринбург · ОТ0000114'}]
        )
        self.assertIn('RosskoWarehouseETL', response.json()['refresh_url'])
        user.is_superuser = False
        user.save(update_fields=['is_superuser'])
        self.assertEqual(
            self.client.get(
                reverse('admin:core_mailimportroute_warehouse_choices'), {'processor': 'rossko_excel'}, secure=True
            ).status_code,
            403,
        )
