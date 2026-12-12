from django.test import TestCase

from vehicle.models import Mark


class VehicleSlugSaveTests(TestCase):
    def test_generated_slug_is_saved_with_partial_update(self):
        mark = Mark.objects.create(name='Partial slug', slug='original-slug')
        Mark.objects.filter(pk=mark.pk).update(slug='')
        mark.refresh_from_db()
        mark.name = 'Updated name'
        mark.save(update_fields=['name'])
        mark.refresh_from_db()
        self.assertEqual(mark.slug, 'updated-name')

    def test_existing_slug_is_preserved_when_name_changes(self):
        mark = Mark.objects.create(name='Original name', slug='stable-slug')
        mark.name = 'Changed name'
        mark.save(update_fields=['name'])
        mark.refresh_from_db()
        self.assertEqual(mark.slug, 'stable-slug')

    def test_empty_update_fields_remains_noop(self):
        mark = Mark.objects.create(name='Empty update', slug='empty-update')
        mark.name = 'Unsaved name'
        mark.save(update_fields=[])
        mark.refresh_from_db()
        self.assertEqual(mark.name, 'Empty update')
