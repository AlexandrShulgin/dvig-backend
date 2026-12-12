from urllib.parse import urlencode

from django.conf import settings


def site_url(path: str = '/') -> str:
    return f'https://{settings.DOMAIN}{path}'


def home_path(_obj=None) -> str:
    return '/'


def catalog_path(_obj=None) -> str:
    return '/catalog'


def category_path(category) -> str:
    return f'{catalog_path()}/{category.slug}-{category.pk}c'


def part_type_path(part_type) -> str:
    return f'{catalog_path()}?part_type_id={part_type.pk}'


def brand_path(brand) -> str:
    return f'{catalog_path()}?brand_id={brand.pk}'


def mark_path(mark) -> str:
    return f'{catalog_path()}/{mark.slug}-{mark.pk}mark'


def model_path(model) -> str:
    return f'{catalog_path()}/{model.slug}-{model.pk}m'


def generation_path(generation) -> str:
    return f'{catalog_path()}/{generation.slug}-{generation.pk}g'


def product_path(product) -> str:
    return f'/product/{product.slug}-{product.pk}'


def seller_path(seller) -> str:
    return f'/shop/{seller.pk}'


def canonical_url(ctx) -> str:
    """Собирает canonical каталога с суффиксами сущностей из контракта витрины"""
    if ctx.product:
        return site_url(product_path(ctx.product))

    simple_paths = {
        frozenset(): home_path,
        frozenset({'category'}): category_path,
        frozenset({'part_type'}): part_type_path,
        frozenset({'brand'}): brand_path,
        frozenset({'mark'}): mark_path,
        frozenset({'mark', 'model'}): model_path,
        frozenset({'mark', 'model', 'generation'}): generation_path,
    }
    combination = ctx.combination()
    if path_builder := simple_paths.get(combination):
        obj = next((getattr(ctx, field) for field in combination), None)
        if ctx.generation:
            obj = ctx.generation
        elif ctx.model:
            obj = ctx.model
        return site_url(path_builder(obj))

    suffixes = {
        'category': 'c',
        'mark': 'mark',
        'model': 'm',
        'generation': 'g',
        'body': 'k',
        'engine': 'e',
        'modification': 'mod',
    }
    segments = [
        f'{getattr(getattr(ctx, field), "slug", None) or field}-{getattr(ctx, field).pk}{suffix}'
        for field, suffix in suffixes.items()
        if getattr(ctx, field)
    ]
    query = urlencode(
        [
            (f'{field}_id', getattr(ctx, field).pk)
            for field in (
                'category',
                'part_type',
                'brand',
                'mark',
                'model',
                'generation',
                'body',
                'engine',
                'modification',
                'complectation',
            )
            if getattr(ctx, field) and field not in suffixes
        ]
    )
    path = '/'.join([catalog_path(), *segments])
    return site_url(f'{path}?{query}' if query else path)
