from django.test import TestCase

from vehicle.models import Mark, BodyType
from utils.model_cache_manager import ModelCacheManager


class ModelCacheManagerTests(TestCase):
    def test_conflicting_object_returns_real_database_id(self):
        existing = Mark.objects.create(name='Cache mark', slug='cache-mark')
        manager = ModelCacheManager(Mark, ['name'], defaults={'slug': 'cache-mark'})
        self.assertIsNone(manager.get_or_prepare(existing.name))
        manager.bulk_create()
        self.assertEqual(manager.get_or_prepare(existing.name).pk, existing.pk)
        self.assertFalse(manager.to_create)

    def test_new_object_has_persisted_primary_key(self):
        manager = ModelCacheManager(Mark, ['name'], defaults={'slug': 'new-cache-mark'})
        manager.get_or_prepare('New cache mark')
        manager.bulk_create()
        obj = manager.get_or_prepare('New cache mark')
        self.assertIsNotNone(obj.pk)
        self.assertEqual(Mark.objects.get(pk=obj.pk).name, obj.name)

    def test_composite_nullable_key_is_reloaded(self):
        manager = ModelCacheManager(BodyType, ['name', 'doors'])
        manager.get_or_prepare('Cache body', None)
        manager.bulk_create()
        obj = manager.get_or_prepare('Cache body', None)
        self.assertEqual(obj.pk, BodyType.objects.get(name='Cache body', doors=None).pk)

    def test_repeated_key_creates_only_one_object(self):
        manager = ModelCacheManager(Mark, ['name'], defaults={'slug': 'repeat-cache-mark'})
        manager.get_or_prepare('Repeated cache mark')
        manager.get_or_prepare('Repeated cache mark')
        manager.bulk_create()
        manager.bulk_create()
        self.assertEqual(Mark.objects.filter(name='Repeated cache mark').count(), 1)
