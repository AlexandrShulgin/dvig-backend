from django.test import TestCase, SimpleTestCase, override_settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile

from catalog.models import Category
from catalog.validators import validate_category_svg


SVG_ROOT = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{}</svg>'


class CategorySvgTests(SimpleTestCase):
    def test_static_icon_with_local_gradient_is_allowed(self):
        file = ContentFile(
            SVG_ROOT.format(
                '<defs><linearGradient id="paint"><stop offset="0" stop-color="red"/></linearGradient></defs>'
                '<path d="M0 0h24v24z" fill="url(#paint)"/>'
            ).encode(),
            name='icon.svg',
        )
        validate_category_svg(file)
        self.assertEqual(file.tell(), 0)

    def test_unsafe_svg_uploads_are_rejected(self):
        for content in (
            SVG_ROOT.format('<script>alert(1)</script>'),
            SVG_ROOT.format('<path onload="alert(1)"/>'),
            SVG_ROOT.format('<use href="https://example.com/icon.svg#icon"/>'),
            SVG_ROOT.format('<path fill="url(https://example.com/paint.svg#paint)"/>'),
            '<?xml-stylesheet href="https://example.com/style.css"?>' + SVG_ROOT.format(''),
            '<!DOCTYPE svg [<!ENTITY value "test">]>' + SVG_ROOT.format('&value;'),
        ):
            with self.subTest(content=content), self.assertRaises(ValidationError):
                validate_category_svg(ContentFile(content.encode(), name='icon.svg'))


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class CategoryMediaApiTests(TestCase):
    def test_media_urls_are_available_in_tree_search_and_detail(self):
        root = Category.add_root(name='Трансмиссия', slug='transmission')
        category = root.add_child(
            name='Сцепление',
            slug='clutch',
            icon='catalog/category/icon/clutch.svg',
            image='catalog/category/image/clutch.webp',
        )
        tree = self.client.get('/api/catalog/categories', {'refresh': '1'}, secure=True)
        self.assertEqual(tree.status_code, 200)
        root_item = next(item for item in tree.json() if item['id'] == root.pk)
        self.assertIsNone(root_item['image_url'])
        self.assertIsNone(root_item['icon_url'])
        search = self.client.get('/api/catalog/categories', {'query': 'Сцепление', 'refresh': '1'}, secure=True)
        detail = self.client.get(f'/api/catalog/category/{category.pk}/', {'refresh': '1'}, secure=True)
        for response in (search, detail):
            self.assertEqual(response.status_code, 200)
        child_item = next(item for item in root_item['children'] if item['id'] == category.pk)
        search_item = next(item for item in search.json() if item['id'] == category.pk)
        for item in (child_item, search_item, detail.json()):
            self.assertEqual(item['icon_url'], category.icon.url)
            self.assertEqual(item['image_url'], category.image.url)
