from .context import SEOContext
from .strategies import BaseSEOStrategy, HomeSEOStrategy, CatalogSEOStrategy, ProductSEOStrategy


ALLOWED_INDEX_COMBINATIONS = {
    frozenset(),
    frozenset({'product'}),
    frozenset({'category'}),
    frozenset({'part_type'}),
    frozenset({'brand'}),
    frozenset({'mark'}),
    frozenset({'mark', 'model'}),
    frozenset({'mark', 'model', 'generation'}),
    frozenset({'category', 'part_type'}),
    frozenset({'category', 'brand'}),
    frozenset({'category', 'mark'}),
    frozenset({'category', 'mark', 'model', 'generation'}),
    frozenset({'category', 'mark', 'model'}),
    frozenset({'category', 'part_type', 'brand'}),
    frozenset({'category', 'part_type', 'mark', 'model', 'generation'}),
    frozenset({'category', 'part_type', 'mark'}),
    frozenset({'category', 'part_type', 'mark', 'model'}),
}


def resolve_strategy(ctx: SEOContext) -> BaseSEOStrategy:
    if ctx.product:
        return ProductSEOStrategy(ctx)
    if ctx.combination():
        return CatalogSEOStrategy(ctx)
    return HomeSEOStrategy(ctx)


def apply_indexing_rules(ctx: SEOContext, response: dict) -> None:
    if ctx.combination() not in ALLOWED_INDEX_COMBINATIONS:
        response['robots'] = 'noindex, follow'


def apply_request_indexing_rules(request, response, *, query=None, sort=None, page=1):
    """Исключает из индекса уточнения, поиск и пагинацию любой страницы витрины"""
    refinement_keys = {
        'in_stock',
        'delivery',
        'price_min',
        'price_max',
        'min-price',
        'max-price',
        'manufacturer',
        'condition',
        'is_used',
        'origin',
        'is_original',
        'has_photos',
        'top_shops',
        'rating_min',
        'has_return',
        'attribute',
    }
    if query or sort or page > 1 or refinement_keys.intersection(request.GET):
        response['robots'] = 'noindex, follow'
