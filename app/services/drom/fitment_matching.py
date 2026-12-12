from django.db.models import Q, Value
from django.db.models.functions import Replace

from vehicle.models import Body, Model, Generation, Modification, GenerationStage
from vehicle.services.body_codes import normalize_body_code

from .fitment_client import DETAILS


def match_variations(variations: list[dict[str, str]]) -> tuple[list[dict], list[dict]]:
    matched = {}
    review = []
    for row in variations:
        candidates = _match_variation(row, variations)
        if len(candidates) != 1:
            review.append({'variation': row, 'candidate_count': len(candidates)})
            continue
        candidate = candidates[0]
        matched[tuple(candidate.items())] = candidate
    return list(matched.values()), review


def _match_variation(row: dict[str, str], variations: list[dict[str, str]]) -> list[dict]:
    fields = [field for field in DETAILS if field in row]
    if len(fields) != 1:
        return []

    models = Model.objects.filter(mark__name__iexact=row['firm'], name__iexact=row['model'], is_active=True)
    generations = Generation.objects.filter(model__in=models, is_active=True)
    field = fields[0]
    code = row[field]
    if field == 'generation':
        return _match_generation(row, variations, generations)

    modifications = Modification.objects.filter(
        stage__generation__in=generations, stage__is_active=True, is_active=True
    )
    if field == 'body':
        bodies = Body.objects.filter(is_active=True, is_code_synthetic=False).filter(
            Q(code__iexact=code) | Q(code_aliases__normalized_code__iexact=normalize_body_code(code))
        )
        pairs = modifications.filter(body__in=bodies).order_by().values_list('stage__generation_id', 'body_id')
    else:
        pairs = (
            modifications.alias(normalized_engine_code=Replace('engine__code', Value('-')))
            .filter(normalized_engine_code__iexact=code.replace('-', ''), engine__is_active=True)
            .order_by()
            .values_list('stage__generation_id', 'engine_id')
        )
    return [{'generation_id': generation_id, f'{field}_id': value} for generation_id, value in pairs.distinct()]


def _match_generation(row: dict[str, str], variations: list[dict[str, str]], generations) -> list[dict]:
    number, separator, stage = row['generation'].partition('.')
    if not separator or not number.isascii() or not stage.isascii() or not number.isdecimal() or not stage.isdecimal():
        return []

    codes = {
        variation.get('generation')
        for variation in variations
        if variation['firm'] == row['firm'] and variation['model'] == row['model']
    }
    matches = []
    for generation in generations.filter(number=number):
        stages = set(
            GenerationStage.objects.filter(generation=generation, is_active=True)
            .order_by()
            .values_list('restyling_number', flat=True)
        )
        if int(stage) in stages and all(f'{number}.{value}' in codes for value in stages):
            matches.append({'generation_id': generation.pk})
    return matches
