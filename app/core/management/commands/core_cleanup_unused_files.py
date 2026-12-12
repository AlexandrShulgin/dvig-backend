import logging

from django.db import models
from django.apps import apps
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Find and optionally delete files from storage that are not referenced in DB'

    FILE_CLEANUP_MODELS = [
        'core.User',
    ]

    def add_arguments(self, parser):
        parser.add_argument(
            '--prefix',
            type=str,
            default='',
            help='Storage prefix to scan, for example: core',
        )
        parser.add_argument('--delete', action='store_true', help='Actually delete unused files')
        parser.add_argument('--limit', type=int, default=None, help='Max files to process')

    def handle(self, *args, **options):
        prefix = options['prefix'].strip('/')

        delete = options['delete']
        limit = options['limit']

        used_files = self.collect_used_files()
        storage_files = self.collect_storage_files(prefix=prefix, limit=limit)

        unused_files = sorted(storage_files - used_files)

        self.stdout.write(f'Used files in DB: {len(used_files)}')
        self.stdout.write(f'Files in storage: {len(storage_files)}')
        self.stdout.write(f'Unused files: {len(unused_files)}')

        for file_name in unused_files:
            if delete:
                default_storage.delete(file_name)
                self.stdout.write(self.style.WARNING(f'Deleted: {file_name}'))
            else:
                self.stdout.write(f'Unused: {file_name}')

        if not delete:
            self.stdout.write(self.style.WARNING('Dry run only. Use --delete to actually delete files.'))

    def collect_used_files(self) -> set[str]:
        used_files = set()

        for model_label in self.FILE_CLEANUP_MODELS:
            model = apps.get_model(model_label)

            file_fields = [field for field in model._meta.get_fields() if isinstance(field, models.FileField)]

            if not file_fields:
                continue

            values = model._default_manager.values_list(*[field.attname for field in file_fields]).iterator(
                chunk_size=2000
            )

            for row in values:
                for file_name in row:
                    if file_name:
                        used_files.add(file_name)

        return used_files

    def collect_storage_files(self, prefix: str = '', limit: int | None = None) -> set[str]:
        files = set()
        processed = 0

        def walk(directory: str):
            nonlocal processed

            dirs, file_names = default_storage.listdir(directory)

            for file_name in file_names:
                full_name = f'{directory}/{file_name}' if directory else file_name
                files.add(full_name)

                processed += 1

                if limit is not None and processed >= limit:
                    return

            for dirname in dirs:
                next_dir = f'{directory}/{dirname}' if directory else dirname
                walk(next_dir)

                if limit is not None and processed >= limit:
                    return

        walk(prefix)

        return files
