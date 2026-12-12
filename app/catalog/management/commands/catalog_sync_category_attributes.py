from django.core.management.base import BaseCommand

from catalog.models import Category, CategoryAttribute


class Command(BaseCommand):
    help = 'Синхронизирует атрибуты родительских категорий с конечными подкатегориями'

    def handle(self, *args, **options):
        deleted_global_bindings_count, _ = CategoryAttribute.objects.filter(attribute__is_global=True).delete()

        synced_count = 0
        for category in Category.objects.filter(numchild__gt=0).order_by('-depth'):
            CategoryAttribute.sync_category_from_descendant_leaves(category)
            synced_count += 1

        if deleted_global_bindings_count:
            self.stdout.write(f'Удалено явных привязок глобальных атрибутов: {deleted_global_bindings_count}')

        self.stdout.write(self.style.SUCCESS(f'Синхронизировано родительских категорий: {synced_count}'))
