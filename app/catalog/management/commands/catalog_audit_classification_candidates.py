import json

from functools import lru_cache
from itertools import batched

from django.core.management.base import BaseCommand

from catalog.models import Product
from catalog.classification import TaxonomyIndex, _source_type_names


class Command(BaseCommand):
    help = 'Проверяет покрытие каталога кандидатами классификации без записи в БД и запросов к OpenAI'

    def handle(self, *args, **options):
        """Проверяет каждый товар тем же индексом, которым ETL формирует список кандидатов"""

        taxonomy = TaxonomyIndex()

        @lru_cache(maxsize=10000)
        def candidates(name, source_type):
            return taxonomy.has_candidates(name, source_type)

        checked = missing = eligible = eligible_missing = 0
        examples = []
        rows = Product.objects.order_by('pk').values(
            'pk',
            'name',
            'is_active',
            'category_id',
            'part_type_id',
            'classification_locked',
            'classification_source',
        )
        for batch in batched(rows.iterator(chunk_size=1000), 1000, strict=False):
            sources = _source_type_names([row['pk'] for row in batch])
            for row in batch:
                checked += 1
                selected = (
                    row['is_active']
                    and row['category_id'] == 1
                    and row['part_type_id'] == 1
                    and not row['classification_locked']
                    and row['classification_source'] == 'service'
                )
                eligible += int(selected)
                if not candidates(row['name'], sources.get(row['pk'], '')):
                    missing += 1
                    eligible_missing += int(selected)
                    if len(examples) < 30:
                        examples.append(
                            {
                                'id': row['pk'],
                                'name': row['name'],
                                'source_type': sources.get(row['pk'], ''),
                                'eligible': selected,
                            }
                        )
            if checked % 10000 == 0:
                self.stdout.write(f'Проверено {checked}, без кандидатов {missing}')
        self.stdout.write(
            json.dumps(
                {
                    'checked': checked,
                    'without_candidates': missing,
                    'eligible': eligible,
                    'eligible_without_candidates': eligible_missing,
                    'active_taxonomy_types': len(taxonomy.candidates),
                    'examples': examples,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
