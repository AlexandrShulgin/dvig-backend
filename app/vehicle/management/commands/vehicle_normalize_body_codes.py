from hashlib import sha1
from collections import Counter

from django.db import transaction
from django.core.management.base import BaseCommand

from slugify import slugify

from vehicle.models import Body, Modification, BodyCodeAlias, Complectation
from vehicle.services.body_codes import normalize_body_code


class Command(BaseCommand):
    help = 'Нормализует коды кузовов и склеивает дубли внутри поколения'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Показать результат без сохранения изменений',
        )

    @staticmethod
    def build_slug(value: str) -> str:
        return slugify(value or '')[:64] or 'body'

    def build_unique_slug(self, *, body: Body, value: str) -> str:
        base_slug = self.build_slug(value)
        queryset = Body.objects.filter(generation_id=body.generation_id)

        def exists(slug: str) -> bool:
            return queryset.filter(slug=slug).exclude(pk=body.pk).exists()

        if not exists(base_slug):
            return base_slug

        digest = sha1(f'{body.generation_id}:{value}'.encode()).hexdigest()[:8]
        prefix = base_slug[: 64 - len(digest) - 1].rstrip('-') or 'body'
        candidate = f'{prefix}-{digest}'[:64]
        if not exists(candidate):
            return candidate

        for index in range(2, 100):
            suffix = f'{digest}-{index}'
            prefix = base_slug[: 64 - len(suffix) - 1].rstrip('-') or 'body'
            candidate = f'{prefix}-{suffix}'[:64]
            if not exists(candidate):
                return candidate

        raise ValueError(f'Не удалось построить уникальный slug для кузова {body.pk}: {value}')

    def ensure_alias(self, *, body: Body, raw_code: str, normalized_code: str, counters: Counter):
        alias, created = BodyCodeAlias.objects.update_or_create(
            body=body,
            raw_code=raw_code,
            defaults={
                'normalized_code': normalized_code,
                'is_primary': raw_code == normalized_code,
                'is_active': True,
            },
        )
        counters['aliases_created' if created else 'aliases_updated'] += 1
        return alias

    def merge_body(self, *, source_body: Body, target_body: Body, normalized_code: str, counters: Counter):
        self.ensure_alias(
            body=target_body, raw_code=source_body.code, normalized_code=normalized_code, counters=counters
        )

        for alias in source_body.code_aliases.all():
            self.ensure_alias(
                body=target_body,
                raw_code=alias.raw_code,
                normalized_code=alias.normalized_code,
                counters=counters,
            )
            alias.is_active = False
            alias.save(update_fields=['is_active', 'updated_at'])

        modifications = Modification.objects.filter(body=source_body).select_related('stage', 'engine')
        for modification in modifications.iterator(chunk_size=1000):
            existing_modification = Modification.objects.filter(
                stage=modification.stage,
                body=target_body,
                engine=modification.engine,
                transmission=modification.transmission,
                drive=modification.drive,
            ).first()

            if existing_modification:
                moved = Complectation.objects.filter(modification=modification).update(
                    modification=existing_modification
                )
                counters['complectations_moved'] += moved
                modification.delete()
                counters['modifications_merged'] += 1
                continue

            modification.body = target_body
            modification.save(update_fields=['body', 'updated_at'])
            counters['modifications_moved'] += 1

        if source_body.is_active:
            source_body.is_active = False
            source_body.save(update_fields=['is_active', 'updated_at'])
            counters['bodies_deactivated'] += 1

        counters['bodies_merged'] += 1

    def normalize_body(self, body: Body, counters: Counter):
        if body.is_code_synthetic:
            counters['skipped_synthetic'] += 1
            return

        raw_code = body.code
        normalized_code = normalize_body_code(raw_code)[:64]
        if not normalized_code:
            counters['skipped_empty'] += 1
            return

        target_body = (
            Body.objects.filter(generation_id=body.generation_id, code=normalized_code).exclude(pk=body.pk).first()
        )
        if target_body:
            self.merge_body(
                source_body=body,
                target_body=target_body,
                normalized_code=normalized_code,
                counters=counters,
            )
            return

        self.ensure_alias(body=body, raw_code=raw_code, normalized_code=normalized_code, counters=counters)
        if raw_code == normalized_code:
            counters['unchanged'] += 1
            return

        body.code = normalized_code
        body.slug = self.build_unique_slug(body=body, value=normalized_code)
        body.save(update_fields=['code', 'slug', 'updated_at'])
        counters['bodies_normalized'] += 1

    def handle(self, *args, **options):
        counters: Counter = Counter()
        dry_run = options['dry_run']
        queryset = Body.objects.select_related('generation', 'body_type', 'family_code').prefetch_related(
            'code_aliases'
        )

        if dry_run:
            self.stdout.write(self.style.WARNING('DRY RUN: изменения будут отменены rollback-транзакцией'))

        with transaction.atomic():
            for body in queryset.order_by('generation_id', 'id').iterator(chunk_size=1000):
                self.normalize_body(body=body, counters=counters)

            if dry_run:
                transaction.set_rollback(True)

        self.stdout.write(
            self.style.SUCCESS(
                'Нормализация завершена: '
                f'bodies_normalized={counters["bodies_normalized"]}, '
                f'bodies_merged={counters["bodies_merged"]}, '
                f'bodies_deactivated={counters["bodies_deactivated"]}, '
                f'modifications_moved={counters["modifications_moved"]}, '
                f'modifications_merged={counters["modifications_merged"]}, '
                f'complectations_moved={counters["complectations_moved"]}, '
                f'aliases_created={counters["aliases_created"]}, '
                f'aliases_updated={counters["aliases_updated"]}, '
                f'unchanged={counters["unchanged"]}, '
                f'skipped_synthetic={counters["skipped_synthetic"]}, '
                f'skipped_empty={counters["skipped_empty"]}'
            )
        )
