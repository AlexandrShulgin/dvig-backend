from types import SimpleNamespace
from functools import partial
from urllib.parse import urlsplit
from xml.sax.saxutils import escape  # nosec B406

from django.conf import settings
from django.http import Http404, HttpResponse
from django.db.models import F, Exists, OuterRef
from django.utils.cache import patch_cache_control
from django.core.paginator import EmptyPage, PageNotAnInteger
from django.contrib.sitemaps import Sitemap
from django.contrib.sitemaps.views import index as django_sitemap_index
from django.views.decorators.cache import cache_page

from seo.context import SEOContext
from seller.models import Seller
from catalog.models import Brand, Product, Category, PartType, ProductVehicleFitment
from vehicle.models import Mark, Model, Generation
from seo.frontend_urls import (
    mark_path,
    brand_path,
    model_path,
    seller_path,
    product_path,
    canonical_url,
    category_path,
    part_type_path,
    generation_path,
)


SITEMAP_LIMIT = getattr(settings, 'SITEMAP_PER_PAGE_LIMIT', 5_000)
SITEMAP_CACHE_TTL = 60 * 60 * 12


def available_products():
    return Product.objects.filter(is_active=True, seller__is_active=True, in_stock=True, min_price__isnull=False)


class StaticViewSitemap(Sitemap):
    priority = 1.0
    changefreq = 'monthly'

    def items(self):
        return ['/'] if settings.DOMAIN == 'dvig.su' else ['/', '/help/returns', '/help/contacts']

    def location(self, page):
        return page


class AvailableCatalogEntitySitemap(Sitemap):
    changefreq = 'weekly'
    priority = 0.7
    model = None
    product_field = ''
    path_builder = None

    def items(self):
        products = available_products().filter(**{self.product_field: OuterRef('pk')})
        return self.model.objects.filter(is_active=True).filter(Exists(products)).order_by('pk')

    def location(self, obj):
        return self.path_builder(obj)


class CategorySitemap(AvailableCatalogEntitySitemap):
    model = Category
    product_field = 'category_id'
    path_builder = staticmethod(category_path)

    def items(self):
        product_category_paths = available_products().values_list('category__path', flat=True).distinct()
        ancestor_paths = {
            path[:depth]
            for path in product_category_paths
            for depth in range(Category.steplen, len(path) + 1, Category.steplen)
        }
        return Category.objects.filter(is_active=True, path__in=ancestor_paths).order_by('pk')


class PartTypeSitemap(AvailableCatalogEntitySitemap):
    model = PartType
    product_field = 'part_type_id'
    path_builder = staticmethod(part_type_path)


class BrandSitemap(AvailableCatalogEntitySitemap):
    model = Brand
    product_field = 'brand_id'
    path_builder = staticmethod(brand_path)


class SellerSitemap(AvailableCatalogEntitySitemap):
    model = Seller
    product_field = 'seller_id'
    path_builder = staticmethod(seller_path)


class AvailableVehicleEntitySitemap(Sitemap):
    changefreq = 'weekly'
    priority = 0.6
    model = None
    fitment_field = ''
    path_builder = None

    def items(self):
        fitments = ProductVehicleFitment.objects.filter(
            is_active=True,
            product__is_active=True,
            product__seller__is_active=True,
            product__in_stock=True,
            product__min_price__isnull=False,
            **{self.fitment_field: OuterRef('pk')},
        )
        return self.model.objects.filter(is_active=True).filter(Exists(fitments)).order_by('pk')

    def location(self, obj):
        return self.path_builder(obj)


class MarkSitemap(AvailableVehicleEntitySitemap):
    model = Mark
    fitment_field = 'generation__model__mark_id'
    path_builder = staticmethod(mark_path)


class ModelSitemap(AvailableVehicleEntitySitemap):
    model = Model
    fitment_field = 'generation__model_id'
    path_builder = staticmethod(model_path)

    def items(self):
        return super().items().select_related('mark')


class GenerationSitemap(AvailableVehicleEntitySitemap):
    model = Generation
    fitment_field = 'generation_id'
    path_builder = staticmethod(generation_path)

    def items(self):
        return super().items().select_related('model__mark')


class ProductSitemap(Sitemap):
    changefreq = 'daily'
    priority = 1.0
    limit = SITEMAP_LIMIT

    def items(self):
        return available_products().only('id', 'slug', 'updated_at').order_by('pk')

    def location(self, product):
        return product_path(product)

    def lastmod(self, product):
        return product.updated_at

    def get_latest_lastmod(self):
        # Индекс sitemap не должен читать все товары только ради необязательного lastmod
        return None


