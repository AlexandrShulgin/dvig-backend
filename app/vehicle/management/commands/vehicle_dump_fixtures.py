import gzip
import math

from pathlib import Path

from django.db import models
from django.core import serializers
from django.core.management.base import BaseCommand, CommandError

from vehicle.models import (
    Body,
    Mark,
    Model,
    Engine,
    Region,
    BodyType,
    Generation,
    Modification,
    BodyCodeAlias,
    Complectation,
    GenerationStage,
    GenerationFamilyCode,
)


CORE_MODELS = (
    Region,
    BodyType,
    Mark,
    Model,
    Generation,
    GenerationStage,
    GenerationFamilyCode,
    Body,
    BodyCodeAlias,
    Engine,
    Modification,
)


class Command(BaseCommand):
    help = 'Выгрузка vehicle fixtures с разбиением Complectation на несколько json.gz файлов'

    # just irun vehicle_dump_fixtures /app/vehicle/fixtures --chunks 10

    def add_arguments(self, parser):
        parser.add_argument(
            'output_directory',
            type=str,
            nargs='?',
            default='/app/vehicle/fixtures',
            help='Папка для fixture-файлов. По умолчанию /app/vehicle/fixtures',
        )
        parser.add_argument(
            '--chunks',
            type=int,
            default=10,
            help='На сколько файлов разбить vehicle.Complectation. По умолчанию 10',
        )
        parser.add_argument(
            '--prefix',
            type=str,
            default='vehicle.catalog',
            help='Префикс файлов. По умолчанию vehicle.catalog',
        )
        parser.add_argument(
            '--keep-existing',
            action='store_true',
            help='Не удалять старые fixture-файлы с таким prefix перед выгрузкой',
        )

    @staticmethod
    def serialize_queryset(queryset: models.QuerySet) -> str:
        return serializers.serialize(
            format='json',
            queryset=queryset,
            indent=None,
            ensure_ascii=False,
            use_natural_foreign_keys=False,
            use_natural_primary_keys=False,
        )

    @classmethod
    def write_fixture(cls, path: Path, queryset: models.QuerySet) -> int:
        data = cls.serialize_queryset(queryset=queryset)
        with gzip.open(path, mode='wt', encoding='utf-8', compresslevel=9) as file:
            file.write(data)
        return queryset.count()

    @staticmethod
    def cleanup_old_files(output_directory: Path, prefix: str):
        patterns = [
            f'{prefix}.core.json.gz',
            f'{prefix}.complectations.*.json.gz',
        ]
        for pattern in patterns:
            for file_path in output_directory.glob(pattern):
                file_path.unlink()

    def dump_core(self, *, output_directory: Path, prefix: str) -> tuple[Path, int]:
        core_path = output_directory / f'{prefix}.core.json.gz'
        total = 0
        with gzip.open(core_path, mode='wt', encoding='utf-8', compresslevel=9) as file:
            file.write('[')
            first = True
            for model_class in CORE_MODELS:
                queryset = model_class.objects.order_by('pk')
                serialized = self.serialize_queryset(queryset=queryset)
                objects_json = serialized.strip()[1:-1]
                if objects_json:
                    if not first:
                        file.write(',')
                    file.write(objects_json)
                    first = False
                total += queryset.count()
            file.write(']')
        return core_path, total

    def dump_complectations(self, *, output_directory: Path, prefix: str, chunks: int) -> list[tuple[Path, int]]:
        total = Complectation.objects.count()
        if total == 0:
            return []

        chunk_size = math.ceil(total / chunks)
        files = []
        for index in range(chunks):
            offset = index * chunk_size
            if offset >= total:
                break

            queryset = Complectation.objects.order_by('pk')[offset : offset + chunk_size]
            file_path = output_directory / f'{prefix}.complectations.{index + 1:04d}.json.gz'
            count = self.write_fixture(path=file_path, queryset=queryset)
            files.append((file_path, count))

        return files

    def handle(self, *args, **options):
        chunks = options['chunks']
        if chunks < 1:
            raise CommandError('--chunks должен быть больше 0')

        output_directory = Path(options['output_directory'])
        output_directory.mkdir(parents=True, exist_ok=True)

        prefix = options['prefix']
        if not options['keep_existing']:
            self.cleanup_old_files(output_directory=output_directory, prefix=prefix)

        core_path, core_count = self.dump_core(output_directory=output_directory, prefix=prefix)
        self.stdout.write(f'{core_path}: {core_count} objects')

        complectation_files = self.dump_complectations(
            output_directory=output_directory,
            prefix=prefix,
            chunks=chunks,
        )
        for file_path, count in complectation_files:
            self.stdout.write(f'{file_path}: {count} objects')

        self.stdout.write(
            self.style.SUCCESS(
                f'Готово: core=1, complectations={len(complectation_files)}, chunks={chunks}, dir={output_directory}'
            )
        )
