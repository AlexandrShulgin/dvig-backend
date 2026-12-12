from typing import Literal

from dataclasses import replace

from django.shortcuts import get_object_or_404

from common.api import cache_response
from geo.models import City
from catalog.models import Brand, Product, Category, PartType
from vehicle.models import Body, Mark, Model, Engine, Generation, Modification, Complectation
from catalog.availability import with_city_offer

from .utils import normalize_canonical_url
from .context import SEOContext
from .schemas import SEOMetaSchema
from .resolver import resolve_strategy, apply_indexing_rules, apply_request_indexing_rules
from .strategies import BaseSEOStrategy, CatalogSEOStrategy
from .product_data import seo_product_prefetches
from .frontend_urls import (
    site_url,
    seller_path,
    catalog_path,
    canonical_url as build_canonical_url,
)

from ninja_extra import http_get, api_controller
from ninja.errors import HttpError
from ninja.decorators import decorate_view


@api_controller('seo', tags=['seo'])
class SEOController:
    @http_get(path='meta', response=SEOMetaSchema, summary='SEO-мета по фильтрам каталога или товару')
    @decorate_view(cache_response(60 * 10, stampede_protection=True))
    def get_meta(
        self,
        request,
        city_id: int | None = None,
        category_id: int | None = None,
        part_type_id: int | None = None,
        brand_id: int | None = None,
        mark_id: int | None = None,
        model_id: int | None = None,
        generation_id: int | None = None,
        body_id: int | None = None,
        engine_id: int | None = None,
        modification_id: int | None = None,
        complectation_id: int | None = None,
        product_id: int | None = None,
        part_id: int | None = None,
        seller_id: int | None = None,
        query: str | None = None,
        page: int = 1,
        sort: str | None = None,
        canonical_url: str | None = None,
        page_type: Literal['home', 'catalog', 'contact'] = 'home',
    ):
        """Возвращает SEO-мета: mark_id — марка авто, brand_id — производитель запчасти"""

        if part_id and product_id and part_id != product_id:
            raise HttpError(422, 'part_id и product_id должны совпадать')
        product_id = product_id or part_id
        if seller_id:
            from seller.models import Seller

            seller = get_object_or_404(Seller, pk=seller_id, is_active=True)
            response = BaseSEOStrategy(SEOContext(canonical_url=site_url(seller_path(seller)))).build_base(
                title=f'{seller.name} — автозапчасти | ДВИГ',
                h1=seller.name,
                description=f'Предложения продавца {seller.name}: цены, наличие и условия получения',
            )
            apply_request_indexing_rules(request, response, query=query, sort=sort, page=page)
            return response

        if page_type == 'contact':
            return BaseSEOStrategy(SEOContext(canonical_url=site_url('/help/contacts'))).build_base(
                title='Контакты и поддержка | ДВИГ.РУ',
                h1='Контакты и поддержка',
                description='Телефон и электронная почта службы поддержки ДВИГ.РУ.',
                schema_type='ContactPage',
            )

        try:
            canonical_url = normalize_canonical_url(canonical_url)
        except ValueError as error:
            raise HttpError(422, str(error)) from error

        city = get_object_or_404(City, id=city_id) if city_id else None
        category = get_object_or_404(Category, id=category_id) if category_id else None
        part_type = (
            get_object_or_404(PartType.objects.select_related('category'), id=part_type_id) if part_type_id else None
        )
        brand = get_object_or_404(Brand, id=brand_id) if brand_id else None
        mark = get_object_or_404(Mark, id=mark_id) if mark_id else None
        model = get_object_or_404(Model.objects.select_related('mark'), id=model_id) if model_id else None
        generation = (
            get_object_or_404(Generation.objects.select_related('model__mark'), id=generation_id)
            if generation_id
            else None
        )
        body = (
            get_object_or_404(Body.objects.select_related('generation__model__mark', 'body_type'), id=body_id)
            if body_id
            else None
        )
        engine = get_object_or_404(Engine, id=engine_id) if engine_id else None
        modification = (
            get_object_or_404(
                Modification.objects.select_related('stage__generation__model__mark', 'body', 'engine'),
                id=modification_id,
            )
            if modification_id
            else None
        )
        complectation = (
            get_object_or_404(
                Complectation.objects.select_related(
                    'modification__stage__generation__model__mark',
                    'modification__body',
                    'modification__engine',
                ),
                id=complectation_id,
            )
            if complectation_id
            else None
        )

        catalog_filters = (
            category_id,
            part_type_id,
            brand_id,
            mark_id,
            model_id,
            generation_id,
            body_id,
            engine_id,
            modification_id,
            complectation_id,
        )
        if product_id and any(catalog_filters):
            raise HttpError(422, 'product_id нельзя смешивать с фильтрами каталога')

        modification = modification or (complectation.modification if complectation else None)
        generation = generation or (modification.stage.generation if modification else None)
        body = body or (modification.body if modification else None)
        engine = engine or (modification.engine if modification else None)
        generation = generation or (body.generation if body else None)
        model = model or (generation.model if generation else None)
        mark = mark or (model.mark if model else None)

        if category and part_type and part_type.category_id != category.id:
            raise HttpError(422, 'Тип запчасти не относится к выбранной категории')
        if model and mark and model.mark_id != mark.id:
            raise HttpError(422, 'Модель не относится к выбранной марке')
        if generation and model and generation.model_id != model.id:
            raise HttpError(422, 'Поколение не относится к выбранной модели')
        if body and generation and body.generation_id != generation.id:
            raise HttpError(422, 'Кузов не относится к выбранному поколению')
        if modification and generation and modification.stage.generation_id != generation.id:
            raise HttpError(422, 'Модификация не относится к выбранному поколению')
        if modification and body and modification.body_id != body.id:
            raise HttpError(422, 'Модификация не относится к выбранному кузову')
        if modification and engine and modification.engine_id != engine.id:
            raise HttpError(422, 'Модификация не относится к выбранному двигателю')
        if complectation and modification and complectation.modification_id != modification.id:
            raise HttpError(422, 'Комплектация не относится к выбранной модификации')

        product = None
        if product_id:
            product = get_object_or_404(
                with_city_offer(
                    Product.objects.select_related('seller', 'brand', 'category', 'part_type').prefetch_related(
                        *seo_product_prefetches()
                    ),
                    city=city,
                ),
                id=product_id,
                is_active=True,
                seller__is_active=True,
            )

        ctx = SEOContext(
            city=city,
            category=category,
            part_type=part_type,
            brand=brand,
            mark=mark,
            model=model,
            generation=generation,
            body=body,
            engine=engine,
            modification=modification,
            complectation=complectation,
            product=product,
            canonical_url=canonical_url,
            query=query,
        )
        if not ctx.canonical_url:
            ctx = replace(ctx, canonical_url=build_canonical_url(ctx))
        if (page_type == 'catalog' or query) and not ctx.combination():
            ctx = replace(ctx, canonical_url=canonical_url or site_url(catalog_path()))
            response = CatalogSEOStrategy(ctx).build()
        else:
            response = resolve_strategy(ctx).build()
        apply_indexing_rules(ctx, response)
        apply_request_indexing_rules(request, response, query=query, sort=sort, page=page)
        return response
