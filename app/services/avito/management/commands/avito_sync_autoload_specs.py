from django.core.management.base import BaseCommand

from services.avito.sync import sync_avito_autoload_specs


class Command(BaseCommand):
    help = 'Синхронизирует категории и поля Avito Autoload'

    def add_arguments(self, parser):
        parser.add_argument(
            '--all',
            action='store_true',
            help='Синхронизировать всё дерево Avito, а не только автозапчасти',
        )

    def handle(self, *args, **options):
        stats = sync_avito_autoload_specs(only_auto_parts=not options['all'])
        self.stdout.write(
            self.style.SUCCESS(f'Avito specs synced: categories={stats["categories"]}, fields={stats["fields"]}')
        )
