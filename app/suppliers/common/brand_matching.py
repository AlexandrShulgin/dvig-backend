from itertools import batched
from collections import defaultdict
from dataclasses import dataclass

from django.utils import timezone
from django.db.models import Func, Value, CharField
from django.db.models.functions import Upper

from catalog.models import Brand


@dataclass
class BrandMatchResult:
    matched: int = 0
    unmatched: int = 0
    ambiguous: int = 0
    preserved: int = 0


def _normalized_name():
    """Убираем пробельные символы и приводим имя к единому регистру на стороне БД"""
    return Func(
        Upper('name'),
        Value('[[:space:]\u00a0\u202f]+'),
        Value(''),
        Value('g'),
        function='REGEXP_REPLACE',
        output_field=CharField(),
    )


def match_supplier_brands(queryset) -> BrandMatchResult:
    """Связывает бренды без учёта регистра и пробельных символов, не заменяя существующие связи

    Учитываются только активные бренды каталога. Неоднозначные и пустые имена
    пропускаются; пунктуация не нормализуется
    """
    result = BrandMatchResult()
    normalized_sources = queryset.annotate(match_name=_normalized_name())
    names = normalized_sources.filter(brand__isnull=True).values_list('match_name', flat=True)
    candidates = defaultdict(list)
    for name, pk in (
        Brand.objects.annotate(match_name=_normalized_name())
        .filter(is_active=True, match_name__in=names)
        .values_list('match_name', 'pk')
    ):
        candidates[name].append(pk)
    sources = normalized_sources.only('pk', 'name', 'brand').iterator(chunk_size=1000)
    for batch in batched(sources, 500, strict=False):
        updates = []
        now = timezone.now()
        for source in batch:
            if source.brand_id is not None:
                result.preserved += 1
                continue
            matches = candidates.get(source.match_name, []) if source.match_name else []
            if not matches:
                result.unmatched += 1
            elif len(matches) > 1:
                result.ambiguous += 1
            else:
                source.brand_id = matches[0]
                source.updated_at = now
                updates.append(source)
        # Условие применяется и внутри bulk_update: ручная связь, появившаяся
        # после чтения, не должна быть перезаписана автоматическим подбором.
        updated = queryset.model.objects.filter(brand__isnull=True).bulk_update(
            updates, ['brand', 'updated_at'], batch_size=500
        )
        result.matched += updated
        result.preserved += len(updates) - updated
    return result
