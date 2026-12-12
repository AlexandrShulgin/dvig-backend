from urllib.parse import urlsplit, parse_qsl, urlencode

from django.conf import settings
from django.db.models import Min, Exists, OuterRef

from catalog.models import Product, ProductVehicleFitment

from .utils import format_price
from .context import SEOContext
from .json_ld import (
    page_json_ld,
    product_json_ld,
    website_json_ld,
    breadcrumb_items,
    breadcrumb_json_ld,
    organization_json_ld,
)
from .product_data import product_images, product_availability, product_pickup_points
from .frontend_urls import site_url, catalog_path


SITE_NAME = 'ДВИГ'
HOME_TITLE = 'Интернет-магазин автозапчастей — контрактные, б/у и новые | ДВИГ'
HOME_DESCRIPTION = (
    'Контрактные, б/у и новые автозапчасти. Широкий каталог товаров, доступные цены и доставка по России.'
)
BASE_KEYWORDS = [
    'автозапчасти',
    'контрактные запчасти',
    'запчасти б/у',
    'новые запчасти',
    'магазин автозапчастей',
    'доставка по России',
    'двиг',
]


class BaseSEOStrategy:
    def __init__(self, ctx: SEOContext):
        self.ctx = ctx

    @staticmethod
    def city_suffix(ctx: SEOContext) -> str:
        if not ctx.city:
            return ''
        return f' {ctx.city.name_loct or f"в {ctx.city.name}"}'

    def build_base(
        self,
        *,
        title: str = HOME_TITLE,
        description: str = HOME_DESCRIPTION,
        keywords: list[str] | None = None,
        robots: str = 'index, follow',
        h1: str = HOME_TITLE,
        image: str | None = None,
        page_type: str = 'website',
        schema_type: str | None = None,
        schema_url: str | None = None,
        breadcrumbs: list[tuple[str, str]] | None = None,
        main_entity: dict | None = None,
    ) -> dict:
        image = image or f'{settings.STATIC_URL}img/no-image.webp'
        canonical_url = self.ctx.canonical_url
        structured_data = [website_json_ld(), organization_json_ld()]
        if schema_type and (url := schema_url or canonical_url):
            breadcrumb = breadcrumb_json_ld(breadcrumbs or [], page_url=url)
            structured_data.append(
                page_json_ld(
                    url=url,
                    page_type=schema_type,
                    name=h1,
                    description=description,
                    breadcrumb=breadcrumb,
                    main_entity=main_entity,
                )
            )
            if breadcrumb:
                structured_data.append(breadcrumb)
        if main_entity:
            structured_data.append(main_entity)
        return {
            'title': title,
            'description': description,
            'keywords': keywords or BASE_KEYWORDS,
            'robots': robots,
            'canonical_url': canonical_url,
            'h1': h1,
            'og': {
                'title': title,
                'description': description,
                'url': canonical_url,
                'locale': 'ru_RU',
                'image': image,
                'type': page_type,
                'site_name': SITE_NAME,
            },
            'twitter': {
                'title': title,
                'description': description,
                'url': canonical_url,
                'image': image,
                'type': page_type,
                'card': 'summary_large_image',
                'site_name': SITE_NAME,
            },
            'json_ld': structured_data,
        }


class HomeSEOStrategy(BaseSEOStrategy):
    def build(self) -> dict:
        return self.build_base()


