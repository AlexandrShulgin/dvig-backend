from django.db import transaction
from django.core.management.base import BaseCommand

from catalog.models import Category, PartType


class Command(BaseCommand):
    help = 'Проверяет или активирует импортированную таксономию с заполненным кодом категории'

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Активировать категории и типы. Без флага команда только показывает объём изменений',
        )

    def handle(self, *args, **options):
        categories = Category.objects.filter(code__isnull=False, is_active=False)
        part_types = PartType.objects.filter(category__code__isnull=False, is_active=False)
        category_count = categories.count()
        part_type_count = part_types.count()
        self.stdout.write(f'Будет активировано: категорий {category_count}, типов {part_type_count}')

        if not options['apply']:
            self.stdout.write(self.style.WARNING('Dry-run: база данных не изменена'))
            return

        with transaction.atomic():
            categories.update(is_active=True)
            part_types.update(is_active=True)
        self.stdout.write(self.style.SUCCESS('Импортированная таксономия активирована'))
