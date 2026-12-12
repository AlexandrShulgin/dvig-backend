from pathlib import Path
from tempfile import NamedTemporaryFile
from contextlib import nullcontext

from django.conf import settings
from django.core.files import File
from django.core.management.base import BaseCommand, CommandError

from common.locks import redis_lock
from project.storages import PublicMediaStorage


class ProductFeedCommand(BaseCommand):
    filename: str
    max_size: int

    def write_feed(self, stream) -> tuple[int, int]:
        raise NotImplementedError

    def add_arguments(self, parser):
        destination = parser.add_mutually_exclusive_group(required=True)
        destination.add_argument('--output', type=Path, help='Локальный путь для проверки фида')
        destination.add_argument('--publish', action='store_true', help='Обновить публичный файл в хранилище')

    def handle(self, *_args, output=None, publish=False, **_options):
        lock = redis_lock(f'{settings.PREFIX}:{self.filename}', timeout=60 * 60 * 3) if publish else nullcontext()
        with lock:
            self.export(output, publish)

    def export(self, output, publish):
        with NamedTemporaryFile(dir=output.parent if output else None, delete=False) as stream:
            temporary_path = Path(stream.name)
        try:
            with temporary_path.open('wb') as stream:
                exported, skipped = self.write_feed(stream)
            if temporary_path.stat().st_size > self.max_size:
                raise CommandError('Фид превышает допустимый размер. Прежний файл сохранён.')
            if publish:
                storage = PublicMediaStorage(
                    file_overwrite=True,
                    object_parameters={'CacheControl': 'max-age=300', 'ContentType': 'application/xml; charset=utf-8'},
                )
                with temporary_path.open('rb') as stream:
                    name = storage.save(f'feeds/{self.filename}', File(stream))
                self.stdout.write(storage.url(name))
            else:
                temporary_path.replace(output)
            self.stdout.write(f'Выгружено: {exported}, пропущено: {skipped}')
        finally:
            temporary_path.unlink(missing_ok=True)
