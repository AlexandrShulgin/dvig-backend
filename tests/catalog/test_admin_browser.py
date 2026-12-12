import os

from unittest import skipUnless
from urllib.parse import parse_qs

from django.conf import settings
from django.test import override_settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase

from utils.browser import browser_page
from catalog.models import Category


@skipUnless(os.environ.get('RUN_ADMIN_BROWSER_TESTS'), 'Требуется браузерный сервис Playwright')
@override_settings(
    STATIC_URL='/static/',
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    STORAGES={**settings.STORAGES, 'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}},
)
class CategoryDragBrowserTests(StaticLiveServerTestCase):
    host = '0.0.0.0'

    def test_category_form_styles_and_move_to_last_root(self):
        user = get_user_model().objects.create_superuser(username='form-admin', phone='+79990000993')
        self.client.force_login(user)
        parent = Category.add_root(name='Browser Parent', slug='browser-parent')
        child = parent.add_child(name='Browser Child', slug='browser-child')
        target = Category.add_root(name='Browser Last Root', slug='browser-last-root')
        base_url = f'http://django-web:{self.server_thread.port}'

        with browser_page() as page:
            page.context.add_cookies(
                [
                    {
                        'name': settings.SESSION_COOKIE_NAME,
                        'value': self.client.cookies[settings.SESSION_COOKIE_NAME].value,
                        'url': base_url,
                    }
                ]
            )
            page.goto(f'{base_url}/admin/catalog/category/{child.pk}/change/', wait_until='domcontentloaded')
            position = page.locator('#id_treebeard_position')
            self.assertIn('border', position.get_attribute('class'))
            position.select_option('right')
            page.locator('#id_node_type').select_option('product')
            page.locator('#select2-id_treebeard_ref_node-container').click()
            page.locator('.select2-container--open .select2-search__field').fill(target.name)
            page.locator('.select2-results__option').filter(has_text=target.name).click()
            with page.expect_navigation(wait_until='domcontentloaded'):
                page.locator('button[name="_save"]').click()
            row = page.locator(f'tr[data-node-id="{child.pk}"]')
            row.wait_for()
            self.assertEqual(row.get_attribute('data-level'), '1')

        child.refresh_from_db()
        self.assertTrue(child.is_root())
        self.assertEqual(child.node_type, 'product')
        self.assertEqual(Category.get_last_root_node().pk, child.pk)

    def test_drag_handle_moves_category_between_unfold_rows(self):
        user = get_user_model().objects.create_superuser(username='browser-admin', phone='+79990000991')
        self.client.force_login(user)
        root = Category.add_root(name='Browser Root', slug='browser-root', node_type='product')
        target = Category.add_root(name='Browser Target', slug='browser-target')
        errors = []
        moves = []
        base_url = f'http://django-web:{self.server_thread.port}'

        with browser_page() as page:
            page.context.add_cookies(
                [
                    {
                        'name': settings.SESSION_COOKIE_NAME,
                        'value': self.client.cookies[settings.SESSION_COOKIE_NAME].value,
                        'url': base_url,
                    }
                ]
            )
            page.on('pageerror', lambda error: errors.append(str(error)))

            def record_move(response):
                if response.url.endswith('/move/'):
                    moves.append((response.status, parse_qs(response.request.post_data)['relation'][0]))

            page.on('response', record_move)
            page.goto(f'{base_url}/admin/catalog/category/', wait_until='domcontentloaded')
            source = page.locator(f'tr[data-node-id="{root.pk}"] .drag-handler')
            destination = page.locator(f'tr[data-node-id="{target.pk}"]')
            source.wait_for()
            self.assertLess(destination.bounding_box()['y'], source.bounding_box()['y'])

            def drag_to_row(y_fraction):
                source.hover()
                box = destination.bounding_box()
                x = box['x'] + 200
                y = box['y'] + box['height'] * y_fraction
                page.mouse.down()
                page.mouse.move(x, y, steps=15)
                page.wait_for_timeout(500)
                page.mouse.move(x + 1, y)
                page.wait_for_timeout(500)
                page.mouse.up()

            with page.expect_navigation(wait_until='domcontentloaded'):
                drag_to_row(0.75)
            self.assertEqual(moves, [(200, 'child')], errors)
            destination.locator('.treebeard-collapse').click()
            source.wait_for()
            self.assertEqual(
                page.locator(f'tr[data-node-id="{root.pk}"]').get_attribute('data-parent-id'), str(target.pk)
            )
            with page.expect_navigation(wait_until='domcontentloaded'):
                drag_to_row(0.1)
            self.assertEqual(moves, [(200, 'child'), (200, 'sibling')], errors)
            self.assertLess(destination.bounding_box()['y'], source.bounding_box()['y'])
            self.assertEqual(errors, [])

        root.refresh_from_db()
        self.assertTrue(root.is_root())
        root_ids = list(Category.get_root_nodes().values_list('pk', flat=True))
        self.assertLess(root_ids.index(root.pk), root_ids.index(target.pk))