class CatalogSEOStrategy(BaseSEOStrategy):
    def _products(self):
        queryset = Product.objects.filter(
            is_active=True, seller__is_active=True, in_stock=True, min_price__isnull=False
        )
        if self.ctx.category:
            queryset = queryset.filter(category__in=self.ctx.category.get_descendants(include_self=True))
        if self.ctx.part_type:
            queryset = queryset.filter(part_type=self.ctx.part_type)
        if self.ctx.brand:
            queryset = queryset.filter(brand=self.ctx.brand)
        fitments = ProductVehicleFitment.objects.filter(product=OuterRef('pk'), is_active=True)
        if self.ctx.mark:
            fitments = fitments.filter(generation__model__mark_id=self.ctx.mark.pk)
        if self.ctx.model:
            fitments = fitments.filter(generation__model_id=self.ctx.model.pk)
        for field in ('generation', 'body', 'engine', 'modification', 'complectation'):
            if value := getattr(self.ctx, field):
                fitments = fitments.filter(**{f'{field}_id': value.pk})
        if any(
            (
                self.ctx.mark,
                self.ctx.model,
                self.ctx.generation,
                self.ctx.body,
                self.ctx.engine,
                self.ctx.modification,
                self.ctx.complectation,
            )
        ):
            queryset = queryset.filter(Exists(fitments))
        return queryset

    def _heading(self) -> str:
        """Собирает читаемый заголовок из выбранных фильтров каталога"""
        names = []
        if self.ctx.category:
            names.append(self.ctx.category.name)
        if self.ctx.part_type and self.ctx.part_type.name not in names:
            names.append(self.ctx.part_type.name)
        if self.ctx.brand:
            names.append(self.ctx.brand.name)
        if self.ctx.mark:
            names.append(self.ctx.mark.name)
        if self.ctx.model:
            names.append(self.ctx.model.name)
        if self.ctx.generation:
            names.append(self.ctx.generation.name)
        if self.ctx.body:
            names.append(self.ctx.body.public_code or self.ctx.body.body_type.full_name)
        if self.ctx.engine:
            names.append(self.ctx.engine.code)
        if self.ctx.modification:
            names.append(self.ctx.modification.name)
        if self.ctx.complectation:
            names.append(str(self.ctx.complectation))
        return ' '.join(names) if names else 'Автозапчасти'

    def build(self) -> dict:
        heading = self._heading()
        if self.ctx.query:
            url = urlsplit(self.ctx.canonical_url or site_url(catalog_path()))
            query_params = dict(parse_qsl(url.query))
            query_params['query'] = self.ctx.query
            search_url = url._replace(query=urlencode(query_params)).geturl()
            return self.build_base(
                title=f'Результаты поиска — {heading} | ДВИГ',
                description='Результаты поиска автозапчастей в каталоге ДВИГ.РУ.',
                robots='noindex, follow',
                h1=heading,
                schema_type='SearchResultsPage',
                schema_url=search_url,
            )

        prices = self._products().aggregate(min_price=Min('min_price'))
        city_suffix = self.city_suffix(self.ctx)
        title = f'{heading} — купить, цена{city_suffix} | ДВИГ'
        description = f'{heading} в наличии{city_suffix}. Доставка и самовывоз, гарантия.'
        if prices['min_price'] is not None:
            description = (
                f'{heading} в наличии{city_suffix}. Цены от {format_price(prices["min_price"])} руб, '
                'доставка и самовывоз, гарантия.'
            )
        keywords = [*BASE_KEYWORDS, heading]
        h1 = f'{heading}{city_suffix}'
        return self.build_base(
            title=title,
            description=description,
            keywords=keywords,
            robots='index, follow' if prices['min_price'] is not None else 'noindex, follow',
            h1=h1,
            schema_type='CollectionPage',
            breadcrumbs=breadcrumb_items(self.ctx),
        )


class ProductSEOStrategy(BaseSEOStrategy):
    def build(self) -> dict:
        product = self.ctx.product
        city_suffix = self.city_suffix(self.ctx)
        price, available = product_availability(product)
        title = f'{product.name} {product.sku} — купить, цена{city_suffix} | ДВИГ'
        description = f'{product.name} {product.sku} в наличии{city_suffix}. Характеристики, описание и фото.'
        if not available:
            title = f'{product.name} {product.sku}{city_suffix} | ДВИГ'
            description = f'{product.name} {product.sku}. Характеристики, описание и фото.'

        images = product_images(product)
        image = images[0] if images else None
        keywords = [*BASE_KEYWORDS, product.name, product.sku]
        if product.brand_id:
            keywords.append(product.brand.name)
        return self.build_base(
            title=title,
            description=description,
            keywords=keywords,
            robots='index, follow' if available else 'noindex, nofollow',
            h1=product.name,
            image=image,
            page_type='product',
            schema_type='WebPage',
            breadcrumbs=breadcrumb_items(self.ctx),
            main_entity=product_json_ld(
                self.ctx,
                pickup_points=product_pickup_points(product, price=price, city=self.ctx.city) if available else (),
            ),
        )