class CatalogFilterSitemap(Sitemap):
    """Страницы сочетаний фильтров с доступными товарами"""

    changefreq = 'weekly'
    priority = 0.6
    limit = SITEMAP_LIMIT

    def __init__(self, fields, vehicle=False):
        self.fields = fields
        self.vehicle = vehicle

    def items(self):
        prefix = 'product__' if self.vehicle else ''
        paths = {
            'category': f'{prefix}category',
            'part_type': f'{prefix}part_type',
            'brand': f'{prefix}brand',
            'mark': 'generation__model__mark',
            'model': 'generation__model',
            'generation': 'generation',
        }
        if self.vehicle:
            queryset = ProductVehicleFitment.objects.filter(
                is_active=True,
                product__in=available_products(),
                generation__is_active=True,
                generation__model__is_active=True,
                generation__model__mark__is_active=True,
            )
        else:
            queryset = available_products()
        for field in self.fields:
            queryset = queryset.filter(**{f'{paths[field]}__is_active': True})
        if 'part_type' in self.fields:
            queryset = queryset.filter(**{f'{prefix}part_type__category_id': F(f'{prefix}category_id')})
        columns = {}
        for field in self.fields:
            columns[f'{field}_pk'] = F(f'{paths[field]}__pk')
            columns[f'{field}_slug'] = F(f'{paths[field]}__slug')
        return queryset.order_by().values(**columns).distinct().order_by(*columns)

    def location(self, row):
        objects = {field: SimpleNamespace(pk=row[f'{field}_pk'], slug=row[f'{field}_slug']) for field in self.fields}
        url = urlsplit(canonical_url(SEOContext(**objects)))
        return f'{url.path}?{url.query}' if url.query else url.path


sitemaps = {
    'static': StaticViewSitemap,
    'categories': CategorySitemap,
    'part-types': PartTypeSitemap,
    'brands': BrandSitemap,
    'sellers': SellerSitemap,
    'marks': MarkSitemap,
    'models': ModelSitemap,
    'generations': GenerationSitemap,
    'products': ProductSitemap,
    'category-part-types': partial(CatalogFilterSitemap, ('category', 'part_type')),
    'category-brands': partial(CatalogFilterSitemap, ('category', 'brand')),
    'category-part-type-brands': partial(CatalogFilterSitemap, ('category', 'part_type', 'brand')),
    'category-marks': partial(CatalogFilterSitemap, ('category', 'mark'), vehicle=True),
    'category-models': partial(CatalogFilterSitemap, ('category', 'mark', 'model'), vehicle=True),
    'category-generations': partial(CatalogFilterSitemap, ('category', 'mark', 'model', 'generation'), vehicle=True),
    'category-part-type-marks': partial(CatalogFilterSitemap, ('category', 'part_type', 'mark'), vehicle=True),
    'category-part-type-models': partial(
        CatalogFilterSitemap, ('category', 'part_type', 'mark', 'model'), vehicle=True
    ),
    'category-part-type-generations': partial(
        CatalogFilterSitemap, ('category', 'part_type', 'mark', 'model', 'generation'), vehicle=True
    ),
}

_cached_sitemap_index = cache_page(SITEMAP_CACHE_TTL)(django_sitemap_index)


def can_view_full_sitemap(request) -> bool:
    if settings.LOAD_TEST_MODE or settings.DOMAIN != 'dvig.su':
        return True

    user = request.user
    return bool(user.is_authenticated and user.is_active and user.is_superuser)


def sitemap_index(request):
    if settings.LOAD_TEST_MODE or settings.DOMAIN != 'dvig.su':
        return _cached_sitemap_index(request, sitemaps=sitemaps)

    visible_sitemaps = sitemaps if can_view_full_sitemap(request) else {'static': StaticViewSitemap}
    response = django_sitemap_index(request, sitemaps=visible_sitemaps)
    patch_cache_control(response, private=True, no_store=True)
    return response


def _build_fast_sitemap(request, section):
    """Формирует XML sitemap без медленного построчного Django-шаблона"""

    try:
        sitemap_class = sitemaps[section] if can_view_full_sitemap(request) else StaticViewSitemap
        sitemap = sitemap_class()
        urls = sitemap.get_urls(
            page=request.GET.get('p', 1),
            site=SimpleNamespace(domain=settings.DOMAIN),
            protocol=request.scheme,
        )
    except (KeyError, EmptyPage, PageNotAnInteger) as error:
        raise Http404('Sitemap page not found') from error

    xml = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for url in urls:
        xml.append(f'<url><loc>{escape(url["location"])}</loc>')
        if url['lastmod']:
            xml.append(f'<lastmod>{url["lastmod"].isoformat()}</lastmod>')
        if url['changefreq']:
            xml.append(f'<changefreq>{url["changefreq"]}</changefreq>')
        if url['priority'] is not None:
            xml.append(f'<priority>{url["priority"]}</priority>')
        xml.append('</url>')
    xml.append('</urlset>')

    response = HttpResponse(''.join(xml), content_type='application/xml')
    if settings.DOMAIN == 'dvig.su' and not settings.LOAD_TEST_MODE:
        patch_cache_control(response, private=True, no_store=True)
    else:
        patch_cache_control(response, public=True, max_age=SITEMAP_CACHE_TTL)
    return response


_cached_fast_sitemap = cache_page(SITEMAP_CACHE_TTL)(_build_fast_sitemap)


def fast_sitemap(request, section):
    if (settings.DOMAIN == 'dvig.su' and not settings.LOAD_TEST_MODE) or settings.TESTING:
        return _build_fast_sitemap(request, section)

    return _cached_fast_sitemap(request, section)
