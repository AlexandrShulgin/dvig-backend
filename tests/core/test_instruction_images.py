from unittest.mock import patch

from django.test import SimpleTestCase

from core.templatetags.instruction_images import instruction_image


class InstructionImageTests(SimpleTestCase):
    def test_renders_hashed_url_and_escapes_caption(self):
        with patch('core.templatetags.instruction_images.static', return_value='/static/image.123.png'):
            result = instruction_image('image02_0.png', '<script>alert(1)</script>')
        self.assertIn('src="/static/image.123.png"', result)
        self.assertIn('&lt;script&gt;', result)
        self.assertNotIn('<script>', result)

    def test_missing_manifest_entry_does_not_render_broken_image(self):
        with patch(
            'core.templatetags.instruction_images.static',
            side_effect=ValueError("Missing staticfiles manifest entry for 'image02_0.png'"),
        ):
            result = instruction_image('image02_0.png', '<Выбор ПВЗ>')
        self.assertIn('Иллюстрация временно недоступна', result)
        self.assertIn('&lt;Выбор ПВЗ&gt;', result)
        self.assertNotIn('<img', result)

    def test_unrelated_storage_errors_are_not_hidden(self):
        with patch('core.templatetags.instruction_images.static', side_effect=ValueError('Invalid storage path')):
            with self.assertRaisesMessage(ValueError, 'Invalid storage path'):
                instruction_image('image02_0.png', 'Выбор ПВЗ')
