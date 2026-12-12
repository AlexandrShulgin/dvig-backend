from unittest.mock import Mock

from django import forms
from django.test import TestCase, RequestFactory
from django.urls import reverse
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.contrib.auth.models import Permission

from common.admin import ReadOnlyModelAdmin, EditableIntegrationFieldsMixin
from transport_companies.cdek.models import CDEKCountry


class IntegrationAdminPermissionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='integration-viewer',
            email='integration-viewer@example.com',
            phone='+79990123980',
            is_staff=True,
        )
        self.country = CDEKCountry.objects.create(code='ZZ', name='Test country')
        self.model_admin = admin.site._registry[CDEKCountry]

    def test_view_permission_does_not_allow_posting_mapping_changes(self):
        self.user.user_permissions.add(Permission.objects.get(codename='view_cdekcountry'))
        self.client.force_login(self.user)
        url = reverse('admin:cdek_cdekcountry_change', args=(self.country.pk,))
        self.assertEqual(self.client.get(url, secure=True).status_code, 200)
        response = self.client.post(url, {'country': '', '_save': 'Save'}, secure=True)
        self.assertEqual(response.status_code, 403)
        self.country.refresh_from_db()
        self.assertIsNone(self.country.country_id)

    def test_change_permission_allows_mapping_but_keeps_source_fields_readonly(self):
        self.user.user_permissions.add(Permission.objects.get(codename='change_cdekcountry'))
        request = RequestFactory().get('/')
        request.user = self.user
        self.assertTrue(self.model_admin.has_change_permission(request, self.country))
        readonly = self.model_admin.get_readonly_fields(request, self.country)
        self.assertNotIn('country', readonly)
        self.assertIn('code', readonly)
        self.assertIn('name', readonly)

    def test_readonly_base_does_not_block_authorized_mapping_editor(self):
        class MappingAdmin(EditableIntegrationFieldsMixin, ReadOnlyModelAdmin):
            list_editable = ('country',)

        model_admin = MappingAdmin(CDEKCountry, admin.site)
        request = RequestFactory().get('/')
        request.user = Mock()
        request.user.has_perm.return_value = False
        self.assertFalse(model_admin.has_change_permission(request, self.country))
        request.user.has_perm.return_value = True
        self.assertTrue(model_admin.has_change_permission(request, self.country))
        request.user.has_perm.assert_called_with('cdek.change_cdekcountry')
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request, self.country))


class CustomAdminPageTests(TestCase):
    def test_page_uses_own_admin_site_context(self):
        from common.admin import BaseModelAdmin

        site = admin.AdminSite(name='integration_admin')
        model_admin = BaseModelAdmin(CDEKCountry, site)
        request = RequestFactory().get('/')
        request.user = Mock(is_active=True, is_staff=True)
        with self.settings(ROOT_URLCONF='project.urls'):
            response = model_admin.render_admin_page(request, 'admin/base_site.html', {'title': 'Test page'})
        self.assertEqual(request.current_app, 'integration_admin')
        self.assertEqual(response.context_data['opts'], CDEKCountry._meta)
        self.assertEqual(response.context_data['title'], 'Test page')
        self.assertIn('site_header', response.context_data)

    def test_both_run_pages_support_file_uploads_and_show_validation_errors(self):
        class UploadForm(forms.Form):
            source = forms.FileField(label='Source file')

        form = UploadForm(data={})
        for domain in ('etl', 'report'):
            with self.subTest(domain=domain):
                html = render_to_string(
                    f'admin/{domain}/{domain}/run_form.html',
                    {'form': form, 'run_list_url': '/run/', 'history_url': '/history/'},
                )
                self.assertIn('enctype="multipart/form-data"', html)
                self.assertIn(str(form.errors['source'][0]), html)
                self.assertIn('Source file', html)
