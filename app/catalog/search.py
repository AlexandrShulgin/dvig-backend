"""Общие правила поиска каталога и подсказок.

Сначала распознаём бренд по вариантам написания. В основном поиске оставшиеся
слова проверяем по сохранённому полнотекстовому вектору, а коды сопоставляем
с SKU, OEM и названием. Объединяем ID совпадений, чтобы PostgreSQL мог выбирать
индексы отдельно для каждой ветки. Поиск по похожести сохраняет распознанный бренд
и используется только при пустой основной выдаче.
"""

import re

from django.db.models import F, Q, Case, When, Value, TextField, FloatField
from django.db.models.functions import Cast
from django.contrib.postgres.search import SearchRank, SearchQuery, SearchVector, TrigramSimilarity

from utils.translit import switch_layout, translit_en_to_ru, translit_ru_to_en

from .oem import oem_exact_filter
from .models import Brand, Product, normalize_product_sku


def _brand_key(value: str) -> str:
    return ''.join(char for char in value.casefold() if char.isalnum() and char != 'ь')


def match_search_brand(query: str, *, autocomplete=False):
    """Возвращает границы фрагмента запроса и ID брендов с таким написанием"""
    variants = {}
    canonical = []
    for pk, name in Brand.objects.filter(is_active=True).values_list('pk', 'name'):
        canonical.append((pk, _brand_key(name)))
        # sch и немое h встречаются в написании европейских брендов.
        phonetic = re.sub(r'(?<=[aeiou])h(?=[lmnrt])', '', name.lower().replace('sch', 'sh'))
        for variant in (
            name,
            translit_ru_to_en(name),
            translit_en_to_ru(name),
            translit_en_to_ru(phonetic),
            switch_layout(name),
        ):
            if key := _brand_key(variant):
                variants.setdefault(key, set()).add(pk)

    tokens = list(re.finditer(r'\S+', query))
    best = (0, False)
    match = None
    for i, first in enumerate(tokens):
        for last in tokens[i:]:
            start, end = first.start(), last.end()
            if end - start > 96:
                break
            key = _brand_key(query[start:end])
            if len(key) < 2:
                continue
            ids = variants.get(key)
            score = (len(key), bool(ids))
            if score <= best:
                continue
            if not ids and autocomplete and end == len(query) and len(key) >= 3:
                ids = {pk for variant, pks in variants.items() if variant.startswith(key) for pk in pks}
            if ids:
                best = score
                if autocomplete and score[1]:
                    ids = ids | {pk for pk, name in canonical if key in name}
                match = (start, end, ids)
    return match


def _code_filter(code: str) -> Q:
    normalized = normalize_product_sku(code)
    # Разделители в обозначениях 10W-40 и 10W40 не должны менять результат
    pattern = r'[-/\s]*'.join(re.escape(char) for char in normalized)
    return (
        Q(sku_normalized=normalized)
        | oem_exact_filter(code)
        | Q(name__iregex=rf'(^|[^[:alnum:]]){pattern}([^[:alnum:]]|$)')
    )


def suggest_entity_matches(queryset, query: str, *, aliases=False, related_ids=()):
    fields = ['name']
    match = Q(name__icontains=query)
    if aliases:
        queryset = queryset.alias(alias_text=Cast('aliases', TextField()))
        fields.append('alias_text')
        match |= Q(alias_text__icontains=query)
    vector = SearchVector(*fields, config='russian')
    match |= Q(suggest_vector=SearchQuery(query, search_type='plain', config='russian'))
    if len(tokens := query.split()) > 1:
        tokens_match = Q()
        for token in tokens:
            token_match = Q(name__icontains=token) | Q(
                suggest_vector=SearchQuery(token, search_type='plain', config='russian')
            )
            if aliases:
                token_match |= Q(alias_text__icontains=token)
            tokens_match &= token_match
        match |= tokens_match
    return queryset.alias(suggest_vector=vector).filter(match | Q(pk__in=related_ids))


def product_search_querysets(base, query: str):
    """Готовит основной поиск и запасной поиск с сохранением бренда и кодов"""
    terms = query.split()
    explicit = '"' in query or 'OR' in terms or any(term.startswith('-') for term in terms)
    brand_ids = []
    text = query
    if not explicit and (brand_match := match_search_brand(query)):
        start, end, brand_ids = brand_match
        text = ' '.join((query[:start] + ' ' + query[end:]).split())

    codes = (
        []
        if explicit
        else [
            term
            for term in text.split()
            if re.fullmatch(r'[a-zA-Z0-9]+(?:[-/][a-zA-Z0-9]+)*', term) and any(c.isdigit() for c in term)
        ]
    )
    words = ' '.join(term for term in text.split() if term not in codes)
    search_query = SearchQuery(words if not explicit else query, search_type='websearch', config='russian')
    candidates = Product.objects.filter(is_active=True).order_by()
    restrictions = Q(brand_id__in=brand_ids) if brand_ids else Q()
    for code in codes:
        restrictions &= _code_filter(code)
    text_candidates = candidates.filter(restrictions)
    if words:
        text_candidates = text_candidates.filter(search_vector=search_query)

    normalized_sku = normalize_product_sku(query)
    exact_oem = oem_exact_filter(query)
    exact = exact_oem
    if normalized_sku:
        exact |= Q(sku_normalized=normalized_sku)
    ids = candidates.filter(exact).values('pk').union(text_candidates.values('pk'))
    if brand_ids and text:
        # Распознанное имя может относиться к автомобилю в названии запчасти.
        full_query = SearchQuery(query, search_type='websearch', config='russian')
        ids = ids.union(candidates.filter(search_vector=full_query).values('pk'))
    if not brand_ids:
        ids = ids.union(candidates.filter(brand__name__icontains=query).values('pk'))
        if codes:
            ids = ids.union(
                candidates.filter(search_vector=SearchQuery(query, search_type='websearch', config='russian')).values(
                    'pk'
                )
            )

    priorities = [When(sku_normalized=normalized_sku, then=Value(3.0)), When(exact_oem, then=Value(2.0))]
    if len(terms) == 1 and terms[0].isalnum():
        priorities.append(When(name__iregex=rf'(^|[^[:alnum:]]){re.escape(query)}([^[:alnum:]]|$)', then=Value(1.0)))
    elif len(terms) > 1 and not explicit:
        priorities.append(When(name__istartswith=query, then=Value(1.0)))
    primary = base.filter(pk__in=ids).annotate(
        rank=Case(
            *priorities,
            default=SearchRank(F('search_vector'), search_query, normalization=32),
            output_field=FloatField(),
        )
    )
    fallback = None
    if words and not codes and not explicit:
        fallback = base.filter(restrictions, name__trigram_similar=words).annotate(
            rank=TrigramSimilarity('name', words)
        )
    elif len(terms) == 1 and codes:
        fallback = base.filter(name__trigram_similar=query).annotate(rank=TrigramSimilarity('name', query))
    return primary, fallback
